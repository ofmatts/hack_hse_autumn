"""Exercise the application through ASGI with the other packages replaced at their ports."""

import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient

from kontur.application.dispatcher import Dispatcher
from kontur.contracts.ports import Report, Step
from kontur.transport.http import create_app

from .support import FLOW, GRAPH, PLAN, RUN, Services


class FlowTests(IsolatedAsyncioTestCase):
    async def test_dispatch_only_after_approval_commit(self):
        services = Services()
        store = services.store
        queue = asyncio.Queue()
        committed = asyncio.Event()
        completed = asyncio.Event()
        saved_steps = {}

        async def approve(plan_id, version, actor, trace_id):
            self.assertFalse(services.runs.wakeup.is_set())
            run = replace(RUN, trace_id=trace_id)
            store.current.return_value = run.snapshot
            queue.put_nowait(run)
            committed.set()
            return run

        async def claim():
            if not queue.empty():
                return replace(queue.get_nowait(), status="RUNNING")

        async def record(run_id, step, ctx):
            self.assertEqual(step.node_id, ctx.node_id)
            saved_steps[step.node_id] = step

        async def execute(graph, worker, update, ctx):
            self.assertTrue(committed.is_set())
            self.assertEqual(graph, GRAPH)
            for node in graph.nodes:
                async with services.tracer.span("agent", ctx, node_id=node.id) as agent:
                    await update(Step(node.id, "RUNNING", started_ms=0), agent)
                    report = Report(node.role, (), (), ())
                    await update(
                        Step(node.id, "SUCCEEDED", report, started_ms=0, finished_ms=1), agent
                    )
            return report

        async def finish(run_id, report, error_code):
            self.assertIsNone(error_code)
            self.assertEqual(len(saved_steps), len(GRAPH.nodes))
            store.read.return_value = replace(
                RUN,
                status="SUCCEEDED",
                trace_id=store.approve.await_args.args[-1],
                result=report.text,
                steps=tuple(saved_steps.values()),
            )
            completed.set()
            return store.read.return_value

        store.approve.side_effect = approve
        store.claim.side_effect = claim
        store.record.side_effect = record
        store.finish.side_effect = finish
        services.engine.execute.side_effect = execute
        app = create_app(services.plans, services.runs, 3)
        dispatcher = Dispatcher(services.runs, AsyncMock(), lambda _: None)
        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(dispatcher.serve())
            try:
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as api:
                    created = await api.post("/api/plans", json=FLOW["create"])
                    self.assertEqual(created.status_code, 201)
                    services.engine.execute.assert_not_awaited()
                    url = f"/api/plans/{PLAN.plan_id}/approve-and-run"
                    accepted = await api.post(url, json={"version": 1})
                    self.assertEqual(accepted.status_code, 202)
                    await completed.wait()
                    current = await api.get(f"/api/runs/{RUN.id}")
                    replay = await api.post(url, json={"version": 1})
                    self.assertEqual(replay.json(), current.json())
                    self.assertEqual(current.json()["trace_id"], accepted.json()["trace_id"])
                    self.assertEqual(current.json()["result"], GRAPH.nodes[-1].role)
                    services.engine.execute.assert_awaited_once()
                    store.approve.assert_awaited_once()
            finally:
                dispatcher.stop()
