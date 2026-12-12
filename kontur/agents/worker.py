"""One node: approved tools, full-page evidence, structured analysis or synthesis."""

from dataclasses import asdict, replace

from kontur.contracts import Context, DomainError, Model, Query, Report, ToolGateway, Tracer
from kontur.contracts.research import PageContent, PageReader, ResearchTask

from .jsonio import input_size
from .prompts import PROMPTS
from .settings import AgentLimits
from .sources import excluded, merge_sources, normalize_source
from .validation import OutputValidator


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
        self.validator = validator or OutputValidator(max_output_bytes=self.limits.max_output_bytes)

    async def execute(self, task: ResearchTask, ctx: Context) -> Report:
        if not isinstance(task, ResearchTask):
            raise DomainError("INVALID_INPUT", "Worker requires the saved ResearchRequest")
        if task.is_final and task.node.calls:
            raise DomainError("TOOL_NOT_APPROVED", "Final node cannot call tools")
        parent_groups = [report.sources for _, report in task.parents]
        parent_sources = merge_sources(parent_groups)
        if any(excluded(source, task.excluded_sources) for source in parent_sources):
            raise DomainError("UNKNOWN_SOURCE", "A parent contains prohibited evidence")
        own_groups, documents, read_ids = [], [], set()
        unavailable = {}
        for index, call in enumerate(task.node.calls):
            if isinstance(call, Query) and call.tool == "web.search" and self.pages is None:
                raise DomainError("TOOLS_UNAVAILABLE", "Full-page reader is required")
            returned = await self.tools.invoke(call, index, ctx)
            if type(returned) is not tuple or len(returned) > self.limits.max_sources_per_call:
                raise DomainError("TOOL_BAD_RESPONSE", "Invalid number or collection of sources")
            sources = tuple(
                source
                for source in merge_sources([returned])
                if not excluded(source, task.excluded_sources)
            )
            if not sources:
                raise DomainError("NO_EVIDENCE", "A tool call returned no allowed evidence")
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
                    if (normalized.id, normalized.locator, normalized.kind, normalized.url) != (
                        source.id,
                        source.locator,
                        source.kind,
                        source.url,
                    ):
                        raise DomainError("SOURCE_COLLISION", "Page reader changed source identity")
                    if excluded(normalized, task.excluded_sources):
                        raise DomainError("NO_EVIDENCE", "Page reader returned prohibited evidence")
                    if not page.complete or len(page.text) > self.limits.max_page_chars:
                        raise DomainError("CONTEXT_LIMIT", "Full page does not fit the page budget")
                    documents.append({"source_id": source.id, "text": page.text})
                    read_ids.add(source.id)
                sources = tuple(source for source in sources if source.id in read_ids)
                if not sources:
                    raise DomainError("NO_EVIDENCE", "No full pages could be read for this query")
            own_groups.append(sources)
        own_sources = merge_sources(own_groups)
        sources = merge_sources([parent_sources, own_sources])
        groups = [*parent_groups, own_sources]
        payload = {
            "request": asdict(task.request),
            "target_report_chars": task.target_report_chars,
            "excluded_sources": list(task.excluded_sources),
            "node": asdict(task.node),
            "parents": [
                {"node_id": name, "report": asdict(report)} for name, report in task.parents
            ],
            "sources": [asdict(source) for source in sources],
            "documents": documents,
            "unavailable_sources": unavailable,
        }
        if not sources:
            if task.node.calls or task.is_final:
                raise DomainError("NO_EVIDENCE", "Research needs allowed evidence")
            template = "brief.v2"
        else:
            template = "synthesis.v2" if task.is_final else "researcher.v2"
        input_size(payload, PROMPTS[template], self.limits.max_input_chars)
        raw = await self.model.complete(template, payload, ctx)
        try:
            if template == "brief.v2":
                result = self.validator.brief(raw, max_chars=task.request.max_report_chars)
            elif template == "synthesis.v2":
                result = self.validator.synthesis(
                    raw, sources=sources, groups=groups, max_chars=task.request.max_report_chars
                )
            else:
                result = self.validator.analysis(
                    raw, sources=sources, groups=groups, max_chars=task.request.max_report_chars
                )
            if unavailable:
                gaps = tuple(
                    f"Full page unavailable for {source_id} ({code})."
                    for source_id, code in unavailable.items()
                )
                output = result.text + "\n\n## Retrieval limitations\n\n" + "\n".join(gaps)
                if len(output) > task.request.max_report_chars:
                    raise DomainError("OUTPUT_LIMIT", "Report and retrieval notes exceed the limit")
                result = replace(result, text=output, gaps=(*result.gaps, *gaps))
        except DomainError as error:
            await self.tracer.event(ctx, "validation.failed", stage=template, error_code=error.code)
            raise
        await self.tracer.event(
            ctx, "validation.passed", stage=template, source_count=len(result.sources)
        )
        return result
