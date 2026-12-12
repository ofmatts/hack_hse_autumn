import asyncio
import copy
import socket
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx
from kontur_tools.pages import ReadPage, public_address
from kontur_tools.sources import ToolError

from tests.application.support import TOOLS


class PageRetrievalTests(IsolatedAsyncioTestCase):
    async def test_pins_public_ip_sni_and_extracts_complete_text(self):
        source = copy.deepcopy(TOOLS["session"][6]["result"]["structuredContent"]["sources"][0])

        def response(request):
            self.assertEqual(request.url.host, "8.8.8.8")
            self.assertEqual(request.headers["host"], httpx.URL(source["url"]).netloc.decode())
            self.assertEqual(request.extensions["sni_hostname"], httpx.URL(source["url"]).host)
            self.assertFalse(request.headers.get("cookie"))
            self.assertEqual(request.headers["connection"], "close")
            self.assertEqual(request.headers["accept-encoding"], "identity")
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html"},
                text="<html><script>hidden secret</script><h1>Heading</h1><p>Full page evidence.</p></html>",
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            with patch("kontur_tools.pages.public_address", return_value="8.8.8.8"):
                result = await ReadPage(client)(
                    {"source": source, "excluded_sources": []},
                    asyncio.get_running_loop().time() + 2,
                )
        self.assertTrue(result["complete"])
        self.assertEqual(result["source"], source)
        self.assertIn("Full page evidence.", result["text"])
        self.assertNotIn("hidden secret", result["text"])

    async def test_dns_private_address_is_rejected(self):
        for address in ("127.0.0.1", "10.0.0.1", "::1", "169.254.169.254"):
            with (
                self.subTest(address=address),
                patch(
                    "kontur_tools.pages.socket.getaddrinfo",
                    return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 80))],
                ),
            ):
                with self.assertRaisesRegex(ToolError, "TOOL_NOT_APPROVED"):
                    await public_address("public.example.test", 80)

    async def test_redirect_is_revalidated_and_body_is_bounded(self):
        source = copy.deepcopy(TOOLS["session"][6]["result"]["structuredContent"]["sources"][0])
        calls = []

        async def resolve(host, port):
            if host == "localhost":
                raise ToolError("TOOL_NOT_APPROVED")
            return "8.8.8.8"

        def redirect(request):
            calls.append(request)
            return httpx.Response(302, headers={"location": "http://localhost/private"})

        async with httpx.AsyncClient(transport=httpx.MockTransport(redirect)) as client:
            with patch("kontur_tools.pages.public_address", side_effect=resolve):
                with self.assertRaisesRegex(ToolError, "TOOL_NOT_APPROVED"):
                    await ReadPage(client)(
                        {"source": source, "excluded_sources": []},
                        asyncio.get_running_loop().time() + 2,
                    )
        self.assertEqual(len(calls), 1)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200,
                    headers={"Content-Type": "text/plain"},
                    content=b"x" * (2 * 1024 * 1024 + 1),
                )
            )
        ) as client:
            with patch("kontur_tools.pages.public_address", return_value="8.8.8.8"):
                with self.assertRaisesRegex(ToolError, "CONTEXT_LIMIT"):
                    await ReadPage(client)(
                        {"source": source, "excluded_sources": []},
                        asyncio.get_running_loop().time() + 2,
                    )

    async def test_denied_source_is_not_fetched(self):
        source = copy.deepcopy(TOOLS["session"][6]["result"]["structuredContent"]["sources"][0])
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: self.fail("Unapproved network request"))
        ) as client:
            with self.assertRaisesRegex(ToolError, "TOOL_NOT_APPROVED"):
                await ReadPage(client)(
                    {"source": source, "excluded_sources": [source["title"]]},
                    asyncio.get_running_loop().time() + 2,
                )
