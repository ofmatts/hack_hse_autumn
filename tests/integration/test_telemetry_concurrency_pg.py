"""Порядок seq, блокировки и откат журнала событий (PostgreSQL)."""

from __future__ import annotations

import asyncio
import unittest
import uuid

from kontur.contracts.ports import Context, DomainError
from kontur.storage.telemetry import PgTracer, TelemetryError, dsn_connector, record_event
from tests.integration.pg_base import PgTestCase


class ConcurrencyTests(PgTestCase):
    async def test_parallel_writers_get_unique_ordered_seq(self) -> None:
        async def worker(label: str) -> None:
            ctx = Context(self.trace_id, str(uuid.uuid4()), None, self.plan_id, self.run_id)
            for index in range(10):
                await self.tracer.event(ctx, "agent.ready", wait_ms=index, stage=label)

        await asyncio.gather(*(worker(f"w{i}") for i in range(6)))
        seqs = [event["seq"] for event in await self.events()]
        self.assertEqual(len(seqs), 60)
        self.assertEqual(len(set(seqs)), 60)
        self.assertEqual(seqs, sorted(seqs))

    async def test_standalone_write_waits_for_open_run_transaction(self) -> None:
        async with self.connection() as conn:
            async with conn.transaction():
                await record_event(conn, self.ctx, "agent.started", stage="a")
                pending = asyncio.create_task(self.tracer.event(self.ctx, "agent.ready"))
                await asyncio.sleep(0.3)
                self.assertFalse(pending.done(), "автономная запись должна ждать runs FOR UPDATE")
                await record_event(conn, self.ctx, "agent.finished", stage="a")
            await asyncio.wait_for(pending, 5)
        self.assertEqual(await self.names(), ["agent.started", "agent.finished", "agent.ready"])

    async def test_rollback_removes_events(self) -> None:
        async with self.connection() as conn:
            with self.assertRaises(RuntimeError):
                async with conn.transaction():
                    await record_event(conn, self.ctx, "agent.started")
                    raise RuntimeError
        self.assertEqual(await self.names(), [])

    async def test_autocommit_without_transaction_is_rejected(self) -> None:
        async with self.connection() as conn:
            await conn.set_autocommit(True)
            with self.assertRaises(DomainError):
                await record_event(conn, self.ctx, "agent.started")
        self.assertEqual(await self.names(), [])

    async def test_lock_timeout_turns_into_storage_error(self) -> None:
        tracer = PgTracer(dsn_connector(self.dsn), self.redactor, lock_timeout_ms=200)
        async with self.connection() as conn, conn.transaction():
            await conn.execute("SELECT 1 FROM kontur.runs WHERE id = %s FOR UPDATE", (self.run_id,))
            with self.assertRaises(TelemetryError) as caught:
                await tracer.event(self.ctx, "agent.ready")
        self.assertEqual(caught.exception.code, "STORAGE_UNAVAILABLE")
        self.assertNotIn("lock", str(caught.exception).lower())


if __name__ == "__main__":
    unittest.main()
