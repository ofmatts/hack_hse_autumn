import asyncio
import re
from urllib.parse import parse_qsl, urlsplit, urlunsplit
from xml.etree import ElementTree

import httpx

from .sources import Source, ToolError, make_source

ARXIV_ENDPOINT = "https://export.arxiv.org/api/query"
ARXIV_ID = re.compile(
    r"(?:[a-z][a-z0-9.-]*/[0-9]{7}|[0-9]{4}\.[0-9]{4,5})v[1-9][0-9]*", re.IGNORECASE
)
ATOM = "{http://www.w3.org/2005/Atom}"
ACCESS_PARAMS = {
    "key",
    "api_key",
    "token",
    "access_token",
    "auth",
    "password",
    "signature",
    "sig",
}


def public_url(url: str) -> str | None:
    if any(char.isspace() or ord(char) < 32 or char == "\\" for char in url):
        return None
    try:
        parts = urlsplit(url)
        if (
            parts.scheme not in {"http", "https"}
            or not parts.hostname
            or parts.username is not None
        ):
            return None
        keys = (
            key.lower().replace("-", "_")
            for key, _ in parse_qsl(parts.query, keep_blank_values=True)
        )
        if any(
            key in ACCESS_PARAMS or key.startswith(("x_amz_", "x_goog_"))
            for key in keys
        ):
            return None
        host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
        port = parts.port
        if port is not None and port != {"http": 80, "https": 443}[parts.scheme]:
            host = f"{host}:{port}"
    except ValueError:
        return None
    normalized = urlunsplit((parts.scheme, host, parts.path, parts.query, ""))
    return normalized if len(normalized) <= 2048 else None


def check_status(response: httpx.Response) -> None:
    if response.status_code == 429:
        raise ToolError("RATE_LIMITED")
    if not response.is_success:
        raise ToolError("TOOL_UNAVAILABLE")


async def web_search(
    client: httpx.AsyncClient,
    endpoint: str,
    api_key: str,
    query: str,
    *,
    backend: str = "provider",
    remember=None,
    deadline: float | None = None,
) -> list[Source]:
    if backend == "deepseek":
        if len(query) > 128:
            # Use a node failure understood by the orchestrator, not INVALID_INPUT
            # (which is reserved for invalid plans and aborts execution).
            raise ToolError("TOOL_UNAVAILABLE")
        payload = {"query": query, "count": 3, "need_content": True}
    else:
        payload = {"query": query, "max_results": 3, "search_depth": "advanced"}
    for attempt in range(2):
        remaining = deadline - asyncio.get_running_loop().time() if deadline else 18
        if remaining <= 0:
            raise ToolError("TOOL_TIMEOUT")
        try:
            response = await client.post(
                endpoint,
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
                timeout=min(8, remaining),
            )
        except httpx.TransportError:
            if attempt:
                raise ToolError("TOOL_UNAVAILABLE") from None
            await asyncio.sleep(min(0.5, remaining))
            continue
        if response.status_code not in {429, 500, 502, 503, 504} or attempt:
            break
        try:
            delay = max(0.5, float(response.headers.get("retry-after", "0.5")))
        except ValueError:
            delay = 0.5
        remaining = deadline - asyncio.get_running_loop().time() if deadline else 18
        if delay >= remaining:
            check_status(response)
        await asyncio.sleep(delay)
    check_status(response)
    try:
        results = response.json()["results"]
    except (ValueError, KeyError, TypeError):
        raise ToolError("TOOL_BAD_RESPONSE") from None
    if not isinstance(results, list):
        raise ToolError("TOOL_BAD_RESPONSE")

    sources: dict[str, Source] = {}
    for item in results[:3]:
        if not isinstance(item, dict):
            continue
        title, url, text = (item.get(key) for key in ("title", "url", "content"))
        if backend == "deepseek" and not text:
            text = item.get("summary") or item.get("snippet")
        if not all(isinstance(value, str) for value in (title, url, text)):
            continue
        locator = public_url(url)
        if locator is None or locator in sources:
            continue
        if source := make_source("web.search", locator, locator, title, text):
            sources[locator] = source
            # Only the actual extracted content is eligible for full-page reading.
            content = item.get("content")
            if backend == "deepseek" and remember is not None and isinstance(content, str) and content.strip():
                remember(source, content)
    return list(sources.values())


def parse_atom(payload: bytes) -> list[Source]:
    try:
        text = payload.decode("utf-8-sig")
        if "<!DOCTYPE" in text:
            raise ValueError
        feed = ElementTree.fromstring(text)
        if feed.tag != f"{ATOM}feed":
            raise ValueError
    except (ValueError, ElementTree.ParseError):
        raise ToolError("TOOL_BAD_RESPONSE") from None

    sources: dict[str, Source] = {}
    for entry in feed.findall(f"{ATOM}entry")[:3]:
        raw_id = entry.findtext(f"{ATOM}id", "").strip()
        if raw_id.startswith(
            ("http://arxiv.org/api/errors", "https://arxiv.org/api/errors")
        ):
            raise ToolError("TOOL_BAD_RESPONSE")
        match = re.fullmatch(r"https?://(?:export\.)?arxiv\.org/abs/(.+)", raw_id)
        if match is None or ARXIV_ID.fullmatch(match[1]) is None:
            continue
        identifier = match[1]
        locator = f"arxiv:{identifier}"
        title = entry.findtext(f"{ATOM}title", "")
        summary = entry.findtext(f"{ATOM}summary", "")
        if source := make_source(
            "arxiv.search",
            locator,
            f"https://arxiv.org/abs/{identifier}",
            title,
            summary,
        ):
            sources.setdefault(locator, source)
    return list(sources.values())


class ArxivSearch:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.lock = asyncio.Lock()
        self.next_request = 0.0

    async def __call__(self, arguments: dict, deadline: float) -> list[Source]:
        loop = asyncio.get_running_loop()
        sent = False
        try:
            async with asyncio.timeout_at(deadline), self.lock:
                if self.next_request >= deadline:
                    raise ToolError("RATE_LIMITED")
                await asyncio.sleep(max(0, self.next_request - loop.time()))
                sent = True
                try:
                    return await self.fetch(arguments["query"])
                finally:
                    self.next_request = loop.time() + 3
        except TimeoutError:
            raise ToolError("TOOL_TIMEOUT" if sent else "RATE_LIMITED") from None

    async def fetch(self, query: str) -> list[Source]:
        async with self.client.stream(
            "GET",
            ARXIV_ENDPOINT,
            params={"search_query": query, "start": 0, "max_results": 3},
        ) as response:
            check_status(response)
            payload = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=65536):
                if len(payload) + len(chunk) > 1024 * 1024:
                    raise ToolError("TOOL_BAD_RESPONSE")
                payload.extend(chunk)
        return parse_atom(payload)
