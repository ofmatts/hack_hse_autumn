import json

from kontur.agents.sources import source_id
from kontur.contracts import Source
from kontur.contracts.research import ResearchRequest, ResearchTask
from tests.engine.helpers import context, node


def source(name="one", *, excerpt="The count is 1200."):
    url = f"https://example.org/{name}"
    return Source(source_id(url), "web.search", url, url, f"Report {name}", excerpt)


def task(*, final=False, calls=None, parents=(), exclusions=(), query="Investigate the question"):
    current = node("research", search=not final)
    if calls is not None:
        from dataclasses import replace

        current = replace(current, calls=calls)
    return ResearchTask(
        query, current, parents, final, ResearchRequest(query, None, None, 50_000), 8000, exclusions
    )


def claim_output(sources):
    return json.dumps(
        {
            "claims": [{"text": "The count is 1200.", "source_ids": [s.id]} for s in sources],
            "gaps": [],
        }
    )


class Model:
    def __init__(self, value=None, function=None):
        self.value, self.function = value, function
        self.calls = []

    async def complete(self, template, payload, ctx):
        self.calls.append((template, payload, ctx))
        if self.function:
            return self.function(template, payload)
        return self.value


class Gateway:
    def __init__(self, sources=(), available=("web.search", "arxiv.search")):
        self.sources, self.names, self.calls = sources, available, []

    async def available(self):
        return self.names

    async def invoke(self, call, index, ctx):
        self.calls.append((call, index, ctx))
        return self.sources


def ctx():
    return context()
