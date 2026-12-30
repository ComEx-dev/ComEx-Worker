"""Exercise the register wire and install contract in docs/architecture/02-registration-client.md."""

from __future__ import annotations

import hashlib
import json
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
from comex_worker.credentials.store import CredentialStore
from comex_worker.registration.client import RegistrationClient
from tests.fakes import make_task
from tests.helpers import (
    env_for_config,
    worker_credential_path,
    write_installed_plugins,
    write_project,
)

runner = CliRunner()

ENROLLMENT_ID = "11111111-1111-4111-8111-111111111111"
WORKER_ID = "22222222-2222-4222-8222-222222222222"
DEVICE_SECRET = "es_" + "C" * 43
API_KEY = "cw_" + "D" * 43
USER_CODE = "ABCD-EFGH"
VERIFICATION_URI = f"https://conductor.hecvncomex.com/workers/register?code={USER_CODE}"
HOSTNAME = "cli-endpoint-register-test-host"
HOST_NAME = "cli-endpoint-register-test"
TASK_TYPE = "comex.sql.query"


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
                    "query": parse_qs(parts.query, keep_blank_values=True),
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


@pytest.fixture
def browser_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url: calls.append(url) or True)
    return calls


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


def _request_payload(*, expires_in: int = 60, interval: int = 0) -> dict[str, Any]:
    return {
        "enrollment_id": ENROLLMENT_ID,
        "device_secret": DEVICE_SECRET,
        "user_code": USER_CODE,
        "verification_uri": VERIFICATION_URI,
        "expires_in": expires_in,
        "interval": interval,
    }


def _status_payload(
    state: str = "ready", *, expires_in: int = 60, interval: int = 0
) -> dict[str, Any]:
    return {
        "enrollment_id": ENROLLMENT_ID,
        "state": state,
        "user_code": USER_CODE,
        "expires_in": expires_in,
        "interval": interval,
    }


def _exchange_payload() -> dict[str, Any]:
    return {
        "worker_id": WORKER_ID,
        "api_key": API_KEY,
        "credential_version": 1,
        "server_url": CANONICAL_SERVER_URL,
        "heartbeat_url": CANONICAL_HEARTBEAT_URL,
        "registration_url": CANONICAL_REGISTRATION_URL,
        "name": HOST_NAME,
        "contract_version": "1.0.0",
    }


def _project(
    tmp_path: Path, gateway: FakeGateway, *, task_types: tuple[str, ...] | None = None
) -> tuple[Path, Path]:
    base_credential_path = (tmp_path / "credentials" / "credential.json").resolve()
    credential_path = worker_credential_path(base_credential_path)

    def mutate(raw: dict[str, Any]) -> None:
        raw["host"]["name"] = HOST_NAME
        raw["conductor"]["base_url"] = f"{gateway.origin}/api"
        raw["conductor"]["credential_ref"] = f"file:{base_credential_path}"
        raw["conductor"]["auth_mode"] = "basic"
        raw.setdefault("registration", {})["base_url"] = f"{gateway.origin}/registration"
        raw["workers"][0]["task_types"] = list(task_types or (TASK_TYPE,))

    path = write_project(tmp_path, mutate=mutate)
    write_installed_plugins(tmp_path / "state", {"test.fixture": list(task_types or (TASK_TYPE,))})
    return path, credential_path


def _invoke(config_path: Path) -> Any:
    return runner.invoke(
        app,
        [
            "--json",
            "register",
            "--headless",
            "--timeout",
            "10",
        ],
        env=env_for_config(config_path),
    )


def _assert_enrollment_request(call: dict[str, Any], config: Any) -> None:
    assert call["method"] == "POST"
    assert call["path"] == "/registration/v1/request"
    assert call["query"] == {}
    assert "authorization" not in call["headers"]
    assert "apikey" not in call["headers"]
    assert "x-enrollment-secret" not in call["headers"]
    assert call["headers"]["content-type"] == "application/json"
    body = call["body"]
    assert isinstance(body, dict)
    assert set(body) == {
        "name",
        "hostname",
        "platform",
        "worker_version",
        "requested_task_types",
    }
    assert body["name"] == (config.workers[0].name or config.workers[0].id)
    assert body["hostname"] == HOSTNAME
    assert body["platform"] in {"linux", "windows", "darwin", "docker"}
    assert body["worker_version"] == __version__
    assert body["requested_task_types"] == sorted(
        {task for worker in config.workers for task in worker.task_types}
    )


def _assert_enrollment_secret_call(call: dict[str, Any], operation: str) -> None:
    assert call["method"] == "POST"
    assert call["path"] == f"/registration/v1/{operation}"
    assert call["query"] == {}
    assert call["headers"]["x-enrollment-secret"] == DEVICE_SECRET
    assert call["headers"]["content-type"] == "application/json"
    assert "authorization" not in call["headers"]
    assert "apikey" not in call["headers"]
    assert call["body"] == {"enrollment_id": ENROLLMENT_ID}


