from __future__ import annotations

import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from typer.testing import CliRunner

from comex_worker import __version__
from comex_worker.cli.app import app
from comex_worker.core.config import load_config
from comex_worker.core.constants import (
    CANONICAL_HEARTBEAT_URL,
    CANONICAL_REGISTRATION_URL,
    CANONICAL_SERVER_URL,
)
from comex_worker.credentials.store import CredentialStore, fingerprint_for
from comex_worker.registration.client import RegistrationClient
from tests.helpers import (
    env_for_config,
    worker_credential_path,
    write_credential,
    write_installed_plugins,
    write_project,
)

runner = CliRunner()

ENROLLMENT_ID = "33333333-3333-4333-8333-333333333333"
WORKER_ID = "22222222-2222-4222-8222-222222222222"
OLD_API_KEY = "cw_" + "B" * 43
NEW_API_KEY = "cw_" + "E" * 43
DEVICE_SECRET = "es_" + "R" * 43
OLD_VERSION = 2
NEW_VERSION = 3
HOSTNAME = "cli-endpoint-rotate-test-host"
HOST_NAME = "cli-endpoint-rotate-test"
TASK_TYPE = "comex.sql.query"
FIXED_NOW = 1_800_000_000.0
ROTATED_AT = "2027-01-15T08:00:00Z"
OVERLAP_VALID_UNTIL = "2027-01-15T08:05:00Z"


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

    def calls(self, path: str) -> list[dict[str, Any]]:
        with self.lock:
            return [item for item in self.requests if item["path"] == path]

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


