import asyncio
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from kontur_tools.registry import build_registry
from kontur_tools.pages import ReadPage
from kontur_tools.search import web_search
from kontur_tools.sources import ToolError, make_source


class SearchContentTests(IsolatedAsyncioTestCase):
    async def test_same_url_from_two_queries_keeps_each_issued_full_text(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: self.fail("No download"))) as client:
            reader=ReadPage(client)
            first=make_source("web.search","https://example.org/a","https://example.org/a","Paper","First excerpt")
            second={**first,"excerpt":"Second excerpt"}
            reader.remember(first,"First full text")
            reader.remember(second,"Second full text")
            for source,expected in ((first,"First full text"),(second,"Second full text")):
                page=await reader({"source":source,"excluded_sources":[]},asyncio.get_running_loop().time()+1)
                self.assertEqual(page["text"],expected)

    async def test_complete_search_content_survives_pdf_or_forbidden_page_download(self):
        full = "Complete provider-extracted PDF page. " * 500
        calls = []

        def respond(request):
            calls.append(request.method)
            if request.method != "POST":
                self.fail("Already extracted full content must not be downloaded again")
            return httpx.Response(200, json={"results": [{
                "title": "Paper", "url": "https://example.org/paper.pdf", "content": full,
            }]})

        with patch.dict("os.environ", {"SEARCH_BACKEND":"deepseek",
                "SEARCH_ENDPOINT":"https://api.deepseek.com/v1/tools/search",
                "SEARCH_API_KEY":"test-secret"}):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                registry = build_registry(client, "live")
                deadline = asyncio.get_running_loop().time() + 2
                sources = await registry["web.search"]({"query":"research"}, deadline)
                self.assertLessEqual(len(sources[0]["excerpt"]), 1200)
                page = await registry["web.read"]({"source":sources[0],"excluded_sources":[]},deadline)
                self.assertEqual(page["text"], full)
                self.assertTrue(page["complete"])
                self.assertEqual(page["source"],sources[0])
                with self.assertRaisesRegex(ToolError, "TOOL_NOT_APPROVED"):
                    await registry["web.read"]({"source":sources[0],
                        "excluded_sources":[sources[0]["url"]]},deadline)
        self.assertEqual(calls, ["POST"])

    async def test_transient_search_failure_retries_inside_deadline(self):
        calls = []
        def respond(request):
            calls.append(request)
            if len(calls) == 1:
                return httpx.Response(503, headers={"retry-after":"0"})
            return httpx.Response(200,json={"results":[{"title":"Paper",
                "url":"https://example.org/a","content":"Complete evidence"}]})
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            result = await web_search(client,"https://api.deepseek.com/v1/tools/search",
                "secret","query",backend="deepseek",
                deadline=asyncio.get_running_loop().time()+2)
        self.assertEqual(len(result),1)
        self.assertEqual(len(calls),2)

    async def test_summary_is_not_cached_as_complete_content(self):
        remembered = []
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(
            200,json={"results":[{"title":"Paper","url":"https://example.org/a",
                "content":"","summary":"Short search summary"}]}))) as client:
            await web_search(client,"https://api.deepseek.com/v1/tools/search","secret",
                "query",backend="deepseek",remember=lambda *args: remembered.append(args))
        self.assertEqual(remembered,[])
