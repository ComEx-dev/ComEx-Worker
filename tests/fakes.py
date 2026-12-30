from __future__ import annotations

import base64
import json
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit


def make_task(
    task_type: str,
    input_data: dict[str, Any],
    *,
    task_id: str | None = None,
    workflow_id: str | None = None,
    correlation_id: str | None = None,
    retry_count: int = 0,
) -> dict[str, Any]:
    task_id = task_id or f"task-{uuid.uuid4().hex[:12]}"
    return {
        "taskId": task_id,
        "workflowInstanceId": workflow_id or f"wf-{uuid.uuid4().hex[:12]}",
        "taskType": task_type,
        "taskDefName": task_type,
        "status": "IN_PROGRESS",
        "inputData": input_data,
        "retryCount": retry_count,
        "scheduledTime": int(time.time() * 1000),
        "startTime": 0,
        "responseTimeoutSeconds": 75,
        "correlationId": correlation_id or f"corr-{uuid.uuid4().hex[:8]}",
        "callbackAfterSeconds": 0,
    }


class _FakeServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], fake: FakeConductor) -> None:
        self.fake = fake
        super().__init__(address, _FakeHandler)


class _FakeHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def fake(self) -> FakeConductor:
        return self.server.fake  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _auth_ok(self) -> bool:
        if self.fake.api_key is not None:
            return self.headers.get("apikey") == self.fake.api_key
        header = self.headers.get("Authorization", "")
        if not header.lower().startswith("basic "):
            return False
        try:
            decoded = base64.b64decode(header.split(" ", 1)[1]).decode("utf-8")
        except Exception:
            return False
        return decoded == f"{self.fake.username}:{self.fake.password}"

    def _send(
        self,
        status: int,
        payload: Any = None,
        *,
        content_type: str = "application/json",
        headers: dict[str, str] | None = None,
    ) -> None:
        if payload is None:
            body = b""
        elif isinstance(payload, (dict, list)):
            body = json.dumps(payload).encode("utf-8")
        elif isinstance(payload, str):
            body = payload.encode("utf-8")
        else:
            body = payload
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _challenge(self) -> None:
        if self.fake.api_key is not None:
            self._send(401, "Unauthorized", content_type="text/plain")
            return
        self._send(
            401,
            "Unauthorized",
            content_type="text/plain",
            headers={"WWW-Authenticate": f'Basic realm="{self.fake.realm}"'},
        )

    def _read_json(self) -> dict[str, Any] | None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _record(self, path: str) -> None:
        self.fake.request_paths.append(path)
        self.fake.request_api_keys.append((path, self.headers.get("apikey", "")))

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        self._record(parts.path)
        if parts.path.startswith("/api/metadata/taskdefs/"):
            if not self._auth_ok():
                self.fake.auth_challenges += 1
                self._challenge()
                return
            if not self.fake.allow_auth:
                self._send(401, "Unauthorized", content_type="text/plain")
                return
            if self.fake.metadata_read_status is not None:
                self._send(
                    self.fake.metadata_read_status,
                    {"error": {"code": "UPSTREAM_ERROR"}},
                )
                return
            name = unquote(parts.path.rsplit("/", 1)[-1])
            with self.fake.lock:
                doc = self.fake.task_defs.get(name)
            if doc is None:
                self._send(404, {"code": "TASK_TYPE_NOT_FOUND"})
                return
            self._send(200, doc)
            return
        if parts.path.startswith("/api/tasks/poll/batch/"):
            if not self._auth_ok():
                self.fake.auth_challenges += 1
                self._challenge()
                return
            if not self.fake.allow_auth:
                self._challenge()
                return
            if self.fake.poll_status is not None:
                self._send(
                    self.fake.poll_status,
                    {"error": {"code": "WORKER_VERSION_UNSUPPORTED"}},
                )
                return
            with self.fake.lock:
                if self.fake.fail_polls > 0:
                    self.fake.fail_polls -= 1
                    status, payload = 503, {"error": "injected poll failure"}
                elif self.fake.delay_polls > 0:
                    delay = self.fake.delay_polls
                    self.fake.delay_polls = 0
                    self.fake.last_poll_started.set()
                    self.fake.release_poll.wait(timeout=10)
                    status, payload = 204, None
                    del delay
                else:
                    task_type = unquote(parts.path.rsplit("/", 1)[-1])
                    if task_type in self.fake.blocked_poll_task_types:
                        self._send(
                            403,
                            {
                                "error": {
                                    "code": "TASK_TYPE_NOT_ALLOWED",
                                    "message": "Task type is not allowed",
                                }
                            },
                        )
                        return
                    query = parse_qs(parts.query)
                    count = int(query.get("count", ["1"])[0])
                    self.fake.worker_ids.add(query.get("workerid", [""])[0])
                    self.fake.poll_counts.append(count)
                    if count <= 0:
                        status, payload = 200, []
                    else:
                        claimed: list[dict[str, Any]] = []
                        remaining: list[dict[str, Any]] = []
                        for task in self.fake.queue:
                            if len(claimed) < count and task.get("taskType") == task_type:
                                claimed.append(task)
                            else:
                                remaining.append(task)
                        self.fake.queue[:] = remaining
                        if claimed:
                            self.fake.claimed.extend(claimed)
                        status, payload = 200, claimed
            self._send(status, payload)
            return
        if parts.path == "/admin/health":
            self._send(200, {"ok": True})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        parts = urlsplit(self.path)
        self._record(parts.path)
        if parts.path == "/api/metadata/taskdefs":
            if not self._auth_ok():
                self.fake.auth_challenges += 1
                self._challenge()
                return
            if not self.fake.allow_auth:
                self._send(401, "Unauthorized", content_type="text/plain")
                return
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw)
            except ValueError:
                self._send(400, {"code": "INVALID_INPUT"})
                return
            if not isinstance(body, list) or not body:
                self._send(400, {"code": "INVALID_INPUT"})
                return
            if self.fake.metadata_status is not None:
                self._send(self.fake.metadata_status, {"error": {"code": "UPSTREAM_ERROR"}})
                return
            stored: list[dict[str, Any]] = []
            with self.fake.lock:
                for item in body:
                    if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                        self._send(400, {"code": "INVALID_INPUT"})
                        return
                    self.fake.task_defs[item["name"]] = item
                    stored.append(item)
                self.fake.metadata_writes.append({"method": "POST", "items": stored})
            self._send(200, stored)
            return
        if parts.path not in {
            "/api/tasks/update-v2",
            "/api/tasks",
        }:
            self._send(404, {"error": "not found"})
            return
        if not self._auth_ok():
            self._challenge()
            return
        if not self.fake.allow_auth:
            self._send(401, "Unauthorized", content_type="text/plain")
            return
        if self.fake.update_status is not None:
            self._send(
                self.fake.update_status,
                {"error": {"code": "WORKER_VERSION_UNSUPPORTED"}},
            )
            return
        if self.fake.hold_updates:
            self.fake.hold_updates = False
            self.fake.update_held.set()
            self.fake.release_update.wait(timeout=10)
        payload = self._read_json()
        if payload is None:
            self._send(400, {"error": "invalid json"})
            return
        with self.fake.lock:
            self.fake.update_paths.append(parts.path)
            task_id = str(payload.get("taskId", ""))
            if parts.path == "/api/tasks/update-v2" and self.fake.fail_update_v2_conflicts > 0:
                self.fake.fail_update_v2_conflicts -= 1
                self._send(409, {"error": {"code": "TASK_ALREADY_TERMINAL"}})
                return
            if self.fake.fail_updates > 0:
                self.fake.fail_updates -= 1
                self.fake.failed_updates.append(payload)
                self._send(503, {"error": "injected update failure"})
                return
            self.fake.updates.append(payload)
            self.fake.results.setdefault(task_id, []).append(payload)
            self.fake.update_statuses.append(str(payload.get("status", "")))
            if self.fake.apply_then_fail_updates > 0:
                self.fake.apply_then_fail_updates -= 1
                self._send(504, {"error": {"code": "UPSTREAM_TIMEOUT"}})
                return
            if parts.path == "/api/tasks":
                self._send(200, task_id, content_type="text/plain")
                return
            if (
                payload.get("status")
                in {
                    "COMPLETED",
                    "FAILED",
                    "FAILED_WITH_TERMINAL_ERROR",
                    "CANCELED",
                }
                and self.fake.queue
            ):
                next_task = self.fake.queue.pop(0)
                self.fake.claimed.append(next_task)
                self._send(200, next_task)
            else:
                self._send(204, None)

    def do_PUT(self) -> None:
        parts = urlsplit(self.path)
        self._record(parts.path)
        if parts.path != "/api/metadata/taskdefs":
            self._send(404, {"error": "not found"})
            return
        if not self._auth_ok():
            self.fake.auth_challenges += 1
            self._challenge()
            return
        if not self.fake.allow_auth:
            self._send(401, "Unauthorized", content_type="text/plain")
            return
        payload = self._read_json()
        if payload is None or not isinstance(payload.get("name"), str):
            self._send(400, {"code": "INVALID_INPUT"})
            return
        if self.fake.metadata_status is not None:
            self._send(self.fake.metadata_status, {"error": {"code": "UPSTREAM_ERROR"}})
            return
        with self.fake.lock:
            self.fake.task_defs[payload["name"]] = payload
            self.fake.metadata_writes.append({"method": "PUT", "items": [payload]})
        self._send(200, payload)


