import asyncio

from kontur.contracts import DomainError, Graph
from kontur.engine import Scheduler

from .helpers import (
    AsyncTestCase,
    MemoryTracer,
    Recorder,
    Worker,
    context,
    entered,
    graph,
    node,
    report,
)


class SchedulerTests(AsyncTestCase):
    def setUp(self):
        self.tracer = MemoryTracer()
        self.engine = Scheduler(tracer=self.tracer, semaphore=asyncio.Semaphore(2))
        self.record = Recorder()

    async def test_invalid_graph_never_calls_worker_or_state_callback(self):
        worker = Worker()
        with self.assertRaises(DomainError):
            await self.engine.execute(Graph("goal", (node("a"),)), worker, self.record, context())
        self.assertEqual(worker.calls, [])
        self.assertEqual(self.record.records, [])

    async def test_parallel_branches_wait_for_all_inputs_in_declared_order(self):
        started = {name: asyncio.Event() for name in ("a", "b", "final")}
        release = asyncio.Event()
        outputs = {name: report(name) for name in started}

        async def execute(task, ctx):
            started[task.node.id].set()
            if not task.is_final:
                await release.wait()
            else:
                self.assertEqual(task.parents, (("b", outputs["b"]), ("a", outputs["a"])))
            return outputs[task.node.id]

        parent = context()
        worker = Worker(execute)
        pending = asyncio.create_task(self.engine.execute(graph(), worker, self.record, parent))
        try:
            await entered(started["a"], started["b"])
            self.assertFalse(started["final"].is_set())
        finally:
            release.set()
        self.assertIs(await pending, outputs["final"])
        contexts = [ctx for _, ctx in worker.calls]
        self.assertEqual(len({ctx.span_id for ctx in contexts}), 3)
        self.assertTrue(all(ctx.parent_span_id == parent.span_id for ctx in contexts))
        self.assertTrue(all(ctx.trace_id == parent.trace_id for ctx in contexts))
        self.assertTrue(all(ctx.node_id == task.node.id for task, ctx in worker.calls))

    async def test_ready_descendant_does_not_wait_for_unrelated_branch(self):
        started = {name: asyncio.Event() for name in ("a", "b", "c")}
        release_a, release_b = asyncio.Event(), asyncio.Event()
        draft = Graph(
            "goal",
            (
                node("a"),
                node("b"),
                node("c", ("a",), search=False),
                node("final", ("b", "c"), search=False),
            ),
        )

        async def execute(task, ctx):
            name = task.node.id
            if name in started:
                started[name].set()
            if name == "a":
                await release_a.wait()
            if name == "b":
                await release_b.wait()
            return report(name)

        pending = asyncio.create_task(
            self.engine.execute(draft, Worker(execute), self.record, context())
        )
        try:
            await entered(started["a"], started["b"])
            release_a.set()
            await entered(started["c"])
            self.assertFalse(release_b.is_set())
        finally:
            release_a.set()
            release_b.set()
        self.assertEqual((await pending).text, "final")

    async def test_two_runs_share_the_same_concurrency_limit(self):
        release, full = asyncio.Event(), asyncio.Event()
        active = peak = 0

        async def execute(task, ctx):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            if active == 2:
                full.set()
            try:
                await release.wait()
                return report(task.node.id)
            finally:
                active -= 1

        worker = Worker(execute)
        pending = [
            asyncio.create_task(self.engine.execute(graph(), worker, Recorder(), context()))
            for _ in range(2)
        ]
        try:
            await entered(full)
            self.assertEqual(active, 2)
        finally:
            release.set()
        results = await asyncio.gather(*pending)
        self.assertTrue(all(result.text == "final" for result in results))
        self.assertEqual(peak, 2)

    async def test_failed_branch_preserves_neighbor_and_skips_final(self):
        neighbor_started, release = asyncio.Event(), asyncio.Event()

        async def execute(task, ctx):
            if task.node.id == "a":
                raise DomainError("PROVIDER_ERROR", "provider details stay private")
            if task.node.id == "b":
                neighbor_started.set()
                await release.wait()
            return report(task.node.id)

        worker = Worker(execute)
        pending = asyncio.create_task(self.engine.execute(graph(), worker, self.record, context()))
        try:
            await entered(neighbor_started)
            self.assertFalse(pending.done())
        finally:
            release.set()
        self.assertIsNone(await pending)
        self.assertEqual(self.record.last("a").error_code, "PROVIDER_ERROR")
        self.assertEqual(self.record.last("b").report.text, "b")
        self.assertEqual(self.record.last("final").status, "SKIPPED")
        self.assertEqual(self.record.last("final").error_code, "UPSTREAM_FAILED")
        self.assertNotIn("final", [task.node.id for task, _ in worker.calls])
        self.assertNotIn("final", [ctx.node_id for ctx, _, _ in self.tracer.events])

    async def test_start_must_be_committed_before_worker_is_called(self):
        recording, commit = asyncio.Event(), asyncio.Event()
        worker = Worker()

        async def record(step, ctx):
            if step.node_id == "a" and step.status == "RUNNING":
                recording.set()
                await commit.wait()
            await self.record(step, ctx)

        pending = asyncio.create_task(self.engine.execute(graph(), worker, record, context()))
        try:
            await entered(recording)
            self.assertNotIn("a", [task.node.id for task, _ in worker.calls])
        finally:
            commit.set()
        await pending

    async def test_success_must_be_committed_before_children_are_unblocked(self):
        saving, commit = asyncio.Event(), asyncio.Event()
        worker = Worker()

        async def record(step, ctx):
            if step.node_id == "a" and step.status == "SUCCEEDED":
                saving.set()
                await commit.wait()
            await self.record(step, ctx)

        pending = asyncio.create_task(self.engine.execute(graph(), worker, record, context()))
        try:
            await entered(saving)
            self.assertNotIn("final", [task.node.id for task, _ in worker.calls])
        finally:
            commit.set()
        await pending

    async def test_failed_start_write_escapes_and_prevents_its_worker(self):
        worker = Worker()

        async def record(step, ctx):
            if step.node_id == "a":
                raise DomainError("STORAGE_UNAVAILABLE", "storage failure")

        with self.assertRaises(ExceptionGroup) as caught:
            await self.engine.execute(graph(), worker, record, context())
        self.assertTrue(caught.exception.subgroup(DomainError))
        self.assertNotIn("a", [task.node.id for task, _ in worker.calls])

    async def test_failed_success_write_escapes_without_running_children(self):
        worker = Worker()

        async def record(step, ctx):
            if step.node_id == "a" and step.status == "SUCCEEDED":
                raise RuntimeError("write failed")

        with self.assertRaises(ExceptionGroup):
            await self.engine.execute(graph(), worker, record, context())
        self.assertNotIn("final", [task.node.id for task, _ in worker.calls])

    async def test_programming_errors_are_not_mislabeled_as_provider_failures(self):
        async def execute(task, ctx):
            raise RuntimeError("implementation bug")

        with self.assertRaises(ExceptionGroup) as caught:
            await self.engine.execute(graph(), Worker(execute), self.record, context())
        self.assertTrue(caught.exception.subgroup(RuntimeError))

    async def test_timeout_and_invalid_result_are_contained(self):
        for bad in ("timeout", "invalid"):
            with self.subTest(bad=bad):

                async def execute(task, ctx, bad=bad):
                    if task.node.id == "a":
                        if bad == "timeout":
                            await asyncio.Event().wait()
                        return None
                    return report(task.node.id)

                engine = Scheduler(
                    tracer=self.tracer, semaphore=asyncio.Semaphore(2), node_timeout=0.01
                )
                records = Recorder()
                self.assertIsNone(
                    await engine.execute(graph(), Worker(execute), records, context())
                )
                expected = "NODE_TIMEOUT" if bad == "timeout" else "INVALID_OUTPUT"
                self.assertEqual(records.last("a").error_code, expected)
                self.assertEqual(records.last("b").status, "SUCCEEDED")

    async def test_cancellation_releases_slots_for_a_later_run(self):
        starts = {name: asyncio.Event() for name in ("a", "b")}

        async def execute(task, ctx):
            starts[task.node.id].set()
            await asyncio.Event().wait()

        pending = asyncio.create_task(
            self.engine.execute(graph(), Worker(execute), self.record, context())
        )
        await entered(*starts.values())
        pending.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        async with asyncio.timeout(2):
            result = await self.engine.execute(graph(), Worker(), Recorder(), context())
        self.assertEqual(result.text, "final")
