"""Authorization state for a single-process library run without a database."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace

from kontur.contracts import DomainError, Revision, Run, Step


class ExecutionRegistry:
    def __init__(self, tracer, *, mode="demo", cleanup=None):
        self.tracer = tracer
        self.cleanup = cleanup
        self.active = {}
        self.locks = {}
        if mode not in {"demo", "live"}:
            raise ValueError("Invalid execution mode")
        self.mode = mode

    async def read(self, run_id):
        try:
            return self.active[run_id]
        except KeyError:
            raise DomainError("NOT_FOUND", "Запуск не активен.") from None

    async def document(self, plan_id, document_id):
        raise DomainError("DOCUMENT_NOT_FOUND", "Автономному запуску не передан документ.")

    async def on_step(self, step, ctx):
        if ctx.run_id not in self.locks:
            raise DomainError("TOOL_NOT_APPROVED", "Запуск не активен.")
        async with self.locks[ctx.run_id]:
            await self._record(step, ctx)

    async def _record(self, step, ctx):
        run = await self.read(ctx.run_id)
        previous = next((item for item in run.steps if item.node_id == step.node_id), None)
        expected = {
            "RUNNING": "PENDING",
            "SUCCEEDED": "RUNNING",
            "FAILED": "RUNNING",
            "SKIPPED": "PENDING",
        }
        if (
            previous is None
            or expected.get(step.status) != previous.status
            or ctx.trace_id != run.trace_id
            or ctx.plan_id != run.snapshot.plan_id
            or ctx.node_id != step.node_id
            or ctx.attempt != 1
        ):
            raise DomainError("TOOL_NOT_APPROVED", "Несогласованный переход шага.")
        event = {
            "RUNNING": "agent.started",
            "SUCCEEDED": "agent.finished",
            "FAILED": "agent.failed",
            "SKIPPED": "agent.skipped",
        }[step.status]
        # A failed event must prevent the provider call, just as a failed Store.record.
        await self.tracer.event(
            ctx, event, **({"error_code": step.error_code} if step.error_code else {})
        )
        steps = tuple(step if item.node_id == step.node_id else item for item in run.steps)
        self.active[run.id] = replace(
            run,
            steps=steps,
            peak_parallel=max(run.peak_parallel, sum(s.status == "RUNNING" for s in steps)),
        )

    @asynccontextmanager
    async def scope(self, plan, ctx):
        if ctx.run_id in self.active or ctx.plan_id != plan.plan_id or ctx.node_id is not None:
            raise DomainError("TOOL_NOT_APPROVED", "Несогласованный запуск.")
        revision = Revision(
            plan.plan_id,
            plan.version,
            plan.graph,
            self.mode,
            plan.planning_trace_id,
            ctx.run_id,
            plan.request,
            plan.target_report_chars,
            plan.excluded_sources,
        )
        self.active[ctx.run_id] = Run(
            ctx.run_id,
            revision,
            ctx.trace_id,
            "RUNNING",
            tuple(Step(node.id, "PENDING") for node in plan.graph.nodes),
            0,
        )
        self.locks[ctx.run_id] = asyncio.Lock()
        try:
            await self.tracer.event(ctx, "run.started")
            yield
            run = await self.read(ctx.run_id)
            success = all(step.status == "SUCCEEDED" for step in run.steps)
            await self.tracer.event(
                ctx,
                "run.finished" if success else "run.failed",
                **({} if success else {"error_code": "BRANCH_FAILED"}),
            )
        finally:
            self.active.pop(ctx.run_id, None)
            self.locks.pop(ctx.run_id, None)
            if self.cleanup:
                self.cleanup(ctx.run_id)
