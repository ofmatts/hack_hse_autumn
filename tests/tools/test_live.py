import os
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from kontur_tools._text import normalize_excerpt
from kontur_tools.reddit import reddit_posts
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

SEARCH_SETTINGS = ("SEARCH_ENDPOINT", "SEARCH_API_KEY")


@unittest.skipUnless(os.getenv("KONTUR_TEST_LIVE") == "1", "set KONTUR_TEST_LIVE=1")
class LiveSearchTests(unittest.IsolatedAsyncioTestCase):
    async def search(
        self, tool: str, query: str, *, backend: str = "provider"
    ) -> list[dict]:
        env = {"AGENT_MODE": "live", "PYTHONUTF8": "1", "SEARCH_BACKEND": backend}
        env.update(
            {key: os.environ[key] for key in SEARCH_SETTINGS if key in os.environ}
        )
        settings = StdioServerParameters(
            command=sys.executable, args=["-m", "kontur_tools"], env=env
        )
        trace: dict[str, str | int] = {
            key: str(uuid4()) for key in ("call_id", "trace_id", "span_id", "run_id")
        }
        trace.update(node_id="live_check", call_index=0)
        async with (
            stdio_client(settings) as (read, write),
            ClientSession(
                read, write, read_timeout_seconds=timedelta(seconds=30)
            ) as client,
        ):
            session = await client.initialize()
            self.assertEqual(session.protocolVersion, "2025-11-25")
            catalog = await client.list_tools()
            self.assertIn(tool, {item.name for item in catalog.tools})
            result = await client.call_tool(
                tool, {"query": query}, meta={"kontur.local/trace": trace}
            )
        self.assertFalse(result.isError, result.structuredContent)
        self.assertIsNotNone(result.structuredContent)
        sources = result.structuredContent["sources"]
        self.assertTrue(sources)
        self.assertTrue(all(source["kind"] == tool for source in sources))
        print(
            f"\n{tool} | call_id={trace['call_id']} | sources={len(sources)}",
            flush=True,
        )
        for source in sources:
            print(
                f"\n{source['title']}\n{source['url']}\n{source['excerpt']}", flush=True
            )
        return sources

    async def test_arxiv_returns_real_papers(self):
        sources = await self.search("arxiv.search", "id:2004.04906 OR id:2009.08553")
        ids = {source["locator"].rsplit("v", 1)[0] for source in sources}
        self.assertEqual(ids, {"arxiv:2004.04906", "arxiv:2009.08553"})
        self.assertTrue(
            all(urlsplit(source["url"]).hostname == "arxiv.org" for source in sources)
        )

    @unittest.skipUnless(
        all(os.getenv(key) for key in SEARCH_SETTINGS),
        "set SEARCH_ENDPOINT and SEARCH_API_KEY to test Reddit",
    )
    async def test_web_search_returns_a_reddit_post(self):
        sources = await self.search(
            "web.search", "site:reddit.com hybrid BM25 semantic search for RAG"
        )
        urls = [urlsplit(source["url"]) for source in sources]
        self.assertTrue(
            any(
                (
                    url.hostname == "reddit.com"
                    or (url.hostname or "").endswith(".reddit.com")
                )
                and "/comments/" in url.path
                for url in urls
            ),
            "The search provider returned no Reddit post",
        )

    @unittest.skipUnless(
        os.getenv("KONTUR_TEST_FULL_SOURCES") == "1", "browser demo is off"
    )
    async def test_full_sources_without_keys(self):
        from playwright.async_api import async_playwright

        backend = "arctic_shift"
        papers = await self.search("arxiv.search", "id:2506.22644", backend=backend)
        paper = papers[0]
        self.assertEqual(paper["locator"], "arxiv:2506.22644v1")
        article_url = paper["url"].replace("/abs/", "/html/", 1)

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome")
            try:
                page = await browser.new_page()
                response = await page.goto(article_url, wait_until="domcontentloaded")
                self.assertIsNotNone(response)
                self.assertTrue(response.ok)
                document = page.locator("article.ltx_document")
                article = await document.inner_text(timeout=15_000)
                headings = await document.locator("section > h2").all_text_contents()
            finally:
                await browser.close()

        self.assertIn("Conclusion", article)
        self.assertIn("References", article)
        self.assertGreater(len(article), 5000)
        output = (
            Path(__file__).resolve().parents[2] / "services/tools/dist/full-sources"
        )
        output.mkdir(parents=True, exist_ok=True)
        (output / "arxiv-article.txt").write_text(
            f"{paper['title']}\n{article_url}\nLicense: https://creativecommons.org/licenses/by/4.0/\n\n"
            f"{article}\n",
            encoding="utf-8",
        )
        print(f"Full arXiv article | chars={len(article)} | sections={len(headings)}")

        query = "r/Rag rag"
        sources = await self.search("web.search", query, backend=backend)
        async with httpx.AsyncClient(timeout=18, trust_env=False) as client:
            posts = await reddit_posts(client, query)
        post = next((item for item in posts if item.url == sources[0]["url"]), None)
        self.assertIsNotNone(
            post, "The archived post is no longer in the search results"
        )
        self.assertEqual(normalize_excerpt(post.text), sources[0]["excerpt"])
        (output / "reddit-post.txt").write_text(
            f"{post.title}\n{post.url}\n\n{post.text}\n", encoding="utf-8"
        )
        print(f"Full archived Reddit post | chars={len(post.text)} | {post.url}")
