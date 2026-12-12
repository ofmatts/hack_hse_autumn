"""Span и ContextVar в журнале событий (PostgreSQL)."""

from __future__ import annotations

import asyncio
import unittest
import uuid

from kontur.contracts.ports import Context, DomainError
from kontur.storage.telemetry import current_context
from tests.integration.pg_base import MARKER, PgTestCase


class SpanTests(PgTestCase):
    async def test_paired_span_writes_started_and_finished(self) -> None:
        async with self.tracer.span("tool", self.ctx) as span:
            self.assertEqual(span.parent_span_id, self.ctx.span_id)
            self.assertEqual(span.run_id, self.run_id)
            self.tracer.set_fields(span, tool="web.search", source_count=3)
        started, finished = await self.events()
        self.assertEqual((started["name"], finished["name"]), ("tool.started", "tool.finished"))
        self.assertEqual(started["span_id"], finished["span_id"])
        self.assertEqual(started["parent_span_id"], self.ctx.span_id)
        self.assertEqual(finished["fields"]["tool"], "web.search")
        self.assertEqual(finished["fields"]["source_count"], 3)
        self.assertGreaterEqual(finished["fields"]["duration_ms"], 0)
        self.assertNotIn("error_code", finished["fields"])

    async def test_failure_records_code_and_reraises_original(self) -> None:
        with self.assertRaises(DomainError) as caught:
            async with self.tracer.span("model", self.ctx):
                raise DomainError("TOOL_TIMEOUT", f"секрет {MARKER}")
        self.assertEqual(caught.exception.code, "TOOL_TIMEOUT")
        failed = (await self.events())[-1]
        self.assertEqual(failed["name"], "model.failed")
        self.assertEqual(failed["level"], "ERROR")
        self.assertEqual(failed["fields"]["error_code"], "TOOL_TIMEOUT")
        self.assertNotIn(MARKER, str(failed))

    async def test_generic_exception_becomes_internal(self) -> None:
        with self.assertRaises(ValueError):
            async with self.tracer.span("planning", None, trace_id=str(uuid.uuid4())):
                raise ValueError(MARKER)

    async def test_cancellation_is_interrupted_and_still_recorded(self) -> None:
        entered = asyncio.Event()

        async def body() -> None:
            async with self.tracer.span("tool", self.ctx):
                entered.set()
                await asyncio.sleep(30)

        task = asyncio.create_task(body())
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        last = (await self.events())[-1]
        self.assertEqual(last["name"], "tool.failed")
        self.assertEqual(last["fields"]["error_code"], "INTERRUPTED")

    async def test_unpaired_span_only_sets_context(self) -> None:
        async with self.tracer.span("agent", self.ctx, node_id="demand"):
            pass
        self.assertEqual(await self.names(), [])

    async def test_context_is_set_and_restored(self) -> None:
        self.assertIsNone(current_context())
        async with self.tracer.span("agent", self.ctx, node_id="demand") as outer:
            self.assertEqual(current_context(), outer)
            async with self.tracer.span("tool", outer) as inner:
                self.assertEqual(current_context(), inner)
                self.assertEqual(inner.parent_span_id, outer.span_id)
                self.assertEqual(inner.node_id, "demand")
            self.assertEqual(current_context(), outer)
        self.assertIsNone(current_context())

    async def test_parallel_tasks_keep_their_own_context(self) -> None:
        seen: dict[str, str] = {}

        async def branch(node: str) -> None:
            async with self.tracer.span("agent", self.ctx, node_id=node) as span:
                await asyncio.sleep(0.05)
                current = current_context()
                assert current is not None
                seen[node] = current.span_id
                self.assertEqual(current.span_id, span.span_id)

        await asyncio.gather(branch("demand"), branch("competition"))
        self.assertEqual(len(set(seen.values())), 2)

    async def test_start_failure_prevents_body(self) -> None:
        ran = False
        ghost = Context(self.trace_id, str(uuid.uuid4()), None, self.plan_id, str(uuid.uuid4()))
        with self.assertRaises(DomainError) as caught:
            async with self.tracer.span("tool", ghost):
                ran = True
        self.assertFalse(ran)
        self.assertEqual(caught.exception.code, "NOT_FOUND")
        self.assertIsNone(current_context())


if __name__ == "__main__":
    unittest.main()
