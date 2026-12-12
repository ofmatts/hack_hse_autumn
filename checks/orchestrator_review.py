"""Explicit review checks: python -m pytest checks/orchestrator_review.py -v.

These are separate from the existing suite so its baseline remains measurable.
Checks assert requirements without xfail or mocks of storage.
"""

import asyncio
import os
import sys
from dataclasses import replace
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from kontur.contracts.codec import decode_source
from kontur.contracts.errors import StorageUnavailable
from kontur.contracts.ports import Claim, Report, Step
from kontur.integrations.mcp import McpClient
from kontur.storage.postgres import PostgresStore, root_context, write_event
from kontur.transport.http import create_app
from tests.application.support import GRAPH, TOOLS, Services
from tests.storage.database import temporary_database


class ApplicationReview(IsolatedAsyncioTestCase):
    async def test_planning_has_one_shared_slot(self):
        """docs/01-architecture.md: one concurrent planning request per server."""
        services = Services()
        entered = asyncio.Event()
        release = asyncio.Event()
        active = peak = 0

        async def propose(goal, ctx):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            if active == 2:
                entered.set()
            try:
                await release.wait()
                return GRAPH
            finally:
                active -= 1

        services.planner.propose.side_effect = propose
        tasks = [asyncio.create_task(services.plans.create("question")) for _ in range(2)]
        try:
            try:
                await asyncio.wait_for(entered.wait(), 0.1)
            except TimeoutError:
                pass
        finally:
            release.set()
            await asyncio.gather(*tasks)
        self.assertEqual(peak, 1, "Concurrent Planner.propose calls exceed the planning budget")

    async def test_mcp_handshake_timeout_is_503_and_session_is_closed(self):
        """docs/08-tools.md: an unavailable catalog returns TOOLS_UNAVAILABLE."""
        services = Services()

        async def never_respond(*args):
            await asyncio.Event().wait()

        session = SimpleNamespace(
            reader=asyncio.get_running_loop().create_future(),
            request=AsyncMock(side_effect=never_respond),
            close=AsyncMock(),
        )
        client = McpClient({"AGENT_MODE": "demo"}, open_session=lambda env: session)
        self.addAsyncCleanup(client.aclose)
        services.tools.available.side_effect = client.available
        app = create_app(services.plans, services.runs, 3)
        original_timeout = asyncio.timeout
        with patch(
            "kontur.integrations.mcp.asyncio.timeout", side_effect=lambda _: original_timeout(0)
        ):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
                response = await api.get("/api/config")
        observed = (response.status_code, response.json()["code"], session.close.await_count)
        self.assertEqual(observed, (503, "TOOLS_UNAVAILABLE", 1))


