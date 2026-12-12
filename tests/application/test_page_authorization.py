import asyncio
from contextlib import aclosing
from dataclasses import asdict, replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from uuid import uuid4

from kontur.agents import build_research_agents
from kontur.contracts import Context, DomainError
from kontur.engine import Graph, Scheduler
from kontur.integrations.gateway import ToolGateway
from kontur.integrations.mcp import McpClient
from kontur.integrations.scope import ExecutionRegistry
from tests.application.support import RUN, TOOLS, Services
from tests.engine.helpers import MemoryTracer


class PageAuthorizationTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.services = Services()
        self.client = AsyncMock()
        self.client.available.return_value = ("web.search", "web.read")
        self.client.version = "1.0.0"
        self.client.call.return_value = TOOLS["session"][6]["result"]["structuredContent"][
            "sources"
        ]
        self.run = replace(RUN, status="RUNNING", steps=(replace(RUN.steps[0], status="RUNNING"),))
        self.services.store.read.return_value = self.run
        self.gateway = ToolGateway(self.services.store, self.client, self.services.tracer, "demo")
        self.ctx = Context(
            RUN.trace_id,
            str(uuid4()),
            plan_id=RUN.snapshot.plan_id,
            run_id=RUN.id,
            node_id="demand",
        )
        self.origin = RUN.snapshot.graph.nodes[0].calls[0]
        (self.source,) = await self.gateway.invoke(self.origin, 0, self.ctx)
        self.client.read_page.return_value = dict(
            source=asdict(self.source), text="Full text", complete=True
        )

    async def read(self, source=None, **kwargs):
        return await self.gateway.read(
            source or self.source,
            origin=self.origin,
            call_index=0,
            excluded_sources=(),
            ctx=self.ctx,
            **kwargs,
        )

    async def test_only_issued_source_once_and_context_checked(self):
        with self.assertRaises(DomainError) as caught:
            await self.read(replace(self.source, title="forged"))
        self.assertEqual(caught.exception.code, "TOOL_NOT_APPROVED")
        self.client.read_page.assert_not_awaited()
        page = await self.read()
        self.assertEqual(page.text, "Full text")
        with self.assertRaises(DomainError):
            await self.read()
        self.client.read_page.assert_awaited_once()
        self.gateway.release_run(RUN.id)
        self.assertFalse(self.gateway.evidence)
        self.assertFalse(self.gateway.read_ids)

    async def test_changed_run_and_exclusions_are_not_read(self):
        for change in (replace(self.ctx, trace_id=str(uuid4())), replace(self.ctx, attempt=2)):
            with self.assertRaises(DomainError):
                await self.gateway.read(
                    self.source, origin=self.origin, call_index=0, excluded_sources=(), ctx=change
                )
        with self.assertRaises(DomainError):
            await self.gateway.read(
                self.source,
                origin=self.origin,
                call_index=0,
                excluded_sources=("changed",),
                ctx=self.ctx,
            )
        self.services.store.read.return_value = replace(self.run, status="FAILED")
        with self.assertRaises(DomainError):
            await self.read()
        self.client.read_page.assert_not_awaited()

    async def test_partial_or_substituted_page_is_bad_response(self):
        self.client.read_page.return_value["complete"] = False
        with self.assertRaises(DomainError) as caught:
            await self.read()
        self.assertEqual(caught.exception.code, "TOOL_BAD_RESPONSE")
        self.assertEqual(self.services.tracer.events[-1][1], "tool.failed")


class AutonomousIntegrationTests(IsolatedAsyncioTestCase):
    async def test_real_agents_mcp_pages_scope_cleanup(self):
        tracer = MemoryTracer()
        async with aclosing(McpClient({"AGENT_MODE": "demo"})) as client:
            registry = ExecutionRegistry(tracer)
            gateway = ToolGateway(registry, client, tracer, "demo")
            registry.cleanup = gateway.release_run
            planner, worker = build_research_agents(
                mode="demo", tools=gateway, tracer=tracer, pages=gateway
            )
            graph = Graph(
                planner=planner,
                worker=worker,
                engine=Scheduler(tracer=tracer, semaphore=asyncio.Semaphore(3)),
                tracer=tracer,
                max_report_chars=20000,
                execution_scope=registry.scope,
            )
            result = await graph.run("Synthetic evidence", on_step=registry.on_step)
            self.assertEqual(result.status, "SUCCEEDED")
            self.assertIn("## Sources", result.markdown)
            self.assertFalse(registry.active)
            self.assertFalse(registry.locks)
            self.assertFalse(gateway.evidence)
            self.assertEqual(
                sum(
                    name == "tool.started" and fields.get("tool") == "web.read"
                    for _, name, fields in tracer.events
                ),
                2,
            )
