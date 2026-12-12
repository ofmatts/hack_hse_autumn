import json
from dataclasses import replace
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker

from kontur.contracts.codec import decode_nodes
from kontur.contracts.errors import StorageUnavailable
from kontur.contracts.ports import DomainError, Graph, Report, Step
from kontur.transport.http import create_app

from .support import FLOW, GRAPH, PLAN, RUN, Services, fixture

SPEC = fixture("contracts/openapi.json")
URL = f"/api/plans/{PLAN.plan_id}"
APPROVE = URL + "/approve-and-run"
RUN_URL = f"/api/runs/{RUN.id}"


def validated(response, status, schema):
    assert response.status_code == status, response.text
    data = response.json()
    Draft202012Validator(
        {"components": SPEC["components"], "$ref": f"#/components/schemas/{schema}"},
        format_checker=FormatChecker(),
    ).validate(data)
    return data


@pytest.fixture
def api():
    services = Services()
    with TestClient(create_app(services.plans, services.runs, 3)) as client:
        yield client, services


def test_create_read_edit_without_execution(api):
    client, service = api
    assert client.get("/api/config").json() == {**FLOW["config"], "run_features": ["stream", "history"]}
    assert (
        validated(client.post("/api/plans", json=FLOW["create"]), 201, "PlanView") == FLOW["draft"]
    )
    assert validated(client.get(URL), 200, "PlanView") == FLOW["draft"]
    graph = Graph(GRAPH.goal, decode_nodes(FLOW["edit"]["nodes"]))
    service.store.revise.return_value = replace(PLAN, graph=graph, version=2)
    assert validated(client.put(URL, json=FLOW["edit"]), 200, "PlanView") == FLOW["saved"]
    service.store.revise.assert_awaited_once_with(PLAN.plan_id, 1, graph)
    service.engine.check.assert_any_call(GRAPH, for_run=True)
    service.engine.check.assert_any_call(graph, for_run=False)
    service.planner.propose.assert_awaited_once()
    service.engine.execute.assert_not_awaited()
    service.tools.invoke.assert_not_awaited()


def test_stale_extra_fields_and_mode_change(api):
    client, service = api
    assert (
        validated(client.post(APPROVE, json={"version": 2}), 409, "Error")["code"]
        == "VERSION_CONFLICT"
    )
    for data in (
        {"version": 1, "nodes": []},
        {"version": True},
        {"version": "1"},
        {"version": 1.0},
    ):
        validated(client.post(APPROVE, json=data), 422, "Error")
    service.runs.mode = "live"
    assert (
        validated(client.post(APPROVE, json={"version": 1}), 409, "Error")["code"] == "MODE_CHANGED"
    )
    service.store.approve.assert_not_awaited()
    assert not service.runs.wakeup.is_set()


def test_approval_and_repeat_after_success_even_when_offline(api):
    client, service = api
    queued = validated(client.post(APPROVE, json={"version": 1}), 202, "RunView")
    assert service.runs.wakeup.is_set()
    service.engine.execute.assert_not_awaited()
    service.store.current.return_value = RUN.snapshot
    service.store.read.return_value = replace(RUN, status="SUCCEEDED", result="Готово")
    service.tools.available.side_effect = AssertionError("MCP queried on replay")
    service.runs.mode = "live"
    repeated = validated(client.post(APPROVE, json={"version": 1}), 202, "RunView")
    assert repeated["id"] == queued["id"]
    assert repeated["trace_id"] == queued["trace_id"]
    assert repeated["result"] == "Готово"
    service.store.approve.assert_awaited_once()


@pytest.mark.parametrize(
    ("exc", "status", "code"),
    [
        (DomainError("INVALID_GRAPH", "SECRET"), 502, "PLANNER_INVALID"),
        (DomainError("PROVIDER_ERROR", "SECRET"), 502, "PROVIDER_ERROR"),
        (TimeoutError("SECRET"), 504, "PLANNER_TIMEOUT"),
    ],
)
def test_planning_error(api, exc, status, code):
    client, service = api
    service.planner.propose.side_effect = exc
    response = client.post("/api/plans", json=FLOW["create"])
    error = validated(response, status, "Error")
    assert code == error["code"] and UUID(error["trace_id"])
    assert "SECRET" not in response.text
    service.store.create.assert_not_awaited()


