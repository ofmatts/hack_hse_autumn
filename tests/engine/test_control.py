import asyncio

from kontur.contracts import Graph, Step
from kontur.engine import Scheduler
from kontur.engine.control import ConcurrencyLimit, ExecutionPaused, agent_slot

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


class ControlTests(AsyncTestCase):
    async def test_growing_and_shrinking_limit_keep_admitted_workers(self):
        limiter = ConcurrencyLimit(1)
        started = {name: asyncio.Event() for name in ("a", "b", "c")}
        release = {name: asyncio.Event() for name in started}
        draft = Graph(
            "goal",
            (
                node("a"),
                node("b"),
                node("c"),
                node("final", ("a", "b", "c"), search=False),
            ),
        )

        async def execute(task, ctx):
            name = task.node.id
            if name in started:
                started[name].set()
                await release[name].wait()
            return report(name)

        engine = Scheduler(tracer=MemoryTracer(), semaphore=limiter)
        pending = asyncio.create_task(engine.execute(draft, Worker(execute), Recorder(), context()))
        try:
            await entered(started["a"])
            self.assertFalse(started["b"].is_set())
            await limiter.resize(2)
            await entered(started["b"])
            await limiter.resize(1)
            release["a"].set()
            # b is still admitted, so shrinking to one must leave c waiting.
            await asyncio.sleep(0.01)
            self.assertFalse(started["c"].is_set())
            release["b"].set()
            await entered(started["c"])
        finally:
            for event in release.values():
                event.set()
        self.assertEqual((await pending).text, "final")
        self.assertEqual(limiter.active, 0)

    async def test_pause_drains_active_work_and_resume_reuses_committed_reports(self):
        limiter, pause = ConcurrencyLimit(1), asyncio.Event()
        engine = Scheduler(tracer=MemoryTracer(), semaphore=limiter)
        started, release = asyncio.Event(), asyncio.Event()
        records = Recorder()

        async def execute(task, ctx):
            if task.node.id == "a":
                started.set()
                await release.wait()
            return report(task.node.id)

        worker = Worker(execute)
        pending = asyncio.create_task(
            engine.execute(graph(), worker, records, context(), pause=pause)
        )
        await entered(started)
        pause.set()
        self.assertFalse(pending.done())
        release.set()
        with self.assertRaises(ExecutionPaused):
            await pending
        self.assertEqual([task.node.id for task, _ in worker.calls], ["a"])
        self.assertEqual(records.last("a").status, "SUCCEEDED")
        self.assertEqual(limiter.active, 0)
        saved = (records.last("a"), Step("b", "PENDING"), Step("final", "PENDING"))
        result = await engine.execute(graph(), worker, records, context(), initial_steps=saved)
        self.assertEqual(result.text, "final")
        self.assertEqual([task.node.id for task, _ in worker.calls], ["a", "b", "final"])
        self.assertEqual(worker.calls[-1][0].parents[1], ("a", saved[0].report))
        self.assertGreaterEqual(records.last("b").started_ms, saved[0].finished_ms)

    async def test_pause_does_not_wait_for_an_unrelated_run_to_release_its_slot(self):
        limiter, pause = ConcurrencyLimit(1), asyncio.Event()
        await limiter.acquire()
        engine = Scheduler(tracer=MemoryTracer(), semaphore=limiter)
        worker = Worker()
        pending = asyncio.create_task(
            engine.execute(graph(), worker, Recorder(), context(), pause=pause)
        )
        pause.set()
        async with asyncio.timeout(1):
            with self.assertRaises(ExecutionPaused):
                await pending
        self.assertEqual(worker.calls, [])
        self.assertEqual(limiter.active, 1)
        await limiter.release()

    async def test_cancellation_and_simultaneous_pause_do_not_leak_a_slot(self):
        limiter = ConcurrencyLimit(1)
        for paused in (False, True):
            pause = asyncio.Event()
            entered_slot = asyncio.Event()

            async def waiting():
                async with agent_slot(limiter, pause):
                    entered_slot.set()
                    await asyncio.Event().wait()

            pending = asyncio.create_task(waiting())
            await entered(entered_slot)
            if paused:
                pause.set()
            pending.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await pending
            self.assertEqual(limiter.active, 0)
