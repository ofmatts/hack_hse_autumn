"""Deterministic planner, worker and trace adapter for the integration stand."""

import asyncio
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from jsonschema import Draft202012Validator

from kontur.contracts.ports import Claim, Context, DomainError, Graph, Report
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
    def __init__(self, gateway, delay):
        self.gateway = gateway
        self.delay = delay

    async def execute(self, task, ctx):
        await asyncio.sleep(self.delay)
        sources = {}
        claims = []
        briefs = []
        for _, report in task.parents:
            claims.extend(report.claims)
            if not report.claims:
                briefs.append(report.text)
            for source in report.sources:
                self._put(sources, source)

        for index, call in enumerate(task.node.calls):
            for source in await self.gateway.invoke(call, index, ctx):
                self._put(sources, source)
                claims.append(Claim(source.excerpt, (source.id,)))

        claims = tuple(dict.fromkeys(claims))
        lines = [
            claim.text + "".join(f" [{source_id}]" for source_id in claim.source_ids)
            for claim in claims
        ]
        if not lines:
            lines = list(dict.fromkeys(briefs)) or [task.node.instruction]
        return Report("\n".join(lines), claims, (), tuple(sources.values()))

    @staticmethod
    def _put(sources, source):
        existing = sources.setdefault(source.id, source)
        if existing.locator != source.locator:
            raise DomainError("SOURCE_COLLISION", "Source identifiers collide")