@pytest.fixture(autouse=True)
def _deterministic_hostname(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("socket.gethostname", lambda: HOSTNAME)
    monkeypatch.setattr("comex_worker.registration.rotate.time.time", lambda: FIXED_NOW)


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


def _rotation_payload(*, expires_in: int = 60, interval: int = 0) -> dict[str, Any]:
    return {
        "enrollment_id": ENROLLMENT_ID,
        "device_secret": DEVICE_SECRET,
        "kind": "rotation",
        "expires_in": expires_in,
        "interval": interval,
        "credential_version_expected": NEW_VERSION,
    }


def _status_payload(
    state: str = "ready", *, expires_in: int = 60, interval: int = 0
) -> dict[str, Any]:
    return {
        "enrollment_id": ENROLLMENT_ID,
        "state": state,
        "expires_in": expires_in,
        "interval": interval,
    }


def _exchange_payload() -> dict[str, Any]:
    return {
        "worker_id": WORKER_ID,
        "api_key": NEW_API_KEY,
        "credential_version": NEW_VERSION,
        "server_url": CANONICAL_SERVER_URL,
        "heartbeat_url": CANONICAL_HEARTBEAT_URL,
        "registration_url": CANONICAL_REGISTRATION_URL,
        "name": HOST_NAME,
        "contract_version": "1.0.0",
    }


def _project(tmp_path: Path, gateway: FakeGateway) -> tuple[Path, Path]:
    credential_path = worker_credential_path(
        (tmp_path / "credentials" / "credential.json").resolve()
    )

    def mutate(raw: dict[str, Any]) -> None:
        raw["host"]["name"] = HOST_NAME
        raw["conductor"]["base_url"] = f"{gateway.origin}/api"
        raw["conductor"]["credential_ref"] = f"file:{tmp_path / 'credentials' / 'credential.json'}"
        raw["conductor"]["auth_mode"] = "basic"
        registration = raw.setdefault("registration", {})
        registration["base_url"] = f"{gateway.origin}/registration"
        registration["worker_id"] = WORKER_ID
        raw["workers"][0]["task_types"] = [TASK_TYPE]

    config_path = write_project(tmp_path, mutate=mutate)
    write_installed_plugins(tmp_path / "state", {"test.fixture": [TASK_TYPE]})
    write_credential(
        credential_path,
        worker_id=WORKER_ID,
        api_key=OLD_API_KEY,
        credential_version=OLD_VERSION,
    )
    return config_path, credential_path


def _invoke(config_path: Path) -> Any:
    return runner.invoke(
        app,
        ["--json", "register", "--rotate", "--timeout", "10"],
        env=env_for_config(config_path),
    )


def _assert_rotate_call(call: dict[str, Any]) -> None:
    assert call["method"] == "POST"
    assert call["path"] == "/registration/v1/rotate"
    assert call["query"] == {}
    assert call["headers"]["apikey"] == OLD_API_KEY
    assert call["headers"]["content-type"] == "application/json"
    assert "x-enrollment-secret" not in call["headers"]
    assert "authorization" not in call["headers"]
    body = call["body"]
    assert isinstance(body, dict)
    assert set(body) == {"worker_version", "hostname", "platform"}
    assert body["worker_version"] == __version__
    assert body["hostname"] == HOSTNAME
    assert body["platform"] in {"linux", "windows", "darwin", "docker"}


def _assert_enrollment_secret_call(call: dict[str, Any], operation: str) -> None:
    assert call["method"] == "POST"
    assert call["path"] == f"/registration/v1/{operation}"
    assert call["query"] == {}
    assert call["headers"]["x-enrollment-secret"] == DEVICE_SECRET
    assert "authorization" not in call["headers"]
    assert "apikey" not in call["headers"]
    assert call["body"] == {"enrollment_id": ENROLLMENT_ID}


def _assert_poll_call(call: dict[str, Any]) -> None:
    assert call["method"] == "GET"
    assert call["path"] == f"/api/tasks/poll/batch/{TASK_TYPE}"
    assert call["query"] == {"workerid": [WORKER_ID], "count": ["0"], "timeout": ["0"]}
    assert call["headers"]["apikey"] == NEW_API_KEY
    assert "x-enrollment-secret" not in call["headers"]
    assert call["body"] is None


def test_rotate_happy_path_claim_status_exchange_probe(
    tmp_path: Path,
    gateway: FakeGateway,
    fake_clock: dict[str, Any],
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    original = credential_path.read_bytes()
    gateway.handlers = {
        ("POST", "/registration/v1/rotate"): lambda request: (202, _rotation_payload(), {}),
        ("POST", "/registration/v1/status"): lambda request: (200, _status_payload(), {}),
        ("POST", "/registration/v1/exchange"): lambda request: (200, _exchange_payload(), {}),
        ("GET", f"/api/tasks/poll/batch/{TASK_TYPE}"): lambda request: (200, [], {}),
    }

    result = _invoke(config_path)

    assert result.exit_code == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    data = payload["data"]
    assert data["rotated"] is True
    assert data["worker_id"] == WORKER_ID
    assert data["credential_version"] == NEW_VERSION
    assert data["fingerprint"] == fingerprint_for(NEW_API_KEY)
    assert data["consumer_name"] == f"worker-{WORKER_ID}-v{NEW_VERSION}"
    assert data["previous_credential_version"] == OLD_VERSION
    assert data["overlap_valid_until"] == OVERLAP_VALID_UNTIL
    combined = result.stdout + result.stderr
    assert OLD_API_KEY not in combined
    assert NEW_API_KEY not in combined
    assert DEVICE_SECRET not in combined

    stored = CredentialStore(credential_path).read()
    assert stored is not None
    assert stored.worker_id == WORKER_ID
    assert stored.api_key == NEW_API_KEY
    assert stored.credential_version == NEW_VERSION
    assert stored.fingerprint == fingerprint_for(NEW_API_KEY)
    assert stored.consumer_name == f"worker-{WORKER_ID}-v{NEW_VERSION}"
    assert stored.server_url == CANONICAL_SERVER_URL
    assert stored.heartbeat_url == CANONICAL_HEARTBEAT_URL
    assert stored.registration_url == CANONICAL_REGISTRATION_URL
    assert stored.rotated_at == ROTATED_AT
    assert stored.previous is not None
    assert stored.previous.api_key == OLD_API_KEY
    assert stored.previous.credential_version == OLD_VERSION
    assert stored.previous.fingerprint == fingerprint_for(OLD_API_KEY)
    assert stored.previous.valid_until == OVERLAP_VALID_UNTIL
    assert credential_path.read_bytes() != original
    assert list(credential_path.parent.glob(".credential-*.tmp")) == []
    if os.name != "nt":
        assert stat.S_IMODE(credential_path.stat().st_mode) == 0o600
    saved = load_config(config_path)
    assert saved.registration.worker_id == WORKER_ID

    paths = [call["path"] for call in gateway.requests]
    assert paths == [
        "/registration/v1/rotate",
        "/registration/v1/status",
        "/registration/v1/exchange",
        f"/api/tasks/poll/batch/{TASK_TYPE}",
    ]
    _assert_rotate_call(gateway.calls("/registration/v1/rotate")[0])
    status_calls = gateway.calls("/registration/v1/status")
    assert len(status_calls) >= 1
    for call in status_calls:
        _assert_enrollment_secret_call(call, "status")
    exchange_calls = gateway.calls("/registration/v1/exchange")
    assert len(exchange_calls) == 1
    _assert_enrollment_secret_call(exchange_calls[0], "exchange")
    poll_calls = gateway.calls(f"/api/tasks/poll/batch/{TASK_TYPE}")
    assert len(poll_calls) == 1
    _assert_poll_call(poll_calls[0])
    assert fake_clock["sleeps"] == []


def _error_handler(status: int, code: str | None, retry_after: str | None = None) -> Any:
    extra = {"Retry-After": retry_after} if retry_after is not None else {}

    def handler(request: dict[str, Any]) -> tuple[int, dict[str, Any], dict[str, str]]:
        del request
        if code is None:
            return status, {"message": "gateway rejected the request"}, extra
        return status, {"error": {"code": code, "message": f"{code} response"}}, extra

    return handler


STAGE_CALLS = {
    "rotate": ("POST", "/registration/v1/rotate"),
    "status": ("POST", "/registration/v1/status"),
    "exchange": ("POST", "/registration/v1/exchange"),
    "poll": ("GET", f"/api/tasks/poll/batch/{TASK_TYPE}"),
}


def _case(
    case_id: str,
    stage: str,
    status: int,
    error_code: str | None,
    expected_code: str,
    expected_exit: int,
    *,
    retry_after: str | None = None,
    expires_in: int = 60,
) -> dict[str, Any]:
    return {
        "id": case_id,
        "stage": stage,
        "status": status,
        "error_code": error_code,
        "expected_code": expected_code,
        "expected_exit": expected_exit,
        "retry_after": retry_after,
        "expires_in": expires_in,
    }


ERROR_CASES = [
    # W4 rotation claim
    _case("w4-401-apisix-native", "rotate", 401, None, "E_AUTH", 6),
    _case("w4-403-worker-not-active", "rotate", 403, "WORKER_NOT_ACTIVE", "E_AUTHORIZATION", 3),
    _case(
        "w4-409-no-active-rotation-request",
        "rotate",
        409,
        "NO_ACTIVE_ROTATION_REQUEST",
        "E_CONFLICT",
        5,
    ),
    _case(
        "w4-409-rotation-in-progress",
        "rotate",
        409,
        "ROTATION_IN_PROGRESS",
        "E_CONFLICT",
        5,
        retry_after="15",
    ),
    _case(
        "w4-410-rotation-request-expired",
        "rotate",
        410,
        "ROTATION_REQUEST_EXPIRED",
        "E_CONFLICT",
        5,
    ),
    _case(
        "w4-429-rate-limited",
        "rotate",
        429,
        "RATE_LIMITED",
        "E_NETWORK",
        7,
        retry_after="5",
    ),
    _case("w4-503-service-unavailable", "rotate", 503, "SERVICE_UNAVAILABLE", "E_NETWORK", 7),
    # W2 rotation enrollment status
    _case("w2-400-invalid-input", "status", 400, "INVALID_INPUT", "E_VALIDATION", 2),
    _case(
        "w2-401-invalid-enrollment-secret",
        "status",
        401,
        "INVALID_ENROLLMENT_SECRET",
        "E_AUTH",
        6,
    ),
    _case(
        "w2-429-rate-limited",
        "status",
        429,
        "RATE_LIMITED",
        "E_NETWORK",
        7,
        retry_after="5",
    ),
    _case(
        "w2-429-enrollment-locked",
        "status",
        429,
        "ENROLLMENT_LOCKED",
        "E_NETWORK",
        7,
        retry_after="300",
    ),
    _case("w2-503-service-unavailable", "status", 503, "SERVICE_UNAVAILABLE", "E_NETWORK", 7),
    # W3 rotation exchange
    _case("w3-400-invalid-input", "exchange", 400, "INVALID_INPUT", "E_VALIDATION", 2),
    _case(
        "w3-401-invalid-enrollment-secret",
        "exchange",
        401,
        "INVALID_ENROLLMENT_SECRET",
        "E_AUTH",
        6,
    ),
    _case(
        "w3-403-enrollment-rejected",
        "exchange",
        403,
        "ENROLLMENT_REJECTED",
        "E_AUTHORIZATION",
        3,
    ),
    _case(
        "w3-409-enrollment-not-ready",
        "exchange",
        409,
        "ENROLLMENT_NOT_READY",
        "E_CONFLICT",
        5,
        retry_after="5",
        expires_in=6,
    ),
    _case(
        "w3-409-enrollment-consumed",
        "exchange",
        409,
        "ENROLLMENT_CONSUMED",
        "E_CONFLICT",
        5,
    ),
    _case(
        "w3-409-enrollment-failed",
        "exchange",
        409,
        "ENROLLMENT_FAILED",
        "E_CONFLICT",
        5,
    ),
    _case(
        "w3-409-enrollment-cancelled",
        "exchange",
        409,
        "ENROLLMENT_CANCELLED",
        "E_CONFLICT",
        5,
    ),
    _case(
        "w3-410-enrollment-expired",
        "exchange",
        410,
        "ENROLLMENT_EXPIRED",
        "E_CONFLICT",
        5,
    ),
    _case(
        "w3-413-payload-too-large",
        "exchange",
        413,
        "PAYLOAD_TOO_LARGE",
        "E_RESOURCE_LIMIT",
        7,
    ),
    _case(
        "w3-415-unsupported-media-type",
        "exchange",
        415,
        "UNSUPPORTED_MEDIA_TYPE",
        "E_VALIDATION",
        2,
    ),
    _case(
        "w3-429-rate-limited",
        "exchange",
        429,
        "RATE_LIMITED",
        "E_NETWORK",
        7,
        retry_after="5",
    ),
    _case("w3-503-service-unavailable", "exchange", 503, "SERVICE_UNAVAILABLE", "E_NETWORK", 7),
    # W7 new-credential verification probe
    _case("w7-401-unauthenticated", "poll", 401, "UNAUTHENTICATED", "E_AUTH", 6),
    _case(
        "w7-403-task-type-not-allowed",
        "poll",
        403,
        "TASK_TYPE_NOT_ALLOWED",
        "E_AUTHORIZATION",
        3,
    ),
    _case("w7-404-task-type-not-found", "poll", 404, "TASK_TYPE_NOT_FOUND", "E_NOT_FOUND", 4),
    _case(
        "w7-426-worker-version-unsupported",
        "poll",
        426,
        "WORKER_VERSION_UNSUPPORTED",
        "E_CONFIG",
        2,
    ),
    _case("w7-429-rate-limited", "poll", 429, "RATE_LIMITED", "E_NETWORK", 7),
    _case("w7-500-internal-error", "poll", 500, "INTERNAL_ERROR", "E_NETWORK", 7),
    _case("w7-502-upstream-error", "poll", 502, "UPSTREAM_ERROR", "E_NETWORK", 7),
    _case(
        "w7-503-assignment-persist-failed",
        "poll",
        503,
        "ASSIGNMENT_PERSIST_FAILED",
        "E_NETWORK",
        7,
    ),
    _case("w7-504-upstream-timeout", "poll", 504, "UPSTREAM_TIMEOUT", "E_NETWORK", 7),
]


@pytest.mark.parametrize("case", ERROR_CASES, ids=[item["id"] for item in ERROR_CASES])
def test_rotate_endpoint_error_mapping(
    case: dict[str, Any],
    tmp_path: Path,
    gateway: FakeGateway,
    fake_clock: dict[str, Any],
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    original = credential_path.read_bytes()
    expires_in = int(case["expires_in"])
    stage = str(case["stage"])

    if stage != "rotate":
        rotation = _rotation_payload(expires_in=expires_in)
        gateway.handlers[("POST", "/registration/v1/rotate")] = lambda request: (202, rotation, {})
    if stage in {"exchange", "poll"}:
        gateway.handlers[("POST", "/registration/v1/status")] = lambda request: (
            200,
            _status_payload(expires_in=expires_in),
            {},
        )
    if stage == "poll":
        gateway.handlers[("POST", "/registration/v1/exchange")] = lambda request: (
            200,
            _exchange_payload(),
            {},
        )
    method, path = STAGE_CALLS[stage]
    gateway.handlers[(method, path)] = _error_handler(
        int(case["status"]), case["error_code"], case["retry_after"]
    )

    result = _invoke(config_path)

    assert result.exit_code == case["expected_exit"], result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == case["expected_code"]
    message = payload["error"]["message"]
    combined = result.stdout + result.stderr
    assert OLD_API_KEY not in combined
    assert NEW_API_KEY not in combined
    assert DEVICE_SECRET not in combined
    assert credential_path.read_bytes() == original
    assert load_config(config_path).registration.worker_id == WORKER_ID

    rotate_calls = gateway.calls("/registration/v1/rotate")
    status_calls = gateway.calls("/registration/v1/status")
    exchange_calls = gateway.calls("/registration/v1/exchange")
    poll_calls = gateway.calls(f"/api/tasks/poll/batch/{TASK_TYPE}")

    if stage == "rotate":
        assert len(rotate_calls) == 1
        _assert_rotate_call(rotate_calls[0])
        assert status_calls == []
        assert exchange_calls == []
        assert poll_calls == []
        assert len(gateway.requests) == 1
        if case["id"] == "w4-401-apisix-native":
            assert "HTTP 401" in message
        if case["id"] == "w4-409-rotation-in-progress":
            assert "Retry after 15s" in message
        if int(case["status"]) >= 500:
            assert "outcome is unknown" in message
            assert WORKER_ID in message
        return

    assert len(rotate_calls) == 1
    _assert_rotate_call(rotate_calls[0])

    if stage == "status":
        assert len(status_calls) >= 1
        for call in status_calls:
            _assert_enrollment_secret_call(call, "status")
        assert exchange_calls == []
        assert poll_calls == []
        if case["id"] in {
            "w2-400-invalid-input",
            "w2-401-invalid-enrollment-secret",
        }:
            assert len(status_calls) == 1
            assert fake_clock["sleeps"] == []
        if case["id"] == "w2-429-enrollment-locked":
            assert len(status_calls) == 1
            assert fake_clock["sleeps"] == []
        if case["id"] == "w2-429-rate-limited":
            assert len(status_calls) >= 2
            assert fake_clock["sleeps"][0] == 5.0
        if case["id"] == "w2-503-service-unavailable":
            assert len(status_calls) >= 2
            assert fake_clock["sleeps"]
        return

    assert len(status_calls) == 1
    _assert_enrollment_secret_call(status_calls[0], "status")

    if stage == "exchange":
        assert poll_calls == []
        assert len(exchange_calls) >= 1
        for call in exchange_calls:
            _assert_enrollment_secret_call(call, "exchange")
        if case["id"] == "w3-409-enrollment-not-ready":
            assert len(exchange_calls) == 2
            assert fake_clock["sleeps"] == [5.0]
        else:
            assert len(exchange_calls) == 1
        if case["id"] in {"w3-429-rate-limited", "w3-503-service-unavailable"}:
            assert "outcome is unknown" in message
        if case["id"] == "w3-409-enrollment-consumed":
            assert "current credential record was kept" in message
            assert "not delivered again" in message
        if case["id"] == "w3-403-enrollment-rejected":
            assert "Rotation enrollment was rejected" in message
        return

    assert len(exchange_calls) == 1
    _assert_enrollment_secret_call(exchange_calls[0], "exchange")
    assert len(poll_calls) == 1
    _assert_poll_call(poll_calls[0])
    assert [call["path"] for call in gateway.requests] == [
        "/registration/v1/rotate",
        "/registration/v1/status",
        "/registration/v1/exchange",
        f"/api/tasks/poll/batch/{TASK_TYPE}",
    ]
