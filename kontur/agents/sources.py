"""Source identity, exclusions and deterministic ordering without network access."""

import hashlib
import re
from dataclasses import replace
from urllib.parse import parse_qsl, urlsplit, urlunsplit
from uuid import UUID

from kontur.contracts import DomainError, Source

_ACCESS_PARAMS = {"key", "api_key", "token", "access_token", "signature", "sig"}


def canonical_url(value: str) -> str:
    try:
        if not isinstance(value, str) or any(
            character.isspace() or character in '<>"\\' for character in value
        ):
            raise ValueError
        parsed = urlsplit(value)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or any(key.casefold() in _ACCESS_PARAMS for key, _ in parse_qsl(parsed.query))
        ):
            raise ValueError
        _ = parsed.port  # Access validates a malformed or out-of-range port.
        return urlunsplit((parsed.scheme, parsed.netloc.lower(), parsed.path, parsed.query, ""))
    except TypeError, ValueError, AttributeError:
        raise DomainError("TOOL_BAD_RESPONSE", "Invalid source address") from None


def source_id(locator: str) -> str:
    return "S-" + hashlib.sha256(locator.encode("utf-8")).hexdigest()[:16]


def excluded(source: Source, restrictions: tuple[str, ...]) -> bool:
    title = " ".join(source.title.casefold().split())
    for restriction in restrictions:
        normalized = " ".join(restriction.casefold().split())
        if normalized.startswith(("http://", "https://")):
            blocked = urlsplit(canonical_url(restriction))
            for locator in (source.url, source.locator):
                if locator and locator.startswith(("http://", "https://")):
                    candidate = urlsplit(canonical_url(locator))
                    if (candidate.netloc, candidate.path.rstrip("/")) == (
                        blocked.netloc,
                        blocked.path.rstrip("/"),
                    ):
                        return True
        elif normalized and normalized in title:
            return True
    return False


def normalize_source(source: Source) -> Source:
    if not isinstance(source, Source) or not all(
        isinstance(value, str) and value.strip()
        for value in (source.id, source.kind, source.locator, source.title, source.excerpt)
    ):
        raise DomainError("TOOL_BAD_RESPONSE", "Invalid source fields")
    if source.kind not in ("web.search", "arxiv.search", "pdf.read"):
        raise DomainError("TOOL_BAD_RESPONSE", "Unknown source kind")
    if source.kind == "web.search":
        url = canonical_url(source.url)
        if source.locator != url:
            raise DomainError("TOOL_BAD_RESPONSE", "Source locator is not canonical")
        source = replace(source, url=url)
    elif source.kind == "arxiv.search":
        if not re.fullmatch(
            r"arxiv:(?:\d{4}\.\d{4,5}|[a-z][a-z.-]+/\d{7})v[1-9]\d*", source.locator, re.IGNORECASE
        ):
            raise DomainError("TOOL_BAD_RESPONSE", "Invalid versioned arXiv locator")
        url = canonical_url(source.url)
        parsed = urlsplit(url)
        if (
            parsed.hostname not in ("arxiv.org", "www.arxiv.org")
            or parsed.path != "/abs/" + source.locator[6:]
        ):
            raise DomainError("TOOL_BAD_RESPONSE", "arXiv address does not match locator")
        source = replace(source, url=url)
    else:
        try:
            if source.url is not None or not source.locator.startswith("pdf:"):
                raise ValueError
            document_id, page = source.locator[4:].rsplit(":p", 1)
            if (
                str(UUID(document_id)) != document_id
                or not 1 <= int(page) <= 10_000
                or str(int(page)) != page
            ):
                raise ValueError
        except ValueError:
            raise DomainError("TOOL_BAD_RESPONSE", "Invalid PDF source locator") from None
    if (
        len(source.title) > 180
        or len(source.locator) > 2048
        or len(source.excerpt) > 1200
        or (source.url is not None and len(source.url) > 2048)
        or source.id != source_id(source.locator)
    ):
        raise DomainError("TOOL_BAD_RESPONSE", "Invalid source identity or excerpt")
    return source


def merge_sources(groups) -> tuple[Source, ...]:
    ordered: dict[str, Source] = {}
    for group in groups:
        for raw in group:
            if (
                not isinstance(raw, Source)
                or not isinstance(raw.id, str)
                or not isinstance(raw.locator, str)
            ):
                raise DomainError("TOOL_BAD_RESPONSE", "Expected a source")
            if raw.id in ordered and ordered[raw.id].locator != raw.locator:
                raise DomainError("SOURCE_COLLISION", "A source ID has conflicting locators")
            source = normalize_source(raw)
            ordered.setdefault(source.id, source)
    return tuple(ordered.values())
