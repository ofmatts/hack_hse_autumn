import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from importlib.resources import files

import httpx

from .pdf import PdfRead, isolated_pdf_worker
from .reddit import reddit_search
from .search import ArxivSearch, public_url, web_search
from .sources import Source, make_source

Adapter = Callable[[dict, float], Awaitable[list[Source]]]
DESCRIPTIONS = {
    "web.search": "Поиск по открытым веб-источникам",
    "arxiv.search": "Поиск аннотаций arXiv",
    "pdf.read": "Извлечение текста с выбранных страниц PDF",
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
        return {name: demo_search(name, queries) for name, queries in fixtures.items()}
    if mode != "live":
        raise ValueError("AGENT_MODE must be demo or live")

    adapters: dict[str, Adapter] = {}
    backend = os.getenv("SEARCH_BACKEND", "provider")
    if backend not in {"provider", "arctic_shift"}:
        raise ValueError("SEARCH_BACKEND must be provider or arctic_shift")
    endpoint = os.getenv("SEARCH_ENDPOINT", "")
    api_key = os.getenv("SEARCH_API_KEY", "")
    if backend == "arctic_shift" or endpoint or api_key:
        if backend == "provider" and not (
            endpoint.startswith("https://") and public_url(endpoint) and api_key.strip()
        ):
            raise ValueError("Set SEARCH_ENDPOINT (HTTPS) and SEARCH_API_KEY together")
        slots = asyncio.Semaphore(2)

        async def web(arguments: dict, deadline: float) -> list[Source]:
            async with asyncio.timeout_at(deadline), slots:
                if backend == "arctic_shift":
                    return await reddit_search(client, arguments["query"])
                return await web_search(client, endpoint, api_key, arguments["query"])

        adapters["web.search"] = web
    adapters["arxiv.search"] = ArxivSearch(client)
    if command := isolated_pdf_worker():
        adapters["pdf.read"] = PdfRead(command)
    return adapters
