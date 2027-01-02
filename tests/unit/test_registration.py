from __future__ import annotations

import json
import os
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from comex_worker.core.config import load_config
from comex_worker.core.constants import (
    CANONICAL_HEARTBEAT_URL,
    CANONICAL_REGISTRATION_URL,
    CANONICAL_SERVER_URL,
    CONTRACT_VERSION,
    VERSION,
)
from comex_worker.core.errors import (
    ConfigError,
    ConflictError,
    NetworkError,
    RequestValidationError,
    StorageError,
)
from comex_worker.credentials.store import CredentialRecord, CredentialStore, fingerprint_for
from comex_worker.registration.client import RegistrationClient
from comex_worker.registration.enroll import (
    build_enrollment_request,
    verification_uri_with_name,
)
from comex_worker.registration.models import EnrollmentRequest, EnrollmentSession
from tests.helpers import worker_credential_path, write_installed_plugins, write_project

ENROLLMENT_ID = "11111111-1111-4111-8111-111111111111"
WORKER_ID = "22222222-2222-4222-8222-222222222222"
DEVICE_SECRET = "es_" + "A" * 43
API_KEY = "cw_" + "B" * 43
USER_CODE = "ABCD-EFGH"
VERIFICATION_URI = f"https://conductor.hecvncomex.com/workers/register?code={USER_CODE}"


def test_verification_uri_with_name_round_trips_special_characters() -> None:
    name = 'Sales Ops & "APAC" / #1'
    uri = verification_uri_with_name(VERIFICATION_URI, name)
    assert uri == (
        "https://conductor.hecvncomex.com/workers/register"
        "?code=ABCD-EFGH&name=Sales+Ops+%26+%22APAC%22+%2F+%231"
    )
    parts = urlsplit(uri)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == (
        "https://conductor.hecvncomex.com/workers/register"
    )
    assert parse_qs(parts.query) == {"code": [USER_CODE], "name": [name]}
    assert verification_uri_with_name(VERIFICATION_URI, None) == VERIFICATION_URI
    assert verification_uri_with_name(VERIFICATION_URI, "") == VERIFICATION_URI


def exchange_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "worker_id": WORKER_ID,
        "api_key": API_KEY,
        "credential_version": 1,
        "server_url": CANONICAL_SERVER_URL,
        "heartbeat_url": CANONICAL_HEARTBEAT_URL,
        "registration_url": CANONICAL_REGISTRATION_URL,
        "name": "dev-host",
        "contract_version": "1.0.0",
    }
    payload.update(overrides)
    return payload


def request_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "enrollment_id": ENROLLMENT_ID,
        "device_secret": DEVICE_SECRET,
        "user_code": USER_CODE,
        "verification_uri": VERIFICATION_URI,
        "expires_in": 60,
        "interval": 0,
    }
    payload.update(overrides)
    return payload


def credential_record(**overrides: Any) -> CredentialRecord:
    payload: dict[str, Any] = {
        "worker_id": WORKER_ID,
        "server_url": CANONICAL_SERVER_URL,
        "heartbeat_url": CANONICAL_HEARTBEAT_URL,
        "registration_url": CANONICAL_REGISTRATION_URL,
        "consumer_name": f"worker-{WORKER_ID}-v1",
        "credential_version": 1,
        "api_key": API_KEY,
        "fingerprint": fingerprint_for(API_KEY),
        "contract_version": "1.0.0",
        "installed_at": "2026-12-26T00:00:00Z",
    }
    payload.update(overrides)
    return CredentialRecord.model_validate(payload)


def project_config(
    tmp_path: Path, *, base_url: str = CANONICAL_REGISTRATION_URL
) -> tuple[Path, Path]:
    base_credential_path = (tmp_path / "credentials" / "credential.json").resolve()
    credential_path = worker_credential_path(base_credential_path)

    def mutate(raw: dict[str, Any]) -> None:
        raw["conductor"]["credential_ref"] = f"file:{base_credential_path}"
        raw["conductor"]["auth_mode"] = "basic"
        raw.setdefault("registration", {})["base_url"] = base_url
        raw["workers"][0]["task_types"] = ["test.enroll_task"]

    config_path = write_project(tmp_path, mutate=mutate)
    write_installed_plugins(tmp_path / "state", {"test.fixture": ["test.enroll_task"]})
    return config_path, credential_path


