import re

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from kontur.contracts.errors import StorageUnavailable
from kontur.contracts.ports import DomainError

ERRORS = {
    "NOT_FOUND": (404, "Объект не найден."),
    "DOCUMENT_NOT_FOUND": (404, "Документ не найден в этом плане."),
    "VERSION_CONFLICT": (409, "Версия плана изменилась."),
    "ALREADY_APPROVED": (409, "План уже утверждён."),
    "MODE_CHANGED": (409, "Режим изменился. Создайте новый план."),
    "RUN_STATE_CONFLICT": (
        409, "Действие недоступно в этом состоянии. Обновите состояние запуска."
    ),
    "PAYLOAD_TOO_LARGE": (413, "Превышен допустимый размер данных."),
    "UNSUPPORTED_MEDIA": (415, "Неподдерживаемый тип содержимого."),
    "INVALID_INPUT": (422, "Проверьте поля запроса."),
    "INVALID_GRAPH": (422, "Проверьте узлы и связи графа."),
    "PARALLEL_REQUIRED": (422, "Нужны две независимые ветви исследования."),
    "SINK_SEARCH": (422, "У итогового узла не должно быть вызовов."),
    "PLANNER_INVALID": (502, "Планировщик вернул некорректный план."),
    "PLANNER_TIMEOUT": (504, "Планировщик не успел ответить."),
    "PROVIDER_ERROR": (502, "Ошибка провайдера модели."),
    "TOOLS_UNAVAILABLE": (503, "Каталог инструментов недоступен."),
    "STORAGE_UNAVAILABLE": (503, "Хранилище недоступно."),
    "INTERNAL": (500, "Внутренняя ошибка."),
}


def error(code: str, path=None, trace_id=None):
    if code not in ERRORS:
        code = "INTERNAL"
    status, message = ERRORS[code]
    if path and not re.fullmatch(
        r"(?:/(?:nodes|version|goal|id|role|instruction|depends_on|calls|query|tool|"
        r"document_id|pages|plan_id|run_id|after|limit|characteristics|system_prompt|"
        r"max_report_chars|max_parallel|target_report_chars|excluded_sources|[0-9]{1,5})){1,10}",
        path,
    ):
        path = None
    return JSONResponse(
        {"code": code, "message": message, "path": path, "trace_id": trace_id},
        status_code=status,
    )


def install_handlers(app):
    @app.exception_handler(DomainError)
    async def domain_error(request: Request, exc: DomainError):
        return error(exc.code, exc.path, getattr(exc, "trace_id", None))

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        return error("INVALID_INPUT")

    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        return error("NOT_FOUND" if exc.status_code == 404 else "INVALID_INPUT")

    @app.middleware("http")
    async def handle_errors(request: Request, call_next):
        try:
            return await call_next(request)
        except StorageUnavailable:
            return error("STORAGE_UNAVAILABLE")
        except Exception:  # noqa: BLE001 -- HTTP boundary must not expose untrusted exceptions.
            # Never include provider exceptions or request bodies in Uvicorn logs.
            return error("INTERNAL")
