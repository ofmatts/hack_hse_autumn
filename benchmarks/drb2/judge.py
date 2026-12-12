"""Запуск официального судьи DRB2 из закреплённого коммита.

Ключ судьи передаётся только через переменные окружения дочернего процесса: в аргументах
командной строки он был бы виден в списке процессов. Свой судья не пишется намеренно:
оценки должны совпадать по методике с лидербордом.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from benchmarks.drb2.dataset import DatasetError

JUDGE_ENV_KEYS: Final = (
    "OPENAI_API_KEY",
    "OPENAI_API_URL",
    "OPENAI_MODEL",
    "OPENAI_REASONING_EFFORT",
    "OPENAI_MAX_OUTPUT_TOKENS",
    "OPENAI_TIMEOUT",
)
JUDGE_RESULT_NAME: Final = "judge.jsonl"
_BASE_ENV_KEYS: Final = ("PATH", "HOME", "LANG", "LC_ALL", "SYSTEMROOT", "TMPDIR", "TEMP")


def judge_environment(source: Mapping[str, str]) -> dict[str, str]:
    """Минимальное окружение дочернего процесса: путь, локаль и настройки судьи."""
    allowed = (*_BASE_ENV_KEYS, *JUDGE_ENV_KEYS, "MAX_WORKERS", "MAX_RETRIES")
    return {key: source[key] for key in allowed if key in source}


def judge_command(official: Path, out_dir: Path, *, chunk_size: int = 50) -> list[str]:
    """Команда запуска ``run_evaluation.py`` со всеми путями вне рабочей копии судьи."""
    # Судья запускается из своего каталога, поэтому все пути делаем абсолютными.
    official, out_dir = official.resolve(), out_dir.resolve()
    # Зависимости судьи (requests, python-docx) ставит uv в его собственное окружение.
    if shutil.which("uv"):
        prefix = ["uv", "run", "--quiet", "--project", str(official), "python"]
    else:
        prefix = [sys.executable]
    return [
        *prefix,
        str(official / "run_evaluation.py"),
        "--pdf_dir",
        str(out_dir / "report"),
        "--out_jsonl",
        str(out_dir / JUDGE_RESULT_NAME),
        "--tasks_jsonl",
        str(official / "tasks_and_rubrics.jsonl"),
        "--log_file",
        str(out_dir / "judge.log"),
        "--chunk_size",
        str(chunk_size),
    ]


def run_judge(
    official: Path,
    out_dir: Path,
    *,
    environ: Mapping[str, str] | None = None,
    chunk_size: int = 50,
) -> Path:
    """Запускает судью. Возвращает путь к JSONL с результатами."""
    env = judge_environment(os.environ if environ is None else environ)
    if not env.get("OPENAI_API_KEY"):
        raise DatasetError("для судьи нужна переменная окружения OPENAI_API_KEY")
    if not (out_dir / "report").is_dir():
        raise DatasetError("нет каталога report: сначала выполните прогон задач")
    command = judge_command(official, out_dir, chunk_size=chunk_size)
    try:
        subprocess.run(command, cwd=official, env=env, check=True, timeout=None)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise DatasetError(f"судья завершился с ошибкой: {type(exc).__name__}") from exc
    return out_dir / JUDGE_RESULT_NAME
