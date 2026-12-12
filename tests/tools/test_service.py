import asyncio
import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import asynccontextmanager
from importlib.machinery import ExtensionFileLoader
from pathlib import Path
from uuid import uuid4

import httpx
from kontur_tools import _text
from kontur_tools.reddit import reddit_search
from kontur_tools.search import ArxivSearch, parse_atom, web_search
from kontur_tools.server import validator
from kontur_tools.sources import ToolError
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

DOCS = Path(__file__).resolve().parents[2] / "docs"
EXAMPLES = json.loads((DOCS / "examples/tools.json").read_text(encoding="utf-8"))


@asynccontextmanager
async def session(*command: str):
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        *command,
        env={**os.environ, "AGENT_MODE": "demo"},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    async def exchange(message: dict) -> dict | None:
        process.stdin.write(json.dumps(message).encode() + b"\n")
        await process.stdin.drain()
        if "id" in message:
            line = await asyncio.wait_for(process.stdout.readline(), 10)
            return json.loads(line)
        return None

    try:
        initialize, _, initialized = EXAMPLES["session"][:3]
        result = await exchange(initialize)
        validator("InitResult").validate(result)
        await exchange(initialized)
        yield exchange, process
    finally:
        process.stdin.close()
        try:
            await asyncio.wait_for(process.wait(), 5)
        except TimeoutError:
            process.kill()
            await process.wait()
        stderr = await process.stderr.read()
        if process.returncode != 0:
            raise RuntimeError(stderr.decode("utf-8", errors="replace"))


def make_pdf() -> bytes:
    writer = PdfWriter()
    for text in (b"First page", b"Second   page", b""):
        page = writer.add_blank_page(200, 200)
        font = DictionaryObject(
            {
                NameObject("/Type"): NameObject("/Font"),
                NameObject("/Subtype"): NameObject("/Type1"),
                NameObject("/BaseFont"): NameObject("/Helvetica"),
            }
        )
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
            }
        )
        stream = DecodedStreamObject()
        stream.set_data(b"BT /F1 12 Tf 20 100 Td (" + text + b") Tj ET")
        page.replace_contents(stream)
    file = io.BytesIO()
    writer.write(file)
    return file.getvalue()


class TextTests(unittest.TestCase):
    def test_native_module_matches_python(self):
        self.assertIsInstance(_text.__loader__, ExtensionFileLoader)
        for text in (
            "",
            " \v\t\n ",
            "  Ёж\u00a0в\r\nлесу\x1c🌲  ",
            "а   б",
            "ёж " * 1000,
        ):
            for limit in (1, 2, 3, 10, 1200):
                with self.subTest(text=text[:40], limit=limit):
                    expected = " ".join(text.split())[:limit].rstrip()
                    self.assertEqual(_text.normalize_excerpt(text, limit), expected)

    def test_missing_extension_fails_before_mcp(self):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "kontur_tools"],
            cwd=DOCS.parent / "services/tools",
            input=b"",
            capture_output=True,
            timeout=10,
            check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"install the wheel", result.stderr)