class FakeWorkerRegistration:
    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.handlers: dict[str, Any] = {}
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                path = urlsplit(self.path).path
                operation = path.rstrip("/").rsplit("/", 1)[-1]
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    body = None
                headers = {key.lower(): value for key, value in self.headers.items()}
                with fake.lock:
                    fake.requests.append(
                        {"operation": operation, "path": path, "headers": headers, "body": body}
                    )
                    handler = fake.handlers.get(operation)
                if handler is None:
                    status, payload, extra = (
                        404,
                        {"error": {"code": "NOT_FOUND", "message": "not found"}},
                        {},
                    )
                else:
                    status, payload, extra = handler(headers, body)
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

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/registration"

    def operations(self, operation: str) -> list[dict[str, Any]]:
        with self.lock:
            return [item for item in self.requests if item["operation"] == operation]

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def fake_registration():
    server = FakeWorkerRegistration()
    server.start()
    try:
        yield server
    finally:
        server.stop()


def happy_handlers(fake: FakeWorkerRegistration, states: list[str] | None = None) -> None:
    sequence = iter(states or ["pending", "approved", "provisioning", "ready"])

    def handle_status(
        headers: dict[str, str], body: dict[str, Any]
    ) -> tuple[int, Any, dict[str, str]]:
        state = next(sequence, "ready")
        return (
            200,
            {"enrollment_id": ENROLLMENT_ID, "state": state, "expires_in": 60, "interval": 0},
            {},
        )

    fake.handlers = {
        "request": lambda headers, body: (201, request_payload(), {}),
        "status": handle_status,
        "exchange": lambda headers, body: (200, exchange_payload(), {}),
    }


def test_enrollment_request_reports_package_version_and_pinned_contract(
    tmp_path: Path,
) -> None:
    config_path, _credential_path = project_config(tmp_path)
    config = load_config(config_path)
    request = build_enrollment_request(config)
    assert request.worker_version == VERSION == "0.7.0"
    assert CONTRACT_VERSION == "1.0.0"


