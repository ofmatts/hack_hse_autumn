import asyncio
import os
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase, skipUnless
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient

from kontur.bootstrap.app import application
from kontur.bootstrap.settings import Settings
from kontur.contracts import DomainError, Report, Step
from kontur.storage.postgres import root_context
from tests.application.support import GRAPH
from tests.storage.database import temporary_database

pytestmark = pytest.mark.postgres


@skipUnless(os.getenv("KONTUR_TEST_DATABASE_URL"), "Set KONTUR_TEST_DATABASE_URL")
class StoredControlTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = await self.enterAsyncContext(temporary_database())
        self.plan = await self.store.create(GRAPH, "demo", str(uuid4()))
        self.run = await self.store.approve(self.plan.plan_id, 1, "operator", str(uuid4()))

    async def test_pause_resume_and_restart_preserve_reports_and_snapshot(self):
        self.assertEqual((await self.store.pause(self.run.id)).status, "PAUSED")
        self.assertIsNone(await self.store.claim())
        await self.store.resume(self.run.id)
        run = await self.store.claim()
        ctx = replace(root_context(run), node_id="demand")
        await self.store.record(run.id, Step("demand", "RUNNING", started_ms=1), ctx)
        await self.store.pause(run.id)
        # Already admitted workers can still commit their reports while the run drains.
        saved = Step(
            "demand",
            "SUCCEEDED",
            Report("Saved findings", (), (), ()),
            started_ms=1,
            finished_ms=10,
        )
        await self.store.record(run.id, saved, ctx)
        paused = await self.store.mark_paused(run.id)
        self.assertEqual(paused.steps[0], saved)
        resumed = await self.store.resume(run.id)
        self.assertEqual(resumed.steps[0], saved)
        await self.store.claim()
        await self.store.pause(run.id)
        await self.store.mark_paused(run.id)
        replacements = await asyncio.gather(
            *(self.store.restart(run.id, "operator", str(uuid4())) for _ in range(3))
        )
        self.assertEqual(len({new.id for new in replacements}), 1)
        new = replacements[0]
        self.assertNotEqual(new.trace_id, run.trace_id)
        self.assertEqual(new.snapshot.graph, run.snapshot.graph)
        self.assertTrue(all(step.status == "PENDING" for step in new.steps))
        old = await self.store.read(run.id)
        self.assertEqual(old.status, "CANCELLED")
        self.assertEqual(old.steps[0], saved)
        self.assertEqual((await self.store.current(self.plan.plan_id)).run_id, new.id)
        self.assertEqual((await self.store.get_revision(self.plan.plan_id, 1)).run_id, new.id)
        self.assertEqual(len(await self.store.list_plans(None, 100)), 1)
        self.assertEqual(len(await self.store.list_revisions(self.plan.plan_id, None, 100)), 1)
        with self.assertRaises(DomainError) as caught:
            await self.store.restart(new.id, "operator", str(uuid4()))
        self.assertEqual(caught.exception.code, "RUN_STATE_CONFLICT")

    async def test_settings_and_pauses_survive_migration_and_recovery(self):
        self.assertEqual(await self.store.get_parallel(3), 3)
        await self.store.set_parallel(1)
        await self.store.migrate()
        await self.store.migrate()
        self.assertEqual(await self.store.get_parallel(8), 1)
        run = await self.store.claim()
        ctx = replace(root_context(run), node_id="demand")
        await self.store.record(run.id, Step("demand", "RUNNING", started_ms=1), ctx)
        await self.store.pause(run.id)
        await self.store.recover()
        recovered = await self.store.read(run.id)
        self.assertEqual(recovered.status, "PAUSED")
        self.assertTrue(all(step.status == "PENDING" for step in recovered.steps))
        self.assertIsNone(await self.store.claim())
        await self.store.resume(run.id)
        self.assertEqual((await self.store.claim()).id, run.id)

    async def test_bootstrap_restores_the_saved_limit(self):
        await self.store.pause(self.run.id)
        settings = Settings.load({"DATABASE_URL": self.store.database_url, "AGENT_MODE": "demo"})
        for expected in (3, 1):
            async with application(settings) as app, AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as api:
                self.assertEqual((await api.get("/api/config")).json()["max_parallel"], expected)
                self.assertEqual(
                    (await api.get(f"/api/runs/{self.run.id}")).json()["status"], "PAUSED"
                )
                if expected == 3:
                    response = await api.patch("/api/config", json={"max_parallel": 1})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.json()["max_parallel"], 1)
