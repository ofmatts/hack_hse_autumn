from collections.abc import Callable
from uuid import uuid4

from kontur.application.plans import check_tools, check_version
from kontur.contracts.ports import (
    Context, DomainError, Engine, Mode, Run, Step, Store, ToolGateway, Tracer, Worker,
)


class RunService:
    def __init__(self, store: Store, engine: Engine, worker: Worker, tools: ToolGateway,
                 tracer: Tracer, mode: Mode, actor: str, wake: Callable[[], None]):
        self.store = store
        self.engine = engine
        self.worker = worker
        self.tools = tools
        self.tracer = tracer
        self.mode = mode
        self.actor = actor
        self.wake = wake

    async def approve(self, plan_id: str, expected: int) -> Run:
        revision = await self.store.current(plan_id)
        check_version(revision, expected)
        if revision.run_id is not None:
            return await self.store.read(revision.run_id)
        if revision.mode != self.mode:
            raise DomainError("MODE_CHANGED", "Режим изменился. Создайте новый план.")
        self.engine.check(revision.graph, for_run=True)
        await check_tools(revision.graph, self.tools, self.mode)
        run = await self.store.approve(plan_id, expected, self.actor, str(uuid4()))
        self.wake()
        return run

    async def execute(self, run: Run) -> Run:
        if run.snapshot.mode != self.mode:
            return await self.store.finish(run.id, None, "MODE_CHANGED")

        async def record(step: Step, ctx: Context) -> None:
            await self.store.record(run.id, step, ctx)

        async with self.tracer.span("run", None, trace_id=run.trace_id,
                                    plan_id=run.snapshot.plan_id, run_id=run.id) as ctx:
            report = await self.engine.execute(run.snapshot.graph, self.worker, record, ctx)
            return await self.store.finish(run.id, report, "BRANCH_FAILED" if report is None else None)
