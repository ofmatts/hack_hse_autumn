from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from hashlib import sha256
from uuid import UUID, uuid4, uuid5

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from kontur.contracts.codec import decode_nodes, decode_report
from kontur.contracts.errors import StorageUnavailable
from kontur.contracts.ports import (
    Context,
    Document,
    DomainError,
    Graph,
    Mode,
    PdfRead,
    Report,
    Revision,
    Run,
    Step,
)
from kontur.contracts.research import ResearchRequest


async def one(db, sql, params=()):
    cursor = await db.execute(sql, params)
    row = await cursor.fetchone()
    if row is None:
        raise DomainError("NOT_FOUND", "Запись не найдена.")
    return row


def revision(row) -> Revision:
    metadata = row.get("research") or {}
    return Revision(
        str(row["plan_id"]),
        row["version"],
        Graph(row["goal"], decode_nodes(row["nodes"])),
        row["mode"],
        str(row["planning_trace_id"]),
        str(row["run_id"]) if row["run_id"] else None,
        ResearchRequest(**metadata["request"]) if metadata else None,
        metadata.get("target_report_chars"),
        tuple(metadata.get("excluded_sources", ())),
    )


async def current(db, plan_id: str) -> Revision:
    row = await one(
        db,
        """
        SELECT p.id AS plan_id, p.goal, p.mode, p.planning_trace_id, p.research,
               v.version, v.nodes, r.id AS run_id
        FROM kontur.plans p
        JOIN kontur.revisions v ON (v.plan_id,v.version) = (p.id,p.current_version)
        LEFT JOIN kontur.runs r ON r.id = (
            SELECT id FROM kontur.runs WHERE plan_id=p.id
            ORDER BY approved_at DESC,id DESC LIMIT 1
        )
        WHERE p.id = %s
    """,
        (plan_id,),
    )
    return revision(row)


async def lock_plan(db, plan_id, expected=None, *, approving=False) -> Revision:
    # Read the run in a fresh READ COMMITTED snapshot after any competing approval commits.
    await one(db, "SELECT id FROM kontur.plans WHERE id=%s FOR UPDATE", (plan_id,))
    plan = await current(db, plan_id)
    if expected is not None and plan.version != expected:
        raise DomainError("VERSION_CONFLICT", "Версия плана изменилась.", "/version")
    if plan.run_id and not approving:
        raise DomainError("ALREADY_APPROVED", "План уже утверждён.")
    return plan


async def check_documents(db, plan_id: str, graph: Graph):
    ids = {c.document_id for node in graph.nodes for c in node.calls if isinstance(c, PdfRead)}
    if ids:
        row = await one(
            db,
            """
            SELECT count(*) AS n FROM kontur.documents WHERE plan_id=%s AND id=ANY(%s::uuid[])
        """,
            (plan_id, list(ids)),
        )
        if row["n"] != len(ids):
            raise DomainError("DOCUMENT_NOT_FOUND", "Неизвестный документ.")


async def insert_revision(db, plan: Revision):
    await db.execute(
        """
        INSERT INTO kontur.revisions(plan_id, version, nodes) VALUES (%s, %s, %s)
    """,
        (plan.plan_id, plan.version, Jsonb([asdict(n) for n in plan.graph.nodes])),
    )


async def read_run(db, run_id: str) -> Run:
    # One statement gives the HTTP reader a consistent snapshot during parallel updates.
    row = await one(
        db,
        """
        SELECT r.id AS run_id, r.plan_id, r.version, r.trace_id, r.status, r.peak_parallel,
               r.result, r.error_code, p.goal, p.mode, p.planning_trace_id, p.research, v.nodes,
               (SELECT jsonb_object_agg(node_id, to_jsonb(s) - 'run_id')
                FROM kontur.steps s WHERE s.run_id = r.id) AS steps
        FROM kontur.runs r
        JOIN kontur.plans p ON p.id=r.plan_id
        JOIN kontur.revisions v ON (v.plan_id,v.version)=(r.plan_id,r.version)
        WHERE r.id=%s
    """,
        (run_id,),
    )
    plan = revision(row)
    if set(row["steps"] or {}) != {node.id for node in plan.graph.nodes}:
        raise RuntimeError("Run does not match revision")
    steps = []
    for node in plan.graph.nodes:
        item = row["steps"][node.id]
        if item["report"] is not None:
            item["report"] = decode_report(item["report"])
        steps.append(Step(**item))
    return Run(
        run_id,
        plan,
        str(row["trace_id"]),
        row["status"],
        tuple(steps),
        row["peak_parallel"],
        row["result"],
        row["error_code"],
    )


