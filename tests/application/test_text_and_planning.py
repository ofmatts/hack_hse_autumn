import asyncio
import json
from copy import deepcopy
from dataclasses import asdict, replace
from unittest import IsolatedAsyncioTestCase

import pytest

from kontur.contracts.codec import decode_report, decode_source
from kontur.contracts.errors import PlanningError
from kontur.contracts.ports import Claim, DomainError, Report
from kontur.integrations.gateway import checked_sources

from .support import GRAPH, TOOLS, Services


class PlanningTests(IsolatedAsyncioTestCase):
    async def test_overlapping_requests_share_one_slot(self):
        services = Services()
        release = asyncio.Event()
        first_entered = asyncio.Event()
        second_started = asyncio.Event()
        active = peak = 0

        async def propose(goal, ctx):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            first_entered.set()
            try:
                await release.wait()
                return GRAPH
            finally:
                active -= 1

        async def second_request():
            second_started.set()
            return await services.plans.create("second")

        services.planner.propose.side_effect = propose
        first = asyncio.create_task(services.plans.create("first"))
        second = None
        try:
            await asyncio.wait_for(first_entered.wait(), 2)
            second = asyncio.create_task(second_request())
            await asyncio.wait_for(second_started.wait(), 2)
            self.assertEqual(services.planner.propose.await_count, 1)
        finally:
            release.set()
            await asyncio.gather(first, *([second] if second else []))
        self.assertEqual(peak, 1)
        self.assertEqual(services.planner.propose.await_count, 2)

    async def test_cancelling_waiter_and_owner_does_not_leak_slot(self):
        services = Services()
        entered = asyncio.Event()

        async def blocked(goal, ctx):
            entered.set()
            await asyncio.Event().wait()

        services.planner.propose.side_effect = blocked
        owner = asyncio.create_task(services.plans.create("owner"))
        waiter = None
        try:
            await asyncio.wait_for(entered.wait(), 2)
            waiter = asyncio.create_task(services.plans.create("waiter"))
            await asyncio.sleep(0)
            self.assertEqual(services.planner.propose.await_count, 1)
            waiter.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await waiter
        finally:
            owner.cancel()
            if waiter:
                waiter.cancel()
            await asyncio.gather(owner, *([waiter] if waiter else []), return_exceptions=True)
        services.planner.propose.side_effect = None
        await asyncio.wait_for(services.plans.create("next"), 2)
        self.assertEqual(services.planner.propose.await_count, 2)

    async def test_invalid_planner_text_has_diagnostic_id_and_no_draft(self):
        for text in ("invalid\x00text", "invalid\ud800text"):
            with self.subTest(text=repr(text)):
                services = Services()
                node = replace(GRAPH.nodes[0], instruction=text)
                services.planner.propose.return_value = replace(
                    GRAPH, nodes=(node, *GRAPH.nodes[1:])
                )
                with self.assertRaises(PlanningError) as caught:
                    await services.plans.create("question")
                self.assertEqual(caught.exception.code, "PLANNER_INVALID")
                self.assertTrue(caught.exception.trace_id)
                services.store.create.assert_not_awaited()


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("invalid\x00text", id="nul"),
        pytest.param("invalid\ud800text", id="high-surrogate"),
        pytest.param("invalid\udffftext", id="low-surrogate"),
    ],
)
@pytest.mark.parametrize("field", ["title", "excerpt", "locator", "url"])
def test_invalid_source_text_is_rejected_by_gateway(text, field):
    raw = deepcopy(TOOLS["session"][6]["result"]["structuredContent"]["sources"])
    raw[0][field] = text
    with pytest.raises(DomainError) as caught:
        checked_sources(GRAPH.nodes[0].calls[0], raw)
    assert caught.value.code == "TOOL_BAD_RESPONSE"


@pytest.mark.parametrize(
    "text",
    [
        pytest.param("invalid\x00text", id="nul"),
        pytest.param("invalid\ud800text", id="high-surrogate"),
        pytest.param("invalid\udffftext", id="low-surrogate"),
    ],
)
@pytest.mark.parametrize("field", ["text", "claim", "gap", "source"])
def test_report_decoder_rejects_unpersistable_text(text, field):
    source = decode_source(TOOLS["arxiv_source"])
    report = Report("valid", (Claim("valid", (source.id,)),), ("valid",), (source,))
    data = json.loads(json.dumps(asdict(report)))
    if field == "text":
        data["text"] = text
    elif field == "claim":
        data["claims"][0]["text"] = text
    elif field == "gap":
        data["gaps"][0] = text
    else:
        data["sources"][0]["excerpt"] = text
    with pytest.raises(ValueError):
        decode_report(data)