def _assert_poll_call(call: dict[str, Any]) -> None:
    assert call["method"] == "GET"
    assert call["path"] == f"/api/tasks/poll/batch/{TASK_TYPE}"
    assert call["query"] == {"workerid": [WORKER_ID], "count": ["0"], "timeout": ["0"]}
    assert call["headers"]["apikey"] == API_KEY
    assert "authorization" not in call["headers"]
    assert "x-enrollment-secret" not in call["headers"]
    assert call["body"] is None


def test_register_happy_path_request_status_exchange_probe(
    tmp_path: Path,
    gateway: FakeGateway,
    fake_clock: dict[str, Any],
    browser_calls: list[str],
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    config = load_config(config_path)
    states = iter(["pending", "approved", "provisioning", "ready"])
    probe_state: list[tuple[bool, str | None]] = []

    def probe(_request: dict[str, Any]) -> tuple[int, list[object], dict[str, str]]:
        probe_state.append(
            (credential_path.exists(), load_config(config_path).registration.worker_id)
        )
        return 200, [], {}

    gateway.handlers = {
        ("POST", "/registration/v1/request"): lambda request: (201, _request_payload(), {}),
        ("POST", "/registration/v1/status"): lambda request: (
            200,
            _status_payload(next(states, "ready")),
            {},
        ),
        ("POST", "/registration/v1/exchange"): lambda request: (200, _exchange_payload(), {}),
        ("GET", f"/api/tasks/poll/batch/{TASK_TYPE}"): probe,
    }

    result = _invoke(config_path)

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    data = payload["data"]
    assert data["worker_id"] == WORKER_ID
    assert data["credential_version"] == 1
    assert data["fingerprint"] == f"sha256:{hashlib.sha256(API_KEY.encode()).hexdigest()}"
    assert probe_state == [(False, None)]
    assert data["consumer_name"] == f"worker-{WORKER_ID}-v1"
    assert data["enrolled"] is True
    combined = result.stdout + result.stderr
    assert DEVICE_SECRET not in combined
    assert API_KEY not in combined
    assert USER_CODE in result.stderr
    assert VERIFICATION_URI in result.stderr
    assert browser_calls == []

    stored = CredentialStore(credential_path).read()
    assert stored is not None
    assert stored.worker_id == WORKER_ID
    assert stored.api_key == API_KEY
    assert stored.credential_version == 1
    assert stored.fingerprint == data["fingerprint"]
    assert stored.consumer_name == f"worker-{WORKER_ID}-v1"
    assert stored.server_url == CANONICAL_SERVER_URL
    assert stored.heartbeat_url == CANONICAL_HEARTBEAT_URL
    assert stored.registration_url == CANONICAL_REGISTRATION_URL
    assert stored.previous is None
    saved = load_config(config_path)
    assert saved.registration.worker_id == WORKER_ID

    paths = [call["path"] for call in gateway.requests]
    assert paths == [
        "/registration/v1/request",
        "/registration/v1/status",
        "/registration/v1/status",
        "/registration/v1/status",
        "/registration/v1/status",
        "/registration/v1/exchange",
        f"/api/tasks/poll/batch/{TASK_TYPE}",
    ]
    request_call = gateway.calls("/registration/v1/request")[0]
    _assert_enrollment_request(request_call, config)
    status_calls = gateway.calls("/registration/v1/status")
    for call in status_calls:
        _assert_enrollment_secret_call(call, "status")
    exchange_calls = gateway.calls("/registration/v1/exchange")
    assert len(exchange_calls) == 1
    _assert_enrollment_secret_call(exchange_calls[0], "exchange")
    poll_calls = gateway.calls(f"/api/tasks/poll/batch/{TASK_TYPE}")
    assert len(poll_calls) == 1
    _assert_poll_call(poll_calls[0])


def _error_handler(status: int, code: str | None, retry_after: str | None = None) -> Any:
    extra = {"Retry-After": retry_after} if retry_after is not None else {}
    if code is None:
        payload = {"message": "Invalid API key"}
    else:
        payload = {"error": {"code": code, "message": f"{code} response"}}

    def handler(_request: dict[str, Any]) -> tuple[int, dict[str, Any], dict[str, str]]:
        return status, payload, extra

    return handler


STAGE_CALLS = {
    "request": ("POST", "/registration/v1/request"),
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
    # W1 enrollment request
    _case("w1-400-invalid-input", "request", 400, "INVALID_INPUT", "E_VALIDATION", 2),
    _case(
        "w1-400-unknown-task-type",
        "request",
        400,
        "UNKNOWN_TASK_TYPE",
        "E_VALIDATION",
        2,
    ),
    _case(
        "w1-413-payload-too-large",
        "request",
        413,
        "PAYLOAD_TOO_LARGE",
        "E_RESOURCE_LIMIT",
        7,
    ),
    _case(
        "w1-415-unsupported-media-type",
        "request",
        415,
        "UNSUPPORTED_MEDIA_TYPE",
        "E_VALIDATION",
        2,
    ),
    _case(
        "w1-429-rate-limited",
        "request",
        429,
        "RATE_LIMITED",
        "E_NETWORK",
        7,
        retry_after="1",
    ),
    _case(
        "w1-503-service-unavailable",
        "request",
        503,
        "SERVICE_UNAVAILABLE",
        "E_NETWORK",
        7,
        retry_after="1",
    ),
    # W2 enrollment status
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
        retry_after="120",
    ),
    _case(
        "w2-503-service-unavailable",
        "status",
        503,
        "SERVICE_UNAVAILABLE",
        "E_NETWORK",
        7,
    ),
    # W3 enrollment exchange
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
    _case(
        "w3-503-service-unavailable",
        "exchange",
        503,
        "SERVICE_UNAVAILABLE",
        "E_NETWORK",
        7,
    ),
    # W7 credential-verification probe
    _case(
        "w7-400-poll-count-exceeded",
        "poll",
        400,
        "POLL_COUNT_EXCEEDED",
        "E_VALIDATION",
        2,
    ),
    _case(
        "w7-400-poll-timeout-exceeded",
        "poll",
        400,
        "POLL_TIMEOUT_EXCEEDED",
        "E_VALIDATION",
        2,
    ),
    _case("w7-401-apisix-native", "poll", 401, None, "E_AUTH", 6),
    _case(
        "w7-403-task-type-not-allowed",
        "poll",
        403,
        "TASK_TYPE_NOT_ALLOWED",
        "E_AUTHORIZATION",
        3,
    ),
    _case(
        "w7-404-task-type-not-found",
        "poll",
        404,
        "TASK_TYPE_NOT_FOUND",
        "E_NOT_FOUND",
        4,
    ),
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
    _case("w7-200-unexpected-task", "poll", 200, None, "E_NETWORK", 7),
]