def test_enrollment_request_uses_worker_name_not_host_name(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["host"]["name"] = "machine-host"
        raw["workers"][0]["name"] = "sales-worker"
        raw["workers"][0]["task_types"] = ["test.enroll_task"]

    config_path = write_project(tmp_path, mutate=mutate)
    write_installed_plugins(tmp_path / "state", {"test.fixture": ["test.enroll_task"]})
    config = load_config(config_path)
    request = build_enrollment_request(config, worker=config.workers[0])
    assert request.name == "sales-worker"
    config.workers[0].name = None
    request = build_enrollment_request(config, worker=config.workers[0])
    assert request.name == config.workers[0].id


def test_scaffold_worker_default_uses_current_user_not_constant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from comex_worker.core.scaffold import dev_config

    monkeypatch.setattr("comex_worker.core.scaffold.getpass.getuser", lambda: "Alice Admin")
    raw = dev_config(tmp_path, task_types=("plugin.task",))
    assert raw["workers"][0]["id"] == "alice-admin"
    assert raw["workers"][0]["name"] == "Alice Admin"
    assert raw["conductor"]["username"] == "alice-admin"
    assert dev_config(tmp_path)["workers"][0]["task_types"] == []


def test_enrollment_request_uses_only_configured_task_types(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = ["hello_work", "comex.worker.healthcheck"]

    config_path = write_project(tmp_path, mutate=mutate)
    write_installed_plugins(
        tmp_path / "state", {"test.fixture": ["hello_work", "comex.worker.healthcheck"]}
    )
    request = build_enrollment_request(load_config(config_path))
    assert request.requested_task_types == ["comex.worker.healthcheck", "hello_work"]


def test_enrollment_request_requires_configured_task_types(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = []

    config_path = write_project(tmp_path, mutate=mutate)
    with pytest.raises(RequestValidationError, match="No task types configured"):
        build_enrollment_request(load_config(config_path))


def test_enrollment_request_bootstraps_without_configured_workers(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"] = []

    config_path = write_project(tmp_path, mutate=mutate)
    request = build_enrollment_request(load_config(config_path))
    assert request.requested_task_types == [
        "comex.sql.healthcheck",
        "comex.worker.healthcheck",
    ]


def test_verify_api_key_uses_bootstrap_task_type_when_worker_task_types_empty(
    tmp_path: Path,
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = []

    config_path = write_project(tmp_path, mutate=mutate)
    config = load_config(config_path)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[])

    client = RegistrationClient(config, transport=httpx.MockTransport(handler))
    client.verify_api_key(WORKER_ID, API_KEY)
    assert len(requests) == 1
    assert requests[0].url.path.endswith("/comex.sql.healthcheck")
    assert requests[0].headers["apikey"] == API_KEY
    client.close()


def test_enrollment_request_explicit_name_overrides_worker_config(tmp_path: Path) -> None:
    config_path, _credential_path = project_config(tmp_path)
    config = load_config(config_path)
    request = build_enrollment_request(config, worker=config.workers[0], name="Explicit Worker")
    assert request.name == "Explicit Worker"


def test_enrollment_contract_flow_and_secret_headers(
    fake_registration: FakeWorkerRegistration, tmp_path: Path
) -> None:
    config_path, credential_path = project_config(tmp_path, base_url=fake_registration.base_url)
    happy_handlers(fake_registration)
    config = load_config(config_path)
    client = RegistrationClient(config, sleep=lambda _seconds: None)
    request = EnrollmentRequest(
        name="dev-host",
        hostname="dev-host.example",
        platform="linux",
        worker_version="0.1.0",
        requested_task_types=["comex.sql.healthcheck"],
    )
    response = client.request_enrollment(request)
    session = EnrollmentSession(
        enrollment_id=response.enrollment_id,
        user_code=response.user_code,
        verification_uri=response.verification_uri,
        device_secret=response.device_secret,
        expires_at=client.monotonic() + response.expires_in,
        interval_seconds=float(response.interval),
        worker_name=request.name,
        hostname=request.hostname,
    )
    status = client.wait_for_ready(session, deadline=session.expires_at)
    assert status.state == "ready"
    exchange = client.exchange_once(session)
    assert exchange.worker_id == WORKER_ID
    assert exchange.api_key == API_KEY
    client.close()

    request_calls = fake_registration.operations("request")
    status_calls = fake_registration.operations("status")
    exchange_calls = fake_registration.operations("exchange")
    assert len(request_calls) == 1
    assert len(status_calls) == 4
    assert len(exchange_calls) == 1
    assert request_calls[0]["body"] == {
        "name": "dev-host",
        "hostname": "dev-host.example",
        "platform": "linux",
        "worker_version": "0.1.0",
        "requested_task_types": ["comex.sql.healthcheck"],
    }
    for call in status_calls + exchange_calls:
        assert call["headers"]["x-enrollment-secret"] == DEVICE_SECRET
        assert call["body"] == {"enrollment_id": ENROLLMENT_ID}
        assert DEVICE_SECRET not in call["path"]
    assert "authorization" not in request_calls[0]["headers"]
    assert "x-enrollment-secret" not in request_calls[0]["headers"]
    assert not credential_path.exists()


def test_exchange_consumed_is_terminal_and_not_replayed(
    fake_registration: FakeWorkerRegistration, tmp_path: Path
) -> None:
    config_path, credential_path = project_config(tmp_path, base_url=fake_registration.base_url)
    fake_registration.handlers["exchange"] = lambda headers, body: (
        409,
        {"error": {"code": "ENROLLMENT_CONSUMED", "message": "consumed"}},
        {},
    )
    config = load_config(config_path)
    client = RegistrationClient(config, sleep=lambda _seconds: None)
    session = EnrollmentSession(
        enrollment_id=ENROLLMENT_ID,
        user_code=USER_CODE,
        verification_uri=VERIFICATION_URI,
        device_secret=DEVICE_SECRET,
        expires_at=client.monotonic() + 60,
        interval_seconds=0.0,
        worker_name="dev-host",
        hostname="dev-host.example",
    )
    with pytest.raises(ConflictError) as exc_info:
        client.exchange_once(session)
    message = exc_info.value.message
    assert "already consumed" in message
    assert ENROLLMENT_ID in message
    assert "dev-host" in message
    assert "orphan" in message
    assert DEVICE_SECRET not in message
    assert len(fake_registration.operations("exchange")) == 1
    assert not credential_path.exists()
    client.close()


def test_exchange_lost_response_is_not_retried(tmp_path: Path) -> None:
    config_path, credential_path = project_config(tmp_path)
    config = load_config(config_path)
    exchange_calls = 0
    now = [0.0]

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal exchange_calls
        if request.url.path.endswith("/request"):
            return httpx.Response(201, json=request_payload())
        if request.url.path.endswith("/status"):
            return httpx.Response(200, json={"state": "ready", "expires_in": 60, "interval": 0})
        if request.url.path.endswith("/exchange"):
            exchange_calls += 1
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(404)

    client = RegistrationClient(
        config,
        transport=httpx.MockTransport(handler),
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
        monotonic=lambda: now[0],
    )
    response = client.request_enrollment(
        EnrollmentRequest(
            name="dev-host",
            hostname="dev-host.example",
            platform="linux",
            worker_version="0.1.0",
            requested_task_types=["comex.sql.healthcheck"],
        )
    )
    session = EnrollmentSession(
        enrollment_id=response.enrollment_id,
        user_code=response.user_code,
        verification_uri=response.verification_uri,
        device_secret=response.device_secret,
        expires_at=client.monotonic() + response.expires_in,
        interval_seconds=0.0,
        worker_name="dev-host",
        hostname="dev-host.example",
    )
    client.wait_for_ready(session, deadline=session.expires_at)
    with pytest.raises(NetworkError) as exc_info:
        client.exchange_once(session)
    assert exchange_calls == 1
    message = exc_info.value.message
    assert "outcome is unknown" in message
    assert ENROLLMENT_ID in message
    assert "orphan" in message
    assert DEVICE_SECRET not in message
    assert API_KEY not in message
    assert not credential_path.exists()
    client.close()


def test_exchange_not_ready_retries_with_retry_after(tmp_path: Path) -> None:
    config_path, _credential_path = project_config(tmp_path)
    config = load_config(config_path)
    sleeps: list[float] = []
    now = [0.0]

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    exchange_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal exchange_calls
        exchange_calls += 1
        if exchange_calls == 1:
            return httpx.Response(
                409,
                json={"error": {"code": "ENROLLMENT_NOT_READY", "message": "wait"}},
                headers={"Retry-After": "5"},
            )
        return httpx.Response(200, json=exchange_payload())

    client = RegistrationClient(
        config,
        transport=httpx.MockTransport(handler),
        sleep=sleep,
        monotonic=lambda: now[0],
    )
    session = EnrollmentSession(
        enrollment_id=ENROLLMENT_ID,
        user_code=USER_CODE,
        verification_uri=VERIFICATION_URI,
        device_secret=DEVICE_SECRET,
        expires_at=now[0] + 60,
        interval_seconds=0.0,
        worker_name="dev-host",
        hostname="dev-host.example",
    )
    result = client.exchange_once(session)
    assert result.worker_id == WORKER_ID
    assert exchange_calls == 2
    assert sleeps == [5.0]
    client.close()


def test_status_lockout_stops_immediately(
    fake_registration: FakeWorkerRegistration, tmp_path: Path
) -> None:
    config_path, _credential_path = project_config(tmp_path, base_url=fake_registration.base_url)
    fake_registration.handlers["status"] = lambda headers, body: (
        429,
        {"error": {"code": "ENROLLMENT_LOCKED", "message": "locked"}},
        {"Retry-After": "300"},
    )
    config = load_config(config_path)
    sleeps: list[float] = []
    client = RegistrationClient(config, sleep=sleeps.append)
    session = EnrollmentSession(
        enrollment_id=ENROLLMENT_ID,
        user_code=USER_CODE,
        verification_uri=VERIFICATION_URI,
        device_secret=DEVICE_SECRET,
        expires_at=client.monotonic() + 60,
        interval_seconds=0.0,
        worker_name="dev-host",
        hostname="dev-host.example",
    )
    with pytest.raises(NetworkError) as exc_info:
        client.wait_for_ready(session, deadline=session.expires_at)
    assert exc_info.value.code.value == "E_NETWORK"
    assert "locked" in exc_info.value.message
    assert sleeps == []
    assert len(fake_registration.operations("status")) == 1
    client.close()


def test_exchange_invalid_endpoint_url_fails_closed(
    fake_registration: FakeWorkerRegistration, tmp_path: Path
) -> None:
    config_path, credential_path = project_config(tmp_path, base_url=fake_registration.base_url)
    fake_registration.handlers["exchange"] = lambda headers, body: (
        200,
        exchange_payload(server_url="https://evil.example.com/api"),
        {},
    )
    config = load_config(config_path)
    client = RegistrationClient(config, sleep=lambda _seconds: None)
    session = EnrollmentSession(
        enrollment_id=ENROLLMENT_ID,
        user_code=USER_CODE,
        verification_uri=VERIFICATION_URI,
        device_secret=DEVICE_SECRET,
        expires_at=client.monotonic() + 60,
        interval_seconds=0.0,
        worker_name="dev-host",
        hostname="dev-host.example",
    )
    with pytest.raises(NetworkError) as exc_info:
        client.exchange_once(session)
    assert "invalid exchange response" in exc_info.value.message
    assert not credential_path.exists()
    client.close()


def test_credential_store_roundtrip_permissions_and_atomic_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "credentials" / "credential.json"
    store = CredentialStore(path)
    record = credential_record()
    assert API_KEY not in repr(record)
    store.write(record)
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    loaded = store.read()
    assert loaded is not None
    assert loaded.api_key == API_KEY
    metadata = store.metadata()
    assert metadata["worker_id"] == WORKER_ID
    assert "api_key" not in metadata
    assert API_KEY not in json.dumps(metadata)

    if os.name != "nt":
        os.chmod(path, 0o644)
        with pytest.raises(ConfigError):
            store.read()
        os.chmod(path, 0o600)

    original = path.read_bytes()
    monkeypatch.setattr(
        os, "replace", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("boom"))
    )
    with pytest.raises(StorageError):
        store.write(credential_record(credential_version=2, consumer_name=f"worker-{WORKER_ID}-v2"))
    assert path.read_bytes() == original
    assert list(path.parent.glob(".credential-*.tmp")) == []


def test_credential_store_rejects_mismatched_fingerprint() -> None:
    with pytest.raises(Exception):
        credential_record(fingerprint="sha256:" + "0" * 64)
