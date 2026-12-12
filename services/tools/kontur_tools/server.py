import asyncio
import json
import sys
from importlib.metadata import version
from importlib.resources import files
from io import TextIOBase
from typing import Any

import anyio
import httpx
from jsonschema import Draft202012Validator, FormatChecker
from mcp import McpError, types
from mcp.server import NotificationOptions, Server
from mcp.server.stdio import stdio_server

from .registry import DESCRIPTIONS, Adapter, build_registry
from .sources import ToolError

MAX_MESSAGE_BYTES = 12 * 1024 * 1024
TRACE_KEY = "kontur.local/trace"
SCHEMA = json.loads(
    files(__package__).joinpath("tools.mcp.schema.json").read_text(encoding="utf-8")
)
DEFINITIONS = SCHEMA["$defs"]


def validator(name: str) -> Draft202012Validator:
    return Draft202012Validator(
        {"$defs": DEFINITIONS, "$ref": f"#/$defs/{name}"},
        format_checker=FormatChecker(),
    )


def expand_refs(value: Any) -> Any:
    if isinstance(value, dict):
        if "$ref" in value:
            return expand_refs(DEFINITIONS[value["$ref"].rsplit("/", 1)[1]])
        return {key: expand_refs(item) for key, item in value.items()}
    if isinstance(value, list):
        return [expand_refs(item) for item in value]
    return value


def log(name: str, **fields: Any) -> None:
    print(json.dumps({"name": name, **fields}), file=sys.stderr, flush=True)


class BoundedStdin(TextIOBase):
    def readline(self, size: int = -1) -> str:
        line = sys.stdin.buffer.readline(MAX_MESSAGE_BYTES + 2)
        frame = line.removesuffix(b"\n").removesuffix(b"\r")
        if len(frame) > MAX_MESSAGE_BYTES or (line and not line.endswith(b"\n")):
            log("transport.closed", code="TOOL_BAD_RESPONSE")
            return ""
        try:
            return line.decode("utf-8")
        except UnicodeDecodeError:
            log("transport.closed", code="TOOL_BAD_RESPONSE")
            return ""


def create_server(adapters: dict[str, Adapter]) -> Server:
    tool_version = version("kontur-tools")
    server = Server("kontur-tools", version=tool_version)
    call_validator = validator("Call")
    output_schema = expand_refs(DEFINITIONS["Output"])

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=name,
                description=DESCRIPTIONS[name],
                outputSchema=output_schema,
                inputSchema=DEFINITIONS[
                    "ReadInput"
                    if name == "web.read"
                    else "PdfInput"
                    if name == "pdf.read"
                    else "SearchInput"
                ],
            )
            for name in adapters
        ]

    async def call_tool(request: types.CallToolRequest) -> types.ServerResult:
        message = request.model_dump(by_alias=True, exclude_unset=True)
        message.update(jsonrpc="2.0", id=server.request_context.request_id)
        adapter = adapters.get(request.params.name)
        if adapter is None or not call_validator.is_valid(message):
            raise McpError(
                types.ErrorData(code=types.INVALID_PARAMS, message="Invalid tool or arguments")
            )

        params = message["params"]
        context = params["_meta"][TRACE_KEY]
        fields = {**context, "tool": params["name"], "tool_version": tool_version}
        loop = asyncio.get_running_loop()
        started = loop.time()
        log("tool.started", **fields)
        code = None
        try:
            value = await adapter(params["arguments"], started + 18)
            body = {"page": value} if params["name"] == "web.read" else {"sources": value}
            if not value:
                raise ToolError("NO_EVIDENCE")
            if not validator("PageSuccess" if params["name"] == "web.read" else "Success").is_valid(
                body
            ):
                raise ToolError("TOOL_BAD_RESPONSE")
        except ToolError as error:
            code = str(error)
        except TimeoutError, httpx.TimeoutException:
            code = "TOOL_TIMEOUT"
        except asyncio.CancelledError:
            log(
                "tool.cancelled",
                **fields,
                duration_ms=round((loop.time() - started) * 1000),
            )
            raise
        except Exception as error:  # noqa: BLE001
            # Исключение провайдера может содержать URL или содержимое запроса.
            code = "TOOL_UNAVAILABLE"
            fields["error_type"] = type(error).__name__

        fields["duration_ms"] = round((loop.time() - started) * 1000)
        if code is None:
            log(
                "tool.finished",
                **fields,
                source_count=1 if "page" in body else len(body["sources"]),
            )
        else:
            log("tool.failed", **fields, code=code)
            body = {"code": code}
        result = types.CallToolResult(
            isError=code is not None,
            structuredContent=body,
            content=[types.TextContent(type="text", text=json.dumps(body, ensure_ascii=False))],
        )
        return types.ServerResult(result)

    # SDK ведёт сессию и отмену; ошибки аргументов у нас относятся к JSON-RPC.
    server.request_handlers[types.CallToolRequest] = call_tool
    return server


async def serve(server: Server) -> None:
    options = server.create_initialization_options(NotificationOptions(tools_changed=False))
    options.capabilities.experimental = None
    async with stdio_server(stdin=anyio.wrap_file(BoundedStdin())) as (
        incoming,
        outgoing,
    ):
        await server.run(incoming, outgoing, options)


async def run(mode: str) -> None:
    async with httpx.AsyncClient(timeout=18, trust_env=False) as client:
        await serve(create_server(build_registry(client, mode)))
