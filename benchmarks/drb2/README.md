# Прогон DeepResearch Bench II против Kontur

Платформа проверяет **всё решение целиком**: она подаёт задачи DRB2 в HTTP API
(`POST /api/plans` → `approve-and-run` → `GET /api/runs/{id}`), сохраняет итоговый текст как
отчёт `idx-N.md`, оценивает отчёты **официальным судьёй** и считает итоги. Бенчмарк не знает про
внутренности модулей: годится любая реализация, которая отвечает по `docs/contracts/openapi.json`.

## Что закреплено

- Официальный репозиторий `imlrz/DeepResearch-Bench-II`, коммит `ca2d511` (судья GPT-5.5).
- `tasks_and_rubrics.jsonl`: 132 задачи, sha256 проверяется перед каждым запуском.
- Задачи 112 и 114 исключены по умолчанию, как в лидерборде (`--include-excluded` возвращает).
- Данные скачиваются в `benchmarks/.cache/` и в git не попадают: лицензии задач разные.

## Запуск

```bash
uv run python -m benchmarks.drb2 fetch                      # скачать и проверить набор
uv run python -m benchmarks.drb2 run --url http://127.0.0.1:8000 --tasks 1-3 --model kontur-v1
export OPENAI_API_KEY=...                                    # только для судьи
uv run python -m benchmarks.drb2 judge --model kontur-v1
uv run python -m benchmarks.drb2 report --model kontur-v1    # summary.md и summary.json
uv run python -m benchmarks.drb2 all --lang en --limit 10    # run, judge и report подряд
```

Результаты лежат в `reports/drb2/` (каталог в `.gitignore`): `runs.jsonl`, `report/<модель>/`,
`judge.jsonl`, `summary.*`. Повторный `run` пропускает успешные задачи, `--force` перезапускает.

## Метрики

- **valid** считается как в официальном `aggregate_scores.py`: среднее по задачам с результатом судьи.
- **strict** делит на все выбранные задачи: упавший запуск, пустой отчёт и сбой судьи дают 0.
  Это главное число: система не должна выигрывать от того, что чаще падает.
- `blocked_rate` — доля рубрик с оценкой −1 (ссылка на запрещённый источник).
- Из журнала событий собираются вызовы модели и инструментов, токены (если известны, иначе
  `н/д`, а не 0), незакрытые span и нарушения порядка `seq`.

## Ограничения

Для live-прогона с DeepSeek задайте в локальном `.env`:
`AGENT_MODE=live`, `LLM_ENDPOINT=https://api.deepseek.com/chat/completions`,
`LLM_MODEL=deepseek-flash`, `LLM_API_KEY`, `SEARCH_BACKEND=deepseek`,
`SEARCH_ENDPOINT=https://api.deepseek.com/v1/tools/search` и `SEARCH_API_KEY`.
Модель и поиск могут использовать один ключ DeepSeek. Поисковые запросы ограничены
128 символами API DeepSeek. После изменения `.env` пересоздайте контейнер приложения:
`docker compose up -d --build app`. Ключ DeepSeek не заменяет `OPENAI_API_KEY`
официального судьи GPT-5.5.

- Судья платный и требует `OPENAI_API_KEY`. Ключ передаётся только в окружении дочернего процесса.
- В демо-режиме Kontur (фикстуры MCP) осмысленных оценок ждать нельзя: бенчмарк измеряет живой режим.
- Результаты одного прогона не доказывают стабильность: LLM-судья и выдача поиска меняются.
- Объём отчёта у судьи ограничен 150 000 символов. У Kontur максимум задаётся через
  `MAX_REPORT_CHARS` (по умолчанию 50 000, до 150 000). Полный исходный prompt отправляется
  без усечения; слишком длинный запрос отклоняется, чтобы сохранить условия задачи.
