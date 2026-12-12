from dataclasses import asdict

from kontur.contracts.ports import Check, Revision, Run


def plan_view(plan: Revision, check: Check) -> dict:
    return {
        "id": plan.plan_id,
        "version": plan.version,
        "mode": plan.mode,
        "status": "APPROVED" if plan.run_id else "DRAFT",
        "run_id": plan.run_id,
        "planning_trace_id": plan.planning_trace_id,
        "parallel_research": check.parallel_research,
        **asdict(plan.graph),
        **(
            {
                "research": {
                    **asdict(plan.request),
                    "target_report_chars": plan.target_report_chars,
                    "excluded_sources": list(plan.excluded_sources),
                }
            }
            if plan.request
            else {}
        ),
    }


def run_view(run: Run) -> dict:
    return {
        "id": run.id,
        "plan_id": run.snapshot.plan_id,
        "version": run.snapshot.version,
        "trace_id": run.trace_id,
        "status": run.status,
        "result": run.result,
        "error_code": run.error_code,
        "peak_parallel": run.peak_parallel,
        "steps": {
            step.node_id: {
                "status": step.status,
                "started_ms": step.started_ms,
                "finished_ms": step.finished_ms,
                "error_code": step.error_code,
                "output": step.report.text if step.report else "",
                "sources": [asdict(s) for s in step.report.sources] if step.report else [],
            }
            for step in run.steps
        },
    }
