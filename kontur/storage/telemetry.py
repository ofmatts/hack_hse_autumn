"""Журнал событий и трассировка в PostgreSQL.

Состав:

* ``record_event`` — запись одного события через уже открытое соединение, для
  ``Store.record`` и других методов Store внутри их транзакции;
* ``read_events_page`` — чтение страницы событий запуска по ``seq``;
* ``PgTracer`` — реализация порта ``Tracer`` с автономными короткими транзакциями;
* ``TraceContextFilter`` — ``logging.Filter`` с идентификаторами текущего span.

Порядок блокировок запуска: runs → steps → events (docs/03-postgresql.md). Любая
запись события запуска сначала берёт ``SELECT ... FOR UPDATE`` строки runs и
только потом получает ``seq``. Строки steps этот модуль не блокирует. Внутри
транзакции Store использовать ``record_event`` с её соединением, а не ``PgTracer``:
второе соединение ждало бы блокировку, которую держит сама транзакция.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Final, Literal

import psycopg
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb

from kontur.contracts.ports import Context, DomainError, Scalar
from kontur.storage.redaction import Redactor, error_code_of

Level = Literal["INFO", "WARN", "ERROR"]

STORAGE_UNAVAILABLE: Final = "STORAGE_UNAVAILABLE"
MAX_LIMIT: Final = 200
MAX_ATTEMPT: Final = 32767  # предел smallint в kontur.events.attempt
DEFAULT_LOCK_TIMEOUT_MS: Final = 5000
# Для span с этими именами Tracer сам пишет пару name.started и name.finished|failed.
PAIRED_SPANS: Final = frozenset({"planning", "tool", "model"})

_EVENT_NAME_RE: Final = re.compile(r"[a-z][a-z0-9_.]{0,63}")
_NODE_ID_RE: Final = re.compile(r"[a-z][a-z0-9_]{0,31}")
_LEVELS: Final = frozenset({"INFO", "WARN", "ERROR"})

_LOG: Final = logging.getLogger("kontur.telemetry")
_CURRENT: ContextVar[Context | None] = ContextVar("kontur_trace_context", default=None)

_LOCK_RUN_SQL: Final = "SELECT 1 FROM kontur.runs WHERE id = %s::uuid FOR UPDATE"
_INSERT_SQL: Final = """
INSERT INTO kontur.events
    (trace_id, span_id, parent_span_id, plan_id, run_id, node_id, attempt, name, level, fields)
VALUES (%s::uuid, %s::uuid, %s::uuid, %s::uuid, %s::uuid, %s, %s, %s, %s, %s)
RETURNING seq
"""
_PAGE_SQL: Final = """
SELECT r.id, e.seq, e.at, e.trace_id, e.span_id, e.parent_span_id, e.plan_id, e.run_id,
       e.node_id, e.attempt, e.name, e.level, e.fields
