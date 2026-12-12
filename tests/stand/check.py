import asyncio
from copy import deepcopy

from httpx import ASGITransport, AsyncClient

from tests.application.support import FLOW


async def scenario(api, *, failure):
    created = await api.post("/api/plans", json=FLOW["create"])
    assert created.status_code == 201, created.text
    plan_url = "/api/plans/" + created.json()["id"]
    edit = deepcopy(FLOW["edit"])
    if failure:
        edit["nodes"][1]["calls"][0]["query"] = "TOOL_TIMEOUT"
    saved = await api.put(plan_url, json=edit)
    assert saved.status_code == 200 and saved.json()["version"] == 2, saved.text
    approve = plan_url + "/approve-and-run"
    conflict = await api.post(approve, json={"version": 1})
    assert conflict.status_code == 409 and conflict.json()["code"] == "VERSION_CONFLICT"
    assert (await api.get(plan_url)).json()["run_id"] is None

    accepted = await api.post(approve, json={"version": 2})
    assert accepted.status_code == 202, accepted.text
    run_url = "/api/runs/" + accepted.json()["id"]
    async with asyncio.timeout(15):
        while True:
            response = await api.get(run_url)
            response.raise_for_status()
            run = response.json()
            if run["status"] in ("SUCCEEDED", "FAILED"):
                break
            await asyncio.sleep(0.02)

    replay = await api.post(approve, json={"version": 2})
    assert replay.status_code == 202 and replay.json() == run
    assert run["trace_id"] == accepted.json()["trace_id"]
    assert run["peak_parallel"] == 2
    steps = run["steps"]
    assert steps["demand"]["status"] == "SUCCEEDED" and steps["demand"]["sources"]
    if failure:
        assert run["status"] == "FAILED" and run["error_code"] == "BRANCH_FAILED"
        assert steps["competition"]["error_code"] == "TOOL_TIMEOUT"
        assert steps["synthesis"]["status"] == "SKIPPED" and run["result"] is None
    else:
        assert run["status"] == "SUCCEEDED" and run["result"] == steps["synthesis"]["output"]
        assert len(steps["synthesis"]["sources"]) == 2

    events = (await api.get(run_url + "/events")).raise_for_status().json()["events"]
    names = [e["name"] for e in events]
    assert names.count("run.approved") == names.count("run.started") == 1
    assert names.count("tool.started") == 2
    assert names.count("tool.failed") == int(failure)
    assert names[-1] == ("run.failed" if failure else "run.finished")
    assert all(e["trace_id"] == run["trace_id"] for e in events)
    return run, events


async def check(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        for failure in (False, True):
            run, events = await scenario(api, failure=failure)
            print(
                f"OK  v1 -> v2 | v1: 409 | v2: 202 | {run['status']} | peak={run['peak_parallel']}"
            )
            for name, step in run["steps"].items():
                print(f"    {name:<12} {step['status']:<10} {step['error_code'] or ''}")
            print(f"    replay: same run | events={len(events)} | trace_id={run['trace_id']}")
            if run["result"]:
                print(run["result"])
