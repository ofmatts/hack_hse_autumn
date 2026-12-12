"""One node: approved tools, full-page evidence, structured analysis or synthesis."""

import json
import re
from dataclasses import asdict, replace

from kontur.contracts import (
    Context,
    DomainError,
    Model,
    Query,
    Report,
    ToolGateway,
    Tracer,
)
from kontur.contracts.research import PageContent, PageReader, ResearchTask

from .jsonio import input_size
from .prompts import PROMPTS
from .settings import AgentLimits
from .sources import excluded, merge_sources, normalize_source
from .validation import OutputValidator


def _fit_context(payload, system, limits):
    """Select labelled passages from complete documents without shortening the query."""
    units = [*payload["documents"], *(p["report"] for p in payload["parents"])]
    originals = [unit["text"] for unit in units]
    for unit in units:
        unit["text"] = ""
    base = input_size(payload, system, limits.max_input_chars)
    if not units:
        return
    budget = limits.max_input_chars - base - 512 - len(units) * 100
    terms = set(
        re.findall(
            r"\w{3,}",
            (
                payload["request"]["query"] + " " + payload["node"]["instruction"]
            ).casefold(),
        )
    )
    while budget > 0:
        quota = min(limits.max_page_chars, budget // len(units))
        if quota < 1:
            break
        for unit, original in zip(units, originals):
            if len(original) <= quota:
                unit["text"] = original
                continue
            width = min(1200, quota)
            chunks = [original[i : i + width] for i in range(0, len(original), width)]
            scores = [
                len(terms.intersection(re.findall(r"\w{3,}", chunk.casefold())))
                for chunk in chunks
            ]
            selected = sorted(
                sorted(range(len(chunks)), key=lambda i: (-scores[i], i))[
                    : max(1, quota // width)
                ]
            )
            unit["text"] = "\n[... passages omitted ...]\n".join(
                chunks[i] for i in selected
            )[:quota]
            unit["excerpted"] = True
            unit["original_chars"] = len(original)
        actual = len(system) + len(json.dumps(payload, ensure_ascii=False))
        if actual <= limits.max_input_chars:
            return
        budget = int(budget * 0.75)
    raise DomainError("CONTEXT_LIMIT", "Research metadata leaves no room for evidence")


class ResearchWorker:
    def __init__(
        self,
        *,
        model: Model,
        tools: ToolGateway,
        tracer: Tracer,
        pages: PageReader,
        limits: AgentLimits | None = None,
        validator: OutputValidator | None = None,
    ):
        self.model, self.tools, self.tracer, self.pages = model, tools, tracer, pages
        self.limits = limits or AgentLimits()
        self.validator = validator or OutputValidator(
            max_output_bytes=self.limits.max_output_bytes
        )

    async def execute(self, task: ResearchTask, ctx: Context) -> Report:
        if not isinstance(task, ResearchTask):
            raise DomainError(
                "INVALID_INPUT", "Worker requires the saved ResearchRequest"
            )
        if task.is_final and task.node.calls:
            raise DomainError("TOOL_NOT_APPROVED", "Final node cannot call tools")
        parent_groups = [report.sources for _, report in task.parents]
        parent_sources = merge_sources(parent_groups)
        if any(excluded(source, task.excluded_sources) for source in parent_sources):
            raise DomainError("UNKNOWN_SOURCE", "A parent contains prohibited evidence")
        own_groups, documents, read_ids = [], [], set()
        unavailable, failed_queries = {}, {}
        for index, call in enumerate(task.node.calls):
            if (
                isinstance(call, Query)
                and call.tool == "web.search"
                and self.pages is None
            ):
                raise DomainError("TOOLS_UNAVAILABLE", "Full-page reader is required")
            try:
                returned = await self.tools.invoke(call, index, ctx)
            except DomainError as error:
                if error.code not in {
                    "NO_EVIDENCE",
                    "TOOL_TIMEOUT",
                    "TOOL_UNAVAILABLE",
                    "RATE_LIMITED",
                }:
                    raise
                failed_queries[str(index)] = error.code
                continue
            if (
                type(returned) is not tuple
                or len(returned) > self.limits.max_sources_per_call
            ):
                raise DomainError(
                    "TOOL_BAD_RESPONSE", "Invalid number or collection of sources"
                )
            sources = tuple(
                source
                for source in merge_sources([returned])
                if not excluded(source, task.excluded_sources)
            )
            if not sources:
                failed_queries[str(index)] = "NO_EVIDENCE"
                continue
            if isinstance(call, Query) and call.tool == "web.search":
                for source in sources:
                    if source.id in read_ids:
                        continue
                    if source.id in unavailable:
                        continue
                    try:
                        page = await self.pages.read(
                            source,
                            origin=call,
                            call_index=index,
                            excluded_sources=task.excluded_sources,
                            ctx=ctx,
                        )
                    except DomainError as error:
                        if error.code not in {
                            "NO_EVIDENCE",
                            "TOOL_TIMEOUT",
                            "TOOL_UNAVAILABLE",
                            "PROVIDER_ERROR",
                            "CONTEXT_LIMIT",
                        }:
                            raise
                        unavailable[source.id] = error.code
                        continue
                    if (
                        not isinstance(page, PageContent)
                        or not isinstance(page.text, str)
                        or not page.text.strip()
                        or type(page.complete) is not bool
                    ):
                        raise DomainError("TOOL_BAD_RESPONSE", "Invalid page content")
                    normalized = normalize_source(page.source)
                    if (
                        normalized.id,
                        normalized.locator,
                        normalized.kind,
                        normalized.url,
                    ) != (
                        source.id,
                        source.locator,
                        source.kind,
                        source.url,
                    ):
                        raise DomainError(
                            "SOURCE_COLLISION", "Page reader changed source identity"
                        )
                    if excluded(normalized, task.excluded_sources):
                        raise DomainError(
                            "NO_EVIDENCE", "Page reader returned prohibited evidence"
                        )
                    if not page.complete:
                        unavailable[source.id] = "CONTEXT_LIMIT"
                        continue
                    documents.append({"source_id": source.id, "text": page.text})
                    read_ids.add(source.id)
                sources = tuple(source for source in sources if source.id in read_ids)
                if not sources:
                    code = (
                        "CONTEXT_LIMIT"
                        if any(
                            unavailable.get(source.id) == "CONTEXT_LIMIT"
                            for source in returned
                        )
                        else "NO_EVIDENCE"
                    )
                    failed_queries[str(index)] = code
                    continue
            own_groups.append(sources)
        own_sources = merge_sources(own_groups)
        if task.node.calls and not own_sources:
            raise DomainError(
                next(iter(failed_queries.values()), "NO_EVIDENCE"),
                "No allowed evidence from the approved queries",
            )
        sources = merge_sources([parent_sources, own_sources])
        groups = [*parent_groups, own_sources]
        payload = {
            "request": asdict(task.request),
            "target_report_chars": task.target_report_chars,
            "excluded_sources": list(task.excluded_sources),
            "node": asdict(task.node),
            "parents": [
                {
                    "node_id": name,
                    "report": {
                        "text": report.text,
                        "source_ids": [source.id for source in report.sources],
                    },
                }
                for name, report in task.parents
            ],
            "sources": [asdict(source) for source in sources],
            "documents": documents,
            "unavailable_sources": unavailable,
            "unavailable_queries": failed_queries,
            "output_constraints": {
                "max_report_chars": task.request.max_report_chars,
                "required_source_groups": [
                    [source.id for source in group] for group in groups if group
                ],
            },
        }
        if not sources:
            if task.node.calls or task.is_final:
                raise DomainError("NO_EVIDENCE", "Research needs allowed evidence")
            # This node only carries saved administrative instructions, not research facts.
            # The full original query remains independently present in every descendant.
            brief = re.sub(
                r"https?://\S+|www\.\S+|\[\^?S-[^\]]*\]",
                "(excluded reference)",
                task.node.instruction,
                flags=re.IGNORECASE,
            )
            brief = brief[: min(2000, task.request.max_report_chars)].strip() or "Scope"
            result = self.validator.brief(
                json.dumps({"brief": brief}), max_chars=task.request.max_report_chars
            )
            await self.tracer.event(
                ctx, "validation.passed", stage="brief.v2", source_count=0
            )
            return result
        else:
            template = "synthesis.v2" if task.is_final else "researcher.v2"
        _fit_context(payload, PROMPTS[template], self.limits)
        for attempt in range(2):
            raw = await self.model.complete(template, payload, ctx)
            try:
                validate = (
                    self.validator.synthesis
                    if task.is_final
                    else self.validator.analysis
                )
                result = validate(
                    raw,
                    sources=sources,
                    groups=groups,
                    max_chars=task.request.max_report_chars,
                )
                break
            except DomainError as error:
                await self.tracer.event(
                    ctx, "validation.failed", stage=template, error_code=error.code
                )
                if attempt or error.code not in {
                    "INVALID_OUTPUT",
                    "OUTPUT_LIMIT",
                    "UNKNOWN_SOURCE",
                    "MISSING_COVERAGE",
                }:
                    raise
                payload["validation_feedback"] = {
                    "error_code": error.code,
                    "path": error.path,
                    "instruction": "Regenerate valid JSON. Follow output_constraints. Use only supplied source_ids; cover every required group. No URLs or manual citation markers in prose.",
                }
                _fit_context(payload, PROMPTS[template], self.limits)
        if unavailable or failed_queries:
            gaps = tuple(
                f"Full page unavailable for {source_id} ({code})."
                for source_id, code in unavailable.items()
            ) + tuple(
                f"Approved query {index} unavailable ({code})."
                for index, code in failed_queries.items()
            )
            output = result.text + "\n\n## Retrieval limitations\n\n" + "\n".join(gaps)
            if len(output) > task.request.max_report_chars:
                raise DomainError(
                    "OUTPUT_LIMIT", "Report and retrieval notes exceed the limit"
                )
            result = replace(result, text=output, gaps=(*result.gaps, *gaps))
        await self.tracer.event(
            ctx, "validation.passed", stage=template, source_count=len(result.sources)
        )
        return result
