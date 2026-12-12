import asyncio
from base64 import b64encode
from dataclasses import replace
from hashlib import sha256
from time import monotonic
from uuid import uuid4

from kontur.contracts.codec import check_jsonb_text, decode_source, source_excluded
from kontur.contracts.ports import (
    Context,
    DomainError,
    Mode,
    PdfRead,
    Query,
    Source,
    Store,
    ToolCall,
    Tracer,
)
from kontur.contracts.research import PageContent

from .mcp import McpClient, failure


class ToolGateway:
    def __init__(self, store: Store, client: McpClient, tracer: Tracer, mode: Mode):
        self.store = store
        self.client = client
        self.tracer = tracer
        self.mode = mode
        self.next_index = {}
        self.busy = set()
        self.evidence = {}
        self.read_ids = {}

    async def available(self) -> tuple[str, ...]:
        return tuple(name for name in await self.client.available() if name != "web.read")

    def release_run(self, run_id: str) -> None:
        for key in list(self.next_index):
            if key[0] == run_id:
                del self.next_index[key]
        for records in (self.evidence, self.read_ids):
            for key in list(records):
                if key[0] == run_id:
                    del records[key]

    async def _authorize(self, call: ToolCall, index: int, ctx: Context):
        if not ctx.run_id or not ctx.node_id or type(index) is not int or ctx.attempt != 1:
            raise failure("TOOL_NOT_APPROVED")
        try:
            run = await self.store.read(ctx.run_id)
        except DomainError as exc:
            if exc.code == "NOT_FOUND":
                raise failure("TOOL_NOT_APPROVED") from None
            raise
        plan = run.snapshot
        node = next((node for node in plan.graph.nodes if node.id == ctx.node_id), None)
        running = any(s.node_id == ctx.node_id and s.status == "RUNNING" for s in run.steps)
        key = (ctx.run_id, ctx.node_id)
        if (
            run.id != ctx.run_id
            or plan.run_id != run.id
            or run.status not in {"RUNNING", "PAUSING"}
            or not running
            or ctx.trace_id != run.trace_id
            or ctx.plan_id != plan.plan_id
            or plan.mode != self.mode
            or node is None
            or not 0 <= index < len(node.calls)
            or node.calls[index] != call
            or index != self.next_index.get(key, 0)
            or key in self.busy
            or (isinstance(call, PdfRead) and self.mode != "live")
        ):
            raise failure("TOOL_NOT_APPROVED")
        # No await between checking and consuming the index, even on provider failure.
        self.next_index[key] = index + 1
        self.busy.add(key)
        return key

    async def _arguments(self, call: ToolCall, plan_id: str) -> dict:
        if isinstance(call, Query):
            return {"query": call.query}
        doc, content = await self.store.document(plan_id, call.document_id)
        if (
            doc.document_id != call.document_id
            or not 0 < len(content) <= 8 * 1024 * 1024
            or len(content) != doc.size_bytes
            or sha256(content).hexdigest() != doc.sha256
        ):
            raise failure("TOOL_NOT_APPROVED")
        return {
            "document_id": doc.document_id,
            "pages": list(call.pages),
            "sha256": doc.sha256,
            "bytes_base64": b64encode(content).decode("ascii"),
        }

    async def invoke(self, call: ToolCall, index: int, ctx: Context) -> tuple[Source, ...]:
        key = await self._authorize(call, index, ctx)
        try:
            return await self._invoke(call, index, ctx)
        finally:
            self.busy.discard(key)

    async def _invoke(self, call, index, parent):
        # The Tracer.span port cannot carry call metadata. Emit this child pair once.
        ctx = replace(parent, span_id=str(uuid4()), parent_span_id=parent.span_id)
        call_id = str(uuid4())
        trace = {
            "call_id": call_id,
            "trace_id": ctx.trace_id,
            "span_id": ctx.span_id,
            "run_id": ctx.run_id,
            "node_id": ctx.node_id,
            "call_index": index,
        }
        fields = {
            "call_id": call_id,
            "tool": call.tool,
            "tool_version": self.client.version,
            "call_index": index,
        }
        started = monotonic()
        await self.tracer.event(ctx, "tool.started", **fields)
        try:
            async with asyncio.timeout(18):
                if call.tool not in await self.available():
                    raise failure("TOOL_UNAVAILABLE")
                arguments = await self._arguments(call, ctx.plan_id)
                raw = await self.client.call(call.tool, arguments, trace)
                sources = checked_sources(call, raw)
        except (TimeoutError, DomainError) as exc:
            code = "TOOL_TIMEOUT" if isinstance(exc, TimeoutError) else exc.code
            if code == "TOOLS_UNAVAILABLE":
                code = "TOOL_UNAVAILABLE"
            await self.tracer.event(
                ctx,
                "tool.failed",
                **fields,
                error_code=code,
                duration_ms=round((monotonic() - started) * 1000),
            )
            raise failure(code) from None
        await self.tracer.event(
            ctx,
            "tool.finished",
            **fields,
            source_count=len(sources),
            duration_ms=round((monotonic() - started) * 1000),
        )
        self.evidence[(parent.run_id, parent.node_id, index)] = sources
        return sources

    async def read(
        self,
        source: Source,
        *,
        origin: ToolCall,
        call_index: int,
        excluded_sources: tuple[str, ...],
        ctx: Context,
    ) -> PageContent:
        if not ctx.run_id or not ctx.node_id or ctx.attempt != 1 or type(call_index) is not int:
            raise failure("TOOL_NOT_APPROVED")
        try:
            run = await self.store.read(ctx.run_id)
        except DomainError as error:
            if error.code == "NOT_FOUND":
                raise failure("TOOL_NOT_APPROVED") from None
            raise
        plan = run.snapshot
        node = next((node for node in plan.graph.nodes if node.id == ctx.node_id), None)
        key = (ctx.run_id, ctx.node_id, call_index)
        used = self.read_ids.get(key, set())
        if (
            run.status not in {"RUNNING", "PAUSING"}
            or plan.run_id != run.id
            or plan.mode != self.mode
            or ctx.trace_id != run.trace_id
            or ctx.plan_id != plan.plan_id
            or not any(s.node_id == ctx.node_id and s.status == "RUNNING" for s in run.steps)
            or node is None
            or not 0 <= call_index < len(node.calls)
            or node.calls[call_index] != origin
            or origin.tool != "web.search"
            or excluded_sources != plan.excluded_sources
            or source not in self.evidence.get(key, ())
            or source.kind != "web.search"
            or source.id in used
            or len(used) >= 3
            or source_excluded(source, excluded_sources)
        ):
            raise failure("TOOL_NOT_APPROVED")
        used.add(source.id)
        self.read_ids[key] = used
        child = replace(ctx, span_id=str(uuid4()), parent_span_id=ctx.span_id)
        call_id = str(uuid4())
        trace = dict(
            call_id=call_id,
            trace_id=child.trace_id,
            span_id=child.span_id,
            run_id=child.run_id,
            node_id=child.node_id,
            call_index=call_index,
        )
        fields = dict(
            call_id=call_id,
            tool="web.read",
            tool_version=self.client.version,
            call_index=call_index,
        )
        started = monotonic()
        await self.tracer.event(child, "tool.started", **fields)
        try:
            async with asyncio.timeout(18):
                await self.client.available()
                raw = await self.client.read_page(
                    {
                        "source": {
                            field: getattr(source, field)
                            for field in ("id", "kind", "locator", "url", "title", "excerpt")
                        },
                        "excluded_sources": list(excluded_sources),
                    },
                    trace,
                )
                check_jsonb_text(raw)
                if (
                    set(raw) != {"source", "text", "complete"}
                    or decode_source(raw["source"]) != source
                    or raw["complete"] is not True
                    or not isinstance(raw["text"], str)
                    or not raw["text"].strip()
                ):
                    raise ValueError("Invalid page")
                if len(raw["text"]) > 200_000:
                    raise failure("CONTEXT_LIMIT")
        except (ValueError, KeyError, TypeError, DomainError, TimeoutError) as error:
            code = (
                "TOOL_TIMEOUT"
                if isinstance(error, TimeoutError)
                else error.code
                if isinstance(error, DomainError)
                else "TOOL_BAD_RESPONSE"
            )
            await self.tracer.event(
                child,
                "tool.failed",
                **fields,
                error_code=code,
                duration_ms=round((monotonic() - started) * 1000),
            )
            raise failure(code) from None
        await self.tracer.event(
            child,
            "tool.finished",
            **fields,
            source_count=1,
            duration_ms=round((monotonic() - started) * 1000),
        )
        return PageContent(source, raw["text"], True)


def checked_sources(call: ToolCall, raw: list[dict]) -> tuple[Source, ...]:
    try:
        sources = tuple(decode_source(item) for item in raw)
    except ValueError, TypeError, KeyError:
        raise failure() from None
    if not sources or any(s.kind != call.tool for s in sources):
        raise failure()
    if isinstance(call, PdfRead):
        expected = {f"pdf:{call.document_id}:p{page}" for page in call.pages}
        if {s.locator for s in sources} != expected or len(sources) != len(expected):
            raise failure()
    return sources
