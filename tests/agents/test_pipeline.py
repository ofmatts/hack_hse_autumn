import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from jsonschema import Draft202012Validator

from kontur.agents import AgentLimits, PlannerAgent, build_research_agents
from kontur.agents.demo import FixtureGateway, FixtureModel, FixturePageReader
from kontur.contracts import DomainError
from kontur.contracts.research import ResearchRequest
from kontur.engine import Graph, Scheduler
from tests.engine.helpers import AsyncTestCase, MemoryTracer, context

from .helpers import Gateway, Model


class PipelineTests(AsyncTestCase):
    def setUp(self):
        self.tracer, self.tools, self.pages = MemoryTracer(), FixtureGateway(), FixturePageReader()
        self.engine = Scheduler(tracer=self.tracer, semaphore=asyncio.Semaphore(2))

    def service(self, **kwargs):
        planner, worker = build_research_agents(
            mode="demo",
            tools=self.tools,
            pages=self.pages,
            tracer=self.tracer,
        )
        return Graph(
            planner=planner,
            worker=worker,
            engine=self.engine,
            tracer=self.tracer,
            max_report_chars=50_000,
            **kwargs,
        )

    async def test_benchmark_prompt_to_self_contained_markdown_without_database(self):
        prompt = "Research the comparison as of September 2023. Include a comparative table."
        result = await self.service().run(prompt)
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertEqual(result.plan.request.query, prompt)
        self.assertIn("# Synthetic", result.markdown)
        self.assertIn("|", result.markdown)
        self.assertIn("https://example.org/demo/", result.markdown)
        self.assertEqual(len(self.tools.calls), 2)
        self.assertEqual(len(self.pages.calls), 2)
        with TemporaryDirectory() as directory:
            target = Path(directory) / "report/demo/idx-2.md"
            target.parent.mkdir(parents=True)
            target.write_text(result.markdown, encoding="utf-8")
            self.assertEqual(target.read_text(encoding="utf-8"), result.markdown)

    async def test_editable_mode_uses_saved_prompt_and_does_not_execute_during_prepare(self):
        service = self.service()
        draft = await service.prepare(
            "original period and requirements", system_prompt="prefer tables"
        )
        self.assertEqual(self.tools.calls, [])
        self.assertEqual(self.pages.calls, [])
        changed = replace(draft.graph.nodes[0], instruction="Focus on implementation barriers")
        revised = service.revise(draft, (changed, *draft.graph.nodes[1:]))
        result = await service.execute(revised)
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertEqual(result.plan.request.system_prompt, "prefer tables")
        self.assertEqual(result.plan.version, 2)

    async def test_multistage_plan_analyzes_parents_without_searching_again(self):
        model = FixtureModel()
        original = model.complete
        stages = (
            ("demand", "Исследовать спрос на шины", [], True),
            ("supply", "Изучить поставщиков шин", [], True),
            ("legal", "Проверить требования к продаже шин", [], True),
            ("economics", "Оценить экономику шинного магазина", ["demand", "supply"], False),
            ("decision", "Подготовить рекомендации по запуску", ["economics", "legal"], False),
        )

        async def complete(template, payload, ctx):
            raw = await original(template, payload, ctx)
            if template == "planner.v2":
                value = json.loads(raw)
                value["nodes"] = [
                    {
                        "id": name,
                        "role": title,
                        "instruction": title + ". Используй выводы входных этапов.",
                        "depends_on": parents,
                        "calls": [{"tool": "web.search", "query": title}] if search else [],
                    }
                    for name, title, parents, search in stages
                ]
                return json.dumps(value, ensure_ascii=False)
            return raw

        model.complete = complete
        planner, worker = build_research_agents(
            mode="live", tools=self.tools, pages=self.pages, tracer=self.tracer, model_adapter=model
        )
        service = Graph(
            planner=planner, worker=worker, engine=self.engine, tracer=self.tracer,
            max_report_chars=50_000,
        )
        draft = await service.prepare("Проанализируй открытие бизнеса по продаже шин")
        self.assertEqual(self.tools.calls, [])
        self.assertEqual([node.role for node in draft.graph.nodes], [s[1] for s in stages])
        result = await service.execute(draft)
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertEqual(len(self.tools.calls), 3)
        analysis = next(
            payload for template, payload, _ in model.calls
            if template == "researcher.v2" and payload["node"]["id"] == "economics"
        )
        self.assertEqual(
            {parent["node_id"] for parent in analysis["parents"]}, {"demand", "supply"}
        )
        self.assertEqual(analysis["documents"], [])
        final = next(payload for template, payload, _ in model.calls if template == "synthesis.v2")
        self.assertEqual({parent["node_id"] for parent in final["parents"]}, {"economics", "legal"})
        self.assertEqual(len(final["sources"]), 3)
        for source in final["sources"]:
            self.assertIn(source["url"], result.markdown)

    async def test_execution_scope_can_authorize_calls_in_memory_and_clean_up(self):
        active, states, events = {}, {}, []
        tools = self.tools
        original_invoke = tools.invoke

        @asynccontextmanager
        async def scope(plan, ctx):
            active[ctx.run_id] = plan
            events.append("open")
            try:
                yield
            finally:
                active.pop(ctx.run_id)
                events.append("close")

        async def record(step, ctx):
            self.assertIn(ctx.run_id, active)
            states[ctx.run_id, step.node_id] = step.status

        async def invoke(call, index, ctx):
            self.assertEqual(states[ctx.run_id, ctx.node_id], "RUNNING")
            node = next(node for node in active[ctx.run_id].graph.nodes if node.id == ctx.node_id)
            self.assertEqual(node.calls[index], call)
            return await original_invoke(call, index, ctx)

        tools.invoke = invoke
        result = await self.service(execution_scope=scope).run("query", on_step=record)
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertEqual(active, {})
        self.assertEqual(events, ["open", "close"])

    async def test_planner_bans_survive_editing_and_reach_page_reader(self):
        model = FixtureModel()
        original = model.complete

        async def complete(template, payload, ctx):
            raw = await original(template, payload, ctx)
            if template == "planner.v2":
                value = json.loads(raw)
                value["excluded_sources"] = ["https://example.org/banned"]
                return json.dumps(value)
            return raw

        model.complete = complete
        planner, worker = build_research_agents(
            mode="live", tools=self.tools, pages=self.pages, tracer=self.tracer, model_adapter=model
        )
        service = Graph(
            planner=planner,
            worker=worker,
            engine=self.engine,
            tracer=self.tracer,
            max_report_chars=50_000,
        )
        plan = await service.prepare("Research this. Do not use https://example.org/banned")
        revised = service.revise(plan, plan.graph.nodes)
        result = await service.execute(revised)
        self.assertEqual(result.status, "SUCCEEDED")
        self.assertEqual(result.plan.excluded_sources, ("https://example.org/banned",))
        for _, kwargs in self.pages.calls:
            self.assertEqual(kwargs["excluded_sources"], ("https://example.org/banned",))

    async def test_missing_live_reader_and_wrong_modes_do_not_fall_back_to_demo(self):
        for mode, expected in (("live", DomainError), ("other", ValueError)):
            with self.subTest(mode=mode), self.assertRaises(expected):
                build_research_agents(mode=mode, tools=self.tools, tracer=self.tracer)

    async def test_missing_catalog_or_oversized_input_prevents_model_call(self):
        request = ResearchRequest("query", None, None, 1000)
        for names, limits, code in (
            ((), AgentLimits(), "TOOLS_UNAVAILABLE"),
            (("pdf.read",), AgentLimits(), "TOOLS_UNAVAILABLE"),
            (("web.search",), AgentLimits(max_input_chars=10), "CONTEXT_LIMIT"),
        ):
            model = Model()
            planner = PlannerAgent(
                model=model, tools=Gateway(available=names), tracer=self.tracer, limits=limits
            )
            with self.subTest(names=names), self.assertRaises(DomainError) as caught:
                await planner.propose(request, context())
            self.assertEqual(caught.exception.code, code)
            self.assertEqual(model.calls, [])

    async def test_v2_contract_schema_accepts_actual_fixture_outputs(self):
        model = FixtureModel()
        outputs = []
        original = model.complete

        async def complete(template, payload, ctx):
            raw = await original(template, payload, ctx)
            outputs.append((template, json.loads(raw)))
            return raw

        model.complete = complete
        planner, worker = build_research_agents(
            mode="live", tools=self.tools, pages=self.pages, tracer=self.tracer, model_adapter=model
        )
        service = Graph(
            planner=planner,
            worker=worker,
            engine=self.engine,
            tracer=self.tracer,
            max_report_chars=50_000,
        )
        self.assertEqual((await service.run("query")).status, "SUCCEEDED")
        schema = json.loads(
            (Path(__file__).parents[2] / "docs/contracts/research-model.schema.json").read_text()
        )
        names = {"planner.v2": "Proposal", "researcher.v2": "Analysis", "synthesis.v2": "Synthesis"}
        for template, output in outputs:
            selected = {"$defs": schema["$defs"], "$ref": f"#/$defs/{names[template]}"}
            Draft202012Validator(selected).validate(output)

    async def test_complete_pipeline_through_real_chat_adapter_and_mock_http(self):
        fixture = FixtureModel()
        requests = []

        async def handler(request):
            requests.append(request)
            body = json.loads(request.content)
            payload = json.loads(body["messages"][1]["content"])
            if "available_tools" in payload:
                template = "planner.v2"
            else:
                template = "researcher.v2" if payload["node"]["calls"] else "synthesis.v2"
            raw = await fixture.complete(template, payload, context())
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {"content": raw},
                            "finish_reason": "stop",
                        }
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            planner, worker = build_research_agents(
                mode="live",
                tools=self.tools,
                pages=self.pages,
                tracer=self.tracer,
                client=client,
                endpoint="https://provider.example/v1/chat/completions",
                model="configured-model",
                api_key="PRIVATE-KEY",
            )
            service = Graph(
                planner=planner,
                worker=worker,
                engine=self.engine,
                tracer=self.tracer,
                max_report_chars=50_000,
            )
            result = await service.run("Research all requirements as of September 2023.")
            self.assertEqual(result.status, "SUCCEEDED")
            self.assertIn("Sources", result.markdown)
            self.assertFalse(client.is_closed)
        self.assertEqual(len(requests), 4)
        self.assertEqual(len(self.pages.calls), 2)
        self.assertNotIn("PRIVATE-KEY", repr(self.tracer.events))
