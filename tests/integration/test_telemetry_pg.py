"""Запись и чтение страниц журнала событий (PostgreSQL)."""

from __future__ import annotations

import unittest
import uuid

from kontur.contracts.ports import Context, DomainError
from kontur.storage.telemetry import read_events_page
from tests.integration.pg_base import PgTestCase


class RecordAndReadTests(PgTestCase):
    async def test_event_roundtrip_matches_contract(self) -> None:
        await self.tracer.event(self.ctx, "agent.started", stage="demand", ignored="x")
        page = await self.page()
        (event,) = page["events"]
        self.assertEqual(event["name"], "agent.started")
        self.assertEqual(event["level"], "INFO")
        self.assertEqual(event["fields"], {"stage": "demand"})
        self.assertEqual(event["run_id"], self.run_id)
        self.assertEqual(event["attempt"], 1)
        self.assertTrue(event["at"].endswith("Z"))
        self.assertEqual(set(page), {"events", "next_after", "has_more"})
        self.assertEqual(page["next_after"], event["seq"])
        self.assertFalse(page["has_more"])

    async def test_levels_follow_event_names(self) -> None:
        for name in ("agent.finished", "agent.skipped", "tool.failed"):
            await self.tracer.event(self.ctx, name)
        levels = [event["level"] for event in await self.events()]
        self.assertEqual(levels, ["INFO", "WARN", "ERROR"])

    async def test_pagination_has_no_gaps_or_duplicates(self) -> None:
        for index in range(7):
            await self.tracer.event(self.ctx, "agent.ready", wait_ms=index)
        seen: list[int] = []
        after, rounds = 0, 0
        while True:
            page = await self.page(after, 3)
            seen += [event["seq"] for event in page["events"]]
            after, rounds = page["next_after"], rounds + 1
            if not page["has_more"]:
                break
        self.assertEqual(len(seen), 7)
        self.assertEqual(seen, sorted(set(seen)))
        self.assertEqual(rounds, 3)
        tail = await self.page(after)
        self.assertEqual((tail["events"], tail["next_after"]), ([], after))

    async def test_unknown_run_is_not_found_and_empty_run_is_ok(self) -> None:
        async with self.connection() as conn:
            with self.assertRaises(DomainError) as caught:
                await read_events_page(conn, str(uuid.uuid4()))
        self.assertEqual(caught.exception.code, "NOT_FOUND")
        self.assertEqual(await self.page(), {"events": [], "next_after": 0, "has_more": False})

    async def test_bad_arguments_are_rejected_before_database(self) -> None:
        async with self.connection() as conn:
            for kwargs in ({"after": -1}, {"limit": 0}, {"limit": 201}, {"after": True}):
                with self.subTest(**kwargs), self.assertRaises(DomainError) as caught:
                    await read_events_page(conn, self.run_id, **kwargs)
                self.assertEqual(caught.exception.code, "INVALID_INPUT")

    async def test_unknown_run_id_in_event_is_not_found(self) -> None:
        ghost = Context(self.trace_id, str(uuid.uuid4()), None, self.plan_id, str(uuid.uuid4()))
        with self.assertRaises(DomainError) as caught:
            await self.tracer.event(ghost, "run.started")
        self.assertEqual(caught.exception.code, "NOT_FOUND")

    async def test_planning_event_without_plan_is_allowed(self) -> None:
        ctx = Context(str(uuid.uuid4()), str(uuid.uuid4()))
        await self.tracer.event(ctx, "planning.started")

    async def test_invalid_context_is_rejected(self) -> None:
        span = str(uuid.uuid4())
        bad = (
            Context(self.trace_id, span, span),
            Context(self.trace_id, span, None, None, self.run_id),
            Context(self.trace_id, span, None, self.plan_id, None, "node_a"),
            Context(self.trace_id, span, attempt=0),
            Context("not-uuid", span),
        )
        for ctx in bad:
            with self.subTest(ctx=ctx), self.assertRaises(DomainError) as caught:
                await self.tracer.event(ctx, "agent.ready")
            self.assertEqual(caught.exception.code, "INVALID_INPUT")
        with self.assertRaises(DomainError):
            await self.tracer.event(self.ctx, "Bad Name")


if __name__ == "__main__":
    unittest.main()
