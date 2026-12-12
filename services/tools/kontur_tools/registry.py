import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from importlib.resources import files

import httpx

from .pages import ReadPage
from .pdf import PdfRead, isolated_pdf_worker
from .reddit import reddit_search
from .search import ArxivSearch, public_url, web_search
from .sources import Source, make_source

Adapter = Callable[[dict, float], Awaitable[list[Source]]]
DESCRIPTIONS = {
    "web.search": "Поиск по открытым веб-источникам",
    "arxiv.search": "Поиск аннотаций arXiv",
    "pdf.read": "Извлечение текста с выбранных страниц PDF",
    "web.read": "Полный текст разрешённого результата веб-поиска",
}


def demo_search(kind: str, fixtures: dict) -> Adapter:
    async def invoke(arguments: dict, deadline: float) -> list[Source]:
        # Небольшая задержка позволяет показать перекрытие ветвей на стенде.
        await asyncio.sleep(0.6)
        sources = []
        for item in fixtures.get(arguments["query"], []):
            if source := make_source(
                kind, item["locator"], item["url"], item["title"], item["excerpt"]
            ):
                sources.append(source)
        return sources

    return invoke


def build_registry(client: httpx.AsyncClient, mode: str) -> dict[str, Adapter]:
    if mode == "demo":
        fixtures = json.loads(
            files(__package__).joinpath("demo.json").read_text(encoding="utf-8")
        )
        adapters = {
            name: demo_search(name, queries) for name, queries in fixtures.items()
        }
        pages = [
            source
            for queries in fixtures.values()
            for sources in queries.values()
            for source in sources
        ]
        adapters["web.read"] = ReadPage(client, fixtures=pages)
        return adapters
    if mode != "live":
        raise ValueError("AGENT_MODE must be demo or live")

    adapters: dict[str, Adapter] = {}
    pages = ReadPage(client)
    backend = os.getenv("SEARCH_BACKEND", "provider")
    if backend not in {"provider", "arctic_shift", "deepseek"}:
        raise ValueError("SEARCH_BACKEND must be provider, arctic_shift or deepseek")
    endpoint = os.getenv("SEARCH_ENDPOINT", "")
    api_key = os.getenv("SEARCH_API_KEY", "")
    if backend in {"arctic_shift", "deepseek"} or endpoint or api_key:
        if backend in {"provider", "deepseek"} and not (
            endpoint.startswith("https://") and public_url(endpoint) and api_key.strip()
        ):
            raise ValueError("Set SEARCH_ENDPOINT (HTTPS) and SEARCH_API_KEY together")
        slots = asyncio.Semaphore(2)

        async def web(arguments: dict, deadline: float) -> list[Source]:
            async with asyncio.timeout_at(deadline), slots:
                if backend == "arctic_shift":
                    return await reddit_search(client, arguments["query"])
                return await web_search(
                    client,
                    endpoint,
                    api_key,
                    arguments["query"],
                    backend=backend,
                    remember=pages.remember,
                    deadline=deadline,
                )

        adapters["web.search"] = web
    adapters["arxiv.search"] = ArxivSearch(client)
    adapters["web.read"] = pages
    if command := isolated_pdf_worker():
        adapters["pdf.read"] = PdfRead(command)
    return adapters
