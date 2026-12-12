import json
from dataclasses import asdict
from pathlib import Path
from uuid import UUID

from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from jsonschema import Draft202012Validator, FormatChecker
from starlette.exceptions import HTTPException

from kontur.application.plans import PlanService
from kontur.application.runs import RunService
from kontur.application.views import plan_view, run_view
from kontur.contracts.codec import decode_node
from kontur.contracts.ports import DomainError

ROOT = Path(__file__).resolve().parents[2]
PDF_LIMIT = 8 * 1024 * 1024

# Only these messages can cross the HTTP boundary.
ERRORS = {
    "NOT_FOUND": (404, "План или запуск не найден."),
    "DOCUMENT_NOT_FOUND": (404, "Вложение не найдено."),
    "VERSION_CONFLICT": (409, "Версия плана изменилась."),
    "ALREADY_APPROVED": (409, "План уже утверждён."),
    "MODE_CHANGED": (409, "Режим изменился. Создайте новый план."),
    "PAYLOAD_TOO_LARGE": (413, "Превышен размер запроса."),
    "UNSUPPORTED_MEDIA": (415, "Неподдерживаемый тип содержимого."),
    "INVALID_INPUT": (422, "Проверьте поле запроса."),
    "INVALID_GRAPH": (422, "Проверьте структуру графа."),
    "PARALLEL_REQUIRED": (422, "Нужны две независимые исследовательские ветви."),
    "SINK_SEARCH": (422, "Уберите вызовы инструментов у итогового узла."),
    "PLANNER_INVALID": (502, "Планировщик вернул некорректный план."),
    "PROVIDER_ERROR": (502, "Ошибка провайдера модели."),
    "PLANNER_TIMEOUT": (504, "Истекло время планирования."),
    "TOOLS_UNAVAILABLE": (503, "Каталог инструментов недоступен."),
    "STORAGE_UNAVAILABLE": (503, "Хранилище недоступно."),
    "INTERNAL": (500, "Внутренняя ошибка."),
}


def error_response(code: str, path=None, trace_id=None):
    if code not in ERRORS:
        code = "INTERNAL"
    status, message = ERRORS[code]
    return JSONResponse({"code": code, "message": message, "path": path, "trace_id": trace_id}, status)


def identifier(value: str, field: str) -> str:
    try:
        if str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise DomainError("INVALID_INPUT", "Invalid UUID", "/" + field)


async def read_body(request: Request, media: str, limit: int) -> bytes:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != media:
        raise DomainError("UNSUPPORTED_MEDIA", "Unexpected content type")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise DomainError("PAYLOAD_TOO_LARGE", "Body exceeds limit")
        body.extend(chunk)
    return bytes(body)


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def create_app(plans: PlanService, runs: RunService, max_parallel: int, *, lifespan=None) -> FastAPI:
    spec = json.loads((ROOT / "docs/contracts/openapi.json").read_text(encoding="utf-8"))
    app = FastAPI(lifespan=lifespan)
    app.openapi = lambda: spec
    validators = {
        name: Draft202012Validator({"components": spec["components"], "$ref": "#/components/schemas/" + name},
                                   format_checker=FormatChecker())
        for name in ("Goal", "Edit", "Revision")
    }

    async def payload(request, name):
        raw = await read_body(request, "application/json", 128 * 1024)
        try:
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
        except (ValueError, RecursionError):
            raise DomainError("INVALID_INPUT", "Invalid JSON") from None
        problem = next(validators[name].iter_errors(data), None)
        if problem:
            path = "/" + "/".join(map(str, problem.absolute_path))
            raise DomainError("INVALID_INPUT", "Invalid request", path)
        if "version" in data and type(data["version"]) is not int:
            raise DomainError("INVALID_INPUT", "Integer required", "/version")
        for i, node in enumerate(data.get("nodes", [])):
            for j, call in enumerate(node["calls"]):
                if call["tool"] == "pdf.read":
                    identifier(call["document_id"], f"nodes/{i}/calls/{j}/document_id")
                    if any(type(page) is not int for page in call["pages"]):
                        raise DomainError("INVALID_INPUT", "Integer required", f"/nodes/{i}/calls/{j}/pages")
        return data

    @app.exception_handler(DomainError)
    async def domain_error(request, exc):
        return error_response(exc.code, exc.path, getattr(exc, "trace_id", None))

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request, exc):
        return error_response("INVALID_INPUT")

    @app.exception_handler(HTTPException)
    async def routing_error(request, exc):
        if exc.status_code == 404:
            return error_response("NOT_FOUND")
        return JSONResponse({"code": "INVALID_INPUT", "message": "Недопустимый запрос.",
                             "path": None, "trace_id": None}, exc.status_code)

    @app.exception_handler(Exception)
    async def unexpected(request, exc):
        return error_response("INTERNAL")

    def view(revision):
        return plan_view(revision, plans.engine.check(revision.graph, for_run=False))

    @app.get("/api/config")
    async def config():
        tools = await plans.tools.available()
        return {"mode": plans.mode, "max_parallel": max_parallel,
                "tools": [name for name in tools if plans.mode == "live" or name != "pdf.read"]}

    @app.post("/api/plans", status_code=201)
    async def create(request: Request):
        data = await payload(request, "Goal")
        return view(await plans.create(data["goal"]))

    @app.get("/api/plans/{plan_id}")
    async def current(plan_id: str):
        return view(await plans.store.current(identifier(plan_id, "plan_id")))

    @app.put("/api/plans/{plan_id}")
    async def edit(plan_id: str, request: Request):
        plan_id = identifier(plan_id, "plan_id")
        data = await payload(request, "Edit")
        nodes = tuple(decode_node(node) for node in data["nodes"])
        return view(await plans.edit(plan_id, data["version"], nodes))

    @app.post("/api/plans/{plan_id}/documents", status_code=201)
    async def attach(plan_id: str, request: Request):
        plan_id = identifier(plan_id, "plan_id")
        content = await read_body(request, "application/pdf", PDF_LIMIT)
        if not content.startswith(b"%PDF-"):
            raise DomainError("UNSUPPORTED_MEDIA", "Invalid PDF signature")
        return asdict(await plans.store.attach(plan_id, content))

    @app.post("/api/plans/{plan_id}/approve-and-run", status_code=202)
    async def approve(plan_id: str, request: Request):
        plan_id = identifier(plan_id, "plan_id")
        data = await payload(request, "Revision")
        return run_view(await runs.approve(plan_id, data["version"]))

    @app.get("/api/runs/{run_id}")
    async def read_run(run_id: str):
        return run_view(await runs.store.read(identifier(run_id, "run_id")))

    @app.get("/api/runs/{run_id}/events")
    async def events(run_id: str, after: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200)):
        rows = await runs.store.events(identifier(run_id, "run_id"), after, limit + 1)
        page = rows[:limit]
        return {"events": page, "next_after": page[-1]["seq"] if page else after, "has_more": len(rows) > limit}

    if (ROOT / "web").is_dir():
        app.mount("/", StaticFiles(directory=ROOT / "web", html=True))

    return app
