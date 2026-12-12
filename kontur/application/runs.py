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
from kontur.engine.control import ExecutionPaused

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
        *,
        limiter=None,
    ):
        self.store = store
        self.engine = engine
        self.worker = worker
        self.tracer = tracer
        self.tools = tools
        self.mode = mode
        self.actor = actor
        self.wakeup = wakeup
        self.limiter = limiter
        self.controls = {}
        self.configuration_lock = asyncio.Lock()

    async def set_parallel(self, limit: int) -> int:
        if type(limit) is not int or not 1 <= limit <= 8:
            raise DomainError("INVALID_INPUT", "Укажите от 1 до 8 агентов.", "/max_parallel")
        if self.limiter is None:
            raise DomainError("RUN_STATE_CONFLICT", "Настройка параллельности недоступна.")
        async with self.configuration_lock:
            await self.store.set_parallel(limit)
            await self.limiter.resize(limit)
        return limit

    async def pause(self, run_id: str) -> Run:
        run = await self.store.pause(run_id)
        control = self.controls.get(run_id)
        if control is not None:
            control.set()
        self.wakeup.set()
        return run

    async def resume(self, run_id: str) -> Run:
        run = await self.store.read(run_id)
        if run.snapshot.mode != self.mode:
            raise DomainError("MODE_CHANGED", "Режим изменился. Создайте новый план.")
        await check_tools(run.snapshot.graph, self.tools)
        run = await self.store.resume(run_id)
        self.wakeup.set()
        return run

    async def restart(self, run_id: str) -> Run:
        run = await self.store.read(run_id)
        if run.snapshot.mode != self.mode:
            raise DomainError("MODE_CHANGED", "Режим изменился. Создайте новый план.")
        self.engine.check(run.snapshot.graph, for_run=True)
        await check_tools(run.snapshot.graph, self.tools)
        run = await self.store.restart(run_id, self.actor, str(uuid4()))
        self.wakeup.set()
        return run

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
        control = asyncio.Event()
        if self.limiter is not None:
            self.controls[run.id] = control
            run = await self.store.read(run.id)
            if run.status not in {"RUNNING", "PAUSING"}:
                self.controls.pop(run.id, None)
                return run
            if run.status == "PAUSING":
                control.set()
        try:
            return await self._execute(run, control)
        finally:
            self.controls.pop(run.id, None)

    async def _execute(self, run: Run, control: asyncio.Event) -> Run:
        async def update(step: Step, ctx: Context) -> None:
            await self.store.record(run.id, step, ctx)

        async with self.tracer.span(
            "run", None, trace_id=run.trace_id, plan_id=run.snapshot.plan_id, run_id=run.id
        ) as ctx:
            if run.snapshot.mode != self.mode:
                for step in run.steps:
                    if step.status != "PENDING":
                        continue
                    async with self.tracer.span("agent", ctx, node_id=step.node_id) as agent:
                        await update(Step(step.node_id, "SKIPPED", error_code="INTERRUPTED"), agent)
                return await self.store.finish(run.id, None, "MODE_CHANGED")

            # A failed write must escape to the dispatcher. Recovery owns incomplete runs.
            options = {"initial_steps": run.steps, "pause": control} if self.limiter else {}
            try:
                report = await self.engine.execute(
                    run.snapshot.graph, _ValidatedWorker(self.worker, run.snapshot), update, ctx,
                    **options,
                )
            except ExecutionPaused:
                return await self.store.mark_paused(run.id)
            return await self.store.finish(run.id, report, None if report else "BRANCH_FAILED")
