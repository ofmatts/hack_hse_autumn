"""Клиент HTTP API Kontur по контракту docs/contracts/openapi.json (только stdlib)."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any, Final

TERMINAL_STATES: Final = frozenset({"SUCCEEDED", "FAILED"})
EVENT_PAGE_LIMIT: Final = 200
_ERROR_BODY_LIMIT: Final = 64 * 1024


class ApiError(Exception):
    """Ответ API с ошибкой или недоступность сервиса. Тело ответа в сообщение не попадает."""

    def __init__(self, status: int, code: str, path: str | None = None) -> None:
        super().__init__(f"HTTP {status} {code}")
        self.status = status
        self.code = code
        self.path = path


class KonturClient:
    def __init__(self, base_url: str, *, timeout: float = 60.0) -> None:
        parsed = urllib.parse.urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("base_url должен быть http(s)-адресом с именем хоста")
        self._base = base_url.rstrip("/")
        self._timeout = timeout

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(  # noqa: S310
            self._base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:  # noqa: S310
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise self._api_error(exc) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ApiError(0, f"UNREACHABLE:{type(exc).__name__}") from None
        try:
            return json.loads(raw)
        except ValueError:
            raise ApiError(0, "INVALID_JSON") from None

    @staticmethod
    def _api_error(exc: urllib.error.HTTPError) -> ApiError:
        code, path = "HTTP_ERROR", None
        try:
            payload = json.loads(exc.read(_ERROR_BODY_LIMIT))
            if isinstance(payload, dict):
                code = str(payload.get("code") or code)[:64]
                raw_path = payload.get("path")
                path = raw_path[:200] if isinstance(raw_path, str) else None
        except ValueError:
            pass
        finally:
            exc.close()
        return ApiError(exc.code, code, path)

    def config(self) -> dict[str, Any]:
        return self._request("GET", "/api/config")

    def create_plan(self, goal: str) -> dict[str, Any]:
        return self._request("POST", "/api/plans", {"goal": goal})

    def approve_and_run(self, plan_id: str, version: int) -> dict[str, Any]:
        return self._request("POST", f"/api/plans/{plan_id}/approve-and-run", {"version": version})

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self._request("GET", f"/api/runs/{run_id}")

    def events_page(self, run_id: str, after: int = 0) -> dict[str, Any]:
        query = urllib.parse.urlencode({"after": after, "limit": EVENT_PAGE_LIMIT})
        return self._request("GET", f"/api/runs/{run_id}/events?{query}")

    def all_events(self, run_id: str) -> list[dict[str, Any]]:
        """Все события запуска постранично. Граница ``after`` исключается самим API."""
        events: list[dict[str, Any]] = []
        after = 0
        while True:
            page = self.events_page(run_id, after)
            events.extend(page["events"])
            if not page["has_more"]:
                return events
            if page["next_after"] <= after:
                raise ApiError(0, "EVENTS_NOT_ADVANCING")
            after = page["next_after"]

    def wait_for_run(
        self,
        run_id: str,
        *,
        deadline_s: float,
        poll_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> dict[str, Any] | None:
        """Опрашивает запуск до SUCCEEDED/FAILED. ``None`` — срок вышел, запуск ещё идёт."""
        end = clock() + deadline_s
        while True:
            run = self.get_run(run_id)
            if run["status"] in TERMINAL_STATES:
                return run
            if clock() >= end:
                return None
            sleep(poll_s)
