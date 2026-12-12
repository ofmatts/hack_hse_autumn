import asyncio
from dataclasses import replace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock

from kontur.application.dispatcher import Dispatcher
from kontur.contracts.errors import StorageUnavailable
from kontur.contracts.ports import Report, Step

from .support import RUN, Services


class ExecutionTests(IsolatedAsyncioTestCase):
    async def test_step_commit_precedes_finish(self):
        services = Services()
        saved = asyncio.Event()
        report = Report("done", (), (), ())

        async def record(*args):
            saved.set()

        async def execute(graph, worker, update, ctx):
            self.assertEqual(ctx.trace_id, RUN.trace_id)
            self.assertEqual(graph, RUN.snapshot.graph)
            await update(Step("demand", "RUNNING", started_ms=0), replace(ctx, node_id="demand"))
            self.assertTrue(saved.is_set())
            services.store.finish.assert_not_awaited()
            return report

        services.store.record.side_effect = record
        services.engine.execute.side_effect = execute
        await services.runs.execute(replace(RUN, status="RUNNING"))
        services.store.finish.assert_awaited_once_with(RUN.id, report, None)

    async def test_mode_change_after_commit(self):
        services = Services()
        services.runs.mode = "live"
        await services.runs.execute(replace(RUN, status="RUNNING"))
        services.engine.execute.assert_not_awaited()
        self.assertEqual(services.store.record.await_count, len(RUN.steps))
        for call in services.store.record.await_args_list:
            self.assertEqual(call.args[1].status, "SKIPPED")
        services.store.finish.assert_awaited_once_with(RUN.id, None, "MODE_CHANGED")

    async def test_queue_without_signal_and_two_slots(self):
        services = Services()
        release = asyncio.Event()
        entered = [asyncio.Event() for _ in range(3)]
        services.store.claim.side_effect = [replace(RUN, id=str(i)) for i in range(3)] + [None] * 5

        async def execute(run):
            entered[int(run.id)].set()
            await release.wait()

        services.runs.execute = execute
        cleanup = Mock()
        dispatcher = Dispatcher(services.runs, AsyncMock(), cleanup)
        task = asyncio.create_task(dispatcher.serve())
        try:
            await asyncio.wait_for(entered[1].wait(), 2)
            self.assertTrue(entered[0].is_set())
            self.assertFalse(entered[2].is_set())
            release.set()
            await asyncio.wait_for(entered[2].wait(), 2)
        finally:
            release.set()
            dispatcher.stop()
            await asyncio.wait_for(task, 2)
        self.assertEqual(cleanup.call_count, 3)

    async def test_database_lock_loss_cancels_active_work(self):
        services = Services()
        services.store.claim.side_effect = [RUN, None]
        cancelled = asyncio.Event()

        async def execute(run):
            services.runs.wakeup.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        services.runs.execute = execute
        check = AsyncMock(side_effect=[None, StorageUnavailable()])
        dispatcher = Dispatcher(services.runs, check, Mock())
        with self.assertRaises(ExceptionGroup) as caught:
            await asyncio.wait_for(dispatcher.serve(), 2)
        self.assertIsInstance(caught.exception.exceptions[0], StorageUnavailable)
        self.assertTrue(cancelled.is_set())
