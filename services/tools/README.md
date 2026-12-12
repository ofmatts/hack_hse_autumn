# MCP-сервис «Контур»

Сервис ищет статьи на arXiv, ищет в интернете и читает текст из PDF. Cython убирает лишние пробелы и обрезает выдержки до 1200 символов. Оркестратор запускает сервис командой `python -m kontur_tools` и общается с ним по MCP через `stdio`.

## Как собрать и проверить

Открой PowerShell в корне проекта. Для сборки нужны `uv` и C-компилятор. На стенде используем Python 3.14.

```powershell
uv python install 3.14
uv build --wheel --python 3.14 --out-dir services/tools/dist services/tools
$wheel = (Get-ChildItem services/tools/dist/*cp314*.whl | Select-Object -First 1).FullName
uv run --no-project --python 3.14 --with $wheel --with pytest python -m pytest -q tests/tools
```

По умолчанию сервер запускается в режиме `demo` с фиксированными данными. Обычные тесты проверяют в том числе вызовы MCP и чтение синтетического PDF.

## Как проверить живой поиск

Из того же PowerShell включи live-тесты. Клиент сам поднимет сервер, отправит запросы и выведет `call_id`, ссылки и выдержки.

```powershell
$env:KONTUR_TEST_LIVE = '1'
uv run --no-project --python 3.14 --with $wheel --with pytest python -m pytest -q -s tests/tools/test_live.py
Remove-Item Env:\KONTUR_TEST_LIVE
```

arXiv работает без ключа. Для проверки обычного провайдера веб-поиска добавь `--env-file .env` после `uv run` и подставь путь к файлу команды. В нём должны быть `SEARCH_ENDPOINT` и `SEARCH_API_KEY`.

## Полная статья и пост без ключей

Для этого прогона нужен установленный Google Chrome. MCP ищет статью и архивный пост, затем Playwright читает HTML статьи, а Arctic Shift отдаёт текст поста. Результаты сохраняются в `services/tools/dist/full-sources/`.

```powershell
$env:KONTUR_TEST_LIVE = '1'
$env:KONTUR_TEST_FULL_SOURCES = '1'
uv run --no-project --python 3.14 --with $wheel --with pytest --with playwright python -m pytest -q -s tests/tools/test_live.py -k full_sources
Remove-Item Env:\KONTUR_TEST_LIVE, Env:\KONTUR_TEST_FULL_SOURCES
```

Для ручного вызова установи `SEARCH_BACKEND=arctic_shift` и `AGENT_MODE=live`. В этом режиме `web.search` проверяет три свежих архивных поста указанного сабреддита. Пример запроса — `r/Rag hybrid retrieval`. Архив может отставать от Reddit. В ответы MCP по-прежнему идут короткие выдержки. Полные тексты сохраняет тест.

Пользовательские PDF в режиме `live` доступны на Linux с изоляцией через `unshare`.
