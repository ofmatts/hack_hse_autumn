"""Общая основа интеграционных тестов на настоящем PostgreSQL.

Нужна пустая тестовая БД с применённым ``docs/sql/001_init.sql`` и переменная
``KONTUR_TEST_DSN``. Без неё тесты пропускаются. Каждый тест создаёт свои
plan/run с новыми UUID и не зависит от остальных.
"""

from __future__ import annotations

import os
import unittest
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import psycopg

from kontur.contracts.ports import Context
from kontur.storage.redaction import Redactor
from kontur.storage.telemetry import PgTracer, dsn_connector, read_events_page

DSN = os.environ.get("KONTUR_TEST_DSN")
MARKER = "SECRET-MARKER-7f3a91c2"
HMAC_KEY = b"0123456789abcdef-test-key"


@unittest.skipUnless(DSN, "KONTUR_TEST_DSN не задан")
class PgTestCase(unittest.IsolatedAsyncioTestCase):
    dsn: str
    redactor: Redactor
    tracer: PgTracer
    plan_id: str
    run_id: str
    trace_id: str
    ctx: Context

    async def asyncSetUp(self) -> None:
        assert DSN is not None
        self.dsn = DSN
        self.redactor = Redactor([MARKER], hmac_key=HMAC_KEY)
        self.tracer = PgTracer(dsn_connector(DSN), self.redactor)
        self.plan_id, self.run_id, self.trace_id = (str(uuid.uuid4()) for _ in range(3))
        async with await psycopg.AsyncConnection.connect(DSN) as conn:
            await conn.execute(
                "INSERT INTO kontur.plans (id, goal, mode, planning_trace_id)"
                " VALUES (%s, 'goal', 'demo', %s)",
                (self.plan_id, str(uuid.uuid4())),
            )
            await conn.execute(
                "INSERT INTO kontur.revisions (plan_id, version, nodes)"
                " VALUES (%s, 1, '[{}]'::jsonb)",
                (self.plan_id,),
            )
            await conn.execute(
                "INSERT INTO kontur.runs (id, plan_id, version, trace_id, approved_by)"
                " VALUES (%s, %s, 1, %s, 'tester')",
                (self.run_id, self.plan_id, self.trace_id),
            )
            for node_id in ("demand", "competition"):
                await conn.execute(
                    "INSERT INTO kontur.steps (run_id, node_id) VALUES (%s, %s)",
                    (self.run_id, node_id),
                )
            await conn.commit()
        self.ctx = Context(
            trace_id=self.trace_id,
            span_id=str(uuid.uuid4()),
            plan_id=self.plan_id,
            run_id=self.run_id,
        )

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[psycopg.AsyncConnection[Any]]:
        async with await psycopg.AsyncConnection.connect(self.dsn) as conn:
            yield conn

    async def page(self, after: int = 0, limit: int = 200) -> dict[str, Any]:
        async with self.connection() as conn:
            return await read_events_page(conn, self.run_id, after, limit)

    async def events(self) -> list[dict[str, Any]]:
        return (await self.page())["events"]

    async def names(self) -> list[str]:
        return [event["name"] for event in await self.events()]
