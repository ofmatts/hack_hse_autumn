"""Итоговый отчёт прогона: JSON для машины и Markdown для людей."""

from __future__ import annotations

import json
import statistics
from pathlib import Path
from typing import Any, Final

from benchmarks.drb2.dataset import DIMENSIONS, OFFICIAL_COMMIT, TASKS_SHA256, Task
from benchmarks.drb2.scoring import TaskScore, aggregate

SUMMARY_JSON: Final = "summary.json"
SUMMARY_MD: Final = "summary.md"


def run_statistics(manifest: dict[int, dict[str, Any]], tasks: list[Task]) -> dict[str, Any]:
    """Статистика прогона Kontur без участия судьи: статусы, время, токены, журнал."""
    entries = [manifest[t.idx] for t in tasks if t.idx in manifest]
    statuses: dict[str, int] = {}
    for entry in entries:
        statuses[entry["status"]] = statuses.get(entry["status"], 0) + 1
    durations = [e["duration_s"] for e in entries if e.get("duration_s") is not None]
    telemetry = [e["telemetry"] for e in entries if "events" in e.get("telemetry", {})]

    def total(key: str) -> int | None:
        values = [t[key] for t in telemetry if t.get(key) is not None]
        return sum(values) if values else None

    return {
        "tasks_selected": len(tasks),
        "tasks_run": len(entries),
        "statuses": statuses,
        "median_duration_s": statistics.median(durations) if durations else None,
        "max_duration_s": max(durations) if durations else None,
        "input_tokens": total("input_tokens"),
        "output_tokens": total("output_tokens"),
        "model_calls": total("model_calls"),
        "tool_calls": total("tool_calls"),
        "runs_with_unclosed_spans": sum(1 for t in telemetry if t["unclosed_spans"]),
        "runs_with_seq_problems": sum(1 for t in telemetry if t["seq_problems"]),
        "reports_with_blocked_sources": sum(1 for e in entries if e.get("blocked_source_ids")),
        "goals_truncated": sum(1 for e in entries if e.get("goal_truncated")),
    }


def build_summary(
    model: str,
    tasks: list[Task],
    manifest: dict[int, dict[str, Any]],
    judged: dict[tuple[str, int], TaskScore],
) -> dict[str, Any]:
    return {
        "benchmark": "DeepResearch Bench II",
        "official_commit": OFFICIAL_COMMIT,
        "tasks_sha256": TASKS_SHA256,
        "scores": aggregate(model, tasks, judged),
        "run": run_statistics(manifest, tasks),
    }


def _pct(value: float | None) -> str:
    return "н/д" if value is None else f"{value * 100:.2f}%"


def _num(value: float | int | None) -> str:
    return "н/д" if value is None else str(value)


def render_markdown(summary: dict[str, Any]) -> str:
    scores, run = summary["scores"], summary["run"]
    lines = [
        f"# DeepResearch Bench II · {scores['model']}",
        "",
        f"Судья: официальный коммит `{summary['official_commit'][:12]}`. "
        f"Покрытие судьёй: {scores['tasks_judged']} из {scores['tasks_selected']} задач.",
        "",
        "| Измерение | valid (как в лидерборде) | strict (сбой = 0) |",
        "|---|---|---|",
    ]
    lines.extend(
        f"| {dim} | {_pct(scores[dim]['valid'])} | {_pct(scores[dim]['strict'])} |"
        for dim in (*DIMENSIONS, "total", "blocked_rate")
    )
    lines += [
        "",
        "## Прогон Kontur",
        "",
        f"- Статусы: {run['statuses']}",
        f"- Длительность, с (медиана, максимум): "
        f"{_num(run['median_duration_s'])}, {_num(run['max_duration_s'])}",
        f"- Вызовы модели и инструментов: {_num(run['model_calls'])}, {_num(run['tool_calls'])}",
        f"- Токены input/output: {_num(run['input_tokens'])}/{_num(run['output_tokens'])}",
        f"- Запусков с незакрытыми span: {run['runs_with_unclosed_spans']}",
        f"- Запусков с нарушением порядка seq: {run['runs_with_seq_problems']}",
        f"- Отчётов с запрещёнными источниками по URL: {run['reports_with_blocked_sources']}",
        f"- Целей, усечённых до текста задачи: {run['goals_truncated']}",
        "",
    ]
    return "\n".join(lines)


def write_summary(out_dir: Path, summary: dict[str, Any]) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out_dir / SUMMARY_JSON, out_dir / SUMMARY_MD
    json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(summary), encoding="utf-8")
    return json_path, md_path
