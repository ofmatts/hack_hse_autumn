import asyncio
import json
from dataclasses import asdict
from pathlib import Path
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from jsonschema import Draft202012Validator, FormatChecker

from kontur.application.plans import PlanService
from kontur.application.runs import RunService
from kontur.application.views import plan_view, run_view
from kontur.contracts.codec import decode_nodes
from kontur.contracts.ports import DomainError

from .errors import install_handlers

ROOT = Path(__file__).resolve().parents[2]


def invalid(path=None):
    return DomainError("INVALID_INPUT", "Проверьте поля запроса.", path)


def identifier(value: str) -> str:
    try:
        if str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise invalid()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result or (isinstance(value, str) and "\x00" in value):
            raise invalid()
        result[key] = value
    return result


def reject_number(value):
    raise invalid()


async def body(request: Request, media: str, limit: int) -> bytes:
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != media:
        raise DomainError("UNSUPPORTED_MEDIA", "Неверный тип данных.")
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > limit:
            raise DomainError("PAYLOAD_TOO_LARGE", "Превышен лимит.")
        data.extend(chunk)
    return bytes(data)


def create_app(plans: PlanService, runs: RunService, max_parallel: int) -> FastAPI:
    spec = json.loads((ROOT / "docs/contracts/openapi.json").read_text(encoding="utf-8"))
    app = FastAPI(docs_url=None, redoc_url=None)
    app.openapi = lambda: spec
    install_handlers(app)
    store = plans.store

    async def payload(request: Request, schema: str) -> dict:
        raw = await body(request, "application/json", 1024 * 1024)
        try:
            data = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=unique_object,
                parse_constant=reject_number,
                parse_float=reject_number,
            )
            json.dumps(data, ensure_ascii=False).encode("utf-8")
        except (ValueError, RecursionError):
            raise invalid() from None
        validator = Draft202012Validator(
            {"components": spec["components"], "$ref": f"#/components/schemas/{schema}"},
            format_checker=FormatChecker(),
        )
        problem = next(validator.iter_errors(data), None)
        if problem:
            path = "/" + "/".join(map(str, problem.absolute_path))
            raise invalid(path)
        return data

    def view(plan):
        return plan_view(plan, plans.engine.check(plan.graph, for_run=False))

    @app.get("/api/config")
    async def config():
        return {
            "mode": plans.mode,
            "max_parallel": runs.limiter.limit if runs.limiter is not None else max_parallel,
            "tools": await plans.tools.available(),
            "run_features": ["stream", "history"] + (
                ["pause", "resume", "restart", "parallelism"] if runs.limiter is not None else []
            ),
            **({"max_prompt_chars": 128_000, "max_report_chars": plans.max_report_chars}
               if plans.research else {}),
        }

    @app.patch("/api/config")
    async def configure(request: Request):
        data = await payload(request, "Parallelism")
        await runs.set_parallel(data["max_parallel"])
        return await config()

    def page_params(request: Request):
        query = request.query_params
        if set(query) - {"before", "limit"} or len(query.multi_items()) != len(query):
            raise invalid()
        limit = query.get("limit", "25")
        if not (limit.isascii() and limit.isdecimal() and len(limit) <= 3):
            raise invalid("/limit")
        limit = int(limit)
        if not 1 <= limit <= 100:
            raise invalid("/limit")
        return query.get("before"), limit

    def version_number(value):
        if not (value.isascii() and value.isdecimal() and len(value) <= 10):
            raise invalid("/version")
        version = int(value)
        if not 1 <= version <= 2**31 - 1:
            raise invalid("/version")
        return version

    @app.get("/api/plans")
    async def plans_page(request: Request):
        before, limit = page_params(request)
        page = await store.list_plans(identifier(before) if before is not None else None, limit + 1)
        return {
            "items": [view(plan) for plan in page[:limit]],
            "next_before": page[limit - 1].plan_id if len(page) > limit else None,
        }

    @app.get("/api/plans/{plan_id}/revisions")
    async def revisions_page(plan_id: str, request: Request):
        before, limit = page_params(request)
        page = await store.list_revisions(
            identifier(plan_id), version_number(before) if before is not None else None, limit + 1
        )
        return {
            "items": [view(plan) for plan in page[:limit]],
            "next_before": page[limit - 1].version if len(page) > limit else None,
        }

    @app.get("/api/plans/{plan_id}/revisions/{version}")
    async def get_revision(plan_id: str, version: str):
        return view(await store.get_revision(identifier(plan_id), version_number(version)))

    @app.post("/api/plans", status_code=201)
    async def create(request: Request):
        data = await payload(request, "Goal")
        return view(await plans.create(**data))

    @app.get("/api/plans/{plan_id}")
    async def current(plan_id: str):
        return view(await store.current(identifier(plan_id)))

    @app.put("/api/plans/{plan_id}")
    async def edit(plan_id: str, request: Request):
        data = await payload(request, "Edit")
        for node in data["nodes"]:
            for call in node["calls"]:
                if call["tool"] == "pdf.read":
                    identifier(call["document_id"])
        return view(
            await plans.edit(identifier(plan_id), data["version"], decode_nodes(data["nodes"]))
        )

    @app.post("/api/plans/{plan_id}/documents", status_code=201)
    async def attach(plan_id: str, request: Request):
        plan_id = identifier(plan_id)
        content = await body(request, "application/pdf", 8 * 1024 * 1024)
        if not content.startswith(b"%PDF-"):
            raise DomainError("UNSUPPORTED_MEDIA", "Неверная сигнатура PDF.")
        return asdict(await store.attach(plan_id, content))

    @app.post("/api/plans/{plan_id}/approve-and-run", status_code=202)
    async def approve(plan_id: str, request: Request):
        data = await payload(request, "Revision")
        return run_view(await runs.approve(identifier(plan_id), data["version"]))

    @app.get("/api/runs/{run_id}")
    async def read(run_id: str):
        return run_view(await store.read(identifier(run_id)))

    @app.post("/api/runs/{run_id}/pause", status_code=202)
    async def pause(run_id: str):
        return run_view(await runs.pause(identifier(run_id)))

    @app.post("/api/runs/{run_id}/resume", status_code=202)
    async def resume(run_id: str):
        return run_view(await runs.resume(identifier(run_id)))

    @app.post("/api/runs/{run_id}/restart", status_code=202)
    async def restart(run_id: str):
        return run_view(await runs.restart(identifier(run_id)))

    @app.get("/api/runs/{run_id}/events")
    async def events(run_id: str, request: Request):
        query = request.query_params
        if set(query) - {"after", "limit"} or len(query.multi_items()) != len(query):
            raise invalid()
        after, limit = query.get("after", "0"), query.get("limit", "100")
        if not all(x.isascii() and x.isdecimal() and len(x) <= 19 for x in (after, limit)):
            raise invalid()
        after, limit = int(after), int(limit)
        if not 1 <= limit <= 200 or after > 2**63 - 1:
            raise invalid()
        page = await store.events(identifier(run_id), after, limit + 1)
        items = page[:limit]
        return {
            "events": items,
            "next_after": items[-1]["seq"] if items else after,
            "has_more": len(page) > limit,
        }

    @app.get("/api/runs/{run_id}/stream")
    async def stream(run_id: str, request: Request):
        run_id = identifier(run_id)
        cursor = request.headers.get("last-event-id", "0")
        if not (cursor.isascii() and cursor.isdecimal() and len(cursor) <= 19):
            raise invalid()
        after = int(cursor)
        if after > 2**63 - 1:
            raise invalid()
        await store.read(run_id)

        async def frames():
            cursor = after
            for tick in range(60):
                if await request.is_disconnected():
                    return
                run = await store.read(run_id)
                events = await store.events(run_id, cursor, 100)
                terminal = run.status in ("SUCCEEDED", "FAILED", "CANCELLED")
                if events or tick == 0 or terminal:
                    if events:
                        cursor = events[-1]["seq"]
                    yield f"id: {cursor}\nevent: run\ndata: {{}}\n\n"
                elif tick % 10 == 0:
                    yield ": keepalive\n\n"
                if terminal:
                    return
                await asyncio.sleep(1)

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    web = ROOT / "web"
    if web.is_dir():
        app.mount("/", StaticFiles(directory=web, html=True))
    return app
