"""Данные DeepResearch Bench II: закреплённая версия, проверка хеша, выбор задач.

Данные не хранятся в репозитории: лицензия у каждой задачи своя (CC BY 4.0, CC BY-NC 4.0,
CC0), поэтому набор скачивается в ``benchmarks/.cache`` и сверяется с зафиксированным
sha256. Официальный судья берётся из того же коммита, чтобы оценки были сопоставимы.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

OFFICIAL_REPO: Final = "https://github.com/imlrz/DeepResearch-Bench-II.git"
OFFICIAL_COMMIT: Final = "ca2d511449646318535fd88c00790f4e85f18a7f"
TASKS_SHA256: Final = "263aaabb8c279fb16cbe7c9499afe82d657a8ab3ccfb07ace084387e367d921a"
TASKS_FILE: Final = "tasks_and_rubrics.jsonl"
# README официального репозитория: задачи временно исключены из подсчёта лидерборда.
LEADERBOARD_EXCLUDED: Final = frozenset({112, 114})
DIMENSIONS: Final = ("info_recall", "analysis", "presentation")
GOAL_MAX_CHARS: Final = 128000  # Goal.goal в OpenAPI
CACHE_DIR: Final = Path(__file__).resolve().parents[1] / ".cache" / "drb2"


class DatasetError(Exception):
    """Набор данных недоступен или не совпадает с закреплённой версией."""


@dataclass(frozen=True, slots=True)
class Task:  # pylint: disable=too-many-instance-attributes
    idx: int
    language: str
    theme: str
    prompt: str
    task: str
    rubric: dict[str, tuple[str, ...]]
    blocked: dict[str, Any]
    license: str

    @property
    def blocked_urls(self) -> tuple[str, ...]:
        urls = self.blocked.get("urls")
        if not isinstance(urls, list):
            return ()
        return tuple(u for u in urls if isinstance(u, str))

    def rubric_count(self, dimension: str) -> int:
        """Число различимых рубрик измерения: судья хранит оценки по тексту рубрики."""
        return len(set(self.rubric.get(dimension, ())))


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _git(*args: str, cwd: Path | None = None) -> str:
    try:
        done = subprocess.run(
            ["git", *args],
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
            timeout=600,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DatasetError(f"git {args[0]} не выполнен: {type(exc).__name__}") from exc
    return done.stdout.strip()


def fetch_official(cache: Path = CACHE_DIR) -> Path:
    """Клонирует официальный репозиторий на закреплённый коммит и проверяет хеш набора."""
    if not (cache / ".git").is_dir():
        cache.parent.mkdir(parents=True, exist_ok=True)
        _git("clone", "--quiet", "--config", "core.autocrlf=false", OFFICIAL_REPO, str(cache))
    if _git("rev-parse", "HEAD", cwd=cache) != OFFICIAL_COMMIT:
        _git("fetch", "--quiet", "origin", cwd=cache)
        _git("checkout", "--quiet", OFFICIAL_COMMIT, cwd=cache)
    verify_tasks_file(cache / TASKS_FILE)
    return cache


def verify_tasks_file(path: Path) -> None:
    if not path.is_file():
        raise DatasetError(f"нет файла задач: {path}")
    actual = sha256_of(path)
    if actual != TASKS_SHA256:
        raise DatasetError(f"sha256 набора не совпал: {actual} вместо {TASKS_SHA256}")


def _parse_task(obj: dict[str, Any]) -> Task:
    content = obj["content"]
    rubric_raw = content.get("rubric") or {}
    rubric = {dim: tuple(rubric_raw.get(dim) or ()) for dim in DIMENSIONS}
    return Task(
        idx=int(obj["idx"]),
        language=str(obj.get("language", "")),
        theme=str(obj.get("theme", "")),
        prompt=str(obj.get("prompt", "")),
        task=str(content.get("task", "")),
        rubric=rubric,
        blocked=content.get("blocked") or {},
        license=str(obj.get("license", "")),
    )


def load_tasks(path: Path, *, verify: bool = True) -> list[Task]:
    if verify:
        verify_tasks_file(path)
    tasks: dict[int, Task] = {}
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                task = _parse_task(json.loads(line))
                tasks[task.idx] = task
    return [tasks[idx] for idx in sorted(tasks)]


def build_goal(task: Task) -> tuple[str, bool]:
    """Цель для планировщика и признак усечения.

    Берётся неизменённый prompt вместе с правилом о запрещённой статье.
    Превышение лимита отклоняется: усечение изменило бы условия бенчмарка.
    """
    prompt = task.prompt if task.prompt.strip() else task.task
    if not prompt.strip() or len(prompt) > GOAL_MAX_CHARS:
        raise DatasetError(f"idx={task.idx}: полный prompt не помещается в Goal")
    return prompt, False


def parse_selection(spec: str) -> set[int]:
    """Разбирает ``1,5,10-12`` в множество номеров."""
    result: set[int] = set()
    for part in spec.split(","):
        piece = part.strip()
        if not piece:
            continue
        low, sep, high = piece.partition("-")
        try:
            start = int(low)
            end = int(high) if sep else start
        except ValueError as exc:
            raise DatasetError(f"неверный номер задачи: {piece!r}") from exc
        if end < start:
            raise DatasetError(f"неверный диапазон: {piece!r}")
        result.update(range(start, end + 1))
    return result


def select_tasks(
    tasks: list[Task],
    *,
    only: set[int] | None = None,
    language: str | None = None,
    limit: int | None = None,
    include_excluded: bool = False,
) -> list[Task]:
    chosen = [
        t
        for t in tasks
        if (only is None or t.idx in only)
        and (language is None or t.language == language)
        and (include_excluded or t.idx not in LEADERBOARD_EXCLUDED)
    ]
    return chosen[:limit] if limit is not None else chosen
