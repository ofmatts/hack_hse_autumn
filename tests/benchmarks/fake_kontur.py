"""Поддельный HTTP-сервис Kontur по контракту docs/contracts/openapi.json для тестов."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, ClassVar

PLAN_ID = "11111111-1111-4111-8111-111111111111"
RUN_ID = "22222222-2222-4222-8222-222222222222"
TRACE_ID = "33333333-3333-4333-8333-333333333333"
SOURCE_ID = "S-0123456789abcdef"


def run_view(status: str, result: str | None, url: str = "https://example.org/a") -> dict[str, Any]:
    source = {
        "id": SOURCE_ID,
        "title": "Источник",
        "url": url,
        "excerpt": "Выдержка",
        "kind": "web.search",
        "locator": url,
    }
    step = {
        "status": status if status != "RUNNING" else "RUNNING",
        "output": result or "",
        "error_code": None,
        "started_ms": 0,
        "finished_ms": 1,
        "sources": [source] if result else [],
    }
    return {
        "id": RUN_ID,
        "plan_id": PLAN_ID,
        "version": 1,
        "trace_id": TRACE_ID,
        "status": status,
        "steps": {"synthesis": step},
        "result": result,
        "peak_parallel": 2,
        "error_code": "BRANCH_FAILED" if status == "FAILED" else None,
    }


def make_event(seq: int, name: str, span: str, **fields: Any) -> dict[str, Any]:
    return {
        "seq": seq,
        "at": "2026-01-01T00:00:00Z",
        "trace_id": TRACE_ID,
        "span_id": span,
        "parent_span_id": None,
        "plan_id": PLAN_ID,
        "run_id": RUN_ID,
        "node_id": None,
        "attempt": 1,
        "name": name,
        "level": "ERROR" if name.endswith(".failed") else "INFO",
        "fields": fields,
    }


class FakeKontur:
    """Сценарий задаётся полями: ответы GET /api/runs/{id} выдаются по очереди."""

    def __init__(self) -> None:
        self.run_sequence: list[dict[str, Any]] = [
            run_view("SUCCEEDED", "Итог [S-0123456789abcdef]")
        ]
        self.events: list[dict[str, Any]] = []
        self.plan_status = 201
        self.requests: list[tuple[str, str, Any]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self) -> None:
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            calls: ClassVar[int] = 0

            def log_message(self, *_args: Any) -> None:
                return

            def _send(self, status: int, payload: Any) -> None:
                raw = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self) -> Any:
                size = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(size)) if size else None

            def do_GET(self) -> None:  # pylint: disable=invalid-name
                owner.requests.append(("GET", self.path, None))
                if self.path == "/api/config":
                    self._send(200, {"mode": "demo", "max_parallel": 3, "tools": ["web.search"]})
                elif self.path.startswith(f"/api/runs/{RUN_ID}/events"):
                    self._events()
                elif self.path == f"/api/runs/{RUN_ID}":
                    seq = owner.run_sequence
                    self._send(200, seq.pop(0) if len(seq) > 1 else seq[0])
                else:
                    self._send(404, _error("NOT_FOUND"))

            def _events(self) -> None:
                query = dict(p.split("=") for p in self.path.split("?", 1)[1].split("&"))
                after, limit = int(query["after"]), int(query["limit"])
                rest = [e for e in owner.events if e["seq"] > after]
                page = rest[:limit]
                self._send(
                    200,
                    {
                        "events": page,
                        "next_after": page[-1]["seq"] if page else after,
                        "has_more": len(rest) > limit,
                    },
                )

            def do_POST(self) -> None:  # pylint: disable=invalid-name
                body = self._body()
                owner.requests.append(("POST", self.path, body))
                if self.path == "/api/plans":
                    if owner.plan_status != 201:
                        self._send(owner.plan_status, _error("PROVIDER_ERROR"))
                        return
                    self._send(201, {"id": PLAN_ID, "version": 1})
                elif self.path == f"/api/plans/{PLAN_ID}/approve-and-run":
                    self._send(202, {"id": RUN_ID, "trace_id": TRACE_ID})
                else:
                    self._send(404, _error("NOT_FOUND"))

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _error(code: str) -> dict[str, Any]:
    return {"code": code, "message": "ошибка", "path": None, "trace_id": None}
