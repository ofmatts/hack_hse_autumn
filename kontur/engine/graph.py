"""One public research object, with autonomous and editable workflows."""

import asyncio
import math
from contextlib import nullcontext
from dataclasses import replace
from uuid import uuid4

from kontur.contracts import (
    Context,
    DomainError,
    Engine,
    Node,
    OnStep,
    Report,
    Step,
    Task,
    Tracer,
)
from kontur.contracts import Graph as GraphPlan
from kontur.contracts.research import (
    ExecutionScope,
    LengthTarget,
    PreparedResearch,
    ResearchPlanner,
    ResearchProposal,
    ResearchRequest,
    ResearchResult,
    ResearchTask,
    ResearchWorker,
    render_markdown,
)


def _positive(value: object) -> bool:
    return type(value) is int and value > 0


def _invalid(message: str, path: str) -> None:
    raise DomainError("INVALID_INPUT", message, path)


class _RunWorker:
    def __init__(self, worker: ResearchWorker, plan: PreparedResearch):
        self.worker = worker
        self.plan = plan
        self.active = 0
        self.peak_parallel = 0

    async def execute(self, task: Task, ctx: Context) -> Report:
        enriched = ResearchTask(
            goal=task.goal,
            node=task.node,
            parents=task.parents,
            is_final=task.is_final,
            request=self.plan.request,
            target_report_chars=self.plan.target_report_chars,
            excluded_sources=self.plan.excluded_sources,
        )
        self.active += 1
        self.peak_parallel = max(self.peak_parallel, self.active)
        try:
            report = await self.worker.execute(enriched, ctx)
            if not isinstance(report, Report):
                raise DomainError("INVALID_OUTPUT", "Worker must return a Report")
            if task.is_final and len(render_markdown(report)) > self.plan.request.max_report_chars:
                raise DomainError("OUTPUT_LIMIT", "Final Markdown exceeds the configured limit")
            return report
        finally:
            self.active -= 1


