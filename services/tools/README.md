# MCP-сервис «Контур»

Вадим запускает `python -m kontur_tools` из окружения с установленным wheel. Сервер читает JSON-RPC из `stdin`, отправляет ответы в `stdout` и пишет события с `call_id` в `stderr`. При сборке в wheel попадают схема MCP и демо-выдержки из `docs/`, чтобы клиент и сервер использовали один контракт.

## Сборка и проверка

Из корня репозитория с `uv` и C-компилятором выполните в PowerShell. Версию Python берите с машины оркестратора. В ветке `orch` для стенда указан CPython 3.14.

```powershell
uv python install 3.14
uv build --wheel --python 3.14 --out-dir services/tools/dist services/tools
$wheel = Get-ChildItem services/tools/dist/kontur_tools-1.0.0-cp314-*.whl | Select-Object -First 1
uv run --no-project --python 3.14 --with $wheel.FullName python -B -m unittest discover -s tests/tools -v
uv run --no-project --python 3.14 --with $wheel.FullName python -B docs/verify.py
```

По умолчанию `AGENT_MODE=demo`. Сервер отдаёт фиксированные источники по запросам из `docs/examples/flow.json` и `docs/examples/tools.json`. Тесты прогоняют отдельный MCP-процесс из установленного пакета, включая `pdf.read` на синтетическом PDF.

Для `AGENT_MODE=live` укажите `SEARCH_ENDPOINT` (HTTPS) и `SEARCH_API_KEY`, чтобы включить `web.search`. Для `arxiv.search` отдельный ключ не нужен. `pdf.read` появляется в live-каталоге при доступном Linux network namespace через `unshare`; на Windows и в приложенческом demo пользовательские PDF отключены.

Для защиты достаточно показать путь одного вызова. Шлюз Вадима передаёт подтверждённый вызов по MCP, адаптер получает текст, `_text.pyx` сворачивает пробелы и обрезает выдержку, а сервер возвращает `Source` со стабильным ID по локатору.
