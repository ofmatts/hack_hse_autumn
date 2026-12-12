"""Контракт внутренних границ. Только типы, без подключения к сервисам."""

from __future__ import annotations

from asyncio import Event
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from .research import ResearchRequest

Mode = Literal["live", "demo"]
RunState = Literal["QUEUED", "RUNNING", "PAUSING", "PAUSED", "SUCCEEDED", "FAILED", "CANCELLED"]
StepState = Literal["PENDING", "RUNNING", "SUCCEEDED", "FAILED", "SKIPPED"]
Scalar = str | int | float | bool | None


class DomainError(Exception):
    def __init__(self, code: str, message: str, path: str | None = None):
        super().__init__(message)
        self.code, self.path = code, path


@dataclass(frozen=True, slots=True)
class Query:
    tool: Literal["web.search", "arxiv.search"]
    query: str


@dataclass(frozen=True, slots=True)
class PdfRead:
    document_id: str
    pages: tuple[int, ...]
    tool: Literal["pdf.read"] = "pdf.read"


ToolCall = Query | PdfRead


@dataclass(frozen=True, slots=True)
class Document:
    document_id: str
    sha256: str
    size_bytes: int


@dataclass(frozen=True, slots=True)
class Node:
    id: str
    role: str
    instruction: str
    depends_on: tuple[str, ...]
    calls: tuple[ToolCall, ...]


@dataclass(frozen=True, slots=True)
class Graph:
    goal: str
    nodes: tuple[Node, ...]


@dataclass(frozen=True, slots=True)
class Revision:
    plan_id: str
    version: int
    graph: Graph
    mode: Mode
    planning_trace_id: str
    run_id: str | None
    request: ResearchRequest | None = None
    target_report_chars: int | None = None
    excluded_sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Source:
    id: str
    kind: str
    locator: str
    url: str | None
    title: str
    excerpt: str


@dataclass(frozen=True, slots=True)
class Claim:
    text: str
    source_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Report:
    text: str
    claims: tuple[Claim, ...]
    gaps: tuple[str, ...]
    sources: tuple[Source, ...]


@dataclass(frozen=True, slots=True)
class Task:
    goal: str
    node: Node
    parents: tuple[tuple[str, Report], ...]
    is_final: bool


@dataclass(frozen=True, slots=True)
class Step:
    node_id: str
    status: StepState
    report: Report | None = None
    error_code: str | None = None
    started_ms: int | None = None
    finished_ms: int | None = None


@dataclass(frozen=True, slots=True)
class Run:
    id: str
    snapshot: Revision
    trace_id: str
    status: RunState
    steps: tuple[Step, ...]
    peak_parallel: int
    result: str | None = None
    error_code: str | None = None


@dataclass(frozen=True, slots=True)
class Context:
    trace_id: str
    span_id: str
    parent_span_id: str | None = None
    plan_id: str | None = None
    run_id: str | None = None
    node_id: str | None = None
    attempt: int = 1


class Tracer(Protocol):
    def span(
        self,
        name: str,
        parent: Context | None,
        *,
        trace_id: str | None = None,
        plan_id: str | None = None,
        run_id: str | None = None,
        node_id: str | None = None,
        attempt: int = 1,
    ) -> AbstractAsyncContextManager[Context]: ...
    async def event(self, ctx: Context, name: str, **fields: Scalar) -> None: ...


class Planner(Protocol):
    async def propose(self, goal: str, ctx: Context) -> Graph: ...


class ToolGateway(Protocol):
    async def available(self) -> tuple[str, ...]: ...
    async def invoke(self, call: ToolCall, index: int, ctx: Context) -> tuple[Source, ...]: ...


class Tool(Protocol):
    name: str
    version: str

    async def invoke(
        self, call: ToolCall, document: bytes | None, ctx: Context
    ) -> tuple[Source, ...]: ...


class Model(Protocol):
    async def complete(self, template: str, payload: dict, ctx: Context) -> str: ...


class Worker(Protocol):
    async def execute(self, task: Task, ctx: Context) -> Report: ...


@dataclass(frozen=True, slots=True)
class Check:
    order: tuple[str, ...]
    sink: str
    parallel_research: bool


OnStep = Callable[[Step, Context], Awaitable[None]]


class Engine(Protocol):
    def check(self, graph: Graph, *, for_run: bool) -> Check: ...
    async def execute(
        self, graph: Graph, worker: Worker, update: OnStep, ctx: Context,
        *, initial_steps: tuple[Step, ...] = (), pause: Event | None = None,
    ) -> Report | None: ...


class Store(Protocol):
    async def attach(self, plan_id: str, content: bytes) -> Document: ...
    async def document(self, plan_id: str, document_id: str) -> tuple[Document, bytes]: ...
    async def create(
        self,
        graph: Graph,
        mode: Mode,
        planning_trace_id: str,
        *,
        request: ResearchRequest | None = None,
        target_report_chars: int | None = None,
        excluded_sources: tuple[str, ...] = (),
    ) -> Revision: ...
    async def current(self, plan_id: str) -> Revision: ...
    async def list_plans(self, before: str | None, limit: int) -> list[Revision]: ...
    async def list_revisions(
        self, plan_id: str, before: int | None, limit: int
    ) -> list[Revision]: ...
    async def get_revision(self, plan_id: str, version: int) -> Revision: ...
    async def revise(self, plan_id: str, expected: int, graph: Graph) -> Revision: ...
    async def approve(self, plan_id: str, expected: int, actor: str, trace_id: str) -> Run: ...
    async def claim(self) -> Run | None: ...
    async def record(self, run_id: str, step: Step, ctx: Context) -> None: ...
    async def finish(self, run_id: str, report: Report | None, error_code: str | None) -> Run: ...
    async def read(self, run_id: str) -> Run: ...
    async def events(self, run_id: str, after: int, limit: int) -> list[dict]: ...
    async def recover(self) -> int: ...
    async def get_parallel(self, default: int) -> int: ...
    async def set_parallel(self, limit: int) -> int: ...
    async def pause(self, run_id: str) -> Run: ...
    async def mark_paused(self, run_id: str) -> Run: ...
    async def resume(self, run_id: str) -> Run: ...
    async def restart(self, run_id: str, actor: str, trace_id: str) -> Run: ...
