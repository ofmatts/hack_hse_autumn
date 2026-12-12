"""Утечки секретов в БД и консоль, привязка logging к span (PostgreSQL)."""

from __future__ import annotations

import io
import logging
import unittest

import psycopg

from kontur.storage.redaction import REDACTED, RedactingFilter
from kontur.storage.telemetry import TraceContextFilter
from tests.integration.pg_base import MARKER, PgTestCase


class LeakTests(PgTestCase):
    async def test_database_secrets_never_reach_fields(self) -> None:
        await self.tracer.event(
            self.ctx,
            "model.finished",
            provider=f"https://x/?k={MARKER}",
            model="fixture-v1",
            request_id="Bearer abcdef",
            prompt="полный текст запроса",
            input_hash=self.redactor.fingerprint("запрос") or "",
        )
        (event,) = await self.events()
        self.assertEqual(event["fields"]["provider"], REDACTED)
        self.assertEqual(event["fields"]["request_id"], REDACTED)
        self.assertEqual(event["fields"]["model"], "fixture-v1")
        self.assertNotIn("prompt", event["fields"])
        async with await psycopg.AsyncConnection.connect(self.dsn) as conn:
            cursor = await conn.execute(
                "SELECT count(*) FROM kontur.events WHERE run_id = %s AND fields::text LIKE %s",
                (self.run_id, f"%{MARKER}%"),
            )
            row = await cursor.fetchone()
        self.assertEqual(row, (0,))

    async def test_trace_filter_adds_ids_and_console_hides_secrets(self) -> None:
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(TraceContextFilter())
        handler.addFilter(RedactingFilter(self.redactor))
        handler.setFormatter(logging.Formatter("%(trace_id)s %(span_id)s %(node_id)s %(message)s"))
        logger = logging.Logger("test.span.logging", logging.INFO)
        logger.addHandler(handler)
        logger.info("вне span")
        async with self.tracer.span("agent", self.ctx, node_id="demand") as span:
            logger.info("запрос %s", MARKER)
        lines = stream.getvalue().splitlines()
        self.assertTrue(lines[0].startswith("- - -"))
        self.assertIn(span.span_id, lines[1])
        self.assertIn("demand", lines[1])
        self.assertNotIn(MARKER, stream.getvalue())


if __name__ == "__main__":
    unittest.main()
