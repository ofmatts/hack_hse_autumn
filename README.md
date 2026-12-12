# hack_hse_autumn

Оркестратор параллельного исследования. [Архитектура и контракты](docs/README.md).

Реализован Core: проверка DAG, параллельный планировщик исполнения и Python API исследования. Реальные Agents, HTTP, хранилище и MCP требуют подключения реализаций смежных модулей. Команды проверки Core работают без БД, сети и ключей провайдеров после установки зависимостей.

## Python API Core

`kontur.engine.Graph` принимает подключаемые `ResearchPlanner`, `ResearchWorker`, `Engine`, `Tracer` и настроенный `max_report_chars`. Типы определены в `kontur.contracts.research`.

```python
# Автономный режим: полный prompt бенчмарка достаточен для входа.
result = await graph.run(prompt)

# Редактируемый режим: исполнители не вызываются до execute().
plan = await graph.prepare(prompt, characteristics="Предпочитай официальные источники")
plan = graph.revise(plan, edited_nodes)
# Приложение сохраняет и согласует конкретную версию.
result = await graph.execute(plan)

# Успешный результат можно передать в DeepResearch Bench II.
if result.status == "SUCCEEDED":
    output_path.write_text(result.markdown, encoding="utf-8")
```

При сбое ветви результат содержит состояния и успешные отчёты соседних узлов, а `markdown` равен `None`. Настройки объёма, сохранность полного prompt и границы интеграции описаны в [контракте Core](docs/modules/engine/INTERFACE.md).

## Окружение

| Компонент | Версия или инструмент |
|---|---|
| Python | CPython 3.14, задан в `.python-version` и `pyproject.toml` |
| Зависимости и виртуальное окружение | `uv` |
| База данных | PostgreSQL 18.7, образ `postgres:18.7` в `compose.yaml` |
| Линтер | Ruff, цель `py314` |
| Тесты | pytest, включая существующие тесты на `unittest` |

Установите [uv](https://docs.astral.sh/uv/getting-started/installation/). Команды из корня репозитория одинаковы в PowerShell, Bash и Zsh.

```console
uv python install
uv sync --locked
uv run --locked python --version
uv run --locked ruff check .
uv run --locked pytest -m "not postgres"
uv run --locked python docs/verify.py
```

Для первичной генерации `uv.lock` выполните `uv lock` и сохраните файл в Git вместе с `pyproject.toml`. После этого разработчики используют `uv sync --locked` с одной версией lock-файла.

## PostgreSQL и интеграционные тесты

```console
docker compose up -d --wait postgres
uv run --locked --env-file .env.example pytest -m postgres
```

Compose запускает PostgreSQL на localhost и применяет начальную миграцию при создании пустого тома. Тесты создают отдельные базы и используют `KONTUR_TEST_DATABASE_URL` с правом `CREATEDB`. Учётные данные из `.env.example` предназначены для локального стенда. Для своего окружения создайте `.env` по этому образцу. Если порт 5432 занят, задайте `KONTUR_POSTGRES_PORT` и обновите порт в обоих DSN.

Команда запуска приложения после подключения реализаций движка, агентов, трассировки и MCP-сервера:

```console
uv run --locked --env-file .env python -m kontur
```

## Синхронизация команды

1. Перед объединением веток проверьте один и тот же коммит и один `uv.lock` на Linux, Windows и macOS. GitHub Actions запускает Ruff, модульные тесты и проверки контрактов на всех трёх ОС. Тесты PostgreSQL в CI выполняются на Linux через тот же Compose.
2. На целевых ОС выполните интеграционный прогон с PostgreSQL из Compose. Проверяйте MCP по stdio через `sys.executable` в том же окружении, пути через `pathlib`, а JSON и логи в UTF-8.
3. После появления пакета `services/tools` соберите wheel Cython на каждой целевой ОС и архитектуре. Установите wheel в чистое окружение и проверьте запуск MCP и импорт `kontur_tools._text`. Каталоги `.venv`, бинарники расширения и wheel между ОС не переносятся.
4. Перед демонстрацией на целевой машине пройдите сквозной сценарий с PostgreSQL, оркестратором и установленным MCP-сервисом. Зафиксируйте коммит, ОС, архитектуру, версию Python, результаты проверок и пропущенные сценарии.

## Оркестратор

Оркестратор сохраняет редактируемые планы, ставит утверждённые версии в очередь PostgreSQL и передаёт их движку. HTTP-контракт и примеры запросов находятся в [docs](docs/README.md).

Для проверки stdio-клиент запускает локальный процесс с ответами из примера MCP.

### Сборка стенда

1. Запустите БД через Compose. При ручном развёртывании примените [миграцию](docs/sql/001_init.sql) к пустой БД через `psql -v ON_ERROR_STOP=1 -d kontur -f docs/sql/001_init.sql`.
2. Задайте переменные окружения по `.env.example`. В режиме `demo` нужны БД и установленный wheel `kontur_tools` с фикстурами. В режиме `live` добавьте настройки провайдеров.
3. Подключите компоненты смежных участников в `kontur/bootstrap/app.py`. Оркестратор использует `Scheduler(tracer=..., semaphore=...)`, `PgTracer(database_url)` и фабрику `kontur.agents.build_agents(mode=..., tools=..., tracer=..., client=..., endpoint=..., model=..., api_key=...)`, которая возвращает пару `(Planner, Worker)`. Эти реализации и пакет инструментов поставляются отдельно.
4. Запустите приложение через `uv run --locked --env-file .env python -m kontur`. После подключения к БД, получения блокировки диспетчера, восстановления запусков и проверки каталога MCP API доступен на `http://127.0.0.1:8000`. Первичная проверка — `GET /api/config`.
