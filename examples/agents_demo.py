"""Offline Graph.run -> Markdown, using explicitly synthetic agents and tools."""

import argparse
import asyncio
import os
from contextlib import aclosing, asynccontextmanager
from pathlib import Path
from uuid import uuid4

from kontur.agents import build_research_agents
from kontur.contracts import Context
from kontur.engine import Graph, Scheduler
from kontur.integrations.gateway import ToolGateway
from kontur.integrations.mcp import McpClient
from kontur.integrations.scope import ExecutionRegistry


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
    env = {"AGENT_MODE": "demo"}
    if "SYSTEMROOT" in os.environ:
        env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
    async with aclosing(McpClient(env)) as client:
        registry = ExecutionRegistry(tracer)
        tools = ToolGateway(registry, client, tracer, "demo")
        registry.cleanup = tools.release_run
        planner, worker = build_research_agents(
            mode="demo", tools=tools, tracer=tracer, pages=tools
        )
        engine = Scheduler(tracer=tracer, semaphore=asyncio.Semaphore(3))
        graph = Graph(
            planner=planner,
            worker=worker,
            engine=engine,
            tracer=tracer,
            max_report_chars=50_000,
            execution_scope=registry.scope,
        )
        result = await graph.run(
            "Compare the two synthetic evidence groups and produce a table.",
            on_step=registry.on_step,
        )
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
