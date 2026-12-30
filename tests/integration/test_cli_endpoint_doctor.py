from __future__ import annotations

import asyncio
import errno
import json
import threading
import uuid
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from typer.testing import CliRunner

from comex_worker.cli.app import app
from tests.helpers import (
    env_for_config,
    worker_credential_path,
    write_credential,
    write_installed_plugins,
    write_project,
)

runner = CliRunner()

TASK_TYPE = "comex.sql.query"
POLL_PATH = f"/api/tasks/poll/batch/{TASK_TYPE}"
WORKER_ID = "22222222-2222-4222-8222-222222222222"
API_KEY = "cw_" + "F" * 43
BASIC_REALM = 'Basic realm="gateway"'


class FakeGateway:
    """Scripted gateway recording method, path, query and headers for doctor probes."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.preflight_response: tuple[int, Any, dict[str, str]] = (
            401,
            {"message": "Invalid API key"},
            {},
        )
        self.auth_response: tuple[int, Any, dict[str, str]] = (200, [], {})
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_GET(self) -> None:
                parts = urlsplit(self.path)
                headers = {key.lower(): value for key, value in self.headers.items()}
                record = {
                    "method": "GET",
                    "path": parts.path,
                    "raw_query": parts.query,
                    "query": parse_qs(parts.query),
                    "headers": headers,
                }
                with fake.lock:
                    fake.requests.append(record)
                if "apikey" in headers:
                    status, payload, extra = fake.auth_response
                else:
                    status, payload, extra = fake.preflight_response
                data = b"" if payload is None else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.end_headers()
                if data:
                    self.wfile.write(data)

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


def _project(tmp_path: Path, gateway: FakeGateway) -> tuple[Path, Path]:
    base_credential_path = (tmp_path / "credentials" / "credential.json").resolve()
    credential_path = worker_credential_path(base_credential_path)

    def mutate(raw: dict[str, Any]) -> None:
        conductor = raw["conductor"]
        conductor.pop("auth_mode")
        conductor.pop("username")
        conductor.pop("password_ref")
        conductor["credential_ref"] = f"file:{base_credential_path}"
        raw["registration"] = {"worker_id": WORKER_ID}
        raw["workers"][0]["task_types"] = [TASK_TYPE]

    config_path = write_project(tmp_path, conductor_url=f"{gateway.origin}/api", mutate=mutate)
    write_installed_plugins(tmp_path / "state", {"test.fixture": [TASK_TYPE]})
    write_credential(credential_path, worker_id=WORKER_ID, api_key=API_KEY)
    return config_path, credential_path


def _invoke(config_path: Path, *args: str) -> Any:
    return runner.invoke(
        app,
        ["--json", "doctor", "--skip-sql", *args],
        env=env_for_config(config_path),
    )


def _result(result: Any) -> dict[str, Any]:
    payload = json.loads(result.stdout)
    assert payload["ok"] is True, result.stdout + result.stderr
    return payload["data"]


def _checks(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {check["name"]: check for check in data["checks"]}


def _assert_preflight_request(call: dict[str, Any]) -> None:
    assert call["method"] == "GET"
    assert call["path"] == POLL_PATH
    assert call["query"] == {"count": ["0"], "timeout": ["0"]}
    assert "apikey" not in call["headers"]
    assert "authorization" not in call["headers"]
    assert "x-enrollment-secret" not in call["headers"]
    assert API_KEY not in call["raw_query"]


def _assert_auth_request(call: dict[str, Any]) -> None:
    assert call["method"] == "GET"
    assert call["path"] == POLL_PATH
    assert call["query"] == {
        "workerid": [WORKER_ID],
        "count": ["0"],
        "timeout": ["0"],
    }
    assert uuid.UUID(call["query"]["workerid"][0]) == uuid.UUID(WORKER_ID)
    assert call["headers"]["apikey"] == API_KEY
    assert "authorization" not in call["headers"]
    assert "x-enrollment-secret" not in call["headers"]
    assert API_KEY not in call["raw_query"]


def test_doctor_happy_path_probes_poll_route_without_claiming(
    tmp_path: Path, gateway: FakeGateway
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    credential_before = credential_path.read_bytes()

    result = _invoke(config_path)

    assert result.exit_code == 0, result.stdout + result.stderr
    data = _result(result)
    assert data["healthy"] is True
    checks = _checks(data)
    assert checks["tls_conductor"]["status"] == "pass"
    assert checks["tls_conductor"]["category"] == "tls"
    assert checks["conductor_auth"]["status"] == "pass"
    assert checks["conductor_auth"]["category"] == "authentication"
    assert checks["clock"]["status"] in {"pass", "warn"}
    assert data["network"]["status_code"] == 401
    assert data["network"]["auth_status_code"] == 200

    assert len(gateway.requests) == 2
    _assert_preflight_request(gateway.requests[0])
    _assert_auth_request(gateway.requests[1])
    assert all(call["query"]["count"] == ["0"] for call in gateway.requests)
    assert API_KEY not in result.stdout + result.stderr
    assert credential_path.read_bytes() == credential_before


def _auth_error_case(
    case_id: str, status: int, code: str, category: str, retryable: bool
) -> dict[str, Any]:
    return {
        "id": case_id,
        "status": status,
        "code": code,
        "category": category,
        "retryable": retryable,
    }


AUTH_ERROR_CASES = [
    _auth_error_case("400-poll-count-exceeded", 400, "POLL_COUNT_EXCEEDED", "http_4xx", False),
    _auth_error_case("400-poll-timeout-exceeded", 400, "POLL_TIMEOUT_EXCEEDED", "http_4xx", False),
    _auth_error_case("401-apisix-native", 401, "UNAUTHENTICATED", "http_401", False),
    _auth_error_case("403-task-type-not-allowed", 403, "TASK_TYPE_NOT_ALLOWED", "http_403", False),
    _auth_error_case("404-task-type-not-found", 404, "TASK_TYPE_NOT_FOUND", "http_4xx", False),
    _auth_error_case(
        "426-worker-version-unsupported", 426, "WORKER_VERSION_UNSUPPORTED", "http_426", False
    ),
    _auth_error_case("429-rate-limited", 429, "RATE_LIMITED", "http_429", True),
    _auth_error_case("500-internal-error", 500, "INTERNAL_ERROR", "http_5xx", True),
    _auth_error_case("502-upstream-error", 502, "UPSTREAM_ERROR", "http_5xx", True),
    _auth_error_case(
        "503-assignment-persist-failed", 503, "ASSIGNMENT_PERSIST_FAILED", "http_5xx", True
    ),
    _auth_error_case("504-upstream-timeout", 504, "UPSTREAM_TIMEOUT", "http_5xx", True),
]


@pytest.mark.parametrize("case", AUTH_ERROR_CASES, ids=[item["id"] for item in AUTH_ERROR_CASES])
def test_doctor_authenticated_probe_error_maps_to_conductor_auth_failure(
    case: dict[str, Any], tmp_path: Path, gateway: FakeGateway
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    credential_before = credential_path.read_bytes()
    status = int(case["status"])
    if status == 401:
        gateway.auth_response = (401, {"message": "Invalid API key"}, {})
    else:
        extra = {"Retry-After": "1"} if status in {429, 503, 504} else {}
        gateway.auth_response = (
            status,
            {
                "error": {
                    "code": case["code"],
                    "message": f"{case['code']} response",
                    "request_id": "req-doctor-1",
                }
            },
            extra,
        )

    result = _invoke(config_path)

    assert result.exit_code == 1, result.stdout + result.stderr
    data = _result(result)
    assert data["healthy"] is False
    checks = _checks(data)
    assert checks["tls_conductor"]["status"] == "pass"
    auth = checks["conductor_auth"]
    assert auth["status"] == "fail"
    assert auth["category"] == "authentication"
    assert auth["evidence"] == "measured"
    if status == 426:
        assert "426" in auth["cause"]
        assert "WORKER_VERSION_UNSUPPORTED" in auth["cause"]
    else:
        assert auth["cause"] == case["category"]
    assert auth["retryable"] is case["retryable"]
    assert data["network"]["auth_status_code"] == status
    assert data["network"]["auth_failure_category"] == case["category"]
    if status == 426:
        remediation = (auth["remediation"] or "").lower()
        assert "upgrade" in remediation
        assert "runbook" in remediation
    assert API_KEY not in result.stdout + result.stderr
    assert credential_path.read_bytes() == credential_before

    assert len(gateway.requests) == 2
    _assert_preflight_request(gateway.requests[0])
    _assert_auth_request(gateway.requests[1])


PREFLIGHT_ERROR_CASES = [
    {
        "id": "403-forbidden-response",
        "status": 403,
        "category": "http_403",
        "www_authenticate": None,
    },
    {
        "id": "500-gateway-error-response",
        "status": 500,
        "category": "http_5xx",
        "www_authenticate": None,
    },
    {
        "id": "200-misrouted-response",
        "status": 200,
        "category": "unexpected_status",
        "www_authenticate": None,
    },
    {
        "id": "401-basic-auth-realm",
        "status": 401,
        "category": "basic_auth_challenge",
        "www_authenticate": BASIC_REALM,
    },
]


@pytest.mark.parametrize(
    "case", PREFLIGHT_ERROR_CASES, ids=[item["id"] for item in PREFLIGHT_ERROR_CASES]
)
def test_doctor_preflight_failure_fails_tls_check(
    case: dict[str, Any], tmp_path: Path, gateway: FakeGateway
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    credential_before = credential_path.read_bytes()
    extra = (
        {"WWW-Authenticate": case["www_authenticate"]}
        if case["www_authenticate"] is not None
        else {}
    )
    payload: Any = [] if case["status"] == 200 else {"message": "gateway response"}
    gateway.preflight_response = (int(case["status"]), payload, extra)

    result = _invoke(config_path)

    assert result.exit_code == 1, result.stdout + result.stderr
    data = _result(result)
    assert data["healthy"] is False
    checks = _checks(data)
    tls = checks["tls_conductor"]
    assert tls["status"] == "fail"
    assert tls["category"] == "tls"
    assert tls["cause"] == case["category"]
    assert checks["conductor_auth"]["status"] == "pass"
    assert data["network"]["status_code"] == case["status"]
    assert data["network"]["tls_failure_category"] == case["category"]
    if case["category"] == "basic_auth_challenge":
        assert "APISIX key-auth" in (tls["remediation"] or "")
    assert API_KEY not in result.stdout + result.stderr
    assert credential_path.read_bytes() == credential_before

    assert len(gateway.requests) == 2
    _assert_preflight_request(gateway.requests[0])
    _assert_auth_request(gateway.requests[1])


def test_doctor_preflight_unreachable_fails_tls_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gateway_host, gateway_port = "127.0.0.1", 8080
    create_connection = asyncio.BaseEventLoop.create_connection

    async def refuse_gateway_connection(
        loop: asyncio.BaseEventLoop,
        protocol_factory: Callable[[], asyncio.BaseProtocol],
        host: str | None = None,
        port: int | None = None,
        **kwargs: Any,
    ) -> tuple[asyncio.Transport, asyncio.BaseProtocol]:
        if (host, port) == (gateway_host, gateway_port):
            raise ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused")
        return await create_connection(loop, protocol_factory, host, port, **kwargs)

    # Refuse the dial shared by the raw TCP check and HTTP probes, before the OS can time out.
    monkeypatch.setattr(asyncio.BaseEventLoop, "create_connection", refuse_gateway_connection)
    base_credential_path = (tmp_path / "credentials" / "credential.json").resolve()
    credential_path = worker_credential_path(base_credential_path)

    def mutate(raw: dict[str, Any]) -> None:
        conductor = raw["conductor"]
        conductor.pop("auth_mode")
        conductor.pop("username")
        conductor.pop("password_ref")
        conductor["credential_ref"] = f"file:{base_credential_path}"
        conductor["trust_env"] = False
        raw["registration"] = {"worker_id": WORKER_ID}
        raw["workers"][0]["task_types"] = [TASK_TYPE]

    config_path = write_project(
        tmp_path, conductor_url=f"http://{gateway_host}:{gateway_port}/api", mutate=mutate
    )
    write_installed_plugins(tmp_path / "state", {"test.fixture": [TASK_TYPE]})
    write_credential(credential_path, worker_id=WORKER_ID, api_key=API_KEY)
    credential_before = credential_path.read_bytes()

    result = _invoke(config_path)

    assert result.exit_code == 1, result.stdout + result.stderr
    data = _result(result)
    assert data["healthy"] is False
    checks = _checks(data)
    assert checks["tcp_conductor"]["status"] == "fail"
    assert checks["tls_conductor"]["status"] == "fail"
    assert checks["tls_conductor"]["cause"] == "connect"
    assert checks["conductor_auth"]["status"] == "fail"
    assert data["network"]["tls_failure_category"] == "connect"
    assert data["network"]["auth_failure_category"] == "connect"
    assert API_KEY not in result.stdout + result.stderr
    assert credential_path.read_bytes() == credential_before


def test_doctor_offline_skips_network_checks_without_http(
    tmp_path: Path, gateway: FakeGateway
) -> None:
    config_path, credential_path = _project(tmp_path, gateway)
    credential_before = credential_path.read_bytes()

    result = _invoke(config_path, "--offline")

    assert result.exit_code == 0, result.stdout + result.stderr
    data = _result(result)
    assert data["healthy"] is True
    checks = _checks(data)
    assert checks["network"]["status"] == "skip"
    for name in ("tls_conductor", "conductor_auth", "tcp_conductor", "dns_conductor", "clock"):
        assert name not in checks
    assert data["network"]["skipped"] is True
    assert data["network"]["timings_ms"] == {}
    assert gateway.requests == []
    assert API_KEY not in result.stdout + result.stderr
    assert credential_path.read_bytes() == credential_before