FROM kontur.runs AS r
LEFT JOIN kontur.events AS e ON e.run_id = r.id AND e.seq > %s
WHERE r.id = %s::uuid
ORDER BY e.seq
LIMIT %s
"""


class TelemetryError(DomainError):
    """Событие не записано или не прочитано. Текст драйвера в сообщение не попадает."""

    def __init__(self, code: str = STORAGE_UNAVAILABLE, message: str = "Event log unavailable"):
        super().__init__(code, message)


def level_for(name: str) -> Level:
    """Уровень по имени: сбои и ошибки проверки — ERROR, пропуск — WARN, остальное — INFO."""
    if name.endswith(".failed"):
        return "ERROR"
    if name == "agent.skipped":
        return "WARN"
    return "INFO"


def current_context() -> Context | None:
    """Контекст span, открытого в текущей задаче asyncio. Только для logging, не для связи."""
    return _CURRENT.get()


class TraceContextFilter(logging.Filter):
    """Фильтр logging: добавляет в запись trace_id, span_id, run_id и node_id текущего span."""

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = _CURRENT.get()
        record.trace_id = ctx.trace_id if ctx else "-"
        record.span_id = ctx.span_id if ctx else "-"
        record.run_id = (ctx.run_id or "-") if ctx else "-"
        record.node_id = (ctx.node_id or "-") if ctx else "-"
        return True


def _canonical_uuid(value: object, label: str) -> str:
    if not isinstance(value, str):
        raise DomainError("INVALID_INPUT", f"{label} must be a UUID string", label)
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise DomainError("INVALID_INPUT", f"{label} must be a UUID string", label) from None


def _optional_uuid(value: object, label: str) -> str | None:
    return None if value is None else _canonical_uuid(value, label)


def validate_event_name(name: str) -> str:
    """Имя события по CHECK из DDL: строчные буквы, цифры, «_» и «.», до 64 символов."""
    if not isinstance(name, str) or not _EVENT_NAME_RE.fullmatch(name):
        raise DomainError("INVALID_INPUT", "Invalid event name", "name")
    return name


def validate_context(ctx: Context) -> Context:
    """Проверяет связи идентификаторов до обращения к БД и возвращает нормализованный контекст."""
    trace_id = _canonical_uuid(ctx.trace_id, "trace_id")
    span_id = _canonical_uuid(ctx.span_id, "span_id")
    parent = _optional_uuid(ctx.parent_span_id, "parent_span_id")
    plan_id = _optional_uuid(ctx.plan_id, "plan_id")
    run_id = _optional_uuid(ctx.run_id, "run_id")
    if parent == span_id:
        raise DomainError("INVALID_INPUT", "A span cannot be its own parent", "parent_span_id")
    if run_id is not None and plan_id is None:
        raise DomainError("INVALID_INPUT", "run_id requires plan_id", "run_id")
    if ctx.node_id is not None:
        if run_id is None:
            raise DomainError("INVALID_INPUT", "node_id requires run_id", "node_id")
        if not isinstance(ctx.node_id, str) or not _NODE_ID_RE.fullmatch(ctx.node_id):
            raise DomainError("INVALID_INPUT", "Invalid node_id", "node_id")
    attempt = ctx.attempt
    if isinstance(attempt, bool) or not isinstance(attempt, int) or not 1 <= attempt <= MAX_ATTEMPT:
        raise DomainError("INVALID_INPUT", "attempt must be in 1..32767", "attempt")
    return replace(
        ctx, trace_id=trace_id, span_id=span_id, parent_span_id=parent,
        plan_id=plan_id, run_id=run_id,
    )  # fmt: skip


_DEFAULT_REDACTOR: list[Redactor] = []


def _default_redactor() -> Redactor:
    """Redactor с секретами из окружения для вызовов без явного redactor."""
    if not _DEFAULT_REDACTOR:
        _DEFAULT_REDACTOR.append(Redactor.from_env())
    return _DEFAULT_REDACTOR[0]


async def record_event(
    conn: psycopg.AsyncConnection[Any],
    ctx: Context,
    name: str,
    *,
    level: Level | None = None,
    redactor: Redactor | None = None,
    **fields: Scalar,
) -> int:
    """Добавляет событие через открытое соединение и возвращает его ``seq``.

    Не выполняет commit, rollback и BEGIN: запись входит в транзакцию вызывающего.
    Для события запуска первым действием берётся ``runs FOR UPDATE``. Строка steps
    не блокируется. Соединение в режиме autocommit без открытой транзакции
    отклоняется для событий запуска: блокировка снялась бы сразу после SELECT.
    """
    ctx = validate_context(ctx)
    name = validate_event_name(name)
    level = level or level_for(name)
    if level not in _LEVELS:
        raise DomainError("INVALID_INPUT", "Invalid level", "level")
    clean = (redactor or _default_redactor()).sanitize_fields(fields)
    if (
        ctx.run_id is not None
        and conn.autocommit
        and conn.info.transaction_status == TransactionStatus.IDLE
    ):
        raise DomainError("INTERNAL", "record_event needs an open transaction for run events")
    try:
        if ctx.run_id is not None:
            cursor = await conn.execute(_LOCK_RUN_SQL, (ctx.run_id,))
            if await cursor.fetchone() is None:
                raise TelemetryError("NOT_FOUND", "Run not found")
        cursor = await conn.execute(
            _INSERT_SQL,
            (ctx.trace_id, ctx.span_id, ctx.parent_span_id, ctx.plan_id, ctx.run_id,
             ctx.node_id, ctx.attempt, name, level, Jsonb(clean)),
        )  # fmt: skip
        row = await cursor.fetchone()
    except psycopg.Error:
        raise TelemetryError from None
    if row is None:
        raise TelemetryError
    return int(row[0])


def _iso_utc(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _event_row(row: tuple[Any, ...]) -> dict[str, Any]:
    (_, seq, at, trace_id, span_id, parent, plan_id, run_id, node_id, attempt, name, level,
     fields) = row  # fmt: skip
    return {
        "at": _iso_utc(at),
        "trace_id": str(trace_id),
        "span_id": str(span_id),
        "parent_span_id": None if parent is None else str(parent),
        "plan_id": None if plan_id is None else str(plan_id),
        "run_id": None if run_id is None else str(run_id),
        "node_id": node_id,
        "attempt": attempt,
        "name": name,
        "level": level,
        "fields": fields,
        "seq": seq,
    }


async def read_events_page(
    conn: psycopg.AsyncConnection[Any], run_id: str, after: int = 0, limit: int = 100
) -> dict[str, Any]:
    """Страница событий запуска: ``{"events", "next_after", "has_more"}``.

    Один SELECT: LEFT JOIN с runs отличает пустую страницу от отсутствующего
    запуска (NOT_FOUND). ``limit + 1`` строк нужно, чтобы вычислить ``has_more``.
    Дубли и потери исключены порядком по ``seq`` и блокировкой runs при записи.
    """
    run = _canonical_uuid(run_id, "run_id")
    if isinstance(after, bool) or not isinstance(after, int) or after < 0:
        raise DomainError("INVALID_INPUT", "after must be a non-negative integer", "after")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise DomainError("INVALID_INPUT", "limit must be in 1..200", "limit")
    try:
        cursor = await conn.execute(_PAGE_SQL, (after, run, limit + 1))
        rows = await cursor.fetchall()
    except psycopg.Error:
        raise TelemetryError from None
    if not rows:
        raise DomainError("NOT_FOUND", "Run not found")
    rows = [row for row in rows if row[1] is not None]
    has_more = len(rows) > limit
    page = [_event_row(row) for row in rows[:limit]]
    return {
        "events": page,
        "next_after": page[-1]["seq"] if page else after,
        "has_more": has_more,
    }


ConnectionFactory = Callable[[], AbstractAsyncContextManager[psycopg.AsyncConnection[Any]]]


def dsn_connector(dsn: str) -> ConnectionFactory:
    """Фабрика коротких соединений по DSN. Для пула передайте свою фабрику."""

    @asynccontextmanager
    async def connect() -> AsyncIterator[psycopg.AsyncConnection[Any]]:
        try:
            conn = await psycopg.AsyncConnection.connect(dsn)
        except psycopg.Error:
            raise TelemetryError from None
        async with conn:
            yield conn

    return connect


class PgTracer:
    """Реализация порта ``Tracer``: каждое событие пишется своей короткой транзакцией.

    * ``span`` для ``planning``, ``tool`` и ``model`` пишет ``name.started`` и затем
      ``name.finished`` или ``name.failed``; для остальных имён (run, agent) только
      устанавливает контекст, жизненный цикл пишет Store.
    * Сбой записи начала span поднимает ``TelemetryError`` до тела. Сбой записи
      завершения не подменяет исключение тела: он уходит в консольный лог
      без текста драйвера.
    * Внутри транзакции Store использовать ``record_event`` с её соединением.
    """

    def __init__(
        self,
        connect: ConnectionFactory,
        redactor: Redactor | None = None,
        *,
        lock_timeout_ms: int = DEFAULT_LOCK_TIMEOUT_MS,
    ) -> None:
        self._connect = connect
        self._redactor = redactor or Redactor.from_env()
        self._lock_timeout_ms = int(lock_timeout_ms)
        self._extra: dict[str, dict[str, Scalar]] = {}

    def set_fields(self, ctx: Context, **fields: Scalar) -> None:
        """Добавляет поля в завершающее событие открытого парного span."""
        self._extra.setdefault(ctx.span_id, {}).update(fields)

    async def event(self, ctx: Context, name: str, **fields: Scalar) -> None:
        """Пишет одно событие в отдельной транзакции."""
        await self._write(ctx, name, None, fields)

    @asynccontextmanager
    async def span(  # noqa: PLR0913 — сигнатуру задаёт порт Tracer
        self,
        name: str,
        parent: Context | None,
        *,
        trace_id: str | None = None,
        plan_id: str | None = None,
        run_id: str | None = None,
        node_id: str | None = None,
        attempt: int = 1,
        fields: Mapping[str, Scalar] | None = None,
    ) -> AsyncIterator[Context]:
        """Открывает span и устанавливает контекст для logging.Filter."""
        validate_event_name(name)
        ctx = validate_context(
            Context(
                trace_id=trace_id or (parent.trace_id if parent else str(uuid.uuid4())),
                span_id=str(uuid.uuid4()),
                parent_span_id=parent.span_id if parent else None,
                plan_id=plan_id or (parent.plan_id if parent else None),
                run_id=run_id or (parent.run_id if parent else None),
                node_id=node_id or (parent.node_id if parent else None),
                attempt=attempt,
            )
        )
        paired = name in PAIRED_SPANS
        started = time.monotonic()
        if paired:
            await self._write(ctx, f"{name}.started", "INFO", dict(fields or {}))
        token = _CURRENT.set(ctx)
        try:
            yield ctx
        except BaseException as exc:
            if paired:
                await self._finish(ctx, f"{name}.failed", started, error_code_of(exc))
            raise
        else:
            if paired:
                await self._finish(ctx, f"{name}.finished", started, None)
        finally:
            self._extra.pop(ctx.span_id, None)
            try:
                _CURRENT.reset(token)
            except ValueError:  # span закрыт в другом контексте: прежнее значение не восстановить
                _CURRENT.set(None)

    async def _finish(self, ctx: Context, name: str, started: float, code: str | None) -> None:
        fields: dict[str, Scalar] = dict(self._extra.pop(ctx.span_id, {}))
        fields["duration_ms"] = max(0, round((time.monotonic() - started) * 1000))
        if code is not None:
            fields["error_code"] = code
        try:
            await asyncio.shield(self._write(ctx, name, None, fields))
        except DomainError as exc:
            _LOG.error("event %s not written: %s", name, exc.code)

    async def _write(
        self, ctx: Context, name: str, level: Level | None, fields: Mapping[str, Scalar]
    ) -> None:
        try:
            async with self._connect() as conn, conn.transaction():
                await conn.execute(
                    "SELECT set_config('lock_timeout', %s, true)", (str(self._lock_timeout_ms),)
                )
                await record_event(conn, ctx, name, level=level, redactor=self._redactor, **fields)
        except psycopg.Error:
            raise TelemetryError from None
