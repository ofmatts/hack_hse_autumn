"""Explicit synthetic providers for offline orchestration demonstrations."""

import json

from kontur.contracts import DomainError, Source
from kontur.contracts.research import PageContent

from .sources import source_id


class FixtureModel:
    def __init__(self, tracer=None):
        self.calls = []
        self.tracer = tracer

    async def complete(self, template, payload, ctx):
        if self.tracer is None:
            return await self._complete(template, payload, ctx)
        async with self.tracer.span("model", ctx) as child:
            await self.tracer.event(
                child,
                "model.request",
                provider="fixture",
                model="demo",
                template=template,
                input_chars=len(json.dumps(payload)),
            )
            result = await self._complete(template, payload, child)
            await self.tracer.event(child, "model.response", output_chars=len(result))
            return result

    async def _complete(self, template, payload, ctx):
        self.calls.append((template, payload, ctx))
        if template == "planner.v2":
            request = payload["request"]
            tool = payload["available_tools"][0]
            nodes = [
                {
                    "id": name,
                    "role": "Researcher",
                    "instruction": "Analyze synthetic demo evidence",
                    "depends_on": [],
                    "calls": [{"tool": tool, "query": f"demo {name}"}],
                }
                for name in ("first", "second")
            ]
            nodes.append(
                {
                    "id": "synthesis",
                    "role": "Synthesis",
                    "instruction": "Compare evidence",
                    "depends_on": ["first", "second"],
                    "calls": [],
                }
            )
            target = request["target_report_chars"]
            return json.dumps(
                {
                    "nodes": nodes,
                    "target_report_chars": (
                        min(8000, request["max_report_chars"]) if target == "auto" else target
                    ),
                    "excluded_sources": [],
                }
            )
        if template == "brief.v2":
            return json.dumps(
                {"brief": "Define the research criteria; no external facts are asserted."}
            )
        sources = payload["sources"]
        claims = [{"text": source["excerpt"], "source_ids": [source["id"]]} for source in sources]
        if template == "researcher.v2":
            return json.dumps({"claims": claims, "gaps": []})
        if template == "synthesis.v2":
            return json.dumps(
                {
                    "title": "Synthetic demonstration report",
                    "sections": [
                        {
                            "heading": "Findings",
                            "paragraphs": claims,
                            "tables": [
                                {
                                    "columns": ["Evidence"],
                                    "rows": [
                                        {
                                            "cells": [claim["text"]],
                                            "source_ids": claim["source_ids"],
                                        }
                                        for claim in claims
                                    ],
                                }
                            ],
                        }
                    ],
                    "gaps": ["Synthetic fixtures demonstrate orchestration, not research quality."],
                }
            )
        raise ValueError("Unknown demo template")


class FixtureGateway:
    def __init__(self):
        self.calls = []

    async def available(self):
        return ("web.search", "arxiv.search")

    async def invoke(self, call, index, ctx):
        self.calls.append((call, index, ctx))
        if call.tool not in ("web.search", "arxiv.search"):
            raise DomainError("TOOL_NOT_APPROVED", "Unsupported fixture tool")
        url = f"https://example.org/demo/{ctx.node_id}/{index}"
        return (
            Source(
                source_id(url),
                "web.search",
                url,
                url,
                f"Synthetic {ctx.node_id}",
                f"Synthetic evidence for {ctx.node_id}.",
            ),
        )


class FixturePageReader:
    def __init__(self):
        self.calls = []

    async def read(self, source, **kwargs):
        self.calls.append((source, kwargs))
        return PageContent(
            source, source.excerpt + " This is a complete synthetic fixture document."
        )
