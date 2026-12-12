"""Командная строка: ``python -m benchmarks.drb2 {fetch,run,judge,report,all}``."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Final

from benchmarks.drb2 import dataset, judge, runner, summary
from benchmarks.drb2.client import ApiError, KonturClient
from benchmarks.drb2.report import validate_label
from benchmarks.drb2.scoring import load_judge_results

DEFAULT_URL: Final = "http://127.0.0.1:8000"
DEFAULT_OUT: Final = Path("reports/drb2")


def _common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="каталог результатов")
    parser.add_argument("--model", default="kontur", help="имя решения в отчётах и CSV")
    parser.add_argument("--tasks", default=None, help="номера задач: 1,5,10-12")
    parser.add_argument("--lang", choices=("en", "zh"), default=None)
    parser.add_argument("--limit", type=int, default=None, help="первые N задач после фильтров")
    parser.add_argument(
        "--include-excluded",
        action="store_true",
        help="включить задачи 112 и 114, исключённые из лидерборда",
    )


def _run_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--url", default=DEFAULT_URL, help="адрес HTTP API Kontur")
    parser.add_argument("--deadline", type=float, default=900.0, help="секунд на один запуск")
    parser.add_argument("--poll", type=float, default=1.0, help="период опроса запуска, с")
    parser.add_argument("--workers", type=int, default=1, help="параллельных задач")
    parser.add_argument("--force", action="store_true", help="перезапустить и успешные задачи")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="benchmarks.drb2", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("fetch", help="скачать и проверить официальный набор")
    for name, helptext in (
        ("run", "прогнать задачи через Kontur"),
        ("judge", "оценить отчёты официальным судьёй"),
        ("report", "собрать итоги из готовых результатов"),
        ("all", "run, judge и report подряд"),
    ):
        command = sub.add_parser(name, help=helptext)
        _common(command)
        if name in {"run", "all"}:
            _run_options(command)
    return parser


def _select(args: argparse.Namespace, cache: Path) -> list[dataset.Task]:
    tasks = dataset.load_tasks(cache / dataset.TASKS_FILE)
    only = dataset.parse_selection(args.tasks) if args.tasks else None
    chosen = dataset.select_tasks(
        tasks,
        only=only,
        language=args.lang,
        limit=args.limit,
        include_excluded=args.include_excluded,
    )
    if not chosen:
        raise dataset.DatasetError("после фильтров не осталось задач")
    return chosen


def _do_run(args: argparse.Namespace, tasks: list[dataset.Task]) -> None:
    client = KonturClient(args.url)
    client.config()  # быстрый отказ, если сервис не поднят
    options = runner.RunOptions(
        out_dir=args.out,
        model_label=args.model,
        run_deadline_s=args.deadline,
        poll_s=args.poll,
        workers=args.workers,
        force=args.force,
    )
    runner.run_tasks(client, tasks, options)


def _do_report(args: argparse.Namespace, tasks: list[dataset.Task]) -> None:
    manifest = runner.load_manifest(args.out)
    judged = load_judge_results(args.out / judge.JUDGE_RESULT_NAME)
    data = summary.build_summary(args.model, tasks, manifest, judged)
    _, md_path = summary.write_summary(args.out, data)
    print(md_path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cache = dataset.fetch_official()
        if args.command == "fetch":
            print(f"[ok] набор проверен: {cache / dataset.TASKS_FILE}")
            return 0
        validate_label(args.model)
        tasks = _select(args, cache)
        if args.command in {"run", "all"}:
            _do_run(args, tasks)
        if args.command in {"judge", "all"}:
            judge.run_judge(cache, args.out)
        if args.command in {"report", "all"}:
            _do_report(args, tasks)
    except (dataset.DatasetError, ApiError, ValueError) as exc:
        print(f"[err] {exc}", file=sys.stderr)
        return 1
    return 0
