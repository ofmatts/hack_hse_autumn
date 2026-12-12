"""One bounded stdio session, shared by concurrent agents.

SelectorEventLoop (required by psycopg on Windows) cannot open asyncio subprocess
pipes. Keep blocking pipe I/O in threads, and all session state on the event loop.
"""

import asyncio
import json
import re
import subprocess
import sys
from collections import deque
from itertools import count
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from kontur.contracts.ports import DomainError

LIMIT = 12 * 1024 * 1024
SCHEMA = Path(__file__).resolve().parents[2] / "docs/contracts/tools.mcp.schema.json"


def failure(code="TOOL_BAD_RESPONSE"):
    return DomainError(code, "Ошибка обмена с инструментом.")


def expanded(schema, definitions):
    if isinstance(schema, list):
        return [expanded(item, definitions) for item in schema]
    if isinstance(schema, dict):
        if "$ref" in schema:
            return expanded(definitions[schema["$ref"].split("/")[-1]], definitions)
        return {key: expanded(value, definitions) for key, value in schema.items()}
    return schema


class StdioSession:
    def __init__(self, process, validate_message):
        self.process = process
        self.validate_message = validate_message
        self.ids = count(1)
        self.pending = {}
        self.cancelled = deque(maxlen=32)
        self.write_lock = asyncio.Lock()
        self.reader = asyncio.create_task(self._receive())

    @classmethod
    def open(cls, env):
        from mcp.types import JSONRPCMessage

        process = subprocess.Popen(
            [sys.executable, "-I", "-m", "kontur_tools"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        return cls(process, JSONRPCMessage.model_validate)

    async def close(self):
        if self.process.poll() is None:
            self.process.kill()
        await asyncio.to_thread(self.process.wait)
        await self.reader
        self.process.stdout.close()
        self.process.stdin.close()

    async def _receive(self):
        code = "TOOL_UNAVAILABLE"
        try:
            while line := await asyncio.to_thread(self.process.stdout.readline, LIMIT + 2):
                if not line.endswith(b"\n") or len(line.rstrip(b"\r\n")) > LIMIT:
                    raise ValueError("Invalid MCP frame")
                message = json.loads(line.decode("utf-8"))
                self.validate_message(message)
                request_id = message["id"]
                if request_id in self.cancelled:
                    self.cancelled.remove(request_id)
                    continue
                if type(request_id) is not int or request_id not in self.pending:
                    raise ValueError("Unknown request")
                future = self.pending.pop(request_id)
                if not future.done():
                    future.set_result(message)
        except ValueError, KeyError, TypeError, RecursionError:
            code = "TOOL_BAD_RESPONSE"
        except OSError:
            pass
        finally:
            if self.process.poll() is None:
                self.process.kill()
            for future in self.pending.values():
                if not future.done():
                    future.set_exception(failure(code))
            self.pending.clear()

    def _write(self, data):
        self.process.stdin.write(data)
        self.process.stdin.flush()

    async def send(self, message):
        self.validate_message(message)
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode()
        if len(data) > LIMIT:
            raise failure()
        async with self.write_lock:
            try:
                await asyncio.to_thread(self._write, data + b"\n")
            except OSError, ValueError:
                raise failure("TOOL_UNAVAILABLE") from None

    async def request(self, method, params):
        if self.reader.done():
            raise failure("TOOL_UNAVAILABLE")
        request_id = next(self.ids)
        future = asyncio.get_running_loop().create_future()
        self.pending[request_id] = future
        try:
            await self.send(
                {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
            )
            response = await future
        except asyncio.CancelledError:
            if method == "tools/call" and not self.reader.done():
                self.cancelled.append(request_id)
                try:
                    async with asyncio.timeout(0.5):
                        await self.send(
                            {
                                "jsonrpc": "2.0",
                                "method": "notifications/cancelled",
                                "params": {"requestId": request_id, "reason": "cancelled"},
                            }
                        )
                except DomainError, TimeoutError:
                    self.process.kill()
            raise
        finally:
            self.pending.pop(request_id, None)
        if "error" in response or "result" not in response:
            raise failure()
        return response


class McpClient:
    def __init__(self, env: dict[str, str], *, open_session=StdioSession.open):
        self.env = env
        self.open_session = open_session
        self.session = None
        self.lock = asyncio.Lock()
        self.version = ""
        self.names = ()
        self.definitions = json.loads(SCHEMA.read_text(encoding="utf-8"))["$defs"]
        self.validators = {
            key: Draft202012Validator(
                {"$defs": self.definitions, "$ref": f"#/$defs/{key}"},
                format_checker=FormatChecker(),
            )
            for key in ("InitResult", "ListResult", "Call", "CallResult")
        }

    async def aclose(self):
        if self.session is not None:
            await self.session.close()
            self.session = None
            self.names = ()

    async def _initialize(self, session):
        response = await session.request(
            "initialize",
            {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "kontur", "version": "1.0.0"},
            },
        )
        if not self.validators["InitResult"].is_valid(response):
            raise failure()
        version = response["result"]["serverInfo"]["version"]
        if not re.fullmatch(r"1\.\d+\.\d+", version) or len(version) > 20:
            raise failure()
        await session.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        response = await session.request("tools/list", {})
        if not self.validators["ListResult"].is_valid(response):
            raise failure()
        output = expanded(self.definitions["Output"], self.definitions)
        names = []
        for tool in response["result"]["tools"]:
            name = tool["name"]
            expected = self.definitions[
                "ReadInput"
                if name == "web.read"
                else "PdfInput"
                if name == "pdf.read"
                else "SearchInput"
            ]
            if name in names or tool["inputSchema"] != expected or tool["outputSchema"] != output:
                raise failure()
            if name != "pdf.read" or self.env["AGENT_MODE"] == "live":
                names.append(name)
        if not names:
            raise failure()
        self.version = version
        self.names = tuple(names)

    async def available(self) -> tuple[str, ...]:
        async with self.lock:
            if self.session and not self.session.reader.done():
                return self.names
            await self.aclose()
            try:
                self.session = self.open_session(self.env)
                async with asyncio.timeout(18):
                    await self._initialize(self.session)
            except asyncio.CancelledError:
                await self.aclose()
                raise
            except DomainError, OSError, ValueError:
                await self.aclose()
                raise failure("TOOLS_UNAVAILABLE") from None
            return self.names

    async def _call(self, name, arguments, trace):
        params = {"name": name, "arguments": arguments, "_meta": {"kontur.local/trace": trace}}
        if not self.validators["Call"].is_valid(
            {"jsonrpc": "2.0", "method": "tools/call", "id": 0, "params": params}
        ):
            raise failure()
        session = self.session
        if session is None or name not in self.names:
            raise failure("TOOL_UNAVAILABLE")
        response = await session.request("tools/call", params)
        if not self.validators["CallResult"].is_valid(response):
            raise failure()
        result = response["result"]
        data = result["structuredContent"]
        try:
            if json.loads(result["content"][0]["text"]) != data:
                raise failure()
        except ValueError, RecursionError:
            raise failure() from None
        if result["isError"] != ("code" in data):
            raise failure()
        if result["isError"]:
            raise failure(data["code"])
        return data

    async def call(self, name, arguments, trace):
        data = await self._call(name, arguments, trace)
        if set(data) != {"sources"}:
            raise failure()
        return data["sources"]

    async def read_page(self, arguments, trace):
        data = await self._call("web.read", arguments, trace)
        if set(data) != {"page"}:
            raise failure()
        return data["page"]
