"""Платформа прогона DeepResearch Bench II против HTTP API Kontur.

Цепочка: задачи DRB2 → ``POST /api/plans`` → ``approve-and-run`` → отчёт ``idx-N.md`` →
официальный судья (закреплённая версия) → подсчёт оценок и телеметрии из журнала событий.
Запуск: ``python -m benchmarks.drb2 --help``.
"""
