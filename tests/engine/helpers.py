import asyncio
import unittest
from contextlib import asynccontextmanager
from uuid import uuid4

from kontur.contracts import Context, Graph, Node, Query, Report
from kontur.contracts.research import ResearchProposal


class AsyncTestCase(unittest.IsolatedAsyncioTestCase):
    # Explicitly exercise the loop supported by MCP stdio on Windows too.
    loop_factory = asyncio.SelectorEventLoop


def node(name, parents=(), *, search=True):
    calls = (Query("web.search", f"research {name}"),) if search else ()
    return Node(name, "researcher", f"Investigate {name}", parents, calls)


def graph(goal="Research the question"):
    return Graph(goal, (node("a"), node("b"), node("final", ("b", "a"), search=False)))


def report(text="Evidence"):
    return Report(text, (), (), ())


def context():
    return Context(str(uuid4()), str(uuid4()), run_id=str(uuid4()))


class MemoryTracer:
    def __init__(self):
        self.spans = []
        self.events = []

    @asynccontextmanager
    async def span(self, name, parent, **fields):
        ctx = Context(
            trace_id=fields.get("trace_id") or parent.trace_id,
            span_id=str(uuid4()),
            parent_span_id=parent.span_id if parent else None,
            plan_id=fields.get("plan_id", parent.plan_id if parent else None),
            run_id=fields.get("run_id", parent.run_id if parent else None),
            node_id=fields.get("node_id", parent.node_id if parent else None),
            attempt=fields.get("attempt", 1),
        )
        self.spans.append((name, ctx))
        yield ctx

    async def event(self, ctx, name, **fields):
        self.events.append((ctx, name, fields))


class Worker:
    def __init__(self, function=None):
        self.calls = []
        self.function = function

    async def execute(self, task, ctx):
        self.calls.append((task, ctx))
        return await self.function(task, ctx) if self.function else report(task.node.id)


class Planner:
    def __init__(self, *, target=1000, function=None):
        self.requests = []
        self.target = target
        self.function = function

    async def propose(self, request, ctx):
        self.requests.append(request)
        if self.function:
            return await self.function(request, ctx)
        return ResearchProposal(graph().nodes, self.target)


class Recorder:
    def __init__(self):
        self.records = []

    async def __call__(self, step, ctx):
        self.records.append((step, ctx))

    def last(self, node_id):
        return next(step for step, _ in reversed(self.records) if step.node_id == node_id)


async def entered(*events):
    async with asyncio.timeout(2):
        await asyncio.gather(*(event.wait() for event in events))
