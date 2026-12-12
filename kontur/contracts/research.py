"""Research-facing contracts, separate from the persisted graph DTO."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Literal, Protocol

from .ports import Context, Graph, Node, Report, Source, Step, Task, ToolCall

LengthTarget = int | Literal["auto"]


@dataclass(frozen=True, slots=True)
class ResearchRequest:
    query: str
    characteristics: str | None
    system_prompt: str | None
    max_report_chars: int
    target_report_chars: LengthTarget = "auto"


@dataclass(frozen=True, slots=True)
class ResearchProposal:
    nodes: tuple[Node, ...]
    target_report_chars: int
    excluded_sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PreparedResearch:
    request: ResearchRequest
    graph: Graph
    target_report_chars: int
    plan_id: str
    planning_trace_id: str
    version: int = 1
    excluded_sources: tuple[str, ...] = ()


ExecutionScope = Callable[[PreparedResearch, Context], AbstractAsyncContextManager[None]]


@dataclass(frozen=True, slots=True)
class ResearchTask(Task):
    request: ResearchRequest
    target_report_chars: int
    excluded_sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PageContent:
    source: Source
    text: str
    complete: bool = True


class PageReader(Protocol):
    async def read(
        self,
        source: Source,
        *,
        origin: ToolCall,
        call_index: int,
        excluded_sources: tuple[str, ...],
        ctx: Context,
    ) -> PageContent: ...


class ResearchPlanner(Protocol):
    async def propose(self, request: ResearchRequest, ctx: Context) -> ResearchProposal: ...


class ResearchWorker(Protocol):
    async def execute(self, task: ResearchTask, ctx: Context) -> Report: ...


def render_markdown(report: Report) -> str:
    """Keep the verified text and make its cited sources visible in the export."""
    if not report.sources:
        return report.text
    lines = [report.text.rstrip(), "", "## Sources", ""]
    for source in report.sources:
        title = " ".join(source.title.split())
        for character in ("\\", "[", "]", "*", "_", "<", ">"):
            title = title.replace(character, "\\" + character)
        if source.url is not None:
            lines.append(f"- [{source.id}](<{source.url}>) — {title}")
            lines.append(f"[{source.id}]: <{source.url}>")
        else:
            lines.append(f"- **{source.id}** — {title} ({source.locator})")
    return "\n".join(lines) + "\n"


@dataclass(frozen=True, slots=True)
class ResearchResult:
    plan: PreparedResearch
    run_id: str
    trace_id: str
    steps: tuple[Step, ...]
    report: Report | None
    peak_parallel: int
    error_code: str | None = None

    @property
    def status(self) -> Literal["SUCCEEDED", "FAILED"]:
        return "SUCCEEDED" if self.report is not None else "FAILED"

    @property
    def markdown(self) -> str | None:
        return render_markdown(self.report) if self.report is not None else None
