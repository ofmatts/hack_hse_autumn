"""Сводка по журналу событий одного запуска: токены, вызовы, незакрытые интервалы.

Работает только с очищенными полями Event из OpenAPI. Неизвестные токены не подменяются
нулём: если ни одно событие модели не передало число, в сводке стоит ``None``.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import Any, Final

_CLOSERS: Final = ("finished", "failed")
_SUM_FIELDS: Final = ("input_tokens", "output_tokens")


def _int_field(event: dict[str, Any], name: str) -> int | None:
    value = (event.get("fields") or {}).get(name)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def unclosed_spans(events: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """События ``X.started``, для которых нет ``X.finished`` или ``X.failed`` с тем же span."""
    started: dict[tuple[str, str], dict[str, Any]] = {}
    closed: set[tuple[str, str]] = set()
    for event in events:
        prefix, _, suffix = str(event.get("name", "")).rpartition(".")
        key = (prefix, str(event.get("span_id")))
        if suffix == "started":
            started[key] = event
        elif suffix in _CLOSERS:
            closed.add(key)
    return [
        {"name": ev["name"], "span_id": ev["span_id"], "node_id": ev.get("node_id")}
        for key, ev in started.items()
        if key not in closed
    ]


def seq_problems(events: list[dict[str, Any]]) -> list[str]:
    """Нарушения порядка чтения: дубли и неубывание seq (O02 из docs/05-testing.md)."""
    seqs = [e["seq"] for e in events]
    problems = []
    if len(set(seqs)) != len(seqs):
        problems.append("duplicate_seq")
    if seqs != sorted(seqs):
        problems.append("seq_not_ascending")
    return problems


def summarize_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    names = Counter(str(e.get("name")) for e in events)
    sums: dict[str, int | None] = dict.fromkeys(_SUM_FIELDS)
    for event in events:
        if event.get("name") != "model.finished":
            continue
        for field in _SUM_FIELDS:
            value = _int_field(event, field)
            if value is not None:
                sums[field] = (sums[field] or 0) + value
    levels = Counter(str(e.get("level")) for e in events)
    error_codes = sorted(
        {code for e in events if (code := (e.get("fields") or {}).get("error_code"))}
    )
    return {
        "events": len(events),
        "model_calls": names["model.started"],
        "model_failures": names["model.failed"],
        "tool_calls": names["tool.started"],
        "tool_failures": names["tool.failed"],
        "agents_started": names["agent.started"],
        "agents_failed": names["agent.failed"],
        "agents_skipped": names["agent.skipped"],
        "input_tokens": sums["input_tokens"],
        "output_tokens": sums["output_tokens"],
        "error_levels": {k: levels[k] for k in ("WARN", "ERROR") if levels[k]},
        "error_codes": error_codes,
        "unclosed_spans": unclosed_spans(events),
        "seq_problems": seq_problems(events),
    }