def test_invalid_proposal_and_unavailable_catalog(api):
    client, service = api
    service.engine.check.side_effect = DomainError("INVALID_GRAPH", "SECRET")
    response = client.post("/api/plans", json=FLOW["create"])
    assert validated(response, 502, "Error")["code"] == "PLANNER_INVALID"
    service.store.create.assert_not_awaited()
    service.engine.check.side_effect = None
    service.tools.available.return_value = ()
    assert (
        validated(client.post(APPROVE, json={"version": 1}), 503, "Error")["code"]
        == "TOOLS_UNAVAILABLE"
    )
    service.store.approve.assert_not_awaited()


@pytest.mark.parametrize(
    "data",
    [
        b"SECRET",
        b'{"goal":"SECRET","goal":"again"}',
        b'{"goal":"  "}',
        b'{"goal":"\\ud800"}',
        b'{"goal":"x","unknown":"SECRET"}',
        b'{"goal":NaN}',
    ],
)
def test_invalid_json(api, data):
    client, service = api
    response = client.post("/api/plans", content=data, headers={"content-type": "application/json"})
    assert validated(response, 422, "Error")["code"] == "INVALID_INPUT"
    assert "SECRET" not in response.text
    service.planner.propose.assert_not_awaited()


def test_storage_and_unexpected_failures(api):
    client, service = api
    for exc, status in (
        (StorageUnavailable("SECRET"), 503),
        (RuntimeError("SECRET"), 500),
        (DomainError("NOT_FOUND", "SECRET"), 404),
    ):
        service.store.current.side_effect = exc
        response = client.get(URL)
        validated(response, status, "Error")
        assert "SECRET" not in response.text
    validated(client.get("/api/plans/SECRET"), 422, "Error")


def test_failed_run_is_readable(api):
    client, service = api
    steps = (
        Step("demand", "SUCCEEDED", Report("Материалы", (), (), ()), started_ms=0, finished_ms=1),
        Step("competition", "FAILED", error_code="NO_EVIDENCE", started_ms=0, finished_ms=2),
        Step("synthesis", "SKIPPED", error_code="UPSTREAM_FAILED"),
    )
    service.store.read.return_value = replace(
        RUN, status="FAILED", steps=steps, error_code="BRANCH_FAILED"
    )
    data = validated(client.get(RUN_URL), 200, "RunView")
    assert data["status"] == "FAILED" and data["result"] is None
    assert data["steps"]["demand"]["output"] == "Материалы"


def test_media_and_size_limits(api):
    client, service = api
    url = URL + "/documents"
    headers = {"content-type": "application/pdf"}
    validated(client.post(url, content=b"SECRET", headers=headers), 415, "Error")
    validated(client.post(url, content=b"%PDF-1"), 415, "Error")
    validated(
        client.post(url, content=b"%PDF-" + bytes(8 * 1024**2), headers=headers), 413, "Error"
    )
    validated(client.post("/api/plans", json={"goal": "я" * 600000}), 413, "Error")
    service.store.attach.assert_not_awaited()


def test_event_page(api):
    client, service = api
    url = RUN_URL + "/events"
    events = fixture("examples/trace.json")["events"]
    service.store.events.return_value = events[:2]
    page = validated(client.get(url + "?limit=1"), 200, "EventPage")
    assert page["has_more"] and page["next_after"] == events[0]["seq"]
    service.store.events.assert_awaited_once_with(RUN.id, 0, 2)
    for query in ("limit=201", "limit=-1", "after=1.5", "limit=2&limit=1", "bad=SECRET"):
        validated(client.get(url + "?" + query), 422, "Error")
    assert "SECRET" not in json.dumps(page)
