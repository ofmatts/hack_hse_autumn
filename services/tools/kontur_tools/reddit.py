import re
from dataclasses import dataclass

import httpx

from .search import check_status
from .sources import Source, ToolError, make_source

POSTS_ENDPOINT = "https://arctic-shift.photon-reddit.com/api/posts/search"
POST_LIMIT = 3
SUBREDDIT = re.compile(r"r/([a-z0-9_]{2,21})", re.IGNORECASE | re.ASCII)
POST_PATH = re.compile(r"/r/[a-zA-Z0-9_]+/comments/[a-z0-9]+(?:/[a-zA-Z0-9_%-]+)?/?")


@dataclass(frozen=True, slots=True)
class RedditPost:
    title: str
    url: str
    text: str


async def reddit_posts(client: httpx.AsyncClient, query: str) -> list[RedditPost]:
    scope, _, phrase = query.strip().partition(" ")
    match = SUBREDDIT.fullmatch(scope)
    if match is None or not phrase.strip():
        raise ToolError("REDDIT_QUERY_REQUIRED")

    # Ограничиваем поиск свежими постами из указанного сабреддита.
    response = await client.get(
        POSTS_ENDPOINT, params={"subreddit": match[1], "limit": POST_LIMIT}
    )
    check_status(response)
    try:
        items = response.json()["data"]
    except (ValueError, KeyError, TypeError):
        raise ToolError("TOOL_BAD_RESPONSE") from None
    if not isinstance(items, list):
        raise ToolError("TOOL_BAD_RESPONSE")

    words = phrase.casefold().split()
    posts = []
    for item in items[:POST_LIMIT]:
        if (
            not isinstance(item, dict)
            or item.get("removed_by_category")
            or item.get("over_18")
        ):
            continue
        title, path, text = (
            item.get(key) for key in ("title", "permalink", "selftext")
        )
        if not all(isinstance(value, str) for value in (title, path, text)):
            continue
        if not POST_PATH.fullmatch(path) or text.strip() in {
            "",
            "[removed]",
            "[deleted]",
        }:
            continue
        haystack = f"{title} {text}".casefold()
        if all(word in haystack for word in words):
            posts.append(RedditPost(title, f"https://www.reddit.com{path}", text))
    return posts


async def reddit_search(client: httpx.AsyncClient, query: str) -> list[Source]:
    posts = await reddit_posts(client, query)
    sources = []
    for post in posts:
        if source := make_source(
            "web.search", post.url, post.url, post.title, post.text
        ):
            sources.append(source)
    return sources
