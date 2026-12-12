"""Bounded full-page retrieval. Every destination is pinned to a public IP."""

import asyncio
import ipaddress
import socket
import time
from collections import OrderedDict
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from .search import check_status, public_url
from .sources import ToolError

MAX_BYTES = 2 * 1024 * 1024
MAX_CHARS = 200_000


def blocked(source: dict, restrictions: list[str]) -> bool:
    title = " ".join(source["title"].casefold().split())
    for restriction in restrictions:
        value = " ".join(restriction.casefold().split())
        if value.startswith(("http://", "https://")):
            denied = urlsplit(value)
            actual = urlsplit(source["url"] or "")
            if (denied.netloc, denied.path.rstrip("/")) == (
                actual.netloc,
                actual.path.rstrip("/"),
            ):
                return True
        elif value and value in title:
            return True
    return False


class PageText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.skip = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style", "noscript", "template"}:
            self.skip += 1
        if not self.skip and tag in {
            "p",
            "div",
            "br",
            "li",
            "h1",
            "h2",
            "h3",
            "tr",
            "section",
        }:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in {"script", "style", "noscript", "template"}:
            self.skip = max(0, self.skip - 1)
        elif not self.skip and tag in {
            "p",
            "div",
            "li",
            "h1",
            "h2",
            "h3",
            "tr",
            "section",
        }:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip:
            self.parts.append(data)

    def text(self):
        return "\n".join(
            line
            for line in (" ".join(s.split()) for s in "".join(self.parts).splitlines())
            if line
        )


async def public_address(host: str, port: int) -> str:
    try:
        records = await asyncio.to_thread(
            socket.getaddrinfo, host, port, type=socket.SOCK_STREAM
        )
        addresses = [record[4][0] for record in records]
        if not addresses or any(
            not ipaddress.ip_address(ip).is_global for ip in addresses
        ):
            raise ToolError("TOOL_NOT_APPROVED")
        return addresses[0]
    except OSError, ValueError:
        raise ToolError("TOOL_UNAVAILABLE") from None


class ReadPage:
    def __init__(self, client: httpx.AsyncClient, *, fixtures=None):
        self.client = client
        self.fixtures = fixtures
        self.slots = asyncio.Semaphore(3)
        self.content = OrderedDict()
        self.content_chars = 0

    def remember(self, source: dict, text: str) -> None:
        """Keep provider-extracted page text, never summaries, within a bounded cache."""
        if not text.strip() or len(text) > MAX_CHARS or "\x00" in text:
            return
        key = tuple(sorted(source.items()))
        previous = self.content.pop(key, None)
        if previous:
            self.content_chars -= len(previous[1])
        self.content[key] = (dict(source), text, time.monotonic())
        self.content_chars += len(text)
        while self.content_chars > 2_000_000 or len(self.content) > 128:
            _, (_, removed, _) = self.content.popitem(last=False)
            self.content_chars -= len(removed)

    async def __call__(self, arguments: dict, deadline: float) -> dict:
        source = arguments["source"]
        restrictions = arguments["excluded_sources"]
        if (
            source["kind"] != "web.search"
            or not source["url"]
            or blocked(source, restrictions)
        ):
            raise ToolError("TOOL_NOT_APPROVED")
        cached = self.content.get(tuple(sorted(source.items())))
        if cached and cached[0] == source and time.monotonic() - cached[2] <= 900:
            return {"source": source, "text": cached[1], "complete": True}
        async with asyncio.timeout_at(deadline), self.slots:
            if self.fixtures is not None:
                if source not in self.fixtures:
                    raise ToolError("TOOL_NOT_APPROVED")
                text = (
                    source["excerpt"] + "\n\nComplete synthetic demonstration document."
                )
            else:
                text = await self.fetch(source, restrictions)
        if not text.strip():
            raise ToolError("NO_EVIDENCE")
        if len(text) > MAX_CHARS:
            raise ToolError("CONTEXT_LIMIT")
        if "\x00" in text:
            raise ToolError("TOOL_BAD_RESPONSE")
        return {"source": source, "text": text, "complete": True}

    async def fetch(self, source, restrictions):
        url = source["url"]
        for _ in range(6):
            normalized = public_url(url)
            if normalized is None or blocked({**source, "url": url}, restrictions):
                raise ToolError("TOOL_NOT_APPROVED")
            original = httpx.URL(normalized)
            ip = await public_address(
                original.host,
                original.port or (443 if original.scheme == "https" else 80),
            )
            # The TCP destination cannot be rebound between validation and connection.
            pinned = original.copy_with(host=ip)
            async with self.client.stream(
                "GET",
                pinned,
                headers={
                    "Host": original.netloc.decode("ascii"),
                    "Cookie": "",
                    "Connection": "close",
                    "Accept-Encoding": "identity",
                },
                extensions={"sni_hostname": original.raw_host.decode("ascii")},
                follow_redirects=False,
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise ToolError("TOOL_BAD_RESPONSE")
                    url = urljoin(normalized, location)
                    continue
                check_status(response)
                if (
                    response.headers.get("content-encoding", "identity").casefold()
                    != "identity"
                ):
                    raise ToolError("TOOL_UNAVAILABLE")
                media = (
                    response.headers.get("content-type", "")
                    .split(";")[0]
                    .lower()
                    .strip()
                )
                if media not in {"text/plain", "text/html", "application/xhtml+xml"}:
                    raise ToolError("TOOL_UNAVAILABLE")
                payload = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(payload) + len(chunk) > MAX_BYTES:
                        raise ToolError("CONTEXT_LIMIT")
                    payload.extend(chunk)
                try:
                    content = payload.decode(
                        response.encoding or "utf-8", errors="replace"
                    )
                except LookupError:
                    raise ToolError("TOOL_BAD_RESPONSE") from None
                if media == "text/plain":
                    return content
                parser = PageText()
                parser.feed(content)
                return parser.text()
        raise ToolError("TOOL_UNAVAILABLE")
