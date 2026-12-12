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
    ):
        self.store = store
        self.engine = engine
        self.planner = planner
        self.tracer = tracer
        self.tools = tools
        self.mode = mode
        self.planning_slot = asyncio.Semaphore(1)

    async def create(self, goal: str) -> Revision:
        goal = goal.strip()
        if not 1 <= len(goal) <= 4000:
            raise DomainError("INVALID_INPUT", "Укажите цель исследования.", "/goal")
        trace_id = str(uuid4())
        async with self.tracer.span("planning", None, trace_id=trace_id) as ctx:
            try:
                async with asyncio.timeout(45):
                    # The 45-second budget includes waiting for the server's planning slot.
                    async with self.planning_slot:
                        proposed = await self.planner.propose(goal, ctx)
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
            return await self.store.create(graph, self.mode, trace_id)

    async def edit(self, plan_id: str, expected: int, nodes: tuple[Node, ...]) -> Revision:
        current = await self.store.current(plan_id)
        check_version(current, expected)
        if current.run_id:
            raise DomainError("ALREADY_APPROVED", "План уже утверждён.")
        graph = Graph(current.graph.goal, normalize(nodes))
        self.engine.check(graph, for_run=False)
        await check_tools(graph, self.tools)
        return await self.store.revise(plan_id, expected, graph)