class McpTests(unittest.IsolatedAsyncioTestCase):
    async def test_demo_matches_examples_and_correlates_logs(self):
        tools_request, expected_catalog, call, expected = EXAMPLES["session"][3:]
        async with session("-m", "kontur_tools") as (exchange, process):
            catalog = await exchange(tools_request)
            validator("ListResult").validate(catalog)
            self.assertEqual(
                catalog["result"]["tools"], [tool for tool in expected_catalog["result"]["tools"]
                                              if tool["name"] != "pdf.read"]
            )
            result = await exchange(call)
            validator("CallResult").validate(result)
            self.assertEqual(
                result["result"]["structuredContent"],
                expected["result"]["structuredContent"],
            )
            self.assertEqual(
                json.loads(result["result"]["content"][0]["text"]),
                result["result"]["structuredContent"],
            )
            call_id = call["params"]["_meta"]["kontur.local/trace"]["call_id"]
            for event_name in ("tool.started", "tool.finished"):
                event = json.loads(await asyncio.wait_for(process.stderr.readline(), 5))
                self.assertEqual(
                    (event["name"], event["call_id"]), (event_name, call_id)
                )
                self.assertNotIn("query", event)

            arxiv = {
                **call["params"],
                "name": "arxiv.search",
                "arguments": {"query": "all:retrieval"},
            }
            result = await exchange({**call, "id": 4, "params": arxiv})
            self.assertEqual(
                result["result"]["structuredContent"],
                {"sources": [EXAMPLES["arxiv_source"]]},
            )
            arxiv["arguments"]["query"] = "no fixture"
            result = await exchange({**call, "id": 5, "params": arxiv})
            validator("CallResult").validate(result)
            self.assertEqual(
                result["result"]["structuredContent"], {"code": "NO_EVIDENCE"}
            )
            self.assertTrue(result["result"]["isError"])

    async def test_invalid_calls_are_protocol_errors(self):
        call = EXAMPLES["session"][5]
        params = call["params"]
        async with session("-m", "kontur_tools") as (exchange, _):
            bad_calls = (
                {**params, "name": "unregistered"},
                {**params, "arguments": {**params["arguments"], "extra": True}},
                {name: value for name, value in params.items() if name != "_meta"},
            )
            for number, bad_params in enumerate(bad_calls, 3):
                result = await exchange({**call, "id": number, "params": bad_params})
                validator("ProtocolError").validate(result)
                self.assertEqual(result["error"]["code"], -32602)

    async def test_demo_calls_overlap_on_one_session(self):
        call = EXAMPLES["session"][5]
        other = EXAMPLES["failure"][0]
        async with session("-m", "kontur_tools") as (_, process):
            for message in (call, other):
                process.stdin.write(json.dumps(message).encode() + b"\n")
            await process.stdin.drain()
            events = [
                json.loads(await asyncio.wait_for(process.stderr.readline(), 5))
                for _ in range(4)
            ]
            self.assertEqual(
                [event["name"] for event in events],
                ["tool.started", "tool.started", "tool.finished", "tool.finished"],
            )
            replies = [
                json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
                for _ in range(2)
            ]
            for reply in replies:
                validator("CallResult").validate(reply)
            self.assertEqual(
                {reply["id"] for reply in replies}, {call["id"], other["id"]}
            )

    async def test_cancellation_keeps_session_available(self):
        call, cancel = EXAMPLES["cancel"]
        async with session("-m", "kontur_tools") as (exchange, process):
            process.stdin.write(json.dumps(call).encode() + b"\n")
            await process.stdin.drain()
            started = json.loads(await asyncio.wait_for(process.stderr.readline(), 5))
            await exchange(cancel)
            cancelled = json.loads(await asyncio.wait_for(process.stderr.readline(), 5))
            self.assertEqual(cancelled["name"], "tool.cancelled")
            self.assertEqual(cancelled["call_id"], started["call_id"])

            next_call = EXAMPLES["session"][5]
            process.stdin.write(json.dumps(next_call).encode() + b"\n")
            await process.stdin.drain()
            # В SDK 1.x отмена может сама завершить JSON-RPC запрос ответом.
            reply = json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
            if reply["id"] == call["id"]:
                reply = json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
            self.assertEqual(reply["id"], next_call["id"])
            self.assertFalse(reply["result"]["isError"])

    async def test_synthetic_pdf_through_mcp(self):
        worker = (
            "import asyncio; from kontur_tools.pdf import PdfRead, WORKER; "
            "from kontur_tools.server import create_server, serve; "
            "asyncio.run(serve(create_server({'pdf.read': PdfRead(WORKER)})))"
        )
        data = make_pdf()
        document_id = str(uuid4())
        args = {
            "document_id": document_id,
            "pages": [2, 1],
            "sha256": hashlib.sha256(data).hexdigest(),
            "bytes_base64": base64.b64encode(data).decode(),
        }
        call = EXAMPLES["session"][5]
        params = {**call["params"], "name": "pdf.read", "arguments": args}
        async with session("-c", worker) as (exchange, _):
            result = await exchange({**call, "params": params})
            validator("CallResult").validate(result)
            sources = result["result"]["structuredContent"]["sources"]
            self.assertEqual(
                [s["excerpt"] for s in sources], ["Second page", "First page"]
            )
            self.assertEqual(
                [s["locator"] for s in sources],
                [f"pdf:{document_id}:p2", f"pdf:{document_id}:p1"],
            )

            for number, (changes, code) in enumerate(
                (
                    ({"pages": [3]}, "OCR_REQUIRED"),
                    ({"pages": [4]}, "PDF_PAGE_RANGE"),
                    ({"sha256": "0" * 64}, "PDF_INVALID"),
                ),
                4,
            ):
                result = await exchange(
                    {
                        **call,
                        "id": number,
                        "params": {**params, "arguments": {**args, **changes}},
                    }
                )
                self.assertTrue(result["result"]["isError"])
                self.assertEqual(result["result"]["structuredContent"], {"code": code})


class SearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_keyless_reddit_search_filters_archived_posts(self):
        post = {
            "title": "RAG with hybrid search",
            "permalink": "/r/Rag/comments/abc123/hybrid_search/",
            "selftext": "A  public\npost about retrieval.",
        }

        def response(request):
            self.assertEqual(request.method, "GET")
            self.assertEqual(request.url.params["subreddit"], "Rag")
            self.assertEqual(request.url.params["limit"], "3")
            self.assertNotIn("Authorization", request.headers)
            return httpx.Response(
                200,
                json={
                    "data": [
                        post,
                        {**post, "removed_by_category": "deleted"},
                        {**post, "permalink": "https://example.org/not-a-post"},
                        {**post, "title": "Unrelated", "selftext": "Other topic"},
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            sources = await reddit_search(client, "r/Rag hybrid retrieval")
            self.assertFalse(await reddit_search(client, "r/Rag gardening"))
            with self.assertRaisesRegex(ToolError, "REDDIT_QUERY_REQUIRED"):
                await reddit_search(client, "hybrid retrieval")
        self.assertEqual(len(sources), 1)
        self.assertEqual(
            sources[0]["url"], "https://www.reddit.com" + post["permalink"]
        )
        self.assertEqual(sources[0]["excerpt"], "A public post about retrieval.")

    async def test_web_preserves_query_and_cleans_sources(self):
        def response(request):
            self.assertEqual(request.headers["Authorization"], "Bearer fixture-key")
            self.assertEqual(
                json.loads(request.content),
                {
                    "query": "точный запрос",
                    "max_results": 3,
                    "search_depth": "advanced",
                },
            )
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "url": "https://EXAMPLE.org:443/report#top",
                            "title": "Отчёт",
                            "content": "  42\tпоездки ",
                        },
                        {
                            "url": "https://example.org/report?access_token=fixture",
                            "title": "Закрытый",
                            "content": "42",
                        },
                    ]
                },
            )

        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            sources = await web_search(
                client, "https://example.org/search", "fixture-key", "точный запрос"
            )
        self.assertEqual(
            [(source["locator"], source["excerpt"]) for source in sources],
            [("https://example.org/report", "42 поездки")],
        )

    async def test_arxiv_rate_limit_and_versioned_sources(self):
        atom = b"""<feed xmlns="http://www.w3.org/2005/Atom">
          <entry><id>http://arxiv.org/abs/2501.12345v2</id><title>Title</title><summary>Some   text</summary></entry>
          <entry><id>http://arxiv.org/abs/2501.12345</id><title>Invalid</title><summary>Skip</summary></entry>
        </feed>"""
        requests = []

        def response(request):
            requests.append(asyncio.get_running_loop().time())
            self.assertEqual(request.url.params["search_query"], "all:retrieval")
            return httpx.Response(200, content=atom)

        loop = asyncio.get_running_loop()
        args = {"query": "all:retrieval"}
        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            search = ArxivSearch(client)
            sources = await search(args, loop.time() + 2)
            self.assertEqual(
                [(s["locator"], s["excerpt"]) for s in sources],
                [("arxiv:2501.12345v2", "Some text")],
            )
            with self.assertRaisesRegex(ToolError, "RATE_LIMITED"):
                await search(args, loop.time() + 1)
            await search(args, loop.time() + 5)
            self.assertGreaterEqual(requests[1] - requests[0], 3)
        with self.assertRaisesRegex(ToolError, "TOOL_BAD_RESPONSE"):
            parse_atom(b"<!DOCTYPE feed><feed />")
