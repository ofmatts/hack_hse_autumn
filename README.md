# hack_hse_autumn

Оркестратор параллельного исследования. [Архитектура и контракты](docs/README.md).

Приложение объединяет редактор планов, HTTP API, PostgreSQL, параллельный DAG, исследовательских агентов, MCP и журнал событий. Bootstrap подключает настоящие реализации Gateway, PageReader и Tracer. В demo модель и материалы синтетические; для live нужны настройки провайдеров.

## Быстрый запуск

```console
docker compose --profile app up -d --build --wait
```

Откройте [http://127.0.0.1:8000/](http://127.0.0.1:8000/). По умолчанию запускается demo: создайте план, отредактируйте узлы, подтвердите и дождитесь Markdown с источниками. Данные и журнал хранятся в PostgreSQL между перезапусками. Остановка: `docker compose --profile app down`; том БД сохраняется.

Вверху интерфейса настройте «Одновременно агентов»: общий лимит от 1 до 8 действует для всех исследований и сохраняется в PostgreSQL. Его можно менять во время работы; уменьшение лимита позволяет уже начатым этапам завершиться. `MAX_PARALLEL` задаёт начальное значение, пока настройка ещё не сохранена через UI.

В ходе исследования кнопка «Приостановить» прекращает запуск следующих этапов и дожидается начатых. «Продолжить» использует сохранённые результаты и выполняет оставшиеся этапы. «Запустить с начала» доступна после паузы или завершения: создаётся новая попытка с новым ID и трассой, прежние отчёты остаются в БД. Перезагрузка страницы сохраняет состояние паузы. Миграция `003_run_controls.sql` применяется приложением автоматически при старте.

Для live задайте `AGENT_MODE=live`, полный Chat Completions endpoint в `LLM_ENDPOINT`, `LLM_MODEL`, `LLM_API_KEY` и настройки поиска в `.env`. Обычный поиск использует `SEARCH_ENDPOINT`/`SEARCH_API_KEY`; `SEARCH_BACKEND=arctic_shift` включает поиск Reddit с запросами `r/subreddit`. Затем повторите команду запуска. Ключи в репозиторий не добавляются.

HTTP сохраняет исходный prompt до 128000 символов, дополнительные требования, системное дополнение и политику объёма с каждой ревизией. Максимум отчёта по умолчанию 50000 символов, настраивается через `MAX_REPORT_CHARS` до 150000; целевой объём можно выбрать в интерфейсе. Вход модели имеет отдельный лимит и включает инструкции и доказательства.

Прогон и оценка [DeepResearch Bench II](benchmarks/drb2/README.md) выполняются отдельно. Demo проверяет механику приложения, а качество исследования оценивается только с live-моделью и официальным судьёй.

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

## Подключение Agents

Синхронная фабрика `kontur.agents.build_research_agents` возвращает пару для `Graph`:

```python
planner, worker = build_research_agents(
    mode="live", tools=tools, pages=pages, tracer=tracer,
    client=client, endpoint=completion_endpoint, model=model_name, api_key=api_key,
)
```

`client` — переданный `httpx.AsyncClient`, endpoint — полный адрес Chat Completions. Адаптер не читает env и не закрывает общий клиент. `pages` реализует `PageReader` и возвращает полный текст только для разрешённых результатов поиска. Контракт подключения и задачи Вадима/Любы описаны в [интерфейсе Agents](docs/modules/agents/INTERFACE.md).

Синтетический сквозной пример создаёт `.md` без внешних API и PostgreSQL:

```console
uv run --locked python examples/agents_demo.py --output report/demo/idx-2.md
```

Пример демонстрирует механику; это не результат оценки DeepResearch Bench II.

## Окружение

| Компонент | Версия или инструмент |
|---|---|
| Python | CPython 3.14, задан в `.python-version` и `pyproject.toml` |
| Зависимости и виртуальное окружение | `uv` |
| База данных | PostgreSQL 18.7, образ `postgres:18.7` в `compose.yaml` |
| Линтер | Ruff, цель `py314` |
| Тесты | pytest, включая существующие тесты на `unittest` |

Установите [uv](https://docs.astral.sh/uv/getting-started/installation/). `uv sync --locked` устанавливает также локальный MCP-пакет и собирает его Cython-расширение: нужен C-компилятор для CPython 3.14 (GCC/Clang или MSVC). Dockerfile уже содержит инструменты сборки. Команды ниже выполняются из корня репозитория.

```console
uv python install
uv sync --locked
uv run --locked python --version
uv run --locked ruff check .
uv run --locked pytest -m "not postgres"
uv run --locked python docs/verify.py
```

## PostgreSQL и интеграционные тесты

```console
docker compose up -d --wait postgres
uv run --locked --env-file .env.example pytest -m postgres
```

Compose запускает PostgreSQL на localhost и применяет начальную миграцию при создании пустого тома. Тесты создают отдельные базы и используют `KONTUR_TEST_DATABASE_URL` с правом `CREATEDB`. Учётные данные из `.env.example` предназначены для локального стенда. Для своего окружения создайте `.env` по этому образцу. Если порт 5432 занят, задайте `KONTUR_POSTGRES_PORT` и обновите порт в обоих DSN.

Команда запуска приложения без Docker после настройки `.env` и запуска PostgreSQL:

```console
uv run --locked --env-file .env python -m kontur
```

## Синхронизация команды

1. Перед объединением веток проверьте один и тот же коммит и один `uv.lock` на Linux, Windows и macOS. GitHub Actions запускает Ruff, модульные тесты и проверки контрактов на всех трёх ОС. Тесты PostgreSQL в CI выполняются на Linux через тот же Compose.
2. На целевых ОС выполните интеграционный прогон с PostgreSQL из Compose. Проверяйте MCP по stdio через `sys.executable` в том же окружении, пути через `pathlib`, а JSON и логи в UTF-8.
3. Проверьте сборку `services/tools` при `uv sync --locked` на каждой целевой ОС и архитектуре. Каталоги `.venv`, бинарники расширения и wheel между ОС не переносятся.
4. Перед демонстрацией на целевой машине пройдите сквозной сценарий с PostgreSQL, оркестратором и установленным MCP-сервисом. Зафиксируйте коммит, ОС, архитектуру, версию Python, результаты проверок и пропущенные сценарии.

## Оркестратор

Оркестратор сохраняет редактируемые планы, ставит утверждённые версии в очередь PostgreSQL и передаёт их движку. HTTP-контракт и примеры запросов находятся в [docs](docs/README.md).

Веб-интерфейс находится в `web/` и открывается по адресу `http://127.0.0.1:8000/`, когда оркестратор раздаёт этот каталог. Для фронтенда достаточно браузера, сборка не требуется. [Браузерные тесты и сценарий демонстрации](tests/e2e/README.md) можно выполнить на контрактных фикстурах до подключения оркестратора.

Команда `uv run --locked pytest -m "not postgres"` проверяет HTTP, диспетчер, агентов и настоящий MCP-процесс. PostgreSQL-тесты дополнительно проверяют штатный bootstrap, миграцию прежних данных, сохранение параметров, перезапуск и полный прогон исследования.

### Проверка оркестратора без других веток

Запустите из корня репозитория в окружении с зависимостями проекта. Если зависимости ещё не установлены, используйте `uv run python -m tests.stand`.

```console
python -m tests.stand
```

Команда прогоняет два сценария через FastAPI внутри процесса. Первый заканчивается `SUCCEEDED`. Во втором ожидается `FAILED` с кодом `TOOL_TIMEOUT` у ветви конкурентов. Данные о спросе сохраняются, синтез получает `SKIPPED`. Оба сценария проверяют конфликт старой версии, два параллельных шага, события и повторное подтверждение без второго запуска. При успешной проверке обе строки начинаются с `OK`, код выхода равен нулю.

Работают HTTP, PlanService, RunService, Dispatcher, Scheduler, ToolGateway и MCP-клиент. Планировщик, исполнители и трассировка тестовые. Отдельный Python-процесс отвечает по stdio данными из `docs/examples`. Внешних запросов нет. Для любой цели используется один граф велопроката. Граф можно редактировать в пределах общего контракта, включая несколько вызовов и промежуточные узлы. Неизвестный запрос возвращает `NO_EVIDENCE`.

Для ручной проверки запустите `python -m tests.stand --serve`. Во втором окне PowerShell выполните команды ниже. Повторите последний GET после завершения шагов.

```powershell
$api = 'http://127.0.0.1:8000/api'
$plan = Invoke-RestMethod "$api/plans" -Method Post -ContentType 'application/json' -Body '{"goal":"Test"}'
$run = Invoke-RestMethod "$api/plans/$($plan.id)/approve-and-run" -Method Post -ContentType 'application/json' -Body '{"version":1}'
Invoke-RestMethod "$api/runs/$($run.id)" | ConvertTo-Json -Depth 8
Invoke-RestMethod "$api/runs/$($run.id)/events" | ConvertTo-Json -Depth 8
```

По умолчанию данные остаются в памяти до остановки процесса. Для проверки с настоящим хранилищем запустите PostgreSQL через Compose и выполните `uv run --env-file .env.example python -m tests.stand --postgres`. Можно добавить `--serve`. Стенд использует `KONTUR_TEST_DATABASE_URL` с правом CREATEDB, создаёт отдельную БД со случайным именем, применяет миграцию и удаляет эту БД при штатном выходе.

### Сборка стенда

1. Запустите БД через Compose. При ручном развёртывании примените [миграцию](docs/sql/001_init.sql) к пустой БД через `psql -v ON_ERROR_STOP=1 -d kontur -f docs/sql/001_init.sql`.
2. Задайте переменные окружения по `.env.example`. В режиме `demo` нужны БД и установленный wheel `kontur_tools` с фикстурами. В режиме `live` добавьте настройки провайдеров.
3. Bootstrap в `kontur/bootstrap/app.py` собирает `Scheduler`, `PgTracer(dsn_connector(...))`, MCP и `build_research_agents(..., pages=tools)`. При старте под блокировкой диспетчера автоматически применяются миграции и восстанавливаются прерванные запуски.
4. Запустите приложение через `uv run --locked --env-file .env python -m kontur`. Первичная проверка — `GET /api/config`. Адрес задаётся `KONTUR_HOST` и `KONTUR_PORT` (по умолчанию `127.0.0.1:8000`).
