import asyncio
import os
import subprocess
import sys
from dataclasses import replace
from hashlib import sha256
from importlib.util import find_spec
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock
from uuid import uuid4

from jsonschema import Draft202012Validator

from kontur.bootstrap.settings import Settings
from kontur.contracts.ports import Context, Document, DomainError, PdfRead, Query
from kontur.integrations.gateway import ToolGateway
from kontur.integrations.mcp import McpClient, StdioSession

from .support import RUN, TOOLS, Services, fixture


class GatewayTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.services = Services()
        self.client = AsyncMock()
        self.client.available.return_value = ("web.search", "pdf.read")
        self.client.version = "1.0.0"
        self.gateway = ToolGateway(self.services.store, self.client, self.services.tracer, "demo")
        self.ctx = Context(
            RUN.trace_id,
            str(uuid4()),
            plan_id=RUN.snapshot.plan_id,
            run_id=RUN.id,
            node_id="demand",
        )
        self.run = replace(RUN, status="RUNNING", steps=(replace(RUN.steps[0], status="RUNNING"),))
        self.services.store.read.return_value = self.run
        self.call = RUN.snapshot.graph.nodes[0].calls[0]

    async def test_exact_call_consumed_once_and_correlated(self):
        self.client.call.return_value = TOOLS["session"][6]["result"]["structuredContent"][
            "sources"
        ]
        results = await asyncio.gather(
            *(self.gateway.invoke(self.call, 0, self.ctx) for _ in range(2)), return_exceptions=True
        )
        self.assertEqual(len([r for r in results if isinstance(r, DomainError)]), 1)
        self.client.call.assert_awaited_once()
        name, args, trace = self.client.call.await_args.args
        self.assertEqual(name, self.call.tool)
        self.assertEqual(args, {"query": self.call.query})
        start, end = self.services.tracer.events
        self.assertEqual(start[0].parent_span_id, self.ctx.span_id)
        self.assertEqual(start[0].span_id, trace["span_id"])
        self.assertEqual(start[2]["call_id"], end[2]["call_id"])
        self.assertEqual(end[1], "tool.finished")

    async def test_reject_changed_context_call_and_status(self):
        for call, index, ctx in [
            (Query("web.search", "changed"), 0, self.ctx),
            (self.call, -1, self.ctx),
            (self.call, 1, self.ctx),
            (self.call, 0, replace(self.ctx, attempt=2)),
            (self.call, 0, replace(self.ctx, trace_id=str(uuid4()))),
        ]:
            with self.assertRaises(DomainError):
                await self.gateway.invoke(call, index, ctx)
        self.services.store.read.return_value = RUN
        with self.assertRaises(DomainError):
            await self.gateway.invoke(self.call, 0, self.ctx)
        self.client.call.assert_not_awaited()

    async def test_pdf_pages_and_hash(self):
        call = PdfRead(TOOLS["pdf_call"]["document_id"], (2,))
        node = replace(self.run.snapshot.graph.nodes[0], calls=(call,))
        plan = replace(
            self.run.snapshot, mode="live", graph=replace(self.run.snapshot.graph, nodes=(node,))
        )
        self.services.store.read.return_value = replace(self.run, snapshot=plan)
        self.gateway.mode = "live"
        self.services.store.document.return_value = (
            Document(call.document_id, "0" * 64, 5),
            b"%PDF-",
        )
        for requested in (replace(call, pages=(3,)), call):
            with self.assertRaises(DomainError):
                await self.gateway.invoke(requested, 0, self.ctx)
        self.client.call.assert_not_awaited()
        self.services.store.document.assert_awaited_once_with(plan.plan_id, call.document_id)

        gateway = ToolGateway(self.services.store, self.client, self.services.tracer, "live")
        doc = Document(call.document_id, sha256(b"%PDF-").hexdigest(), 5)
        self.services.store.document.return_value = doc, b"%PDF-"
        self.client.call.return_value = [TOOLS["pdf_source"]]
        result = await gateway.invoke(call, 0, self.ctx)
        self.assertEqual(result[0].locator, f"pdf:{doc.document_id}:p2")

    async def test_invalid_source_fails_without_retry(self):
        self.client.call.return_value = [TOOLS["arxiv_source"]]
        with self.assertRaises(DomainError) as caught:
            await self.gateway.invoke(self.call, 0, self.ctx)
        self.assertEqual(caught.exception.code, "TOOL_BAD_RESPONSE")
        self.assertEqual(self.services.tracer.events[-1][1], "tool.failed")
        with self.assertRaises(DomainError):
            await self.gateway.invoke(self.call, 0, self.ctx)
        self.client.call.assert_awaited_once()


