"""Подсчёт оценок DRB2 по выводу судьи.

Две метрики на каждое измерение и итог:

* ``valid`` — как в официальном ``aggregate_scores.py``: доля рубрик с оценкой 1 по задачам,
  у которых есть валидный результат судьи, затем среднее по задачам;
* ``strict`` — то же, но знаменатель включает все выбранные задачи: упавший запуск Kontur,
  отсутствующий отчёт и сбой судьи дают 0. Отказ системы не должен повышать среднее.

Доля блокировок ``blocked_rate`` — доля рубрик с оценкой −1 (отчёт сослался на запрещённый
источник). Она считается по тому же правилу, что и официальная.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchmarks.drb2.dataset import DIMENSIONS, Task


@dataclass(frozen=True, slots=True)
class TaskScore:
    idx: int
    fractions: dict[str, float | None]
    total: float | None
    blocked_rate: float | None


def _is_number(value: Any) -> bool:
    """bool — подкласс int: ``true`` от судьи не должно превращаться в оценку 1."""
    return isinstance(value, int | float) and not isinstance(value, bool)


def score_payload(idx: int, payload: Any) -> TaskScore | None:
    """Оценка одной задачи. ``None`` — результат судьи отсутствует или не соответствует форме."""
    if not isinstance(payload, dict) or not isinstance(payload.get("scores"), dict):
        return None
    counts = {"ones": 0, "blocked": 0, "items": 0}
    fractions: dict[str, float | None] = {}
    for dim in DIMENSIONS:
        block = payload["scores"].get(dim)
        values = [
            item["score"]
            for item in (block.values() if isinstance(block, dict) else ())
            if isinstance(item, dict) and _is_number(item.get("score"))
        ]
        ones = sum(1 for v in values if v == 1)
        counts["ones"] += ones
        counts["blocked"] += sum(1 for v in values if v == -1)
        counts["items"] += len(values)
        fractions[dim] = ones / len(values) if values else None
    if not counts["items"]:
        return TaskScore(idx, fractions, None, None)
    return TaskScore(
        idx, fractions, counts["ones"] / counts["items"], counts["blocked"] / counts["items"]
    )


def load_judge_results(path: Path) -> dict[tuple[str, int], TaskScore]:
    """Читает JSONL судьи. При повторных строках по (модель, idx) остаётся последняя."""
    results: dict[tuple[str, int], TaskScore] = {}
    if not path.is_file():
        return results
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
            idx = int(obj["idx"])
            model = str(obj["model"])
        except ValueError, KeyError, TypeError:
            continue
        scored = score_payload(idx, obj.get("result"))
        if scored is not None:
            results[(model, idx)] = scored
    return results


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


def aggregate(
    model: str, tasks: list[Task], judged: dict[tuple[str, int], TaskScore]
) -> dict[str, Any]:
    """Итоги модели по выбранным задачам."""
    scores = {t.idx: judged.get((model, t.idx)) for t in tasks}
    valid = [s for s in scores.values() if s is not None]
    summary: dict[str, Any] = {
        "model": model,
        "tasks_selected": len(tasks),
        "tasks_judged": len(valid),
        "coverage": len(valid) / len(tasks) if tasks else None,
        "missing_idx": sorted(i for i, s in scores.items() if s is None),
    }
    for dim in (*DIMENSIONS, "total", "blocked_rate"):
        picked = [(s.fractions.get(dim) if dim in DIMENSIONS else getattr(s, dim)) for s in valid]
        numbers = [v for v in picked if v is not None]
        # Для доли блокировок «сбой = 0» не имеет смысла: упавший запуск не означает отсутствие
        # ссылок на запрещённые источники, поэтому строгого значения у неё нет.
        strict = sum(numbers) / len(tasks) if tasks and dim != "blocked_rate" else None
        summary[dim] = {"valid": _mean(numbers), "strict": strict}
    return summary