def root_context(run: Run) -> Context:
    return Context(
        run.trace_id,
        str(uuid5(UUID(run.trace_id), "run")),
        plan_id=run.snapshot.plan_id,
        run_id=run.id,
    )


async def write_event(db, ctx: Context, name: str, **fields):
    """The caller already holds the run lock. Only lifecycle metadata belongs here."""
    level = "ERROR" if name.endswith(".failed") else "INFO"
    if name == "agent.skipped":
        level = "WARN"
    await db.execute(
        """
        INSERT INTO kontur.events(trace_id, span_id, parent_span_id, plan_id, run_id,
                                  node_id, attempt, name, level, fields)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    """,
        (
            ctx.trace_id,
            ctx.span_id,
            ctx.parent_span_id,
            ctx.plan_id,
            ctx.run_id,
            ctx.node_id,
            ctx.attempt,
            name,
            level,
            Jsonb(fields),
        ),
    )


class PostgresStore:
    def __init__(self, database_url: str, event_writer=write_event):
        self.database_url = database_url
        self.write_event = event_writer

    @asynccontextmanager
    async def connection(self, *, autocommit=False):
        try:
            async with await psycopg.AsyncConnection.connect(
                self.database_url, row_factory=dict_row, autocommit=autocommit, connect_timeout=5
            ) as db:
                yield db
        except psycopg.Error:
            raise StorageUnavailable("PostgreSQL operation failed") from None

    @asynccontextmanager
    async def dispatcher_lock(self):
        async with self.connection(autocommit=True) as db:
            row = await one(db, "SELECT pg_try_advisory_lock(761204) AS acquired")
            if not row["acquired"]:
                raise RuntimeError("Dispatcher already running")

            async def check_lock():
                try:
                    await db.execute("SELECT 1")
                except psycopg.Error:
                    raise StorageUnavailable("Dispatcher lock lost") from None

            yield check_lock

    async def migrate(self):
        from pathlib import Path

        migrations = Path(__file__).with_name("migrations")
        async with self.connection(autocommit=True) as db:
            row = await one(db, "SELECT to_regclass('kontur.plans') AS existing")
            if row["existing"] is None:
                await db.execute((migrations / "001_init.sql").read_text(encoding="utf-8"))
            await db.execute((migrations / "002_research.sql").read_text(encoding="utf-8"))
            await db.execute((migrations / "003_run_controls.sql").read_text(encoding="utf-8"))

    async def create(
        self,
        graph: Graph,
        mode: Mode,
        planning_trace_id: str,
        *,
        request=None,
        target_report_chars=None,
        excluded_sources=(),
    ) -> Revision:
        plan = Revision(
            str(uuid4()),
            1,
            graph,
            mode,
            planning_trace_id,
            None,
            request,
            target_report_chars,
            excluded_sources,
        )
        metadata = (
            {
                "request": asdict(request),
                "target_report_chars": target_report_chars,
                "excluded_sources": list(excluded_sources),
            }
            if request
            else None
        )
        async with self.connection() as db:
            await db.execute(
                """
                INSERT INTO kontur.plans(id, goal, mode, planning_trace_id, research) VALUES (%s,%s,%s,%s,%s)
            """,
                (plan.plan_id, graph.goal, mode, planning_trace_id, Jsonb(metadata)),
            )
            await check_documents(db, plan.plan_id, graph)
            await insert_revision(db, plan)
        return plan

    async def current(self, plan_id: str) -> Revision:
        async with self.connection() as db:
            return await current(db, plan_id)

    async def list_plans(self, before: str | None, limit: int) -> list[Revision]:
        async with self.connection() as db:
            if before is not None:
                await one(db, "SELECT id FROM kontur.plans WHERE id=%s", (before,))
            rows = await db.execute(
                """
                SELECT p.id AS plan_id, p.goal, p.mode, p.planning_trace_id, p.research,
                       v.version, v.nodes, r.id AS run_id
                FROM kontur.plans p
                JOIN kontur.revisions v ON (v.plan_id,v.version) = (p.id,p.current_version)
                LEFT JOIN kontur.runs r ON r.id = (
                    SELECT id FROM kontur.runs WHERE plan_id=p.id AND version=v.version
                    ORDER BY approved_at DESC,id DESC LIMIT 1
                )
                WHERE %s::uuid IS NULL OR (p.created_at,p.id) <
                    (SELECT created_at,id FROM kontur.plans WHERE id=%s)
                ORDER BY p.created_at DESC, p.id DESC LIMIT %s
                """,
                (before, before, limit),
            )
            return [revision(row) for row in await rows.fetchall()]

    async def list_revisions(self, plan_id: str, before: int | None, limit: int) -> list[Revision]:
        async with self.connection() as db:
            await one(db, "SELECT id FROM kontur.plans WHERE id=%s", (plan_id,))
            rows = await db.execute(
                """
                SELECT p.id AS plan_id, p.goal, p.mode, p.planning_trace_id, p.research,
                       v.version, v.nodes, r.id AS run_id
                FROM kontur.plans p JOIN kontur.revisions v ON v.plan_id = p.id
                LEFT JOIN kontur.runs r ON r.id = (
                    SELECT id FROM kontur.runs WHERE plan_id=p.id AND version=v.version
                    ORDER BY approved_at DESC,id DESC LIMIT 1
                )
                WHERE p.id=%s AND (%s::integer IS NULL OR v.version < %s)
                ORDER BY v.version DESC LIMIT %s
                """,
                (plan_id, before, before, limit),
            )
            return [revision(row) for row in await rows.fetchall()]

    async def get_revision(self, plan_id: str, version: int) -> Revision:
        async with self.connection() as db:
            row = await one(
                db,
                """
                SELECT p.id AS plan_id, p.goal, p.mode, p.planning_trace_id, p.research,
                       v.version, v.nodes, r.id AS run_id
                FROM kontur.plans p JOIN kontur.revisions v ON v.plan_id = p.id
                LEFT JOIN kontur.runs r ON r.id = (
                    SELECT id FROM kontur.runs WHERE plan_id=p.id AND version=v.version
                    ORDER BY approved_at DESC,id DESC LIMIT 1
                )
                WHERE p.id=%s AND v.version=%s
                """,
                (plan_id, version),
            )
            return revision(row)

    async def revise(self, plan_id: str, expected: int, graph: Graph) -> Revision:
        async with self.connection() as db:
            plan = await lock_plan(db, plan_id, expected)
            if graph.goal != plan.graph.goal:
                raise DomainError("INVALID_INPUT", "Цель неизменяема.")
            await check_documents(db, plan_id, graph)
            new = replace(plan, version=expected + 1, graph=graph)
            await insert_revision(db, new)
            await db.execute(
                "UPDATE kontur.plans SET current_version=%s WHERE id=%s", (new.version, plan_id)
            )
            return new

    async def attach(self, plan_id: str, content: bytes) -> Document:
        if len(content) > 8 * 1024 * 1024:
            raise DomainError("PAYLOAD_TOO_LARGE", "Слишком большой файл.")
        if not content.startswith(b"%PDF-"):
            raise DomainError("UNSUPPORTED_MEDIA", "Неверная сигнатура PDF.")
        digest = sha256(content).hexdigest()
        async with self.connection() as db:
            await lock_plan(db, plan_id)
            cursor = await db.execute(
                "SELECT id,sha256 FROM kontur.documents WHERE plan_id=%s", (plan_id,)
            )
            documents = await cursor.fetchall()
            for item in documents:
                if item["sha256"] == digest:
                    return Document(str(item["id"]), digest, len(content))
            if len(documents) >= 3:
                raise DomainError("INVALID_INPUT", "Допускается до трёх документов.")
            doc = Document(str(uuid4()), digest, len(content))
            await db.execute(
                """
                INSERT INTO kontur.documents(id,plan_id,sha256,content) VALUES (%s,%s,%s,%s)
            """,
                (doc.document_id, plan_id, digest, content),
            )
            return doc

    async def document(self, plan_id: str, document_id: str) -> tuple[Document, bytes]:
        async with self.connection() as db:
            cursor = await db.execute(
                """
                SELECT sha256,content FROM kontur.documents WHERE plan_id=%s AND id=%s
            """,
                (plan_id, document_id),
            )
            row = await cursor.fetchone()
            if row is None:
                raise DomainError("DOCUMENT_NOT_FOUND", "Неизвестный документ.")
            return Document(document_id, row["sha256"], len(row["content"])), row["content"]

    async def approve(self, plan_id: str, expected: int, actor: str, trace_id: str) -> Run:
        async with self.connection() as db:
            plan = await lock_plan(db, plan_id, expected, approving=True)
            if plan.run_id:
                return await read_run(db, plan.run_id)
            await check_documents(db, plan_id, plan.graph)
            return await self._new_run(db, plan, actor, trace_id)

    async def _new_run(self, db, plan, actor, trace_id):
        run_id = str(uuid4())
        await db.execute(
            """INSERT INTO kontur.runs(id,plan_id,version,approved_by,trace_id)
               VALUES (%s,%s,%s,%s,%s)""",
            (run_id, plan.plan_id, plan.version, actor, trace_id),
        )
        await db.execute(
            """INSERT INTO kontur.steps(run_id,node_id)
               SELECT %s, node->>'id' FROM kontur.revisions, jsonb_array_elements(nodes) AS node
               WHERE plan_id=%s AND version=%s""",
            (run_id, plan.plan_id, plan.version),
        )
        run = await read_run(db, run_id)
        await self.write_event(db, root_context(run), "run.approved", version=plan.version)
        return run

    async def get_parallel(self, default: int) -> int:
        async with self.connection() as db:
            cursor = await db.execute(
                "SELECT value FROM kontur.runtime_settings WHERE key='max_parallel'"
            )
            row = await cursor.fetchone()
            return row["value"] if row else default

    async def set_parallel(self, limit: int) -> int:
        async with self.connection() as db:
            await db.execute(
                """INSERT INTO kontur.runtime_settings(key,value) VALUES ('max_parallel',%s)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (limit,),
            )
        return limit

    async def pause(self, run_id: str) -> Run:
        async with self.connection() as db:
            await one(db, "SELECT id FROM kontur.runs WHERE id=%s FOR UPDATE", (run_id,))
            run = await read_run(db, run_id)
            if run.status in {"PAUSED", "PAUSING"}:
                return run
            if run.status not in {"QUEUED", "RUNNING"}:
                raise DomainError("RUN_STATE_CONFLICT", "Запуск уже завершён.")
            status = "PAUSED" if run.status == "QUEUED" else "PAUSING"
            await db.execute("UPDATE kontur.runs SET status=%s WHERE id=%s", (status, run_id))
            await self.write_event(db, root_context(run), "run.pause_requested")
            return replace(run, status=status)

    async def mark_paused(self, run_id: str) -> Run:
        async with self.connection() as db:
            await one(db, "SELECT id FROM kontur.runs WHERE id=%s FOR UPDATE", (run_id,))
            run = await read_run(db, run_id)
            if run.status != "PAUSING" or any(s.status == "RUNNING" for s in run.steps):
                raise RuntimeError("Run has not drained for pause")
            await db.execute("UPDATE kontur.runs SET status='PAUSED' WHERE id=%s", (run_id,))
            await self.write_event(db, root_context(run), "run.paused")
            return replace(run, status="PAUSED")

    async def resume(self, run_id: str) -> Run:
        async with self.connection() as db:
            await one(db, "SELECT id FROM kontur.runs WHERE id=%s FOR UPDATE", (run_id,))
            run = await read_run(db, run_id)
            if run.status in {"QUEUED", "RUNNING"}:
                return run
            if run.status != "PAUSED":
                raise DomainError("RUN_STATE_CONFLICT", "Дождитесь приостановки запуска.")
            await db.execute("UPDATE kontur.runs SET status='QUEUED' WHERE id=%s", (run_id,))
            await self.write_event(db, root_context(run), "run.resumed")
            return replace(run, status="QUEUED")

    async def restart(self, run_id: str, actor: str, trace_id: str) -> Run:
        async with self.connection() as db:
            original = await read_run(db, run_id)
            plan = await lock_plan(db, original.snapshot.plan_id, approving=True)
            if plan.run_id != run_id:
                return await read_run(db, plan.run_id)
            await one(db, "SELECT id FROM kontur.runs WHERE id=%s FOR UPDATE", (run_id,))
            original = await read_run(db, run_id)
            if original.status not in {"PAUSED", "SUCCEEDED", "FAILED", "CANCELLED"}:
                raise DomainError("RUN_STATE_CONFLICT", "Сначала приостановите запуск.")
            if original.status == "PAUSED":
                await db.execute(
                    """UPDATE kontur.runs SET status='CANCELLED',finished_at=clock_timestamp()
                       WHERE id=%s""", (run_id,),
                )
                await self.write_event(db, root_context(original), "run.cancelled")
            return await self._new_run(db, plan, actor, trace_id)

    async def claim(self) -> Run | None:
        async with self.connection() as db:
            cursor = await db.execute("""
                WITH picked AS (
                    SELECT id FROM kontur.runs WHERE status='QUEUED'
                    ORDER BY approved_at,id FOR UPDATE SKIP LOCKED LIMIT 1
                )
                UPDATE kontur.runs r SET status='RUNNING',
                    started_at=COALESCE(started_at,clock_timestamp())
                FROM picked WHERE r.id=picked.id RETURNING r.id
            """)
            row = await cursor.fetchone()
            if row is None:
                return None
            run = await read_run(db, str(row["id"]))
            await self.write_event(db, root_context(run), "run.started")
            return run

    async def read(self, run_id: str) -> Run:
        async with self.connection() as db:
            return await read_run(db, run_id)

    async def events(self, run_id: str, after: int, limit: int) -> list[dict]:
        async with self.connection() as db:
            await one(db, "SELECT id FROM kontur.runs WHERE id=%s", (run_id,))
            cursor = await db.execute(
                """
                SELECT seq, to_char(at AT TIME ZONE 'UTC','YYYY-MM-DD"T"HH24:MI:SS.US"Z"') AS at,
                       trace_id::text, span_id::text, parent_span_id::text, plan_id::text,
                       run_id::text, node_id, attempt, name, level, fields
                FROM kontur.events WHERE run_id=%s AND seq>%s ORDER BY seq LIMIT %s
            """,
                (run_id, after, limit),
            )
            return await cursor.fetchall()

    async def record(self, run_id: str, step: Step, ctx: Context) -> None:
        async with self.connection() as db:
            row = await one(
                db,
                """
                SELECT status,plan_id,trace_id FROM kontur.runs WHERE id=%s FOR UPDATE
            """,
                (run_id,),
            )
            if (
                row["status"] not in {"RUNNING", "PAUSING"}
                or ctx.run_id != run_id
                or ctx.node_id != step.node_id
                or ctx.trace_id != str(row["trace_id"])
                or ctx.plan_id != str(row["plan_id"])
            ):
                raise RuntimeError("Step context does not match active run")
            await self._transition(db, step, ctx)

    async def _transition(self, db, step: Step, ctx: Context) -> None:
        previous, event = {
            "RUNNING": ("PENDING", "agent.started"),
            "SKIPPED": ("PENDING", "agent.skipped"),
            "SUCCEEDED": ("RUNNING", "agent.finished"),
            "FAILED": ("RUNNING", "agent.failed"),
        }[step.status]
        report = Jsonb(asdict(step.report)) if step.report else None
        cursor = await db.execute(
            """
            UPDATE kontur.steps
            SET status=%s, started_ms=COALESCE(started_ms,%s), finished_ms=%s,
                report=%s, error_code=%s
            WHERE run_id=%s AND node_id=%s AND status=%s
            RETURNING started_ms,finished_ms
        """,
            (
                step.status,
                step.started_ms,
                step.finished_ms,
                report,
                step.error_code,
                ctx.run_id,
                step.node_id,
                previous,
            ),
        )
        row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("Unexpected step transition")
        if step.status == "RUNNING":
            await db.execute(
                """
                UPDATE kontur.runs r SET peak_parallel=GREATEST(peak_parallel, (
                    SELECT count(*) FROM kontur.steps WHERE run_id=r.id AND status='RUNNING'
                )) WHERE id=%s
            """,
                (ctx.run_id,),
            )
        fields = {}
        if step.error_code:
            fields["error_code"] = step.error_code
        if row["finished_ms"] is not None:
            fields["duration_ms"] = row["finished_ms"] - row["started_ms"]
        await self.write_event(db, ctx, event, **fields)

    async def finish(self, run_id: str, report: Report | None, error_code: str | None) -> Run:
        async with self.connection() as db:
            await one(db, "SELECT id FROM kontur.runs WHERE id=%s FOR UPDATE", (run_id,))
            run = await read_run(db, run_id)
            if final_report(run) != report or (report is None) != (error_code is not None):
                raise RuntimeError("Final report does not match recorded steps")
            return await self._close(db, run, report, error_code)

    async def _close(self, db, run, report, error_code):
        status = "SUCCEEDED" if report else "FAILED"
        result = report.text if report else None
        row = await one(
            db,
            """
            UPDATE kontur.runs
            SET status=%s, finished_at=clock_timestamp(), result=%s, error_code=%s
            WHERE id=%s AND status IN ('RUNNING','PAUSING')
            RETURNING GREATEST(0,extract(epoch FROM finished_at-started_at)*1000)::bigint AS ms
        """,
            (status, result, error_code, run.id),
        )
        fields = {"duration_ms": row["ms"]}
        if error_code:
            fields["error_code"] = error_code
        await self.write_event(
            db, root_context(run), "run.finished" if report else "run.failed", **fields
        )
        return replace(run, status=status, result=result, error_code=error_code)

    async def recover(self) -> int:
        async with self.connection() as db:
            # A requested pause survives a server restart. In-flight work is retried on resume;
            # already committed reports remain untouched.
            cursor = await db.execute(
                "SELECT id FROM kontur.runs WHERE status='PAUSING' ORDER BY id FOR UPDATE"
            )
            for row in await cursor.fetchall():
                await db.execute(
                    """UPDATE kontur.steps SET status='PENDING', started_ms=NULL,
                       finished_ms=NULL, report=NULL, error_code=NULL
                       WHERE run_id=%s AND status='RUNNING'""", (row["id"],),
                )
                await db.execute("UPDATE kontur.runs SET status='PAUSED' WHERE id=%s", (row["id"],))
                paused = await read_run(db, str(row["id"]))
                await self.write_event(db, root_context(paused), "run.paused", recovered=True)
            cursor = await db.execute("""
                SELECT id, GREATEST(0,extract(epoch FROM clock_timestamp()-started_at)*1000)::bigint AS ms
                FROM kontur.runs WHERE status='RUNNING' ORDER BY id FOR UPDATE
            """)
            rows = await cursor.fetchall()
            for row in rows:
                run = await read_run(db, str(row["id"]))
                root = root_context(run)
                for step in run.steps:
                    if step.status not in {"PENDING", "RUNNING"}:
                        continue
                    if step.status == "RUNNING":
                        start = await one(
                            db,
                            """
                            SELECT span_id FROM kontur.events
                            WHERE run_id=%s AND node_id=%s AND name='agent.started'
                            ORDER BY seq DESC LIMIT 1
                        """,
                            (run.id, step.node_id),
                        )
                        span_id = str(start["span_id"])
                        interrupted = replace(
                            step,
                            status="FAILED",
                            error_code="INTERRUPTED",
                            finished_ms=max(step.started_ms, row["ms"]),
                        )
                    else:
                        span_id = str(uuid4())
                        interrupted = replace(step, status="SKIPPED", error_code="INTERRUPTED")
                    ctx = replace(
                        root, span_id=span_id, parent_span_id=root.span_id, node_id=step.node_id
                    )
                    await self._transition(db, interrupted, ctx)
                run = await read_run(db, run.id)
                report = final_report(run)
                await self._close(db, run, report, None if report else "INTERRUPTED")
            return len(rows)


def final_report(run: Run) -> Report | None:
    if run.status not in {"RUNNING", "PAUSING"} or any(
        s.status in {"PENDING", "RUNNING"} for s in run.steps
    ):
        raise RuntimeError("Run is not ready to finish")
    if any(s.status != "SUCCEEDED" for s in run.steps):
        return None
    parents = {parent for node in run.snapshot.graph.nodes for parent in node.depends_on}
    (sink,) = (step for step in run.steps if step.node_id not in parents)
    return sink.report
