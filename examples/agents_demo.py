"""Offline Graph.run -> Markdown, using explicitly synthetic agents and tools."""

import argparse
import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

from kontur.agents import build_research_agents
from kontur.agents.demo import FixtureGateway
from kontur.contracts import Context
from kontur.engine import Graph, Scheduler


class DemoTracer:
    @asynccontextmanager
    async def span(self, name, parent, **fields):
        yield Context(
            trace_id=fields.get("trace_id") or parent.trace_id,
            span_id=str(uuid4()),
            parent_span_id=parent.span_id if parent else None,
            plan_id=fields.get("plan_id", parent.plan_id if parent else None),
            run_id=fields.get("run_id", parent.run_id if parent else None),
            node_id=fields.get("node_id", parent.node_id if parent else None),
        )

    async def event(self, ctx, name, **fields):
        pass


async def main(output):
    tracer = DemoTracer()
    planner, worker = build_research_agents(mode="demo", tools=FixtureGateway(), tracer=tracer)
    engine = Scheduler(tracer=tracer, semaphore=asyncio.Semaphore(3))
    graph = Graph(
        planner=planner, worker=worker, engine=engine, tracer=tracer, max_report_chars=50_000
    )
    result = await graph.run("Compare the two synthetic evidence groups and produce a table.")
    if result.status != "SUCCEEDED":
        raise SystemExit(result.error_code)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(result.markdown, encoding="utf-8")
    print(f"Synthetic Markdown written to {output} ({len(result.markdown)} characters)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args()
    asyncio.run(main(options.output), loop_factory=asyncio.SelectorEventLoop)
