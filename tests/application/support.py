import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from kontur.application.plans import PlanService
from kontur.application.runs import RunService
from kontur.contracts.codec import decode_nodes
from kontur.contracts.ports import Check, Context, Engine, Graph, Revision, Run, Step, Store


DOCS = Path(__file__).resolve().parents[2] / "docs"


def fixture(name):
    return json.loads((DOCS / name).read_text(encoding="utf-8"))


FLOW = fixture("examples/flow.json")
TOOLS = fixture("examples/tools.json")
DRAFT = FLOW["draft"]
GRAPH = Graph(DRAFT["goal"], decode_nodes(DRAFT["nodes"]))
PLAN = Revision(DRAFT["id"], 1, GRAPH, "demo", DRAFT["planning_trace_id"], None)
RUN = Run(
    FLOW["queued"]["id"],
    replace(PLAN, run_id=FLOW["queued"]["id"]),
    FLOW["queued"]["trace_id"],
    "QUEUED",
    tuple(Step(n.id, "PENDING") for n in GRAPH.nodes),
    0,
)


class Trace:
    def __init__(self):
        self.events = []

    @asynccontextmanager
    async def span(self, name, parent, **kwargs):
        if parent:
            yield replace(parent, span_id=str(uuid4()), parent_span_id=parent.span_id, **kwargs)
        else:
            yield Context(span_id=str(uuid4()), **kwargs)

    async def event(self, ctx, name, **fields):
        self.events.append((ctx, name, fields))


class Services:
    def __init__(self):
        self.store = Mock(spec=Store)
        self.store.current.return_value = PLAN
        self.store.create.return_value = PLAN
        self.store.approve.return_value = RUN
        self.store.read.return_value = RUN
        self.engine = Mock(spec=Engine)
        self.engine.check.return_value = Check(tuple(n.id for n in GRAPH.nodes), "synthesis", True)
        self.tools = AsyncMock()
        self.tools.available.return_value = ("web.search", "arxiv.search")
        self.tracer = Trace()
        self.planner = AsyncMock()
        self.planner.propose.return_value = GRAPH
        self.plans = PlanService(
            self.store, self.engine, self.planner, self.tracer, self.tools, "demo"
        )
        self.runs = RunService(
            self.store,
            self.engine,
            AsyncMock(),
            self.tracer,
            self.tools,
            "demo",
            "operator",
            asyncio.Event(),
        )