class Graph:
    """Dependencies belong to the instance; all mutable run state is local."""

    def __init__(
        self,
        *,
        planner: ResearchPlanner,
        worker: ResearchWorker,
        engine: Engine,
        tracer: Tracer,
        max_report_chars: int,
        max_prompt_chars: int = 128_000,
        planning_timeout: float = 45,
        planning_semaphore: asyncio.Semaphore | None = None,
        execution_scope: ExecutionScope | None = None,
    ):
        if not _positive(max_report_chars) or not _positive(max_prompt_chars):
            raise ValueError("Report and prompt maxima must be positive integers")
        if (
            isinstance(planning_timeout, bool)
            or not math.isfinite(planning_timeout)
            or planning_timeout <= 0
        ):
            raise ValueError("planning_timeout must be positive and finite")
        self.planner = planner
        self.worker = worker
        self.engine = engine
        self.tracer = tracer
        self.max_report_chars = max_report_chars
        self.max_prompt_chars = max_prompt_chars
        self.planning_timeout = planning_timeout
        self.execution_scope = execution_scope
        self.planning_semaphore = (
            planning_semaphore if planning_semaphore is not None else asyncio.Semaphore(1)
        )

    def _request(
        self,
        query: str,
        characteristics: str | None,
        system_prompt: str | None,
        max_report_chars: int | None,
        target_report_chars: LengthTarget,
    ) -> ResearchRequest:
        if not isinstance(query, str) or not query.strip() or len(query) > self.max_prompt_chars:
            _invalid("Expected a nonempty prompt within the configured maximum", "/query")
        for name, value in (("characteristics", characteristics), ("system_prompt", system_prompt)):
            if value is not None and not isinstance(value, str):
                _invalid("Expected text or null", f"/{name}")
        maximum = self.max_report_chars if max_report_chars is None else max_report_chars
        if not _positive(maximum) or maximum > self.max_report_chars:
            _invalid("Requested maximum must fit the configured maximum", "/max_report_chars")
        if target_report_chars != "auto" and (
            not _positive(target_report_chars) or target_report_chars > maximum
        ):
            _invalid("Target must be positive and fit the maximum", "/target_report_chars")
        return ResearchRequest(query, characteristics, system_prompt, maximum, target_report_chars)

    async def prepare(
        self,
        query: str,
        *,
        characteristics: str | None = None,
        system_prompt: str | None = None,
        max_report_chars: int | None = None,
        target_report_chars: LengthTarget = "auto",
    ) -> PreparedResearch:
        request = self._request(
            query,
            characteristics,
            system_prompt,
            max_report_chars,
            target_report_chars,
        )
        plan_id, planning_trace_id = str(uuid4()), str(uuid4())
        async with (
            self.planning_semaphore,
            self.tracer.span(
                "planning",
                None,
                trace_id=planning_trace_id,
                plan_id=plan_id,
            ) as ctx,
        ):
            timeout = asyncio.timeout(self.planning_timeout)
            try:
                async with timeout:
                    proposal = await self.planner.propose(request, ctx)
            except TimeoutError:
                code = "PLANNER_TIMEOUT" if timeout.expired() else "PROVIDER_ERROR"
                raise DomainError(code, "Planning did not complete") from None
            except DomainError as error:
                if error.code == "INVALID_OUTPUT":
                    raise DomainError(
                        "PLANNER_INVALID", "Invalid planner output", error.path
                    ) from None
                raise
            if not isinstance(proposal, ResearchProposal):
                raise DomainError("PLANNER_INVALID", "Expected a research proposal")
            target = (
                proposal.target_report_chars
                if request.target_report_chars == "auto"
                else request.target_report_chars
            )
            if not _positive(target) or target > request.max_report_chars:
                raise DomainError("PLANNER_INVALID", "Invalid proposed report length")
            graph = GraphPlan(request.query, proposal.nodes)
            try:
                self.engine.check(graph, for_run=True)
            except DomainError as error:
                raise DomainError("PLANNER_INVALID", "Invalid proposed graph", error.path) from None
        plan = PreparedResearch(
            request,
            graph,
            target,
            plan_id,
            planning_trace_id,
            excluded_sources=proposal.excluded_sources,
        )
        self._validate_plan(plan, for_run=True)
        return plan

    def _validate_plan(self, plan: PreparedResearch, *, for_run: bool) -> None:
        if not isinstance(plan, PreparedResearch) or not isinstance(plan.request, ResearchRequest):
            _invalid("Expected a prepared research plan", "/plan")
        request = plan.request
        self._request(
            request.query,
            request.characteristics,
            request.system_prompt,
            request.max_report_chars,
            request.target_report_chars,
        )
        if not isinstance(plan.graph, GraphPlan) or plan.graph.goal != request.query:
            _invalid("Plan must preserve the original prompt", "/plan/graph/goal")
        if (
            not _positive(plan.target_report_chars)
            or plan.target_report_chars > request.max_report_chars
        ):
            _invalid("Invalid planned report length", "/plan/target_report_chars")
        if (
            request.target_report_chars != "auto"
            and plan.target_report_chars != request.target_report_chars
        ):
            _invalid("Plan must preserve the requested target", "/plan/target_report_chars")
        if not _positive(plan.version):
            _invalid("Invalid plan version", "/plan/version")
        if type(plan.excluded_sources) is not tuple or any(
            not isinstance(item, str)
            or not item.strip()
            or item.casefold() not in request.query.casefold()
            for item in plan.excluded_sources
        ):
            _invalid(
                "Source exclusions must occur in the original prompt", "/plan/excluded_sources"
            )
        self.engine.check(plan.graph, for_run=for_run)

    def revise(self, plan: PreparedResearch, nodes: tuple[Node, ...]) -> PreparedResearch:
        """Edit nodes without changing the research request; the app persists versions."""
        self._validate_plan(plan, for_run=False)
        graph = GraphPlan(plan.request.query, nodes)
        self.engine.check(graph, for_run=False)
        return replace(plan, graph=graph, version=plan.version + 1)

    async def execute(
        self,
        plan: PreparedResearch,
        *,
        on_step: OnStep | None = None,
    ) -> ResearchResult:
        """Execute this exact plan. Authorization and version locking belong to the app."""
        self._validate_plan(plan, for_run=True)
        steps: dict[str, Step] = {}

        async def record(step: Step, ctx: Context) -> None:
            if on_step is not None:
                await on_step(step, ctx)
            steps[step.node_id] = step

        run_id, trace_id = str(uuid4()), str(uuid4())
        worker = _RunWorker(self.worker, plan)
        async with self.tracer.span(
            "run",
            None,
            trace_id=trace_id,
            plan_id=plan.plan_id,
            run_id=run_id,
        ) as ctx:
            scope = self.execution_scope(plan, ctx) if self.execution_scope else nullcontext()
            async with scope:
                report = await self.engine.execute(plan.graph, worker, record, ctx)
        return ResearchResult(
            plan=plan,
            run_id=run_id,
            trace_id=trace_id,
            steps=tuple(steps[node.id] for node in plan.graph.nodes),
            report=report,
            peak_parallel=worker.peak_parallel,
            error_code="BRANCH_FAILED" if report is None else None,
        )

    async def run(
        self,
        query: str,
        *,
        characteristics: str | None = None,
        system_prompt: str | None = None,
        max_report_chars: int | None = None,
        target_report_chars: LengthTarget = "auto",
        on_step: OnStep | None = None,
    ) -> ResearchResult:
        plan = await self.prepare(
            query,
            characteristics=characteristics,
            system_prompt=system_prompt,
            max_report_chars=max_report_chars,
            target_report_chars=target_report_chars,
        )
        return await self.execute(plan, on_step=on_step)