class FakeConductor:
    """In-memory Conductor gateway used only for local tests and benchmarks."""

    def __init__(
        self,
        username: str = "dev-worker-1",
        password: str = "test-worker-password",
        *,
        realm: str = "ComEx worker",
        api_key: str | None = None,
    ) -> None:
        self.username = username
        self.password = password
        self.realm = realm
        self.api_key = api_key
        self.queue: list[dict[str, Any]] = []
        self.claimed: list[dict[str, Any]] = []
        self.updates: list[dict[str, Any]] = []
        self.results: dict[str, list[dict[str, Any]]] = {}
        self.update_statuses: list[str] = []
        self.worker_ids: set[str] = set()
        self.task_defs: dict[str, dict[str, Any]] = {}
        self.metadata_writes: list[dict[str, Any]] = []
        self.metadata_status: int | None = None
        self.metadata_read_status: int | None = None
        self.request_api_keys: list[tuple[str, str]] = []
        self.poll_counts: list[int] = []
        self.auth_challenges = 0
        self.fail_polls = 0
        self.fail_updates = 0
        self.failed_updates: list[dict[str, Any]] = []
        self.apply_then_fail_updates = 0
        self.update_paths: list[str] = []
        self.request_paths: list[str] = []
        self.fail_update_v2_conflicts = 0
        self.hold_updates = False
        self.update_held = threading.Event()
        self.release_update = threading.Event()
        self.delay_polls = 0
        self.allow_auth = True
        self.poll_status: int | None = None
        self.blocked_poll_task_types: set[str] = set()
        self.update_status: int | None = None
        self.last_poll_started = threading.Event()
        self.release_poll = threading.Event()
        self.lock = threading.RLock()
        self._server: _FakeServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api"

    def start(self) -> FakeConductor:
        self._server = _FakeServer(("127.0.0.1", 0), self)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="fake-conductor",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> FakeConductor:
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.stop()

    def enqueue(self, task_type: str, input_data: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        task = make_task(task_type, input_data, **kwargs)
        with self.lock:
            self.queue.append(task)
        return task

    def wait_for_result(self, task_id: str, timeout: float = 15.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                results = self.results.get(task_id)
                if results:
                    return results[-1]
            time.sleep(0.05)
        raise AssertionError(f"Timed out waiting for result for task {task_id}")
