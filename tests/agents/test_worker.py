import json

from kontur.agents import AgentLimits, ResearchWorker
from kontur.agents.demo import FixturePageReader
from kontur.contracts import DomainError, Query, Report
from kontur.contracts.research import PageContent
from tests.engine.helpers import AsyncTestCase, MemoryTracer

from .helpers import Gateway, Model, claim_output, ctx, source, task


class WorkerTests(AsyncTestCase):
    def setUp(self):
        self.source = source()
        self.tools = Gateway((self.source,))
        self.pages = FixturePageReader()
        self.model = Model(claim_output([self.source]))
        self.tracer = MemoryTracer()
        self.worker = ResearchWorker(
            model=self.model, tools=self.tools, pages=self.pages, tracer=self.tracer
        )

    async def test_full_page_text_reaches_model_before_analysis(self):
        complete_text = "Long full page content. " * 100

        async def read(source, **kwargs):
            return PageContent(source, complete_text)

        self.pages.read = read
        report = await self.worker.execute(task(), ctx())
        self.assertEqual(report.sources, (self.source,))
        template, payload, _ = self.model.calls[0]
        self.assertEqual(template, "researcher.v2")
        self.assertEqual(payload["documents"][0]["text"], complete_text)
        self.assertEqual(payload["request"]["query"], "Investigate the question")

    async def test_prohibited_source_is_filtered_before_page_read_or_model(self):
        blocked = source("banned", excerpt="Never give this text to the model")
        self.tools.sources = (blocked, self.source)
        await self.worker.execute(task(exclusions=(blocked.url,)), ctx())
        self.assertEqual([item[0].id for item in self.pages.calls], [self.source.id])
        self.assertNotIn("Never give this text", json.dumps(self.model.calls[0][1]))

    async def test_no_allowed_evidence_prevents_model_and_page_calls(self):
        for returned, bans in (((), ()), ((self.source,), (self.source.title,))):
            self.tools.sources = returned
            with self.subTest(returned=returned), self.assertRaises(DomainError) as caught:
                await self.worker.execute(task(exclusions=bans), ctx())
            self.assertEqual(caught.exception.code, "NO_EVIDENCE")
        self.assertEqual(self.pages.calls, [])
        self.assertEqual(self.model.calls, [])

    async def test_page_reader_cannot_change_identity_or_return_truncated_content(self):
        for page, code in (
            (PageContent(source("other"), "text"), "SOURCE_COLLISION"),
            (PageContent(self.source, "text", complete=False), "CONTEXT_LIMIT"),
            (PageContent(self.source, ""), "TOOL_BAD_RESPONSE"),
        ):

            async def read(source, page=page, **kwargs):
                return page

            self.pages.read = read
            with self.subTest(page=page), self.assertRaises(DomainError) as caught:
                await self.worker.execute(task(), ctx())
            self.assertEqual(caught.exception.code, code)
        self.assertEqual(self.model.calls, [])

    async def test_page_and_aggregate_context_limits_apply_to_any_model(self):
        async def read(source, **kwargs):
            return PageContent(source, "x" * 1000)

        self.pages.read = read
        for limits in (AgentLimits(max_page_chars=10), AgentLimits(max_input_chars=100)):
            worker = ResearchWorker(
                model=self.model,
                tools=self.tools,
                pages=self.pages,
                tracer=self.tracer,
                limits=limits,
            )
            with self.subTest(limits=limits), self.assertRaises(DomainError) as caught:
                await worker.execute(task(), ctx())
            self.assertEqual(caught.exception.code, "CONTEXT_LIMIT")
        self.assertEqual(self.model.calls, [])

    async def test_only_approved_calls_are_executed_and_duplicate_pages_read_once(self):
        calls = (Query("web.search", "first query"), Query("web.search", "second query"))
        self.model.value = json.dumps(
            {"claims": [{"text": "1200 bicycles", "source_ids": [self.source.id]}], "gaps": []}
        )
        await self.worker.execute(task(calls=calls), ctx())
        self.assertEqual(
            [(call, index) for call, index, _ in self.tools.calls], list(zip(calls, (0, 1)))
        )
        self.assertEqual(len(self.pages.calls), 1)
        self.assertEqual(len(self.model.calls), 1)

    async def test_tool_commands_in_model_output_are_not_executed(self):
        self.model.value = json.dumps({"claims": [], "gaps": [], "tool": "new_search"})
        with self.assertRaises(DomainError) as caught:
            await self.worker.execute(task(), ctx())
        self.assertEqual(caught.exception.code, "INVALID_OUTPUT")
        self.assertEqual(len(self.tools.calls), 1)

    async def test_synthesis_never_searches_and_preserves_parent_order(self):
        other = source("two")
        parents = (
            ("second", Report("second", (), (), (other,))),
            ("first", Report("first", (), (), (self.source,))),
        )
        self.model.value = json.dumps(
            {
                "title": "Report",
                "sections": [
                    {
                        "heading": "Analysis",
                        "paragraphs": [
                            {
                                "text": "Both groups contribute.",
                                "source_ids": [other.id, self.source.id],
                            }
                        ],
                        "tables": [],
                    }
                ],
                "gaps": [],
            }
        )
        result = await self.worker.execute(task(final=True, parents=parents), ctx())
        self.assertTrue(result.text.startswith("# Report"))
        self.assertEqual(self.tools.calls, [])
        self.assertEqual(self.pages.calls, [])
        self.assertEqual(
            [item["node_id"] for item in self.model.calls[0][1]["parents"]], ["second", "first"]
        )

    async def test_brief_has_no_external_facts_and_final_without_evidence_fails(self):
        self.model.value = '{"brief":"Define the research criteria."}'
        result = await self.worker.execute(task(calls=()), ctx())
        self.assertEqual(result.sources, ())
        self.assertEqual(self.model.calls[0][0], "brief.v2")
        with self.assertRaises(DomainError) as caught:
            await self.worker.execute(task(final=True), ctx())
        self.assertEqual(caught.exception.code, "NO_EVIDENCE")

    async def test_existing_task_cannot_silently_drop_research_parameters(self):
        from kontur.contracts import Task
        from tests.engine.helpers import node

        with self.assertRaises(DomainError) as caught:
            await self.worker.execute(Task("goal", node("a"), (), False), ctx())
        self.assertEqual(caught.exception.code, "INVALID_INPUT")

    async def test_source_group_from_every_parent_is_required(self):
        other = source("two")
        parents = (
            ("one", Report("one", (), (), (self.source,))),
            ("two", Report("two", (), (), (other,))),
        )
        no_calls = task(calls=(), parents=parents)
        with self.assertRaises(DomainError) as caught:
            await self.worker.execute(no_calls, ctx())
        self.assertEqual(caught.exception.code, "MISSING_COVERAGE")

    async def test_unreachable_page_is_not_replaced_with_snippet_and_other_pages_survive(self):
        missing = source("missing", excerpt="Never use this snippet as full evidence")
        self.tools.sources = (missing, self.source)
        original_read = self.pages.read

        async def read(source, **kwargs):
            if source.id == missing.id:
                raise DomainError("TOOL_TIMEOUT", "private provider message")
            return await original_read(source, **kwargs)

        self.pages.read = read
        result = await self.worker.execute(task(), ctx())
        self.assertEqual(result.sources, (self.source,))
        self.assertIn("TOOL_TIMEOUT", result.text)
        self.assertNotIn("private provider message", result.text)
        self.assertNotIn("Never use this snippet", json.dumps(self.model.calls[0][1]))
        self.assertEqual(
            self.model.calls[0][1]["unavailable_sources"], {missing.id: "TOOL_TIMEOUT"}
        )
