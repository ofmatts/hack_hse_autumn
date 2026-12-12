"""Сборка отчёта для судьи из RunView и проверка запрещённых источников."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Final

from benchmarks.drb2.dataset import Task

_MODEL_RE: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def validate_label(label: str) -> str:
    """Имя модели становится именем каталога отчётов: только безопасные символы."""
    if not _MODEL_RE.fullmatch(label):
        raise ValueError("имя модели: латиница, цифры, _ . -, до 64 символов")
    return label


def report_path(out_dir: Path, label: str, idx: int) -> Path:
    return out_dir / "report" / label / f"idx-{idx}.md"


def final_step(run: dict[str, Any]) -> dict[str, Any] | None:
    """Шаг с итоговым текстом: ``result`` равен output финального шага (docs/02-contracts)."""
    for step in run.get("steps", {}).values():
        if step.get("output") == run.get("result"):
            return step
    return None


def render_report(run: dict[str, Any]) -> str | None:
    """Текст отчёта: результат финального узла и перечень его источников.

    Берётся только ``result`` успешного запуска. Частичные результаты упавшего запуска в
    отчёт не попадают: иначе провал выглядел бы как неполный, но принятый ответ.
    """
    result = run.get("result")
    if run.get("status") != "SUCCEEDED" or not isinstance(result, str) or not result.strip():
        return None
    lines = [result.strip(), ""]
    sources = (final_step(run) or {}).get("sources", [])
    if sources:
        lines.append("## Sources")
        for source in sources:
            link = source.get("url") or source.get("locator", "")
            lines.append(f"- [{source['id']}] {source.get('title', '')} — {link}")
    return "\n".join(lines).rstrip() + "\n"


def blocked_hits(run: dict[str, Any], task: Task) -> list[str]:
    """ID источников отчёта, адрес которых входит в запрещённый список задачи."""
    banned = {u.rstrip("/").lower() for u in task.blocked_urls}
    return sorted(
        s["id"]
        for s in (final_step(run) or {}).get("sources", [])
        if str(s.get("url") or s.get("locator", "")).rstrip("/").lower() in banned
    )
