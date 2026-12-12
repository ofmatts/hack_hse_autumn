import asyncio
from dataclasses import asdict, replace
from uuid import uuid4

from kontur.contracts.codec import check_jsonb_text
from kontur.contracts.errors import PlanningError
from kontur.contracts.ports import (
    DomainError,
    Engine,
    Graph,
    Mode,
    Node,
    PdfRead,
    Planner,
    Query,
    Revision,
    Store,
    ToolGateway,
    Tracer,
)
from kontur.contracts.research import ResearchProposal, ResearchRequest


def check_version(revision: Revision, expected: int) -> None:
    if revision.version != expected:
        raise DomainError("VERSION_CONFLICT", "Версия плана изменилась.", "/version")


def normalize(nodes: tuple[Node, ...]) -> tuple[Node, ...]:
    normalized = tuple(
        replace(
            node,
            role=node.role.strip(),
            instruction=node.instruction.strip(),
            calls=tuple(
                replace(call, query=call.query.strip()) if isinstance(call, Query) else call
                for call in node.calls
            ),
        )
        for node in nodes
    )
    try:
        check_jsonb_text([asdict(node) for node in normalized])
    except ValueError:
        raise DomainError("INVALID_GRAPH", "Недопустимый текст узла.", "/nodes") from None
    return normalized


async def check_tools(graph: Graph, tools: ToolGateway) -> None:
    available = await tools.available()
    for i, node in enumerate(graph.nodes):
        for j, call in enumerate(node.calls):
            if call.tool not in available:
                raise DomainError(
                    "TOOLS_UNAVAILABLE", "Инструмент недоступен.", f"/nodes/{i}/calls/{j}"
                )


class PlanService:
    def __init__(
        self,
        store: Store,
        engine: Engine,
        planner: Planner,
        tracer: Tracer,
        tools: ToolGateway,
        mode: Mode,
        *,
        research: bool = False,
        max_report_chars: int = 50_000,
    ):
        self.store = store
        self.engine = engine
        self.planner = planner
        self.tracer = tracer
        self.tools = tools
        self.mode = mode
        self.planning_slot = asyncio.Semaphore(1)
        self.research = research
        self.max_report_chars = max_report_chars

    async def create(
        self,
        goal: str,
        *,
        characteristics=None,
        system_prompt=None,
        max_report_chars=None,
        target_report_chars="auto",
    ) -> Revision:
        goal = goal if self.research else goal.strip()
        if not goal.strip() or len(goal) > 128_000:
            raise DomainError("INVALID_INPUT", "Укажите цель исследования.", "/goal")
        maximum = self.max_report_chars if max_report_chars is None else max_report_chars
        if type(maximum) is not int or not 1 <= maximum <= self.max_report_chars:
            raise DomainError("INVALID_INPUT", "Недопустимый объём отчёта.", "/max_report_chars")
        if target_report_chars != "auto" and (
            type(target_report_chars) is not int or not 1 <= target_report_chars <= maximum
        ):
            raise DomainError(
                "INVALID_INPUT", "Недопустимый целевой объём.", "/target_report_chars"
            )
        for value in (characteristics, system_prompt):
            if value is not None and (not isinstance(value, str) or len(value) > 16_000):
                raise DomainError("INVALID_INPUT", "Слишком длинные инструкции.")
        request = ResearchRequest(
            goal, characteristics, system_prompt, maximum, target_report_chars
        )
        try:
            check_jsonb_text(asdict(request))
        except ValueError:
            raise DomainError("INVALID_INPUT", "Недопустимый текст запроса.") from None
        trace_id = str(uuid4())
        metadata = {}
        async with self.tracer.span("planning", None, trace_id=trace_id) as ctx:
            try:
                async with asyncio.timeout(45):
                    # The 45-second budget includes waiting for the server's planning slot.
                    async with self.planning_slot:
                        proposed = await self.planner.propose(
                            request if self.research else goal, ctx
                        )
                if self.research:
                    if not isinstance(proposed, ResearchProposal):
                        raise PlanningError("PLANNER_INVALID", trace_id)
                    target = (
                        proposed.target_report_chars
                        if target_report_chars == "auto"
                        else target_report_chars
                    )
                    if type(target) is not int or not 1 <= target <= maximum:
                        raise PlanningError("PLANNER_INVALID", trace_id)
                    restrictions = proposed.excluded_sources
                    if (
                        type(restrictions) is not tuple
                        or len(restrictions) > 64
                        or any(
                            not isinstance(item, str)
                            or not item.strip()
                            or len(item) > 2048
                            or item.casefold() not in goal.casefold()
                            for item in restrictions
                        )
                    ):
                        raise PlanningError("PLANNER_INVALID", trace_id)
                    metadata = dict(
                        request=request, target_report_chars=target, excluded_sources=restrictions
                    )
                    proposed = Graph(goal, proposed.nodes)
                if not isinstance(proposed, Graph):
                    raise PlanningError("PLANNER_INVALID", trace_id)
                graph = Graph(goal, normalize(proposed.nodes))
                self.engine.check(graph, for_run=True)
                if any(isinstance(c, PdfRead) for n in graph.nodes for c in n.calls):
                    raise PlanningError("PLANNER_INVALID", trace_id)
                await check_tools(graph, self.tools)
            except TimeoutError:
                raise PlanningError("PLANNER_TIMEOUT", trace_id) from None
            except DomainError as exc:
                code = exc.code
                if code not in {"PROVIDER_ERROR", "TOOLS_UNAVAILABLE", "PLANNER_TIMEOUT"}:
                    code = "PLANNER_INVALID"
                raise PlanningError(code, trace_id) from None
            return await self.store.create(graph, self.mode, trace_id, **metadata)

    async def edit(self, plan_id: str, expected: int, nodes: tuple[Node, ...]) -> Revision:
        current = await self.store.current(plan_id)
        check_version(current, expected)
        if current.run_id:
            raise DomainError("ALREADY_APPROVED", "План уже утверждён.")
        graph = Graph(current.graph.goal, normalize(nodes))
        self.engine.check(graph, for_run=False)
        await check_tools(graph, self.tools)
        return await self.store.revise(plan_id, expected, graph)
