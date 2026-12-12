import asyncio
from dataclasses import replace
from uuid import uuid4

from kontur.contracts.ports import (
    DomainError, Engine, Graph, Mode, Node, PdfRead, Planner, Query, Revision,
    Store, ToolGateway, Tracer,
)


def check_version(revision: Revision, expected: int) -> None:
    if revision.version != expected:
        raise DomainError("VERSION_CONFLICT", "Версия плана изменилась.", "/version")


def clean_node(node: Node) -> Node:
    calls = tuple(
        replace(call, query=call.query.strip()) if isinstance(call, Query) else call
        for call in node.calls
    )
    return replace(node, role=node.role.strip(), instruction=node.instruction.strip(), calls=calls)


async def check_tools(graph: Graph, gateway: ToolGateway, mode: Mode) -> None:
    available = await gateway.available()
    for i, node in enumerate(graph.nodes):
        for j, call in enumerate(node.calls):
            if call.tool not in available or (mode == "demo" and isinstance(call, PdfRead)):
                raise DomainError("INVALID_GRAPH", "Инструмент недоступен.", f"/nodes/{i}/calls/{j}")


class PlanService:
    def __init__(self, store: Store, engine: Engine, planner: Planner,
                 tools: ToolGateway, tracer: Tracer, mode: Mode):
        self.store = store
        self.engine = engine
        self.planner = planner
        self.tools = tools
        self.tracer = tracer
        self.mode = mode
        self.planning_slot = asyncio.Semaphore(1)

    async def create(self, goal: str) -> Revision:
        goal = goal.strip()
        if not 1 <= len(goal) <= 4000:
            raise DomainError("INVALID_INPUT", "Укажите цель длиной до 4000 символов.", "/goal")
        trace_id = str(uuid4())
        try:
            async with self.tracer.span("planning", None, trace_id=trace_id) as ctx:
                try:
                    async with asyncio.timeout(45), self.planning_slot:
                        proposal = await self.planner.propose(goal, ctx)
                except TimeoutError:
                    raise DomainError("PLANNER_TIMEOUT", "Истекло время планирования.") from None

                graph = Graph(goal, tuple(clean_node(node) for node in proposal.nodes))
                try:
                    self.engine.check(graph, for_run=True)
                    if any(isinstance(c, PdfRead) for n in graph.nodes for c in n.calls):
                        raise DomainError("INVALID_GRAPH", "Планировщик указал вложение.")
                    await check_tools(graph, self.tools, self.mode)
                except DomainError as exc:
                    if exc.code not in {"INVALID_GRAPH", "PARALLEL_REQUIRED", "SINK_SEARCH"}:
                        raise
                    raise DomainError("PLANNER_INVALID", "Планировщик вернул неверный граф.") from exc
                return await self.store.create(graph, self.mode, trace_id)
        except DomainError as exc:
            exc.trace_id = trace_id
            raise

    async def edit(self, plan_id: str, expected: int, nodes: tuple[Node, ...]) -> Revision:
        revision = await self.store.current(plan_id)
        check_version(revision, expected)
        if revision.run_id is not None:
            raise DomainError("ALREADY_APPROVED", "План уже утверждён.")
        graph = Graph(revision.graph.goal, tuple(clean_node(node) for node in nodes))
        self.engine.check(graph, for_run=False)
        await check_tools(graph, self.tools, revision.mode)
        return await self.store.revise(plan_id, expected, graph)