@pytest.mark.postgres
@skipUnless(os.getenv("KONTUR_TEST_DATABASE_URL"), "Set KONTUR_TEST_DATABASE_URL")
class PostgresReview(IsolatedAsyncioTestCase):
    if sys.platform == "win32":
        loop_factory = asyncio.SelectorEventLoop

    async def asyncSetUp(self):
        self.store = await self.enterAsyncContext(temporary_database())
        self.plan = await self.store.create(GRAPH, "demo", str(uuid4()))

    async def approve(self, store=None):
        return await (store or self.store).approve(self.plan.plan_id, 1, "review", str(uuid4()))

    async def test_failed_approval_event_rolls_back_whole_approval(self):
        async def fail(*args, **kwargs):
            raise RuntimeError("synthetic event failure")

        broken = PostgresStore(self.store.database_url, event_writer=fail)
        with self.assertRaises(RuntimeError):
            await self.approve(broken)
        self.assertIsNone((await self.store.current(self.plan.plan_id)).run_id)
        async with self.store.connection() as db:
            for table in ("runs", "steps", "events"):
                cursor = await db.execute(f"SELECT count(*) AS n FROM kontur.{table}")
                self.assertEqual((await cursor.fetchone())["n"], 0)
        self.assertEqual((await self.approve()).status, "QUEUED")

    async def test_failed_claim_event_leaves_work_queued(self):
        run = await self.approve()

        async def fail(*args, **kwargs):
            raise RuntimeError("synthetic event failure")

        broken = PostgresStore(self.store.database_url, event_writer=fail)
        with self.assertRaises(RuntimeError):
            await broken.claim()
        self.assertEqual((await self.store.read(run.id)).status, "QUEUED")
        self.assertEqual(
            [e["name"] for e in await self.store.events(run.id, 0, 100)], ["run.approved"]
        )
        self.assertEqual((await self.store.claim()).id, run.id)

    async def test_terminated_lock_connection_is_detected(self):
        async with self.store.dispatcher_lock() as check:
            async with self.store.connection() as db:
                cursor = await db.execute("""
                    SELECT pg_terminate_backend(pid) AS terminated
                    FROM pg_locks WHERE locktype='advisory' AND objid=761204
                      AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
                """)
                rows = await cursor.fetchall()
                self.assertEqual([r["terminated"] for r in rows], [True])
            with self.assertRaises(StorageUnavailable):
                await check()
        async with self.store.dispatcher_lock() as check:
            await check()

    async def test_mode_changed_in_queue_does_not_execute_engine(self):
        await self.approve()
        run = await self.store.claim()
        services = Services()
        services.runs.store = self.store
        services.runs.mode = "live"
        closed = await services.runs.execute(run)
        services.engine.execute.assert_not_awaited()
        self.assertEqual((closed.status, closed.error_code), ("FAILED", "MODE_CHANGED"))
        self.assertTrue(
            all(s.status == "SKIPPED" and s.error_code == "INTERRUPTED" for s in closed.steps)
        )

    async def test_event_cursor_does_not_lose_late_commits(self):
        await self.approve()
        run = await self.store.claim()
        root = root_context(run)
        inserted = asyncio.Event()
        release = asyncio.Event()

        async def pause_first_commit(db, ctx, name, **fields):
            await write_event(db, ctx, name, **fields)
            if ctx.node_id == "demand":
                inserted.set()
                await release.wait()

        slow = PostgresStore(self.store.database_url, event_writer=pause_first_commit)

        async def start(store, node):
            ctx = replace(root, span_id=str(uuid4()), parent_span_id=root.span_id, node_id=node)
            await store.record(run.id, Step(node, "RUNNING", started_ms=0), ctx)

        first = asyncio.create_task(start(slow, "demand"))
        second = None
        try:
            await asyncio.wait_for(inserted.wait(), 5)
            second = asyncio.create_task(start(self.store, "competition"))
            initial = await self.store.events(run.id, 0, 100)
            self.assertEqual([e["name"] for e in initial], ["run.approved", "run.started"])
        finally:
            release.set()
            await asyncio.gather(first, *([second] if second else []))
        later = await self.store.events(run.id, initial[-1]["seq"], 100)
        all_events = await self.store.events(run.id, 0, 100)
        self.assertEqual(initial + later, all_events)
        self.assertEqual([e["node_id"] for e in later], ["demand", "competition"])

    async def test_mcp_source_cannot_poison_postgres_jsonb(self):
        """An accepted source must be persistable; malformed tool data is a branch failure."""
        with self.assertRaises(ValueError):
            decode_source(dict(TOOLS["arxiv_source"], excerpt="text\x00from PDF"))
        source = decode_source(TOOLS["arxiv_source"])
        report = Report("checked claim", (Claim("claim", (source.id,)),), (), (source,))
        await self.approve()
        run = await self.store.claim()
        ctx = replace(root_context(run), node_id="demand", span_id=str(uuid4()))
        await self.store.record(run.id, Step("demand", "RUNNING", started_ms=0), ctx)
        await self.store.record(
            run.id, Step("demand", "SUCCEEDED", report, started_ms=0, finished_ms=1), ctx
        )
        self.assertEqual((await self.store.read(run.id)).steps[0].report, report)
