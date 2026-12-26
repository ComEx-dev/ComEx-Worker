from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit


def utc_now_iso(offset_seconds: float = 0.0) -> str:
    moment = datetime.now(UTC) + timedelta(seconds=offset_seconds)
    return moment.isoformat().replace("+00:00", "Z")


@dataclass
class FakeCredential:
    heartbeat_url: str
    api_key: str
    worker_id: str
    credential_version: int = 1


class _FakeHeartbeatServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], fake: FakeHeartbeatServer) -> None:
        self.fake = fake
        super().__init__(address, _FakeHeartbeatHandler)


class _FakeHeartbeatHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def fake(self) -> FakeHeartbeatServer:
        return self.server.fake  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(
        self,
        status: int,
        payload: Any = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        if payload is None:
            body = b""
        elif isinstance(payload, (dict, list)):
            body = json.dumps(payload).encode("utf-8")
        elif isinstance(payload, str):
            body = payload.encode("utf-8")
        elif isinstance(payload, bytes):
            body = payload
        else:
            body = str(payload).encode("utf-8")
        self.send_response(status)
        response_headers = {"Content-Type": "application/json", "X-Request-Id": str(uuid.uuid4())}
        response_headers.update(headers or {})
        response_headers.setdefault("Content-Length", str(len(body)))
        for key, value in response_headers.items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_POST(self) -> None:
        parts = urlsplit(self.path)
        if parts.path != "/heartbeat/v1":
            self._send(404, {"error": "not found"}, headers={"Content-Type": "text/plain"})
            return
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b""
        try:
            payload = json.loads(raw) if raw else None
        except ValueError:
            payload = None
        headers = {key.lower(): value for key, value in self.headers.items()}
        with self.fake.lock:
            self.fake.requests.append(
                {
                    "method": self.command,
                    "path": parts.path,
                    "headers": headers,
                    "body": raw,
                    "json": payload,
                }
            )
            if headers.get("apikey") != self.fake.api_key:
                status, response_payload, response_headers = 401, "Unauthorized", {}
            elif self.fake.responses:
                status, response_payload, response_headers = self.fake.responses.pop(0)
            else:
                status = 200
                response_payload = self.fake.success_payload()
                response_headers = {}
        self._send(status, response_payload, headers=response_headers)


class FakeHeartbeatServer:
    def __init__(
        self,
        *,
        worker_id: str | None = None,
        api_key: str | None = None,
        interval: int = 30,
        offline_after: int = 90,
        min_worker_version: str = "0.2.0",
        contract_version: str = "1.0.0",
    ) -> None:
        self.worker_id = worker_id or str(uuid.uuid4())
        self.api_key = api_key or "cw_" + "A" * 43
        self.interval = interval
        self.offline_after = offline_after
        self.min_worker_version = min_worker_version
        self.contract_version = contract_version
        self.requests: list[dict[str, Any]] = []
        self.responses: list[tuple[int, Any, dict[str, str]]] = []
        self.lock = threading.RLock()
        self._server: _FakeHeartbeatServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def port(self) -> int:
        assert self._server is not None
        return int(self._server.server_address[1])

    @property
    def heartbeat_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/heartbeat/v1"

    def success_payload(self, **overrides: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "worker_id": self.worker_id,
            "server_time": utc_now_iso(),
            "heartbeat_interval_seconds": self.interval,
            "offline_after_seconds": self.offline_after,
            "rotation_requested": False,
            "min_worker_version": self.min_worker_version,
            "contract_version": self.contract_version,
            "upgrade_required": False,
        }
        payload.update(overrides)
        return payload

    def push_response(
        self,
        status: int,
        payload: Any = None,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.responses.append((status, payload, headers or {}))

    def push_success(self, **overrides: Any) -> None:
        self.responses.append((200, self.success_payload(**overrides), {}))

    def start(self) -> FakeHeartbeatServer:
        self._server = _FakeHeartbeatServer(("127.0.0.1", 0), self)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="fake-heartbeat",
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

    def __enter__(self) -> FakeHeartbeatServer:
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.stop()


def make_credential(server: FakeHeartbeatServer) -> FakeCredential:
    return FakeCredential(
        heartbeat_url=server.heartbeat_url,
        api_key=server.api_key,
        worker_id=server.worker_id,
        credential_version=2,
    )
