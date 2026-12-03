from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import dashboard
from .config import load_config
from .store import QueueError, QueueStore


class QueueHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: tuple[str, int],
        db_path: str | None,
        token: str,
        config: dict | None,
    ) -> None:
        super().__init__(address, QueueHandler)
        self.db_path = db_path
        self.token = token
        self.config = config if config is not None else load_config()

    def store(self) -> QueueStore:
        return QueueStore(self.db_path)


class QueueHandler(BaseHTTPRequestHandler):
    server: QueueHTTPServer

    def log_message(self, *_: object) -> None:
        return None

    def send_json(self, status: int, value: Any) -> None:
        body = json.dumps(value, ensure_ascii=False, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def authorized(self) -> bool:
        expected = f"Bearer {self.server.token}"
        return hmac.compare_digest(
            self.headers.get("Authorization", "").encode(), expected.encode()
        )

    def body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 <= length <= 1_000_000:
            raise QueueError("request body too large")
        data = json.loads(self.rfile.read(length) or b"{}")
        if not isinstance(data, dict):
            raise QueueError("JSON object required")
        return data

    def do_GET(self) -> None:
        self.dispatch("GET")

    def do_POST(self) -> None:
        self.dispatch("POST")

    def dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        if method == "GET" and parsed.path == "/health":
            self.send_json(200, {"ok": True})
            return
        if method in ("GET", "POST") and parsed.path.rstrip("/") == "/dashboard":
            basic = (
                "Basic "
                + base64.b64encode(("pm:" + self.server.token).encode()).decode()
            )
            if not (
                self.authorized()
                or hmac.compare_digest(
                    self.headers.get("Authorization", "").encode(), basic.encode()
                )
            ):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="PM dashboard"')
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return
            self.dashboard_request(method, parsed.query)
            return
        if not self.authorized():
            self.send_json(401, {"error": "unauthorized"})
            return
        try:
            with self.server.store() as store:
                result = self.route(store, method, parsed.path, parse_qs(parsed.query))
            self.send_json(200, result)
        except (QueueError, ValueError, KeyError, json.JSONDecodeError) as error:
            self.send_json(400, {"error": str(error)})
        except (sqlite3.Error, OSError) as error:
            self.send_json(500, {"error": type(error).__name__})

    def dashboard_request(self, method, query):
        params = parse_qs(query)
        if method == "GET" and params.get("live") == ["1"]:
            from .live import stream

            stream(self, params)
            return
        if method == "GET":
            self.send_dashboard(query)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if (
                self.headers.get_content_type() != "application/x-www-form-urlencoded"
                or not 0 < size <= 64000
            ):
                raise ValueError("Invalid form")
            fields = parse_qs(
                self.rfile.read(size).decode(), strict_parsing=True, max_num_fields=6
            )
            kind, task, record, token = (
                fields[k][0] for k in ("kind", "task", "record", "token")
            )
            if not hmac.compare_digest(
                token.encode(), dashboard.form_token(kind, task, record).encode()
            ):
                self.send_error(403, "Refresh the inbox and retry")
                return
            with self.server.store() as store:
                if kind == "reply":
                    answer = fields["answer"][0].strip()
                    if not 0 < len(answer) <= 4000:
                        raise ValueError("Reply must contain 1 to 4000 characters")
                    store.provide_input(task, answer, expected_event=int(record))
                elif kind == "approval":
                    choice = fields["choice"][0]
                    approval = store.get_approval(int(record))
                    if (
                        choice not in ("approve", "reject")
                        or not approval
                        or approval["task_id"] != task
                    ):
                        raise ValueError("Invalid approval")
                    store.decide_approval(int(record), choice == "approve")
                else:
                    raise ValueError("Unknown decision")
        except (ValueError, KeyError) as error:
            self.send_error(409, str(error))
            return
        self.send_response(303)
        self.send_header("Location", f"?view=overview&saved={task}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def send_dashboard(self, query: str) -> None:
        try:
            with self.server.store() as store:
                body = dashboard.render(store, parse_qs(query), self.server.config)
        except (sqlite3.Error, OSError, ValueError) as error:
            self.send_json(500, {"error": type(error).__name__})
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        script = Path(dashboard.__file__).with_name("dashboard.js").read_bytes()
        digest = base64.b64encode(hashlib.sha256(script).digest()).decode()
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'self'; connect-src 'self'; "
            f"script-src 'sha256-{digest}'",
        )
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def route(
        self,
        store: QueueStore,
        method: str,
        path: str,
        query: dict[str, list[str]],
    ) -> Any:
        if method == "GET" and path == "/v1/status":
            return store.status()
        if method == "GET" and path == "/v1/tasks":
            return store.list_tasks(
                status=self.one(query, "status"),
                project=self.one(query, "project"),
                limit=int(self.one(query, "limit") or 100),
            )
        if method == "POST" and path == "/v1/tasks":
            data = self.body()
            return store.create_task(
                data.pop("project"),
                data.pop("title"),
                source=data.pop("source", "http"),
                actor=data.pop("actor", "http"),
                **data,
            )
        parts = path.strip("/").split("/")
        if len(parts) >= 3 and parts[:2] == ["v1", "tasks"]:
            task_id = parts[2]
            if method == "GET" and len(parts) == 3:
                task = store.task_details(task_id)
                if not task:
                    raise QueueError(f"no task {task_id}")
                return task
            if method == "POST" and len(parts) == 4 and parts[3] == "triage":
                data = self.body()
                ready = bool(data.pop("ready", False))
                current = store.get_task(task_id)
                if not current:
                    raise QueueError(f"no task {task_id}")
                if ready and current["status"] not in (
                    "inbox",
                    "blocked",
                    "failed",
                    "ready",
                ):
                    raise QueueError(f"cannot queue a task from {current['status']}")
                task = store.update_task(task_id, **data) if data else current
                if ready and current["status"] == "ready":
                    return task
                return store.transition(task_id, "ready", actor="pm") if ready else task
            if method == "POST" and len(parts) == 4 and parts[3] == "cancel":
                task = store.get_task(task_id)
                if not task:
                    raise QueueError(f"no task {task_id}")
                if task["status"] == "running":
                    raise QueueError("stop the worker before cancelling a running task")
                return store.transition(task_id, "cancelled", actor="user")
            if method == "POST" and len(parts) == 4 and parts[3] == "question":
                return store.request_input(task_id, self.body()["question"])
            if method == "POST" and len(parts) == 4 and parts[3] == "input":
                return store.provide_input(task_id, self.body()["text"])
            if method == "POST" and len(parts) == 4 and parts[3] == "review":
                data = self.body()
                current = store.get_task(task_id)
                if not current or current["status"] != "review":
                    raise QueueError("review decision requires a task in review")
                decision = data["decision"]
                reason = data.get("reason", "")
                if decision == "waiting_user":
                    return store.request_approval(
                        task_id,
                        data.get("action", "test"),
                        reason or "owner review required",
                    )
                target = {"done": "done", "retry": "ready", "blocked": "blocked"}.get(
                    decision
                )
                if not target:
                    raise QueueError("invalid review decision")
                return store.transition(task_id, target, actor="pm", reason=reason)
            if method == "POST" and len(parts) == 4 and parts[3] == "approval":
                data = self.body()
                return store.request_approval(
                    task_id,
                    data["action"],
                    data["reason"],
                    run_id=data.get("run_id"),
                    payload=data.get("payload"),
                    head_sha=data.get("head_sha", ""),
                )
        if method == "GET" and path == "/v1/approvals":
            return store.list_approvals(self.one(query, "status") or "pending")
        if method == "POST" and len(parts) == 4 and parts[:2] == ["v1", "approvals"]:
            approval_id = int(parts[2])
            if parts[3] == "approve":
                return store.decide_approval(approval_id, True)
            if parts[3] == "reject":
                return store.decide_approval(approval_id, False)
        if method == "POST" and path in ("/v1/scheduler/pause", "/v1/scheduler/resume"):
            paused = "1" if path.endswith("pause") else "0"
            store.set_meta("paused", paused)
            if paused == "0":
                store.set_meta("failures_in_row", "0")
            return store.status()
        if method == "GET" and path == "/v1/notifications":
            return store.notifications(
                int(self.one(query, "after") or 0),
                self.one(query, "pending") == "1",
            )
        if (
            method == "POST"
            and len(parts) == 4
            and parts[:2] == ["v1", "notifications"]
        ):
            if parts[3] != "delivered":
                raise QueueError("unknown notification action")
            store.mark_delivered(int(parts[2]))
            return {"ok": True}
        if method == "POST" and path == "/v1/decisions":
            data = self.body()
            return {"id": store.decide(data["text"], task_id=data.get("task_id"))}
        if method == "GET" and path == "/v1/decisions":
            return store.decisions(int(self.one(query, "limit") or 20))
        raise QueueError(f"no route {method} {path}")

    @staticmethod
    def one(query: dict[str, list[str]], key: str) -> str | None:
        values = query.get(key)
        return values[-1] if values else None


def make_server(
    db_path: str | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    token: str,
    config: dict | None = None,
) -> QueueHTTPServer:
    if not token:
        raise QueueError("PM_QUEUE_TOKEN is required")
    return QueueHTTPServer((host, port), db_path, token, config)


def serve(
    db_path: str | None = None,
    *,
    host: str = "127.0.0.1",
    port: int = 8766,
    config: dict | None = None,
) -> None:
    with make_server(
        db_path,
        host=host,
        port=port,
        token=os.environ.get("PM_QUEUE_TOKEN", ""),
        config=config,
    ) as server:
        server.serve_forever()
