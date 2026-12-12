"""DeepSeek Search wire format and configuration isolation."""

import json
import unittest

import httpx
from kontur_tools.search import web_search
from kontur_tools.sources import ToolError

from kontur.bootstrap.settings import Settings
from kontur.engine.scheduler import NODE_FAILURES


class DeepSeekTests(unittest.IsolatedAsyncioTestCase):
    async def test_search_requests_content_and_falls_back_to_summary(self):
        async def handler(request):
            self.assertEqual(
                json.loads(request.content),
                {
                    "query": "research",
                    "count": 3,
                    "need_content": True,
                },
            )
            self.assertEqual(request.headers["Authorization"], "Bearer search-secret")
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "title": "Paper",
                            "url": "https://example.org/paper",
                            "content": "",
                            "summary": "Verified search summary",
                        }
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            sources = await web_search(
                client,
                "https://api.deepseek.com/v1/tools/search",
                "search-secret",
                "research",
                backend="deepseek",
            )
        self.assertEqual(len(sources), 1)
        self.assertEqual(sources[0]["excerpt"], "Verified search summary")

    async def test_long_query_is_rejected_without_truncating(self):
        def unexpected(_request):
            self.fail("An invalid query must not reach the provider")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(unexpected)
        ) as client:
            with self.assertRaisesRegex(ToolError, "^TOOL_UNAVAILABLE$") as error:
                await web_search(
                    client,
                    "https://api.deepseek.com/v1/tools/search",
                    "secret",
                    "x" * 129,
                    backend="deepseek",
                )
        self.assertIn(str(error.exception), NODE_FAILURES)

    def test_settings_only_pass_search_credentials_to_tools(self):
        settings = Settings.load(
            {
                "DATABASE_URL": "postgresql://localhost/kontur",
                "AGENT_MODE": "live",
                "LLM_ENDPOINT": "https://api.deepseek.com/chat/completions",
                "LLM_MODEL": "deepseek-flash",
                "LLM_API_KEY": "model-secret",
                "SEARCH_BACKEND": "deepseek",
                "SEARCH_ENDPOINT": "https://api.deepseek.com/v1/tools/search",
                "SEARCH_API_KEY": "search-secret",
            }
        )
        self.assertEqual(settings.tool_env["SEARCH_BACKEND"], "deepseek")
        self.assertEqual(settings.tool_env["SEARCH_API_KEY"], "search-secret")
        self.assertNotIn("LLM_API_KEY", settings.tool_env)