@pytest.mark.parametrize("case", ERROR_CASES, ids=[item["id"] for item in ERROR_CASES])
def test_register_rejects_endpoint_failures(
    case: dict[str, Any],
    tmp_path: Path,
    gateway: FakeGateway,
    fake_clock: dict[str, Any],
    browser_calls: list[str],
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    config = load_config(config_path)
    expires_in = int(case["expires_in"])
    stage = str(case["stage"])

    if stage != "request":
        gateway.handlers[("POST", "/registration/v1/request")] = lambda request: (
            201,
            _request_payload(expires_in=expires_in),
            {},
        )
    if stage in {"exchange", "poll"}:
        gateway.handlers[("POST", "/registration/v1/status")] = lambda request: (
            200,
            _status_payload("ready", expires_in=expires_in),
            {},
        )
    if stage == "poll":
        gateway.handlers[("POST", "/registration/v1/exchange")] = lambda request: (
            200,
            _exchange_payload(),
            {},
        )
    method, path = STAGE_CALLS[stage]
    if case["id"] == "w7-200-unexpected-task":
        gateway.handlers[(method, path)] = lambda _request: (
            200,
            [
                make_task(
                    TASK_TYPE, {"resource_id": "demo-sales", "sql": "SELECT order_id FROM sales"}
                )
            ],
            {},
        )
    else:
        gateway.handlers[(method, path)] = _error_handler(
            case["status"], case["error_code"], case["retry_after"]
        )

    result = _invoke(config_path)

    assert result.exit_code == case["expected_exit"], result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == case["expected_code"]
    combined = result.stdout + result.stderr
    assert DEVICE_SECRET not in combined
    assert API_KEY not in combined
    assert not credential_path.exists()
    assert load_config(config_path).registration.worker_id is None
    assert browser_calls == []

    request_calls = gateway.calls("/registration/v1/request")
    status_calls = gateway.calls("/registration/v1/status")
    exchange_calls = gateway.calls("/registration/v1/exchange")
    poll_calls = gateway.calls(f"/api/tasks/poll/batch/{TASK_TYPE}")

    if stage == "request":
        if case["status"] in {429, 503}:
            assert len(request_calls) == 3
            assert fake_clock["sleeps"] == [1.0, 1.0]
        else:
            assert len(request_calls) == 1
        for call in request_calls:
            _assert_enrollment_request(call, config)
        assert len(gateway.requests) == len(request_calls)
        return

    assert len(request_calls) == 1
    _assert_enrollment_request(request_calls[0], config)

    if stage == "status":
        assert len(status_calls) >= 1
        for call in status_calls:
            _assert_enrollment_secret_call(call, "status")
        assert gateway.requests == request_calls + status_calls
        if case["id"] in {
            "w2-400-invalid-input",
            "w2-401-invalid-enrollment-secret",
            "w2-429-enrollment-locked",
        }:
            assert len(status_calls) == 1
        if case["id"] == "w2-429-enrollment-locked":
            assert fake_clock["sleeps"] == []
            assert "wait 120s" in payload["error"]["message"]
        if case["id"] == "w2-429-rate-limited":
            assert len(status_calls) >= 2
            assert fake_clock["sleeps"]
            assert fake_clock["sleeps"][0] == 5.0
        if case["id"] == "w2-503-service-unavailable":
            assert len(status_calls) >= 2
            assert fake_clock["sleeps"]
        return

    assert len(status_calls) == 1
    _assert_enrollment_secret_call(status_calls[0], "status")

    if stage == "exchange":
        assert len(exchange_calls) >= 1
        for call in exchange_calls:
            _assert_enrollment_secret_call(call, "exchange")
        assert gateway.requests == request_calls + status_calls + exchange_calls
        if case["id"] == "w3-409-enrollment-not-ready":
            assert len(exchange_calls) == 2
            assert fake_clock["sleeps"] == [5.0]
        else:
            assert len(exchange_calls) == 1
        return

    assert len(exchange_calls) == 1
    _assert_enrollment_secret_call(exchange_calls[0], "exchange")
    assert len(poll_calls) == 1
    _assert_poll_call(poll_calls[0])
    assert [call["path"] for call in gateway.requests] == [
        "/registration/v1/request",
        "/registration/v1/status",
        "/registration/v1/exchange",
        f"/api/tasks/poll/batch/{TASK_TYPE}",
    ]


@pytest.mark.parametrize(
    ("status", "response", "expected_code", "expected_exit", "policy_mismatch"),
    [
        pytest.param(
            403,
            {"error": {"code": "TASK_TYPE_NOT_ALLOWED", "message": "Task type not allowed"}},
            "E_AUTHORIZATION",
            3,
            True,
            id="narrower-approval",
        ),
        pytest.param(
            403,
            {"error": {"code": "WORKER_NOT_ACTIVE", "message": "Worker is not active"}},
            "E_AUTHORIZATION",
            3,
            False,
            id="inactive-worker",
        ),
        pytest.param(
            403, {"message": "Forbidden"}, "E_AUTHORIZATION", 3, False, id="native-forbidden"
        ),
        pytest.param(
            401, {"message": "Invalid API key in request"}, "E_AUTH", 6, False, id="native-401"
        ),
    ],
)
def test_issue_22_register_probe_failure_guides_only_task_policy_mismatch(
    status: int,
    response: dict[str, Any],
    expected_code: str,
    expected_exit: int,
    policy_mismatch: bool,
    tmp_path: Path,
    gateway: FakeGateway,
) -> None:
    approved_task_type = "comex.sql.extract"
    config_path, credential_path = _project(
        tmp_path, gateway, task_types=(TASK_TYPE, approved_task_type)
    )
    original_config = config_path.read_bytes()
    gateway.handlers = {
        ("POST", "/registration/v1/request"): lambda _: (201, _request_payload(), {}),
        ("POST", "/registration/v1/status"): lambda _: (200, _status_payload(), {}),
        ("POST", "/registration/v1/exchange"): lambda _: (200, _exchange_payload(), {}),
        ("GET", f"/api/tasks/poll/batch/{TASK_TYPE}"): lambda _: (status, response, {}),
    }
    if policy_mismatch:
        gateway.handlers[("GET", f"/api/tasks/poll/batch/{approved_task_type}")] = lambda _: (
            200,
            [],
            {},
        )

    result = _invoke(config_path)

    assert result.exit_code == expected_exit, result.output
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    error = payload["error"]
    assert error["code"] == expected_code
    assert error["retryable"] is False
    message = error["message"]
    if policy_mismatch:
        assert f"task type '{TASK_TYPE}' was not approved" in message
        assert "The enrollment exchange succeeded and cannot be repeated" in message
        assert "workers[].task_types" in message
        assert f"revoke worker {WORKER_ID} in Worker Management" in message
        assert "then run 'comex-worker register' for a fresh enrollment" in message
    else:
        assert "new API key" in message
        assert "fresh enrollment" not in message
    assert not credential_path.exists()
    assert config_path.read_bytes() == original_config
    assert API_KEY not in result.output
    assert DEVICE_SECRET not in result.output
    request, status_call, exchange, probe = gateway.requests
    assert request["body"]["requested_task_types"] == [approved_task_type, TASK_TYPE]
    _assert_enrollment_secret_call(status_call, "status")
    _assert_enrollment_secret_call(exchange, "exchange")
    _assert_poll_call(probe)
