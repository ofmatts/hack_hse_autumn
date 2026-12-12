"""Bad external text must fail one branch, while the dispatcher keeps working."""

import asyncio
import os
import sys
from copy import deepcopy
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase, skipUnless
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from kontur.application.dispatcher import Dispatcher
from kontur.application.runs import RunService
from kontur.engine.scheduler import Scheduler
from kontur.integrations.gateway import ToolGateway
from kontur.storage.postgres import write_event
from tests.application.support import FLOW, GRAPH
from tests.stand.components import Trace, Worker
from tests.storage.database import temporary_database

pytestmark = pytest.mark.postgres


@skipUnless(os.getenv("KONTUR_TEST_DATABASE_URL"), "Set KONTUR_TEST_DATABASE_URL")
class TextSafetyTests(IsolatedAsyncioTestCase):
    if sys.platform == "win32":
        loop_factory = asyncio.SelectorEventLoop

    async def check_branch_failure(self, *, bad_report):
        poisoned = True

        async with temporary_database() as store, store.dispatcher_lock() as check_lock:

            async def event(ctx, name, **fields):
                async with store.connection() as db:
                    await db.execute(
                        "SELECT id FROM kontur.runs WHERE id=%s FOR UPDATE", (ctx.run_id,)
                    )
                    await write_event(db, ctx, name, **fields)

            tracer = Trace(event)
            client = AsyncMock()
            client.available.return_value = ("web.search",)
            client.version = "1.0.0"

            async def tool_response(name, arguments, trace):
                sources = deepcopy(FLOW["completed"]["steps"][trace["node_id"]]["sources"])
                if poisoned and not bad_report and trace["node_id"] == "demand":
                    sources[0]["excerpt"] = "invalid\x00text"
                return sources

            client.call.side_effect = tool_response
            tools = ToolGateway(store, client, tracer, "demo")
            fixture_worker = Worker(tools, 0)
            worker = AsyncMock()

            async def worker_response(task, ctx):
                report = await fixture_worker.execute(task, ctx)
                if poisoned and bad_report and task.node.id == "demand":
                    return replace(report, gaps=("invalid\ud800text",))
                return report

            worker.execute.side_effect = worker_response
            runs = RunService(
                store,
                Scheduler(tracer=tracer, semaphore=asyncio.Semaphore(3)),
                worker,
                tracer,
                tools,
                "demo",
                "test-operator",
                asyncio.Event(),
            )
            dispatcher = Dispatcher(runs, check_lock, tools.release_run)

            async def approve():
                plan = await store.create(GRAPH, "demo", str(uuid4()))
                return await runs.approve(plan.plan_id, 1)

            async def finished(run):
                async with asyncio.timeout(10):
                    while True:
                        current = await store.read(run.id)
                        if current.status in ("SUCCEEDED", "FAILED"):
                            return current
                        await asyncio.sleep(0.01)

            first = await approve()
            task = asyncio.create_task(dispatcher.serve())
            try:
                failed = await finished(first)
                self.assertEqual((failed.status, failed.error_code), ("FAILED", "BRANCH_FAILED"))
                self.assertIsNone(failed.result)
                self.assertEqual(
                    [step.status for step in failed.steps], ["FAILED", "SUCCEEDED", "SKIPPED"]
                )
                code = "INVALID_OUTPUT" if bad_report else "TOOL_BAD_RESPONSE"
                self.assertEqual(failed.steps[0].error_code, code)
                self.assertTrue(failed.steps[1].report.sources)
                events = await store.events(first.id, 0, 100)
                self.assertTrue(
                    any(
                        e["name"] == "agent.failed" and e["fields"]["error_code"] == code
                        for e in events
                    )
                )
                poisoned = False
                succeeded = await finished(await approve())
                self.assertEqual(succeeded.status, "SUCCEEDED")
                self.assertTrue(succeeded.result)
                self.assertFalse(task.done(), "Bad provider data stopped the dispatcher")
            finally:
                dispatcher.stop()
                await asyncio.wait_for(task, 5)

    async def test_invalid_source_preserves_sibling_and_next_run(self):
        await self.check_branch_failure(bad_report=False)

    async def test_invalid_report_preserves_sibling_and_next_run(self):
        await self.check_branch_failure(bad_report=True)
