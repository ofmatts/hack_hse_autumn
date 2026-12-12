"""Прогон задач DRB2 через HTTP API Kontur и сохранение отчётов для судьи."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from benchmarks.drb2.client import ApiError, KonturClient
from benchmarks.drb2.dataset import Task, build_goal
from benchmarks.drb2.events import summarize_events
from benchmarks.drb2.report import blocked_hits, render_report, report_path, validate_label

MANIFEST_NAME: Final = "runs.jsonl"
_LOCK: Final = threading.Lock()


@dataclass(frozen=True, slots=True)
class RunOptions:
    out_dir: Path
    model_label: str = "kontur"
    run_deadline_s: float = 900.0
    poll_s: float = 1.0
    workers: int = 1
    force: bool = False
    collect_events: bool = True


def _execute(client: KonturClient, goal: str, entry: dict[str, Any], options: RunOptions):
    """План → утверждение → ожидание. Заполняет идентификаторы и статус в ``entry``."""
    plan = client.create_plan(goal)
    entry["plan_id"] = plan["id"]
    queued = client.approve_and_run(plan["id"], plan["version"])
    entry.update(run_id=queued["id"], trace_id=queued["trace_id"])
    run = client.wait_for_run(
        queued["id"], deadline_s=options.run_deadline_s, poll_s=options.poll_s
    )
    if run is None:
        entry.update(status="TIMEOUT", error_code="BENCH_DEADLINE")
    else:
        entry.update(
            status=run["status"],
            error_code=run.get("error_code"),
            peak_parallel=run.get("peak_parallel"),
        )
    return run


def run_task(client: KonturClient, task: Task, options: RunOptions) -> dict[str, Any]:
    """Один сквозной прогон. Любой сбой превращается в запись манифеста со стабильным кодом."""
    goal, truncated = build_goal(task)
    entry: dict[str, Any] = {
        "idx": task.idx,
        "model": options.model_label,
        "goal_truncated": truncated,
        "status": "ERROR",
        "error_code": None,
        "plan_id": None,
        "run_id": None,
        "trace_id": None,
        "duration_s": None,
        "report_chars": 0,
    }
    started = time.monotonic()
    run: dict[str, Any] | None = None
    try:
        run = _execute(client, goal, entry, options)
    except ApiError as exc:
        entry.update(status="ERROR", error_code=exc.code)
    except KeyError, TypeError:
        entry.update(status="ERROR", error_code="BAD_RESPONSE")
    entry["duration_s"] = round(time.monotonic() - started, 3)
    if run is not None:
        text = render_report(run)
        if text is not None:
            path = report_path(options.out_dir, options.model_label, task.idx)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            entry["report_chars"] = len(text)
        entry["blocked_source_ids"] = blocked_hits(run, task)
    if options.collect_events and entry["run_id"]:
        try:
            entry["telemetry"] = summarize_events(client.all_events(entry["run_id"]))
        except (ApiError, KeyError, TypeError) as exc:
            entry["telemetry"] = {"error": getattr(exc, "code", "BAD_RESPONSE")}
    return entry


def load_manifest(out_dir: Path) -> dict[int, dict[str, Any]]:
    """Последняя запись по каждой задаче: повторный прогон заменяет предыдущий."""
    path = out_dir / MANIFEST_NAME
    entries: dict[int, dict[str, Any]] = {}
    if path.is_file():
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                item = json.loads(line)
                entries[int(item["idx"])] = item
    return entries


def _append(out_dir: Path, entry: dict[str, Any]) -> None:
    with _LOCK, (out_dir / MANIFEST_NAME).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def run_tasks(
    client: KonturClient,
    tasks: Iterable[Task],
    options: RunOptions,
    progress: Callable[[str], None] = print,
) -> dict[int, dict[str, Any]]:
    validate_label(options.model_label)
    options.out_dir.mkdir(parents=True, exist_ok=True)
    done = load_manifest(options.out_dir)
    pending = [
        t for t in tasks if options.force or done.get(t.idx, {}).get("status") != "SUCCEEDED"
    ]
    progress(f"[run] задач к прогону: {len(pending)}, успешные ранее пропущены")

    def work(task: Task) -> dict[str, Any]:
        entry = run_task(client, task, options)
        _append(options.out_dir, entry)
        progress(f"[run] idx={task.idx} {entry['status']} {entry['error_code'] or ''}".rstrip())
        return entry

    with ThreadPoolExecutor(max_workers=max(1, options.workers)) as pool:
        for entry in pool.map(work, pending):
            done[int(entry["idx"])] = entry
    return done
