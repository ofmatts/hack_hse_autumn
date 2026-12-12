"""Run against an isolated database per test, never against application tables."""

import asyncio
import os
import sys
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase, skipUnless
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from kontur.contracts.ports import DomainError, PdfRead, Report, Step
from kontur.storage.postgres import PostgresStore, root_context
from tests.application.support import DOCS, GRAPH


pytestmark = pytest.mark.postgres
MIGRATION = DOCS.parent / "kontur/storage/migrations/001_init.sql"


@skipUnless(os.getenv("KONTUR_TEST_DATABASE_URL"), "Set KONTUR_TEST_DATABASE_URL")
class PostgresTests(IsolatedAsyncioTestCase):
    if sys.platform == "win32":
        loop_factory = asyncio.SelectorEventLoop

    async def asyncSetUp(self):
        url = os.environ["KONTUR_TEST_DATABASE_URL"]
        admin = await psycopg.AsyncConnection.connect(url, autocommit=True)
        self.addAsyncCleanup(admin.close)
        name = "kontur_test_" + uuid4().hex
        await admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        self.addAsyncCleanup(
            admin.execute, sql.SQL("DROP DATABASE {}").format(sql.Identifier(name))
        )
        self.store = PostgresStore(make_conninfo(url, dbname=name))
        async with self.store.connection(autocommit=True) as db:
            await db.execute(MIGRATION.read_text(encoding="utf-8"))
        self.plan = await self.store.create(GRAPH, "demo", str(uuid4()))
        self.plan_id = self.plan.plan_id

    async def approve(self):
        return await self.store.approve(self.plan_id, 1, "operator", str(uuid4()))

    async def test_deferred_fk(self):
        self.assertEqual(self.plan, await self.store.current(self.plan_id))
        async with await psycopg.AsyncConnection.connect(self.store.database_url) as db:
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                async with db.transaction():
                    await db.execute(
                        """
                        INSERT INTO kontur.plans(id,goal,mode,planning_trace_id)
                        VALUES (%s,'test','demo',%s)
                    """,
                        (uuid4(), uuid4()),
                    )
            cursor = await db.execute("SELECT count(*) FROM kontur.plans")
            self.assertEqual(await cursor.fetchone(), (1,))

    async def test_two_edits(self):
        results = await asyncio.gather(
            *(self.store.revise(self.plan_id, 1, GRAPH) for _ in range(2)), return_exceptions=True
        )
        self.assertEqual(
            [r.code for r in results if isinstance(r, DomainError)], ["VERSION_CONFLICT"]
        )
        self.assertEqual((await self.store.current(self.plan_id)).version, 2)

    async def test_edit_vs_approval(self):
        edit, run = await asyncio.gather(
            self.store.revise(self.plan_id, 1, GRAPH), self.approve(), return_exceptions=True
        )
        plan = await self.store.current(self.plan_id)
        if plan.run_id:
            self.assertEqual((edit.code, run.id), ("ALREADY_APPROVED", plan.run_id))
        else:
            self.assertEqual((edit.version, run.code), (2, "VERSION_CONFLICT"))

    async def test_many_approvals_and_two_claims(self):
        runs = await asyncio.gather(*(self.approve() for _ in range(10)))
        self.assertEqual(len({(r.id, r.trace_id) for r in runs}), 1)
        self.assertEqual(len(runs[0].steps), len(GRAPH.nodes))
        self.assertEqual(await self.store.recover(), 0)
        claims = await asyncio.gather(self.store.claim(), self.store.claim())
        (run,) = (r for r in claims if r)
        events = await self.store.events(run.id, 0, 100)
        self.assertEqual([e["name"] for e in events], ["run.approved", "run.started"])
        self.assertEqual(await self.store.events(run.id, events[0]["seq"], 1), events[1:])

    async def test_rollback_on_event_failure(self):
        await self.approve()
        run = await self.store.claim()

        async def fail(*args, **kwargs):
            raise RuntimeError("event insert failed")

        broken = PostgresStore(self.store.database_url, event_writer=fail)
        events = await self.store.events(run.id, 0, 100)
        ctx = replace(root_context(run), node_id="demand", span_id=str(uuid4()))
        with self.assertRaises(RuntimeError):
            await broken.record(run.id, Step("demand", "RUNNING", started_ms=1), ctx)
        self.assertEqual(run, await self.store.read(run.id))
        self.assertEqual(events, await self.store.events(run.id, 0, 100))

    async def start_step(self, run, node):
        root = root_context(run)
        ctx = replace(root, span_id=str(uuid4()), parent_span_id=root.span_id, node_id=node)
        await self.store.record(run.id, Step(node, "RUNNING", started_ms=2), ctx)
        return ctx

    async def complete_step(self, run, ctx):
        step = Step(
            ctx.node_id, "SUCCEEDED", Report(ctx.node_id, (), (), ()), started_ms=2, finished_ms=7
        )
        await self.store.record(run.id, step, ctx)
        return step.report

    async def check_debug_queries(self, run):
        queries = (DOCS / "sql/debug.sql").read_text(encoding="utf-8")
        queries = queries.replace(":'run_id'", "{run}").replace(":'trace_id'", "{trace}")
        async with self.store.connection() as db:
            for query in queries.split(";"):
                if query.strip():
                    statement = sql.SQL(query).format(
                        run=sql.Literal(run.id), trace=sql.Literal(run.trace_id)
                    )
                    cursor = await db.execute(statement)
                    await cursor.fetchall()

    async def test_recover_preserves_success(self):
        await self.approve()
        run = await self.store.claim()
        first, second = await asyncio.gather(
            self.start_step(run, "demand"), self.start_step(run, "competition")
        )
        await self.complete_step(run, first)
        self.assertEqual(await self.store.recover(), 1)
        recovered = await self.store.read(run.id)
        self.assertEqual(recovered.peak_parallel, 2)
        self.assertEqual(recovered.error_code, "INTERRUPTED")
        self.assertEqual([s.status for s in recovered.steps], ["SUCCEEDED", "FAILED", "SKIPPED"])
        self.assertEqual(recovered.steps[0].report.text, "demand")
        self.assertGreaterEqual(recovered.steps[1].finished_ms, 2)
        events = await self.store.events(run.id, 0, 100)
        (failed,) = (e for e in events if e["name"] == "agent.failed")
        self.assertEqual(failed["span_id"], second.span_id)
        self.assertEqual(await self.store.recover(), 0)
        await self.check_debug_queries(run)

    async def test_recover_completed_synthesis(self):
        await self.approve()
        run = await self.store.claim()
        for step in run.steps:
            await self.complete_step(run, await self.start_step(run, step.node_id))
        self.assertEqual(await self.store.recover(), 1)
        replay = await self.approve()
        self.assertEqual((replay.status, replay.result), ("SUCCEEDED", "synthesis"))
        self.assertIsNone(await self.store.claim())
        await self.check_debug_queries(run)

    async def test_finish_requires_terminal_steps_and_correct_report(self):
        await self.approve()
        run = await self.store.claim()
        with self.assertRaises(RuntimeError):
            await self.store.finish(run.id, None, "BRANCH_FAILED")
        for step in run.steps:
            report = await self.complete_step(run, await self.start_step(run, step.node_id))
        with self.assertRaises(RuntimeError):
            await self.store.finish(run.id, replace(report, text="wrong"), None)
        closed = await self.store.finish(run.id, report, None)
        self.assertEqual(closed, await self.store.read(run.id))

    async def test_exclusive_dispatcher(self):
        async with self.store.dispatcher_lock() as check:
            await check()
            with self.assertRaisesRegex(RuntimeError, "already running"):
                async with self.store.dispatcher_lock():
                    self.fail("Two simultaneous dispatchers")
        async with self.store.dispatcher_lock() as check:
            await check()

    async def test_documents_are_scoped_and_immutable(self):
        pdf = b"%PDF-1"
        doc = await self.store.attach(self.plan_id, pdf)
        self.assertEqual(doc, await self.store.attach(self.plan_id, pdf))
        self.assertEqual((doc, pdf), await self.store.document(self.plan_id, doc.document_id))
        other = await self.store.create(GRAPH, "live", str(uuid4()))
        node = replace(GRAPH.nodes[0], calls=(PdfRead(doc.document_id, (1,)),))
        graph = replace(GRAPH, nodes=(node, *GRAPH.nodes[1:]))
        with self.assertRaises(DomainError) as caught:
            await self.store.revise(other.plan_id, 1, graph)
        self.assertEqual(caught.exception.code, "DOCUMENT_NOT_FOUND")
        await self.store.attach(self.plan_id, b"%PDF-2")
        await self.store.attach(self.plan_id, b"%PDF-3")
        with self.assertRaises(DomainError):
            await self.store.attach(self.plan_id, b"%PDF-4")
        await self.approve()
        with self.assertRaises(DomainError):
            await self.store.attach(self.plan_id, pdf)
