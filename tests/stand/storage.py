from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID, uuid4, uuid5

from kontur.application.plans import check_version
from kontur.contracts.ports import Context, Document, DomainError, Revision, Run, Step


def root(run):
    return Context(
        run.trace_id,
        str(uuid5(UUID(run.trace_id), "run")),
        plan_id=run.snapshot.plan_id,
        run_id=run.id,
    )


class MemoryStore:
    """Single-loop test double. Each mutation completes without yielding."""

    def __init__(self):
        self.plans = {}
        self.runs = {}
        self.revisions = {}
        self.log = []
        self.documents = {}
        self.parallel = None

    async def get_parallel(self, default):
        return self.parallel if self.parallel is not None else default

    async def set_parallel(self, limit):
        self.parallel = limit
        return limit

    async def pause(self, run_id):
        run = await self.read(run_id)
        if run.status in {"PAUSED", "PAUSING"}:
            return run
        if run.status not in {"QUEUED", "RUNNING"}:
            raise DomainError("RUN_STATE_CONFLICT", "Run is complete")
        run = replace(run, status="PAUSED" if run.status == "QUEUED" else "PAUSING")
        self.runs[run_id] = run
        await self.event(root(run), "run.pause_requested")
        return run

    async def mark_paused(self, run_id):
        run = await self.read(run_id)
        assert run.status == "PAUSING" and all(s.status != "RUNNING" for s in run.steps)
        self.runs[run_id] = replace(run, status="PAUSED")
        await self.event(root(run), "run.paused")
        return self.runs[run_id]

    async def resume(self, run_id):
        run = await self.read(run_id)
        if run.status in {"RUNNING", "QUEUED"}:
            return run
        if run.status != "PAUSED":
            raise DomainError("RUN_STATE_CONFLICT", "Wait for pause")
        self.runs[run_id] = replace(run, status="QUEUED")
        await self.event(root(run), "run.resumed")
        return self.runs[run_id]

    async def restart(self, run_id, actor, trace_id):
        original = await self.read(run_id)
        plan = await self.current(original.snapshot.plan_id)
        if plan.run_id != run_id:
            return await self.read(plan.run_id)
        if original.status not in {"PAUSED", "SUCCEEDED", "FAILED", "CANCELLED"}:
            raise DomainError("RUN_STATE_CONFLICT", "Pause first")
        if original.status == "PAUSED":
            self.runs[run_id] = replace(original, status="CANCELLED")
            await self.event(root(original), "run.cancelled")
        plan = replace(plan, run_id=str(uuid4()))
        run = Run(plan.run_id, plan, trace_id, "QUEUED",
                  tuple(Step(node.id, "PENDING") for node in plan.graph.nodes), 0)
        self.plans[plan.plan_id] = plan
        self.runs[run.id] = run
        await self.event(root(run), "run.approved", version=plan.version)
        return run

    async def current(self, plan_id):
        if plan_id not in self.plans:
            raise DomainError("NOT_FOUND", "Unknown plan")
        return self.plans[plan_id]

    async def create(self, graph, mode, planning_trace_id):
        plan = Revision(str(uuid4()), 1, graph, mode, planning_trace_id, None)
        self.plans[plan.plan_id] = plan
        self.revisions[plan.plan_id] = {plan.version: plan}
        return plan

    async def list_plans(self, before, limit):
        ids = list(reversed(self.plans))
        if before is not None:
            await self.current(before)
            ids = ids[ids.index(before) + 1:]
        return [self.plans[plan_id] for plan_id in ids[:limit]]

    async def list_revisions(self, plan_id, before, limit):
        await self.current(plan_id)
        versions = reversed(self.revisions[plan_id])
        return [
            await self.get_revision(plan_id, version)
            for version in versions if before is None or version < before
        ][:limit]

    async def get_revision(self, plan_id, version):
        current = await self.current(plan_id)
        if current.version == version:
            return current
        try:
            return self.revisions[plan_id][version]
        except KeyError:
            raise DomainError("NOT_FOUND", "Unknown revision") from None

    async def draft(self, plan_id):
        plan = await self.current(plan_id)
        if plan.run_id:
            raise DomainError("ALREADY_APPROVED", "Approved")
        return plan

    async def revise(self, plan_id, expected, graph):
        plan = await self.draft(plan_id)
        check_version(plan, expected)
        self.plans[plan_id] = replace(plan, version=expected + 1, graph=graph)
        self.revisions[plan_id][expected + 1] = self.plans[plan_id]
        return self.plans[plan_id]

    async def attach(self, plan_id, content):
        await self.draft(plan_id)
        docs = self.documents.setdefault(plan_id, {})
        digest = sha256(content).hexdigest()
        for doc, _ in docs.values():
            if doc.sha256 == digest:
                return doc
        if len(docs) >= 3:
            raise DomainError("INVALID_INPUT", "Document limit")
        doc = Document(str(uuid4()), digest, len(content))
        docs[doc.document_id] = doc, content
        return doc

    async def document(self, plan_id, document_id):
        try:
            return self.documents[plan_id][document_id]
        except KeyError:
            raise DomainError("DOCUMENT_NOT_FOUND", "Unknown document") from None

    async def approve(self, plan_id, expected, actor, trace_id):
        plan = await self.current(plan_id)
        check_version(plan, expected)
        if plan.run_id:
            return await self.read(plan.run_id)
        plan = replace(plan, run_id=str(uuid4()))
        steps = tuple(Step(node.id, "PENDING") for node in plan.graph.nodes)
        run = Run(plan.run_id, plan, trace_id, "QUEUED", steps, 0)
        self.plans[plan_id] = plan
        self.runs[run.id] = run
        await self.event(root(run), "run.approved", version=expected)
        return run

    async def read(self, run_id):
        if run_id not in self.runs:
            raise DomainError("NOT_FOUND", "Unknown run")
        return self.runs[run_id]

    async def claim(self):
        for run in self.runs.values():
            if run.status == "QUEUED":
                self.runs[run.id] = replace(run, status="RUNNING")
                await self.event(root(run), "run.started")
                return self.runs[run.id]
        return None

    async def record(self, run_id, step, ctx):
        run = await self.read(run_id)
        steps = tuple(step if old.node_id == step.node_id else old for old in run.steps)
        active = sum(item.status == "RUNNING" for item in steps)
        self.runs[run_id] = replace(run, steps=steps, peak_parallel=max(active, run.peak_parallel))
        name = {
            "RUNNING": "agent.started",
            "SUCCEEDED": "agent.finished",
            "FAILED": "agent.failed",
            "SKIPPED": "agent.skipped",
        }[step.status]
        fields = {"error_code": step.error_code} if step.error_code else {}
        await self.event(ctx, name, **fields)

    async def finish(self, run_id, report, error_code):
        run = await self.read(run_id)
        self.runs[run_id] = replace(
            run,
            status="FAILED" if error_code else "SUCCEEDED",
            result=report.text if report else None,
            error_code=error_code,
        )
        if error_code:
            await self.event(root(run), "run.failed", error_code=error_code)
        else:
            await self.event(root(run), "run.finished")
        return self.runs[run_id]

    async def event(self, ctx, name, **fields):
        level = "ERROR" if name.endswith(".failed") else "INFO"
        self.log.append(
            dict(
                asdict(ctx),
                seq=len(self.log) + 1,
                at=datetime.now(UTC).isoformat(),
                name=name,
                level="WARN" if name == "agent.skipped" else level,
                fields=fields,
            )
        )

    async def events(self, run_id, after, limit):
        await self.read(run_id)
        return [e for e in self.log[after:] if e["run_id"] == run_id][:limit]


@asynccontextmanager
async def storage(postgres):
    if not postgres:

        async def check_lock():
            pass

        store = MemoryStore()
        yield store, store.event, check_lock
        return

    from kontur.storage.postgres import write_event
    from tests.storage.database import temporary_database

    async with temporary_database() as store, store.dispatcher_lock() as check_lock:
        await store.recover()

        async def event(ctx, name, **fields):
            async with store.connection() as db:
                await db.execute("SELECT id FROM kontur.runs WHERE id=%s FOR UPDATE", (ctx.run_id,))
                await write_event(db, ctx, name, **fields)

        yield store, event, check_lock
