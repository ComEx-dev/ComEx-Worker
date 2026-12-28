from __future__ import annotations

import json
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.core.config import load_config
from comex_worker.registration.client import RegistrationClient
from tests.helpers import (
    env_for_config,
    worker_credential_path,
    write_credential,
    write_project,
)

pytestmark = pytest.mark.usefixtures("no_supervisor")
runner = CliRunner()

WORKER_ID = "22222222-2222-4222-8222-222222222222"
OPERATION_ID = "op-unregister-1"
API_KEY = "cw_" + "D" * 43
UNREGISTER_PATH = "/registration/v1/unregister"
REASON = "decommissioning test host"


class FakeGateway:
    """Scripted HTTP gateway recording method, path, query, headers and JSON body."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.handlers: dict[tuple[str, str], Any] = {}
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _handle(self, method: str) -> None:
                parts = urlsplit(self.path)
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    body = None
                headers = {key.lower(): value for key, value in self.headers.items()}
                record = {
                    "method": method,
                    "path": parts.path,
                    "raw_query": parts.query,
                    "query": parse_qs(parts.query),
                    "headers": headers,
                    "body": body,
                }
                with fake.lock:
                    fake.requests.append(record)
                    handler = fake.handlers.get((method, parts.path))
                if handler is None:
                    status, payload, extra = (
                        404,
                        {"error": {"code": "NOT_FOUND", "message": "route not found"}},
                        {},
                    )
                else:
                    status, payload, extra = handler(record)
                data = b"" if payload is None else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if data:
                    self.wfile.write(data)

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def origin(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def gateway() -> Any:
    fake = FakeGateway()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    state: dict[str, Any] = {"now": 1000.0, "sleeps": []}

    def sleep(seconds: float) -> None:
        state["sleeps"].append(seconds)
        state["now"] += seconds

    real_init = RegistrationClient.__init__

    def init(self: RegistrationClient, config: Any, **kwargs: Any) -> None:
        kwargs.setdefault("sleep", sleep)
        kwargs.setdefault("monotonic", lambda: state["now"])
        real_init(self, config, **kwargs)

    monkeypatch.setattr(RegistrationClient, "__init__", init)
    return state


def _project(tmp_path: Path, gateway: FakeGateway) -> tuple[Path, Path]:
    base_credential_path = (tmp_path / "credentials" / "credential.json").resolve()
    credential_path = worker_credential_path(base_credential_path)

    def mutate(raw: dict[str, Any]) -> None:
        raw["conductor"]["credential_ref"] = f"file:{base_credential_path}"
        registration = raw.setdefault("registration", {})
        registration["base_url"] = f"{gateway.origin}/registration"
        registration["worker_id"] = WORKER_ID

    config_path = write_project(tmp_path, mutate=mutate)
    write_credential(credential_path, worker_id=WORKER_ID, api_key=API_KEY)
    return config_path, credential_path


def _invoke(config_path: Path, *args: str) -> Any:
    return runner.invoke(
        app,
        ["--json", "unregister", *args],
        env=env_for_config(config_path),
    )


def _assert_unregister_call(call: dict[str, Any], *, reason: str | None) -> None:
    assert call["method"] == "POST"
    assert call["path"] == UNREGISTER_PATH
    assert call["query"] == {}
    assert call["raw_query"] == ""
    assert call["headers"]["apikey"] == API_KEY
    assert "authorization" not in call["headers"]
    assert "x-enrollment-secret" not in call["headers"]
    raw_key = call["headers"].get("idempotency-key")
    assert raw_key is not None
    parsed_key = uuid.UUID(raw_key)
    assert str(parsed_key) == raw_key
    if reason is None:
        assert call["body"] is None
        assert "content-type" not in call["headers"]
    else:
        assert call["headers"]["content-type"] == "application/json"
        assert call["body"] == {"reason": reason}


def _gateway_error(status: int, code: str, *, retry_after: str | None = None) -> Any:
    extra = {"Retry-After": retry_after} if retry_after is not None else {}

    def handler(request: dict[str, Any]) -> tuple[int, dict[str, Any], dict[str, str]]:
        del request
        return status, {"error": {"code": code, "message": f"{code} response"}}, extra

    return handler


@pytest.mark.parametrize(
    "reason",
    [None, REASON, "x" * 256],
    ids=["without-reason", "with-reason", "reason-at-max-length"],
)
def test_unregister_happy_path_request_and_local_wipe(
    reason: str | None,
    tmp_path: Path,
    gateway: FakeGateway,
    fake_clock: dict[str, Any],
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    snapshot: dict[str, Any] = {}

    def accepted(request: dict[str, Any]) -> tuple[int, dict[str, Any], dict[str, str]]:
        del request
        snapshot["credential_exists"] = credential_path.exists()
        snapshot["worker_id"] = load_config(config_path).registration.worker_id
        return (
            202,
            {"operation_id": OPERATION_ID, "worker_id": WORKER_ID, "state": "revoking"},
            {"Location": f"/registration/v1/operations/{OPERATION_ID}"},
        )

    gateway.handlers[("POST", UNREGISTER_PATH)] = accepted
    args = ("--reason", reason) if reason is not None else ()

    result = _invoke(config_path, *args)

    assert result.exit_code == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    data = payload["data"]
    assert data["unregistered"] is True
    assert data["already_unregistered"] is False
    assert data["operation_id"] == OPERATION_ID
    assert data["worker_id"] == WORKER_ID
    assert data["state"] == "revoking"
    assert data["local_credential_wiped"] is True
    assert data["config_updated"] is True
    assert data["runtime_stopped"] is False
    assert API_KEY not in result.stdout + result.stderr

    assert snapshot == {"credential_exists": True, "worker_id": WORKER_ID}
    assert len(gateway.requests) == 1
    _assert_unregister_call(gateway.requests[0], reason=reason)
    assert not credential_path.exists()
    saved = load_config(config_path)
    assert saved.registration.worker_id is None
    assert fake_clock["sleeps"] == []


@pytest.mark.parametrize(
    ("status", "response_payload"),
    [
        (401, {"message": "Invalid API key"}),
        (403, {"error": {"code": "WORKER_NOT_ACTIVE", "message": "Worker is not active"}}),
    ],
    ids=["401-apisix-native", "403-worker-not-active"],
)
def test_unregister_already_gone_treats_as_unregistered_and_wipes(
    status: int,
    response_payload: dict[str, Any],
    tmp_path: Path,
    gateway: FakeGateway,
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    snapshot: dict[str, Any] = {}

    def gone(request: dict[str, Any]) -> tuple[int, dict[str, Any], dict[str, str]]:
        del request
        snapshot["credential_exists"] = credential_path.exists()
        snapshot["worker_id"] = load_config(config_path).registration.worker_id
        return status, response_payload, {}

    gateway.handlers[("POST", UNREGISTER_PATH)] = gone

    result = _invoke(config_path)

    assert result.exit_code == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    data = payload["data"]
    assert data["unregistered"] is True
    assert data["already_unregistered"] is True
    assert data["worker_id"] == WORKER_ID
    assert data["operation_id"] is None
    assert data["state"] == "already_unregistered"
    assert data["local_credential_wiped"] is True
    assert data["config_updated"] is True
    assert data["runtime_stopped"] is False
    assert API_KEY not in result.stdout + result.stderr

    assert snapshot == {"credential_exists": True, "worker_id": WORKER_ID}
    assert len(gateway.requests) == 1
    _assert_unregister_call(gateway.requests[0], reason=None)
    assert not credential_path.exists()
    assert load_config(config_path).registration.worker_id is None


def _error_case(
    case_id: str,
    status: int,
    error_code: str,
    expected_code: str,
    expected_exit: int,
    expected_retryable: bool,
    *,
    retry_after: str | None = None,
) -> dict[str, Any]:
    return {
        "id": case_id,
        "status": status,
        "error_code": error_code,
        "expected_code": expected_code,
        "expected_exit": expected_exit,
        "expected_retryable": expected_retryable,
        "retry_after": retry_after,
    }


ERROR_CASES = [
    _error_case("w5-429-rate-limited", 429, "RATE_LIMITED", "E_NETWORK", 7, True, retry_after="1"),
    _error_case(
        "w5-503-service-unavailable",
        503,
        "SERVICE_UNAVAILABLE",
        "E_NETWORK",
        7,
        True,
        retry_after="2",
    ),
    _error_case(
        "w5-403-forbidden-is-not-already-unregistered",
        403,
        "FORBIDDEN",
        "E_AUTHORIZATION",
        3,
        False,
    ),
]


@pytest.mark.parametrize("case", ERROR_CASES, ids=[item["id"] for item in ERROR_CASES])
def test_unregister_endpoint_error_mapping_keeps_credential(
    case: dict[str, Any],
    tmp_path: Path,
    gateway: FakeGateway,
    fake_clock: dict[str, Any],
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    credential_before = credential_path.read_bytes()
    gateway.handlers[("POST", UNREGISTER_PATH)] = _gateway_error(
        int(case["status"]), str(case["error_code"]), retry_after=case["retry_after"]
    )

    result = _invoke(config_path)

    assert result.exit_code == case["expected_exit"], result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == case["expected_code"]
    assert payload["error"]["retryable"] is case["expected_retryable"]
    assert API_KEY not in result.stdout + result.stderr
    assert len(gateway.requests) == 1
    _assert_unregister_call(gateway.requests[0], reason=None)
    assert credential_path.read_bytes() == credential_before
    assert load_config(config_path).registration.worker_id == WORKER_ID
    assert fake_clock["sleeps"] == []


def test_unregister_reason_over_limit_rejected_without_http(
    tmp_path: Path, gateway: FakeGateway
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    credential_before = credential_path.read_bytes()

    result = _invoke(config_path, "--reason", "x" * 257)

    assert result.exit_code == 2, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_VALIDATION"
    assert API_KEY not in result.stdout + result.stderr
    assert gateway.requests == []
    assert credential_path.read_bytes() == credential_before
    assert load_config(config_path).registration.worker_id == WORKER_ID


def test_unregister_repeat_after_wipe_exits_not_found_without_http(
    tmp_path: Path, gateway: FakeGateway
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    gateway.handlers[("POST", UNREGISTER_PATH)] = lambda request: (
        202,
        {"operation_id": OPERATION_ID, "worker_id": WORKER_ID, "state": "revoking"},
        {},
    )

    first = _invoke(config_path)

    assert first.exit_code == 0, first.stdout + first.stderr
    assert not credential_path.exists()
    assert load_config(config_path).registration.worker_id is None
    assert len(gateway.requests) == 1

    second = _invoke(config_path)

    assert second.exit_code == 4, second.stdout + second.stderr
    payload = json.loads(second.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_NOT_FOUND"
    assert API_KEY not in second.stdout + second.stderr
    assert len(gateway.requests) == 1
    assert not credential_path.exists()
    assert load_config(config_path).registration.worker_id is None
