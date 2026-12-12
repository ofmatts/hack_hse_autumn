import asyncio
import os
import sys
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase, skipUnless
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from kontur.bootstrap.app import application
from kontur.bootstrap.settings import Settings
from kontur.contracts import Report, Step
from kontur.contracts.research import ResearchRequest
from kontur.storage.postgres import root_context
from tests.application.support import GRAPH
from tests.storage.database import temporary_database

pytestmark = pytest.mark.postgres


@skipUnless(os.getenv("KONTUR_TEST_DATABASE_URL"), "Set KONTUR_TEST_DATABASE_URL")
class ResearchIntegrationTests(IsolatedAsyncioTestCase):
    if sys.platform == "win32":
        loop_factory = asyncio.SelectorEventLoop

    async def test_real_bootstrap_restarts_preserves_request_and_runs(self):
        async with temporary_database() as store:
            settings = Settings.load({"DATABASE_URL": store.database_url, "AGENT_MODE": "demo"})
            goal = "  Full original prompt " + "x" * 5000 + "  "
            async with (
                application(settings) as app,
                AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api,
            ):
                created = await api.post(
                    "/api/plans",
                    json=dict(
                        goal=goal,
                        characteristics="compare",
                        system_prompt="sections",
                        max_report_chars=20000,
                        target_report_chars=9000,
                    ),
                )
                self.assertEqual(created.status_code, 201, created.text)
                plan = created.json()
                saved = await api.put(
                    "/api/plans/" + plan["id"], json=dict(version=1, nodes=plan["nodes"])
                )
                self.assertEqual(saved.status_code, 200, saved.text)
            async with (
                application(settings) as app,
                AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api,
            ):
                path = "/api/plans/" + plan["id"]
                restored = (await api.get(path)).json()
                self.assertEqual(restored["goal"], goal)
                self.assertEqual(restored["research"]["target_report_chars"], 9000)
                self.assertEqual(restored["research"]["characteristics"], "compare")
                self.assertEqual((await store.get_revision(plan["id"], 1)).request.query, goal)
                self.assertEqual((await store.list_plans(None, 10))[0].request.query, goal)
                self.assertEqual((await api.get("/")).status_code, 200)
                accepted = await api.post(path + "/approve-and-run", json={"version": 2})
                self.assertEqual(accepted.status_code, 202, accepted.text)
                run = accepted.json()
                async with asyncio.timeout(15):
                    while True:
                        current = (await api.get("/api/runs/" + run["id"])).json()
                        if current["status"] in {"SUCCEEDED", "FAILED"}:
                            break
                        await asyncio.sleep(0.02)
                self.assertEqual(current["status"], "SUCCEEDED", current)
                self.assertIn("## Sources", current["result"])
                self.assertEqual(current["peak_parallel"], 2)
                repeated = (await api.post(path + "/approve-and-run", json={"version": 2})).json()
                self.assertEqual(
                    (repeated["id"], repeated["trace_id"]), (run["id"], run["trace_id"])
                )
                events = (await api.get("/api/runs/" + run["id"] + "/events?limit=200")).json()[
                    "events"
                ]
                self.assertEqual(
                    sum(
                        e["name"] == "tool.started" and e["fields"].get("tool") == "web.read"
                        for e in events
                    ),
                    2,
                )
                self.assertEqual(sum(e["name"] == "model.started" for e in events), 3)

    async def test_existing_database_migration_and_long_report(self):
        async with temporary_database() as store:
            original = await store.create(GRAPH, "demo", str(uuid4()))
            async with store.connection() as db:
                await db.execute("ALTER TABLE kontur.plans DROP COLUMN research")
                await db.execute("ALTER TABLE kontur.plans DROP CONSTRAINT plans_goal_check")
                await db.execute(
                    "ALTER TABLE kontur.plans ADD CONSTRAINT plans_goal_check CHECK(char_length(goal)<=4000)"
                )
                await db.execute("ALTER TABLE kontur.runs DROP CONSTRAINT runs_result_check")
                await db.execute(
                    "ALTER TABLE kontur.runs ADD CONSTRAINT runs_result_check CHECK(result IS NULL OR char_length(result)<=6000)"
                )
            await store.migrate()
            await store.migrate()
            self.assertEqual(await store.current(original.plan_id), original)
            request = ResearchRequest("x" * 5000, "criteria", "instructions", 20000, 10000)
            plan = await store.create(
                replace(GRAPH, goal=request.query),
                "demo",
                str(uuid4()),
                request=request,
                target_report_chars=10000,
                excluded_sources=("denied",),
            )
            self.assertEqual(await store.current(plan.plan_id), plan)
            await store.approve(plan.plan_id, 1, "test", str(uuid4()))
            run = await store.claim()
            report = Report("x" * 10000, (), (), ())
            for step in run.steps:
                ctx = replace(root_context(run), span_id=str(uuid4()), node_id=step.node_id)
                await store.record(run.id, Step(step.node_id, "RUNNING", started_ms=0), ctx)
                await store.record(
                    run.id,
                    Step(step.node_id, "SUCCEEDED", report, started_ms=0, finished_ms=1),
                    ctx,
                )
            closed = await store.finish(run.id, report, None)
            self.assertEqual(len(closed.result), 10000)
            self.assertEqual((await store.read(run.id)).snapshot.request, request)
