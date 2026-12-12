"""JSON at the HTTP and PostgreSQL boundaries. Keep collections immutable in Python."""

import re
from hashlib import sha256
from urllib.parse import parse_qsl, urlsplit

from .ports import Claim, Node, PdfRead, Query, Report, Source


def check_jsonb_text(value: object) -> None:
    """Reject strings PostgreSQL JSONB cannot store, without changing their content."""
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("Invalid JSONB text")
        value.encode("utf-8")
    elif isinstance(value, dict):
        for key, item in value.items():
            check_jsonb_text(key)
            check_jsonb_text(item)
    elif isinstance(value, (tuple, list)):
        for item in value:
            check_jsonb_text(item)


def source_excluded(source: Source, restrictions: tuple[str, ...]) -> bool:
    title = " ".join(source.title.casefold().split())

    def address(value):
        parsed = urlsplit(value)
        return (
            parsed.hostname,
            parsed.port or (443 if parsed.scheme.casefold() == "https" else 80),
            parsed.path.rstrip("/"),
        )

    for item in restrictions:
        normalized = " ".join(item.casefold().split())
        if normalized.startswith(("http://", "https://")):
            try:
                if any(
                    address(value) == address(item)
                    for value in (source.url, source.locator)
                    if value and value.startswith(("http://", "https://"))
                ):
                    return True
            except ValueError:
                return True
        elif normalized and normalized in title:
            return True
    return False


def decode_nodes(items: list[dict]) -> tuple[Node, ...]:
    check_jsonb_text(items)

    def decode_call(call):
        if call["tool"] == "pdf.read":
            return PdfRead(call["document_id"], tuple(call["pages"]))
        return Query(**call)

    return tuple(
        Node(
            item["id"],
            item["role"],
            item["instruction"],
            tuple(item["depends_on"]),
            tuple(decode_call(call) for call in item["calls"]),
        )
        for item in items
    )


def check_url(value: str) -> None:
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("Invalid URL")
    if any(char.isspace() or ord(char) < 32 or char == "\\" for char in value):
        raise ValueError("Invalid URL")
    url = urlsplit(value)
    if (
        url.scheme not in ("http", "https")
        or not url.hostname
        or url.username is not None
        or url.fragment
        or url.port == 0
    ):
        raise ValueError("Invalid URL")
    credentials = {
        "key",
        "api_key",
        "token",
        "access_token",
        "auth",
        "password",
        "signature",
        "sig",
    }
    for key, _ in parse_qsl(url.query, keep_blank_values=True):
        name = key.casefold().replace("-", "_")
        if name in credentials or name.startswith(("x_amz_", "x_goog_")):
            raise ValueError("Private URL")


def decode_source(item: dict) -> Source:
    check_jsonb_text(item)
    source = Source(**item)
    for value, maximum in ((source.title, 180), (source.locator, 2048), (source.excerpt, 1200)):
        if not isinstance(value, str) or not value.strip() or len(value) > maximum:
            raise ValueError("Invalid source field")
    if source.id != "S-" + sha256(source.locator.encode()).hexdigest()[:16]:
        raise ValueError("Invalid source ID")
    if source.kind == "pdf.read":
        if source.url is not None or not source.locator.startswith("pdf:"):
            raise ValueError("Invalid PDF source")
    elif source.kind in ("web.search", "arxiv.search"):
        check_url(source.url)
        if source.kind == "web.search" and source.locator != source.url:
            raise ValueError("Invalid web locator")
        if source.kind == "arxiv.search":
            identifier = source.locator.removeprefix("arxiv:")
            if (
                not source.locator.startswith("arxiv:")
                or not re.fullmatch(
                    r"(?:[a-zA-Z][a-zA-Z0-9.-]*/\d{7}|\d{4}\.\d{4,5})v[1-9]\d*", identifier
                )
                or source.url != "https://arxiv.org/abs/" + identifier
            ):
                raise ValueError("Invalid arXiv locator")
    else:
        raise ValueError("Unknown source kind")
    return source


def decode_report(data: dict) -> Report:
    check_jsonb_text(data)
    if set(data) != {"text", "claims", "gaps", "sources"}:
        raise ValueError("Invalid report fields")
    if not all(isinstance(data[key], list) for key in ("claims", "gaps", "sources")):
        raise ValueError("Invalid report arrays")
    text = data["text"]
    if not isinstance(text, str) or not text.strip() or len(text) > 150_000:
        raise ValueError("Invalid report text")
    if not all(isinstance(gap, str) and gap.strip() for gap in data["gaps"]):
        raise ValueError("Invalid gap")
    sources = tuple(decode_source(item) for item in data["sources"])
    ids = {source.id for source in sources}
    if len(ids) != len(sources) or len(ids) > 48:
        raise ValueError("Invalid report sources")
    claims = []
    for item in data["claims"]:
        claim = Claim(**item)
        if (
            not isinstance(claim.text, str)
            or not claim.text.strip()
            or not isinstance(claim.source_ids, list)
            or not claim.source_ids
            or not set(claim.source_ids) <= ids
        ):
            raise ValueError("Invalid claim")
        claims.append(Claim(claim.text, tuple(claim.source_ids)))
    return Report(text, tuple(claims), tuple(data["gaps"]), sources)