# Use a separate process with the team's documented wire messages, without any API keys.
SERVER = """
import json,sys
session=json.load(open('docs/examples/tools.json',encoding='utf-8'))['session']
def read():
    return json.loads(sys.stdin.buffer.readline())
def respond(request,index):
    msg=session[index]
    if index == 6:
        result=msg["result"]
        data=result["structuredContent"]
        data["sources"][0]["title"]=request["params"]["arguments"]["query"]
        result["content"][0]["text"]=json.dumps(data)
    msg['id']=request['id']
    print(json.dumps(msg),flush=True)
respond(read(),1)
assert read()['method']=='notifications/initialized'
respond(read(),4)
first=read()
second=read()
respond(second,6)
respond(first,6)
read()
"""


class StdioTests(IsolatedAsyncioTestCase):
    async def open_session(self, code):
        process = await asyncio.to_thread(
            subprocess.Popen,
            [sys.executable, "-I", "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        schema = Draft202012Validator(fixture("contracts/tools.mcp.schema.json"))
        session = StdioSession(process, schema.validate)
        self.addAsyncCleanup(session.close)
        return session

    async def test_handshake_and_reverse_response_order(self):
        client = McpClient({"AGENT_MODE": "demo"})
        session = await self.open_session(SERVER)
        client.session = session
        async with asyncio.timeout(5):
            await client._initialize(session)
            self.assertNotIn("pdf.read", await client.available())
            params = TOOLS["session"][5]["params"]
            trace = params["_meta"]["kontur.local/trace"]
            results = await asyncio.gather(
                *(
                    client.call(params["name"], {"query": query}, dict(trace, call_id=str(uuid4())))
                    for query in ("first", "second")
                )
            )
        self.assertEqual([items[0]["title"] for items in results], ["first", "second"])

    async def test_eof_and_unknown_id(self):
        for code, expected in [
            ("input()", "TOOL_UNAVAILABLE"),
            (
                "import json; input(); print(json.dumps(dict(jsonrpc='2.0', id=999, result=dict(tools=[]))))",
                "TOOL_BAD_RESPONSE",
            ),
        ]:
            session = await self.open_session(code)
            with self.assertRaises(DomainError) as caught:
                await asyncio.wait_for(session.request("tools/list", {}), 3)
            self.assertEqual(caught.exception.code, expected)

    async def test_cancel_does_not_break_next_call(self):
        code = (
            SERVER.split("first=read()")[0]
            + """
first=read()
cancel=read()
assert cancel['method']=='notifications/cancelled'
assert cancel['params']['requestId']==first['id']
respond(first,6)
respond(read(),6)
read()
"""
        )
        session = await self.open_session(code)
        client = McpClient({"AGENT_MODE": "demo"})
        await client._initialize(session)
        sent = asyncio.Event()
        send = session.send

        async def watch(message):
            await send(message)
            sent.set()

        session.send = watch
        params = TOOLS["session"][5]["params"]
        async with asyncio.timeout(5):
            call = asyncio.create_task(session.request("tools/call", params))
            await sent.wait()
            call.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await call
            result = await session.request("tools/call", params)
        self.assertFalse(result["result"]["isError"])

    async def test_installed_wheel(self):
        if find_spec("kontur_tools") is None:
            self.skipTest("Install kontur_tools wheel for this integration test")
        env = dict(os.environ, AGENT_MODE="demo", DATABASE_URL="unused")
        client = McpClient(Settings.load(env).tool_env)
        self.addAsyncCleanup(client.aclose)
        self.assertIn("web.search", await client.available())
        params = TOOLS["session"][5]["params"]
        async with asyncio.timeout(18):
            result = await client.call(
                params["name"], params["arguments"], params["_meta"]["kontur.local/trace"]
            )
        self.assertEqual(
            result[0]["id"], TOOLS["session"][6]["result"]["structuredContent"]["sources"][0]["id"]
        )
