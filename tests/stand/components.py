"""Only the two-branch graph from docs/examples/flow.json is supported."""

import asyncio
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4, uuid5

from jsonschema import Draft202012Validator

from kontur.contracts.ports import Check, Claim, Context, DomainError, Graph, Report, Step, Task
from kontur.integrations.mcp import StdioSession
from tests.application.support import GRAPH, fixture


def open_session(env):
    schema = Draft202012Validator(fixture("contracts/tools.mcp.schema.json"))
    process = subprocess.Popen(
        [sys.executable, "-I", str(Path(__file__).with_name("tools.py"))],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=env,
    )
    return StdioSession(process, schema.validate)


class Trace:
    def __init__(self, event):
        self.event = event

    @asynccontextmanager
    async def span(self, name, parent, **kwargs):
        if parent:
            yield replace(parent, span_id=str(uuid4()), parent_span_id=parent.span_id, **kwargs)
        else:
            span = uuid5(UUID(kwargs["trace_id"]), "run") if name == "run" else uuid4()
            yield Context(span_id=str(span), **kwargs)


class Planner:
    async def propose(self, goal, ctx):
        return Graph(goal, GRAPH.nodes)


class Worker:
    def __init__(self, gateway):
        self.gateway = gateway

    async def execute(self, task, ctx):
        if task.is_final:
            parents = [report for _, report in task.parents]
            return Report(
                "\n".join(report.text for report in parents),
                tuple(claim for report in parents for claim in report.claims),
                (),
                tuple(source for report in parents for source in report.sources),
            )
        sources = await self.gateway.invoke(task.node.calls[0], 0, ctx)
        claims = tuple(Claim(source.excerpt, (source.id,)) for source in sources)
        text = "\n".join(f"{source.excerpt} [{source.id}]" for source in sources)
        return Report(text, claims, (), sources)


class PreparedEngine:
    def __init__(self, tracer, delay):
        self.tracer = tracer
        self.delay = delay
        self.slots = asyncio.Semaphore(3)

    def check(self, graph, *, for_run):
        def shape(node):
            return node.id, node.depends_on, tuple(call.tool for call in node.calls)

        if tuple(map(shape, graph.nodes)) != tuple(map(shape, GRAPH.nodes)):
            raise DomainError("INVALID_GRAPH", "Unsupported fixture graph", "/nodes")
        for node in graph.nodes:
            if not node.role or not node.instruction or any(not c.query for c in node.calls):
                raise DomainError("INVALID_GRAPH", "Empty field", "/nodes")
        return Check(tuple(n.id for n in graph.nodes), "synthesis", True)

    async def execute(self, graph, worker, update, ctx):
        first, second, sink = graph.nodes
        start = monotonic()

        def elapsed():
            return round((monotonic() - start) * 1000)

        async def execute_node(node, parents=()):
            async with self.tracer.span("agent", ctx, node_id=node.id) as agent:
                if any(report is None for _, report in parents):
                    await update(Step(node.id, "SKIPPED", error_code="UPSTREAM_FAILED"), agent)
                    return None
                async with self.slots:
                    running = Step(node.id, "RUNNING", started_ms=elapsed())
                    await update(running, agent)
                    await asyncio.sleep(self.delay)
                    task = Task(graph.goal, node, parents, node == sink)
                    try:
                        report = await worker.execute(task, agent)
                    except DomainError as exc:
                        finished = replace(running, status="FAILED", error_code=exc.code)
                    else:
                        finished = replace(running, status="SUCCEEDED", report=report)
                    await update(replace(finished, finished_ms=elapsed()), agent)
                    return finished.report

        async with asyncio.TaskGroup() as group:
            left = group.create_task(execute_node(first))
            right = group.create_task(execute_node(second))
        return await execute_node(sink, ((first.id, left.result()), (second.id, right.result())))
