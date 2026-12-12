import asyncio
from dataclasses import replace

from kontur.contracts import DomainError, Report, Source
from kontur.contracts.research import ResearchProposal
from kontur.engine import Graph, Scheduler

from .helpers import AsyncTestCase, MemoryTracer, Planner, Worker, entered, node, report


class ResearchGraphTests(AsyncTestCase):
    def setUp(self):
        self.tracer = MemoryTracer()
        self.planner = Planner()
        self.worker = Worker()
        self.engine = Scheduler(tracer=self.tracer, semaphore=asyncio.Semaphore(2))
        self.graph = Graph(
            planner=self.planner,
            worker=self.worker,
            engine=self.engine,
            tracer=self.tracer,
            max_report_chars=20_000,
        )

    async def test_benchmark_prompt_is_sufficient_and_preserved_for_every_worker(self):
        prompt = "\n" + "Исследуй социальную защиту. " * 200
        prompt += "\nПериод: сентябрь 2023. Не используй эталонную статью.\n"
        result = await self.graph.run(prompt)
        self.assertEqual(self.planner.requests[0].query, prompt)
        self.assertIsNone(self.planner.requests[0].characteristics)
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertEqual(result.plan.graph.goal, prompt)
        self.assertEqual(result.plan.target_report_chars, 1000)
        self.assertEqual(len(result.steps), 3)
        for task, ctx in self.worker.calls:
            self.assertEqual(task.goal, prompt)
            self.assertIs(task.request, result.plan.request)
            self.assertEqual(task.target_report_chars, 1000)
            self.assertEqual(ctx.trace_id, result.trace_id)
            self.assertEqual(ctx.run_id, result.run_id)

    async def test_prepare_and_revise_never_execute_workers_or_replan(self):
        plan = await self.graph.prepare("original prompt", characteristics="official sources")
        self.assertEqual(self.worker.calls, [])
        edited = replace(plan.graph.nodes[0], instruction="Focus on India")
        revised = self.graph.revise(plan, (edited, *plan.graph.nodes[1:]))
        self.assertEqual(revised.version, 2)
        self.assertEqual(revised.plan_id, plan.plan_id)
        self.assertEqual(revised.request, plan.request)
        self.assertNotEqual(plan.graph.nodes[0].instruction, edited.instruction)
        self.assertEqual(len(self.planner.requests), 1)
        self.assertEqual(self.worker.calls, [])
        result = await self.graph.execute(revised)
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertEqual(len(self.planner.requests), 1)
        self.assertEqual(self.worker.calls[0][0].node.instruction, "Focus on India")

    async def test_temporarily_sequential_draft_can_be_saved_but_not_executed(self):
        plan = await self.graph.prepare("prompt")
        revised = self.graph.revise(
            plan,
            (
                node("a"),
                node("b", ("a",)),
                node("final", ("b",), search=False),
            ),
        )
        with self.assertRaises(DomainError) as caught:
            await self.graph.execute(revised)
        self.assertEqual(caught.exception.code, "PARALLEL_REQUIRED")
        self.assertEqual(self.worker.calls, [])

    async def test_invalid_parameters_are_rejected_before_planning(self):
        cases = (
            {"query": " "},
            {"query": "x", "characteristics": []},
            {"query": "x", "system_prompt": {}},
            {"query": "x", "max_report_chars": 0},
            {"query": "x", "max_report_chars": 20_001},
            {"query": "x", "max_report_chars": True},
            {"query": "x", "target_report_chars": 0},
            {"query": "x", "target_report_chars": True},
            {"query": "x", "target_report_chars": "unlimited"},
            {"query": "x", "max_report_chars": 10, "target_report_chars": 11},
        )
        for parameters in cases:
            with self.subTest(parameters=parameters), self.assertRaises(DomainError) as caught:
                await self.graph.run(**parameters)
            self.assertEqual(caught.exception.code, "INVALID_INPUT")
        self.assertEqual(self.planner.requests, [])
        self.assertEqual(self.worker.calls, [])

    async def test_explicit_target_and_prompt_addition_reach_all_workers(self):
        result = await self.graph.run(
            "research",
            characteristics="compare programs",
            system_prompt="write in Russian",
            max_report_chars=500,
            target_report_chars=400,
        )
        self.assertEqual(result.plan.target_report_chars, 400)
        for task, _ in self.worker.calls:
            self.assertEqual(task.request.characteristics, "compare programs")
            self.assertEqual(task.request.system_prompt, "write in Russian")
            self.assertEqual(task.request.max_report_chars, 500)
            self.assertEqual(task.target_report_chars, 400)

    async def test_out_of_bounds_automatic_target_is_an_invalid_proposal(self):
        self.planner.target = 20_001
        with self.assertRaises(DomainError) as caught:
            await self.graph.run("research")
        self.assertEqual(caught.exception.code, "PLANNER_INVALID")
        self.assertEqual(self.worker.calls, [])

    async def test_invalid_proposal_does_not_create_an_executable_plan(self):
        async def propose(request, ctx):
            return ResearchProposal((node("a"),), 100)

        self.planner.function = propose
        with self.assertRaises(DomainError) as caught:
            await self.graph.prepare("research")
        self.assertEqual(caught.exception.code, "PLANNER_INVALID")
        self.assertEqual(caught.exception.path, "/nodes/0/calls")
        self.assertEqual(self.worker.calls, [])

    async def test_invalid_planner_json_maps_to_planner_error_without_raw_content(self):
        async def propose(request, ctx):
            raise DomainError("INVALID_OUTPUT", "raw model content", "/nodes")

        self.planner.function = propose
        with self.assertRaises(DomainError) as caught:
            await self.graph.run("research")
        self.assertEqual(caught.exception.code, "PLANNER_INVALID")
        self.assertEqual(caught.exception.path, "/nodes")
        self.assertNotIn("raw model content", str(caught.exception))
        self.assertEqual(self.worker.calls, [])

    async def test_execution_rejects_replaced_prompt_or_limit(self):
        plan = await self.graph.prepare("original")
        tampered = (
            replace(plan, graph=replace(plan.graph, goal="different prompt")),
            replace(plan, request=replace(plan.request, max_report_chars=100_000)),
            replace(plan, target_report_chars=20_001),
        )
        for invalid in tampered:
            with self.subTest(plan=invalid), self.assertRaises(DomainError):
                await self.graph.execute(invalid)
        self.assertEqual(self.worker.calls, [])

    async def test_final_markdown_contains_citation_destinations(self):
        source = Source(
            "S-0123456789abcdef",
            "web.search",
            "https://example.org/evidence",
            "https://example.org/evidence",
            "Public report",
            "Synthetic evidence",
        )

        async def execute(task, ctx):
            return Report("Claim [S-0123456789abcdef]", (), (), (source,))

        self.worker.function = execute
        result = await self.graph.run("research")
        self.assertIn(source.url, result.markdown)
        self.assertIn(source.id, result.markdown)
        self.assertEqual(result.report.sources, (source,))

    async def test_source_list_counts_toward_final_length_limit(self):
        source = Source(
            "S-0123456789abcdef",
            "web.search",
            "https://example.org/evidence",
            "https://example.org/evidence",
            "Report",
            "Synthetic evidence",
        )

        async def execute(task, ctx):
            return Report("ok", (), (), (source,)) if task.is_final else report("ok")

        self.worker.function = execute
        result = await self.graph.run("research", max_report_chars=10, target_report_chars=5)
        self.assertEqual(result.status, "FAILED")
        self.assertEqual(result.error_code, "BRANCH_FAILED")
        self.assertIsNone(result.markdown)
        steps = {step.node_id: step for step in result.steps}
        self.assertEqual(steps["final"].error_code, "OUTPUT_LIMIT")
        self.assertEqual(steps["a"].report.text, "ok")
        self.assertEqual(steps["b"].status, "SUCCEEDED")

    async def test_report_can_exceed_old_limit_and_counts_unicode_characters(self):
        async def execute(task, ctx):
            return report("я" * 7000) if task.is_final else report()

        self.worker.function = execute
        result = await self.graph.run("research", max_report_chars=7000, target_report_chars=7000)
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertEqual(len(result.markdown), 7000)
        self.assertEqual(len(result.markdown.encode("utf-8")), 14_000)

    async def test_two_concurrent_requests_do_not_share_request_state(self):
        roots_entered, release = asyncio.Event(), asyncio.Event()
        active = 0

        async def execute(task, ctx):
            nonlocal active
            if not task.is_final:
                active += 1
                if active == 2:
                    roots_entered.set()
                await release.wait()
            return report(task.request.query)

        self.worker.function = execute
        runs = [
            asyncio.create_task(self.graph.run(query, characteristics=query))
            for query in ("first", "second")
        ]
        try:
            await entered(roots_entered)
        finally:
            release.set()
        first, second = await asyncio.gather(*runs)
        self.assertEqual(first.markdown, "first")
        self.assertEqual(second.markdown, "second")
        self.assertNotEqual(first.run_id, second.run_id)
        self.assertNotEqual(first.trace_id, second.trace_id)
        for task, _ in self.worker.calls:
            self.assertEqual(task.request.query, task.request.characteristics)

    async def test_planning_timeout_is_finite_and_never_starts_workers(self):
        async def propose(request, ctx):
            await asyncio.Event().wait()

        self.planner.function = propose
        service = Graph(
            planner=self.planner,
            worker=self.worker,
            engine=self.engine,
            tracer=self.tracer,
            max_report_chars=1000,
            planning_timeout=0.01,
        )
        with self.assertRaises(DomainError) as caught:
            await service.run("research")
        self.assertEqual(caught.exception.code, "PLANNER_TIMEOUT")
        self.assertEqual(self.worker.calls, [])

    async def test_state_callback_failure_does_not_produce_a_success_result(self):
        async def record(step, ctx):
            raise RuntimeError("write failed")

        with self.assertRaises(ExceptionGroup):
            await self.graph.run("research", on_step=record)
        self.assertEqual(self.worker.calls, [])

    async def test_slow_state_write_does_not_inflate_measured_worker_parallelism(self):
        saving_a, saved_b, commit = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def record(step, ctx):
            if step.node_id == "a" and step.status == "SUCCEEDED":
                saving_a.set()
                await commit.wait()
            if step.node_id == "b" and step.status == "SUCCEEDED":
                saved_b.set()

        pending = asyncio.create_task(self.graph.run("research", on_step=record))
        try:
            await entered(saving_a, saved_b)
        finally:
            commit.set()
        result = await pending
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertEqual(result.peak_parallel, 1)
