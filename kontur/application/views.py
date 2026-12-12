from dataclasses import asdict

from kontur.contracts.ports import Check, Revision, Run


def plan_view(revision: Revision, check: Check) -> dict:
    return {
        "id": revision.plan_id, "version": revision.version,
        "goal": revision.graph.goal, "nodes": [asdict(n) for n in revision.graph.nodes],
        "status": "APPROVED" if revision.run_id else "DRAFT",
        "parallel_research": check.parallel_research, "mode": revision.mode,
        "planning_trace_id": revision.planning_trace_id, "run_id": revision.run_id,
    }


def run_view(run: Run) -> dict:
    steps = {}
    for step in run.steps:
        report = step.report
        steps[step.node_id] = {
            "status": step.status, "output": report.text if report else "",
            "sources": [asdict(s) for s in report.sources] if report else [],
            "started_ms": step.started_ms, "finished_ms": step.finished_ms,
            "error_code": step.error_code,
        }
    return {
        "id": run.id, "plan_id": run.snapshot.plan_id, "version": run.snapshot.version,
        "trace_id": run.trace_id, "status": run.status, "steps": steps,
        "peak_parallel": run.peak_parallel, "result": run.result, "error_code": run.error_code,
    }
