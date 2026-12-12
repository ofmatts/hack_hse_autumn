from hashlib import sha256
from typing import TypedDict

from ._text import normalize_excerpt


class Source(TypedDict):
    id: str
    kind: str
    locator: str
    url: str | None
    title: str
    excerpt: str


class ToolError(Exception):
    """Ожидаемая ошибка инструмента со стабильным кодом."""


def make_source(
    kind: str, locator: str, url: str | None, title: str, text: str
) -> Source | None:
    excerpt = normalize_excerpt(text)
    if not excerpt:
        return None
    return Source(
        id="S-" + sha256(locator.encode("utf-8")).hexdigest()[:16],
        kind=kind,
        locator=locator,
        url=url,
        title=title.strip()[:180] or locator[:180],
        excerpt=excerpt,
    )
