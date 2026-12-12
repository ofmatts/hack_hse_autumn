import asyncio
from dataclasses import asdict, replace
from uuid import uuid4

from kontur.contracts.codec import check_jsonb_text
from kontur.contracts.ports import (
    Context,
    DomainError,
    Engine,
    Mode,
    Report,
    Run,
    Step,
    Store,
    Task,
    ToolGateway,
    Tracer,
    Worker,
)
from kontur.contracts.research import ResearchTask, render_markdown

from .plans import check_tools, check_version


class _ValidatedWorker:
    def __init__(self, worker: Worker, revision=None):
        self.worker = worker
        self.revision = revision

    async def execute(self, task: Task, ctx: Context) -> Report:
        revision = self.revision
        if revision is not None and revision.request is not None:
            task = ResearchTask(
                task.goal,
                task.node,
                task.parents,
                task.is_final,
                revision.request,
                revision.target_report_chars,
                revision.excluded_sources,
            )
        report = await self.worker.execute(task, ctx)
        try:
            check_jsonb_text(asdict(report))
            if revision is not None and revision.request is not None:
                if task.is_final:
                    report = replace(report, text=render_markdown(report))
                if len(report.text) > revision.request.max_report_chars:
                    raise DomainError("OUTPUT_LIMIT", "Превышен объём отчёта.")
        except ValueError, TypeError:
            # Raise while still inside the Worker's boundary: only this branch fails.
            raise DomainError("INVALID_OUTPUT", "Недопустимый текст результата.") from None
        return report


class RunService:
    def __init__(
        self,
        store: Store,
        engine: Engine,
        worker: Worker,
        tracer: Tracer,
        tools: ToolGateway,
        mode: Mode,
        actor: str,
        wakeup: asyncio.Event,
    ):
        self.store = store
        self.engine = engine
        self.worker = worker
        self.tracer = tracer
        self.tools = tools
        self.mode = mode
        self.actor = actor
        self.wakeup = wakeup

    async def approve(self, plan_id: str, expected: int) -> Run:
        revision = await self.store.current(plan_id)
        check_version(revision, expected)
        if revision.run_id:
            return await self.store.read(revision.run_id)
        if revision.mode != self.mode:
            raise DomainError("MODE_CHANGED", "Режим изменился. Создайте новый план.")
        self.engine.check(revision.graph, for_run=True)
        await check_tools(revision.graph, self.tools)
        run = await self.store.approve(plan_id, expected, self.actor, str(uuid4()))
        self.wakeup.set()
        return run

    async def execute(self, run: Run) -> Run:
        async def update(step: Step, ctx: Context) -> None:
            await self.store.record(run.id, step, ctx)

        async with self.tracer.span(
            "run", None, trace_id=run.trace_id, plan_id=run.snapshot.plan_id, run_id=run.id
        ) as ctx:
            if run.snapshot.mode != self.mode:
                for step in run.steps:
                    async with self.tracer.span("agent", ctx, node_id=step.node_id) as agent:
                        await update(Step(step.node_id, "SKIPPED", error_code="INTERRUPTED"), agent)
                return await self.store.finish(run.id, None, "MODE_CHANGED")

            # A failed write must escape to the dispatcher. Recovery owns incomplete runs.
            report = await self.engine.execute(
                run.snapshot.graph, _ValidatedWorker(self.worker, run.snapshot), update, ctx
            )
            return await self.store.finish(run.id, report, None if report else "BRANCH_FAILED")
