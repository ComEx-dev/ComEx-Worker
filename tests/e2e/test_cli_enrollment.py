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
import yaml
from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.core.config import load_config
from comex_worker.core.constants import (
    CANONICAL_HEARTBEAT_URL,
    CANONICAL_REGISTRATION_URL,
    CANONICAL_SERVER_URL,
)
from comex_worker.core.errors import AuthenticationError
from comex_worker.credentials.store import CredentialRecord, CredentialStore, fingerprint_for
from comex_worker.registration.client import RegistrationClient
from comex_worker.supervisor.lock import InstanceLock
from tests.helpers import (
    env_for_config,
    worker_credential_path,
    write_credential,
    write_installed_plugins,
    write_project,
)

pytestmark = pytest.mark.usefixtures("no_supervisor")
runner = CliRunner()

ENROLLMENT_ID = "11111111-1111-4111-8111-111111111111"
WORKER_ID = "22222222-2222-4222-8222-222222222222"
DEVICE_SECRET = "es_" + "C" * 43
API_KEY = "cw_" + "D" * 43
NEW_KEY = "cw_" + "E" * 43
ROTATION_SECRET = "es_" + "R" * 43
USER_CODE = "ABCD-EFGH"
VERIFICATION_URI = f"https://conductor.hecvncomex.com/workers/register?code={USER_CODE}"


def _invoke(config_path: Path, *args: str, stdin: str | None = None) -> Any:
    return runner.invoke(
        app,
        ["--json", *args],
        env=env_for_config(config_path),
        input=stdin,
    )


def _payload(result: Any) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


def _request_payload(**overrides: Any) -> dict[str, Any]:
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


def _exchange_payload(**overrides: Any) -> dict[str, Any]:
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


class FakeRegistrationServer:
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
                operation = urlsplit(self.path).path.rstrip("/").rsplit("/", 1)[-1]
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(raw) if raw else None
                except ValueError:
                    body = None
                headers = {key.lower(): value for key, value in self.headers.items()}
                with fake.lock:
                    fake.requests.append({"operation": operation, "headers": headers, "body": body})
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
        self._thread.start()

    @property
    def base_url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/registration"

    def operations(self, operation: str) -> list[dict[str, Any]]:
        with self.lock:
            return [item for item in self.requests if item["operation"] == operation]

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)


@pytest.fixture
def fake_registration(monkeypatch: pytest.MonkeyPatch):
    # Fake responses can still carry a real approval URL; only dedicated tests observe the handoff.
    monkeypatch.setattr("webbrowser.open", lambda url: False)
    server = FakeRegistrationServer()
    try:
        yield server
    finally:
        server.close()


def _project(tmp_path: Path, fake: FakeRegistrationServer) -> tuple[Path, Path]:
    base_credential_path = (tmp_path / "credentials" / "credential.json").resolve()
    credential_path = worker_credential_path(base_credential_path)

    def mutate(raw: dict[str, Any]) -> None:
        raw["conductor"]["credential_ref"] = f"file:{base_credential_path}"
        raw["conductor"]["auth_mode"] = "basic"
        raw.setdefault("registration", {})["base_url"] = fake.base_url
        raw["workers"][0]["task_types"] = ["test.enroll_task"]

    path = write_project(tmp_path, mutate=mutate)
    write_installed_plugins(tmp_path / "state", {"test.fixture": ["test.enroll_task"]})
    return path, credential_path


def _install_happy(fake: FakeRegistrationServer, states: list[str] | None = None) -> None:
    sequence = iter(states or ["pending", "approved", "provisioning", "ready"])

    def status(headers: dict[str, str], body: dict[str, Any]) -> tuple[int, Any, dict[str, str]]:
        return (
            200,
            {
                "enrollment_id": ENROLLMENT_ID,
                "state": next(sequence, "ready"),
                "expires_in": 60,
                "interval": 0,
            },
            {},
        )

    fake.handlers = {
        "request": lambda headers, body: (201, _request_payload(), {}),
        "status": status,
        "exchange": lambda headers, body: (200, _exchange_payload(), {}),
    }


def test_cli_register_headless_installs_credential_and_shows_metadata(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration)
    browser_calls: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url: browser_calls.append(url) or True)
    verify_calls: list[tuple[str, str]] = []

    def fake_verify(
        self: RegistrationClient,
        worker_id: str,
        api_key: str,
        *,
        task_type: str | None = None,
    ) -> None:
        verify_calls.append((worker_id, api_key))

    monkeypatch.setattr(RegistrationClient, "verify_api_key", fake_verify)

    result = _invoke(config_path, "register", "--headless")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["worker_id"] == WORKER_ID
    assert data["credential_version"] == 1
    assert data["fingerprint"] == fingerprint_for(API_KEY)
    assert data["config_updated"] is True
    assert browser_calls == []
    assert verify_calls == [(WORKER_ID, API_KEY)]
    combined = result.stdout + result.stderr
    assert USER_CODE in result.stderr
    assert VERIFICATION_URI in result.stderr
    assert DEVICE_SECRET not in combined
    assert API_KEY not in combined
    assert credential_path.is_file()
    stored = json.loads(credential_path.read_text(encoding="utf-8"))
    assert stored["api_key"] == API_KEY
    assert stored["worker_id"] == WORKER_ID
    assert stored["fingerprint"] == fingerprint_for(API_KEY)
    saved = load_config(config_path)
    assert saved.registration.worker_id == WORKER_ID
    assert saved.registration.base_url == fake_registration.base_url

    status_result = _invoke(config_path, "status")
    status_data = _payload(status_result)
    assert status_data["data"]["worker_id"] == WORKER_ID
    assert status_data["data"]["credential"]["fingerprint"] == fingerprint_for(API_KEY)
    assert API_KEY not in status_result.output
    list_result = _invoke(config_path, "list")
    list_data = _payload(list_result)
    assert list_data["data"]["instances"][0]["worker_id"] == WORKER_ID
    assert API_KEY not in list_result.output

    request_call = fake_registration.operations("request")[0]
    assert request_call["headers"]["content-type"] == "application/json"
    assert "authorization" not in request_call["headers"]
    assert "x-enrollment-secret" not in request_call["headers"]
    for call in fake_registration.operations("status") + fake_registration.operations("exchange"):
        assert call["headers"]["x-enrollment-secret"] == DEVICE_SECRET
        assert call["body"] == {"enrollment_id": ENROLLMENT_ID}


def test_cli_register_prompts_for_worker_name_then_opens_browser(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, _credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration)
    browser_calls: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url: browser_calls.append(url) or True)

    def fake_verify(
        self: RegistrationClient,
        worker_id: str,
        api_key: str,
        *,
        task_type: str | None = None,
    ) -> None:
        return None

    monkeypatch.setattr(RegistrationClient, "verify_api_key", fake_verify)
    result = _invoke(config_path, "register", stdin="Prompted Worker\n")
    assert result.exit_code == 0, result.output
    request_call = fake_registration.operations("request")[0]
    assert request_call["body"]["name"] == "Prompted Worker"
    assert len(browser_calls) == 1
    assert browser_calls[0] == (f"{VERIFICATION_URI}&name=Prompted+Worker")
    opened = urlsplit(browser_calls[0])
    assert parse_qs(opened.query) == {"code": [USER_CODE], "name": ["Prompted Worker"]}


def test_cli_register_bootstraps_worker_when_none_configured(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, _credential_path = _project(tmp_path, fake_registration)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw.pop("workers", None)
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    _install_happy(fake_registration)

    def fake_verify(
        self: RegistrationClient,
        worker_id: str,
        api_key: str,
        *,
        task_type: str | None = None,
    ) -> None:
        assert task_type == "comex.sql.healthcheck"

    monkeypatch.setattr(RegistrationClient, "verify_api_key", fake_verify)
    result = _invoke(config_path, "register", "--name", "Admin", "--headless")
    assert result.exit_code == 0, result.output
    request_call = fake_registration.operations("request")[0]
    assert request_call["body"]["requested_task_types"] == [
        "comex.sql.healthcheck",
        "comex.worker.healthcheck",
    ]
    saved = load_config(config_path)
    assert len(saved.workers) == 1
    assert saved.workers[0].id.startswith("admin-")
    assert saved.workers[0].task_types == []
    assert saved.workers[0].name == "Admin"


def test_cli_register_name_argument_skips_prompt(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, _credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration)

    def fake_verify(
        self: RegistrationClient,
        worker_id: str,
        api_key: str,
        *,
        task_type: str | None = None,
    ) -> None:
        return None

    monkeypatch.setattr(RegistrationClient, "verify_api_key", fake_verify)
    result = _invoke(config_path, "register", "--name", "Argument Worker", "--headless")
    assert result.exit_code == 0, result.output
    request_call = fake_registration.operations("request")[0]
    assert request_call["body"]["name"] == "Argument Worker"


def test_cli_register_existing_worker_name_credential_conflicts_before_enrollment(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, _credential_path = _project(tmp_path, fake_registration)
    base_credential_path = (tmp_path / "credentials" / "credential.json").resolve()
    credential_path = worker_credential_path(base_credential_path, "host-test-dev-1")
    _install_credential(config_path, credential_path)
    credential_before = credential_path.read_bytes()
    config_before = config_path.read_bytes()

    result = _invoke(config_path, "register", "--name", "host-test-dev-1", "--headless")

    assert result.exit_code == 5
    payload = json.loads(result.stdout)
    error = payload["error"]
    assert error["code"] == "E_CONFLICT"
    assert error["retryable"] is False
    assert "worker name 'host-test-dev-1'" in error["message"]
    assert fake_registration.operations("request") == []
    assert credential_path.read_bytes() == credential_before
    assert config_path.read_bytes() == config_before
    assert API_KEY not in result.output


def test_cli_register_prompt_routes_by_worker_name_and_duplicate_conflicts(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw["supervisor"]["max_workers"] = 3
    raw["supervisor"]["max_sql_connections"] = 12
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    _install_credential(config_path, credential_path)
    credential_before = credential_path.read_bytes()
    base_credential_path = (tmp_path / "credentials" / "credential.json").resolve()
    _install_happy(fake_registration)

    def fake_verify(
        self: RegistrationClient,
        worker_id: str,
        api_key: str,
        *,
        task_type: str | None = None,
    ) -> None:
        return None

    monkeypatch.setattr(RegistrationClient, "verify_api_key", fake_verify)
    for index, name in enumerate(("test-data-1", "test-data-2")):
        args = ["register"] if index == 0 else ["register", "--worker", "dev-worker-1"]
        result = runner.invoke(
            app,
            args,
            env=env_for_config(config_path),
            input=f"{name}\n",
        )
        assert result.exit_code == 0, result.output
        output = result.stdout + result.stderr
        assert f"Your worker name: {name}" in output
        assert f"  worker: {name}" in output
        assert "  worker: dev-worker-1" not in output
        assert "[Development Worker]" not in output
        assert worker_credential_path(base_credential_path, name).is_file()
    assert [call["body"]["name"] for call in fake_registration.operations("request")] == [
        "test-data-1",
        "test-data-2",
    ]
    assert credential_path.read_bytes() == credential_before

    duplicate = runner.invoke(
        app,
        ["register", "--worker", "dev-worker-1", "--name", "test-data-1"],
        env=env_for_config(config_path),
        input="",
    )
    assert duplicate.exit_code != 0
    assert "already exists" in (duplicate.stdout + duplicate.stderr)
    assert len(fake_registration.operations("request")) == 2
    assert worker_credential_path(base_credential_path, "test-data-1").is_file()


def test_cli_unregister_selects_multiple_installed_workers(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    second_id = "33333333-3333-4333-8333-333333333333"
    second_key = "cw_" + "F" * 43
    second_path = worker_credential_path(
        (tmp_path / "credentials" / "credential.json").resolve(), "health-check-1"
    )
    write_credential(credential_path, worker_id=WORKER_ID, api_key=API_KEY)
    write_credential(second_path, worker_id=second_id, api_key=second_key)
    keys = {API_KEY: WORKER_ID, second_key: second_id}
    fake_registration.handlers["unregister"] = lambda headers, body: (
        202,
        {
            "operation_id": f"op-{headers['apikey'][-4:]}",
            "worker_id": keys[headers["apikey"]],
            "state": "revoking",
        },
        {},
    )
    seen: list[list[str]] = []

    def select(options: list[str], **kwargs: Any) -> list[str]:
        seen.append(list(options))
        return list(options)

    monkeypatch.setattr("comex_worker.cli.select.select_many", select)
    result = _invoke(config_path, "unregister")

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["unregistered"] is True
    assert [item["worker"] for item in data["workers"]] == ["dev-worker-1", "health-check-1"]
    assert seen == [["dev-worker-1", "health-check-1"]]
    assert not credential_path.exists()
    assert not second_path.exists()
    calls = fake_registration.operations("unregister")
    assert len(calls) == 2
    assert {call["headers"]["apikey"] for call in calls} == {API_KEY, second_key}
    assert API_KEY not in result.output and second_key not in result.output


def test_cli_rotate_command_selects_multiple_installed_workers(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    second_id = "33333333-3333-4333-8333-333333333333"
    second_key = "cw_" + "F" * 43
    second_new_key = "cw_" + "G" * 43
    second_secret = "es_" + "S" * 43
    second_path = worker_credential_path(
        (tmp_path / "credentials" / "credential.json").resolve(), "health-check-1"
    )
    write_credential(credential_path, worker_id=WORKER_ID, api_key=API_KEY)
    write_credential(second_path, worker_id=second_id, api_key=second_key)
    enrollments = {
        API_KEY: (ENROLLMENT_ID, ROTATION_SECRET),
        second_key: (WORKER_ID, second_secret),
    }
    exchanges = {
        ROTATION_SECRET: (WORKER_ID, NEW_KEY),
        second_secret: (second_id, second_new_key),
    }

    def rotate(headers: dict[str, str], body: dict[str, Any]) -> tuple[int, Any, dict[str, str]]:
        enrollment_id, secret = enrollments[headers["apikey"]]
        return (
            202,
            {
                "enrollment_id": enrollment_id,
                "device_secret": secret,
                "kind": "rotation",
                "expires_in": 60,
                "interval": 0,
                "credential_version_expected": 2,
            },
            {},
        )

    def exchange(headers: dict[str, str], body: dict[str, Any]) -> tuple[int, Any, dict[str, str]]:
        worker_id, api_key = exchanges[headers["x-enrollment-secret"]]
        return (
            200,
            _exchange_payload(worker_id=worker_id, api_key=api_key, credential_version=2),
            {},
        )

    monkeypatch.setattr(
        RegistrationClient,
        "verify_api_key",
        lambda self, worker_id, api_key, *, task_type=None: None,
    )
    fake_registration.handlers = {
        "rotate": rotate,
        "status": lambda headers, body: (
            200,
            {"state": "ready", "expires_in": 60, "interval": 0},
            {},
        ),
        "exchange": exchange,
    }
    seen: list[list[str]] = []

    def select(options: list[str], **kwargs: Any) -> list[str]:
        seen.append(list(options))
        return list(options)

    monkeypatch.setattr("comex_worker.cli.select.select_many", select)
    result = _invoke(config_path, "rotate")

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["rotated"] is True
    assert [item["worker"] for item in data["workers"]] == ["dev-worker-1", "health-check-1"]
    assert [item["credential_version"] for item in data["workers"]] == [2, 2]
    assert seen == [["dev-worker-1", "health-check-1"]]
    assert CredentialStore(credential_path).read().credential_version == 2  # type: ignore[union-attr]
    assert CredentialStore(second_path).read().credential_version == 2  # type: ignore[union-attr]
    assert len(fake_registration.operations("rotate")) == 2
    combined = result.stdout + result.stderr
    assert API_KEY not in combined and NEW_KEY not in combined
    assert second_key not in combined and second_new_key not in combined


def test_cli_register_persists_worker_config_and_host_status_reports_it(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from comex_worker.registration.enroll import worker_credential_route_id

    config_path, _credential_path = _project(tmp_path, fake_registration)
    raw_before = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw_before["supervisor"]["max_sql_connections"] = 8
    config_path.write_text(yaml.safe_dump(raw_before, sort_keys=False), encoding="utf-8")
    _install_happy(fake_registration)
    monkeypatch.setattr(
        RegistrationClient,
        "verify_api_key",
        lambda self, worker_id, api_key, *, task_type=None: None,
    )
    result = _invoke(config_path, "register", "--name", "Status Worker", "--headless")
    assert result.exit_code == 0, result.output

    expected_id = worker_credential_route_id(load_config(config_path).workers[0], "Status Worker")
    raw_after = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert raw_after["resources"] == raw_before["resources"]
    assert raw_after["sql_policies"] == raw_before["sql_policies"]
    assert raw_after["supervisor"] == raw_before["supervisor"]
    assert raw_after["workers"][0] == raw_before["workers"][0]
    added = raw_after["workers"][1]
    assert added["id"] == expected_id
    assert added["name"] == "Status Worker"
    assert added["task_types"] == raw_before["workers"][0]["task_types"]
    assert added["resources"] == raw_before["workers"][0]["resources"]
    assert added["policies"] == raw_before["workers"][0]["policies"]

    status_result = _invoke(config_path, "host", "status")
    assert status_result.exit_code == 0, status_result.output
    status_data = json.loads(status_result.stdout)["data"]
    reported = {worker["worker_id"]: worker for worker in status_data["workers"]}
    assert reported[expected_id]["name"] == "Status Worker"


def test_cli_register_prompt_rejects_existing_name_until_new(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, _credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration)

    def fake_verify(
        self: RegistrationClient,
        worker_id: str,
        api_key: str,
        *,
        task_type: str | None = None,
    ) -> None:
        return None

    monkeypatch.setattr(RegistrationClient, "verify_api_key", fake_verify)
    result = runner.invoke(
        app,
        ["register"],
        env=env_for_config(config_path),
        input="Development Worker\ndev-worker-1\nNew Worker\n",
    )
    assert result.exit_code == 0, result.output
    output = result.stdout + result.stderr
    assert output.count("Your worker name:") >= 3
    assert "already exists" in output
    assert "[Development Worker]" not in output
    request_call = fake_registration.operations("request")[0]
    assert request_call["body"]["name"] == "New Worker"


def test_cli_register_probe_failure_installs_no_credential(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration)

    def failing_verify(
        self: RegistrationClient,
        worker_id: str,
        api_key: str,
        *,
        task_type: str | None = None,
    ) -> None:
        raise AuthenticationError("New API key was rejected during verification (HTTP 401)")

    monkeypatch.setattr(RegistrationClient, "verify_api_key", failing_verify)
    result = _invoke(config_path, "register", "--headless")
    assert result.exit_code == 6
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "E_AUTH"
    assert not credential_path.exists()
    assert load_config(config_path).registration.worker_id is None
    assert API_KEY not in result.output


def test_cli_register_rejected_leaves_no_credential(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration, states=["pending", "rejected"])
    fake_registration.handlers["status"] = lambda headers, body: (
        200,
        {
            "enrollment_id": ENROLLMENT_ID,
            "state": "rejected",
            "expires_in": 60,
            "interval": 0,
            "rejection_reason": "not allowed",
        },
        {},
    )
    result = _invoke(config_path, "register", "--headless")
    assert result.exit_code == 3
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "E_AUTHORIZATION"
    assert "rejected" in payload["error"]["message"]
    assert not credential_path.exists()
    assert fake_registration.operations("exchange") == []


def test_cli_register_timeout_expiry_leaves_no_credential(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    fake_registration.handlers = {
        "request": lambda headers, body: (201, _request_payload(expires_in=60, interval=1), {}),
        "status": lambda headers, body: (
            200,
            {"enrollment_id": ENROLLMENT_ID, "state": "pending", "expires_in": 60, "interval": 1},
            {},
        ),
    }
    result = _invoke(config_path, "register", "--headless", "--timeout", "0.05")
    assert result.exit_code == 5
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "E_CONFLICT"
    assert not credential_path.exists()
    assert fake_registration.operations("exchange") == []


def test_cli_register_exchange_consumed_recovery_message(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration, states=["ready"])
    fake_registration.handlers["exchange"] = lambda headers, body: (
        409,
        {"error": {"code": "ENROLLMENT_CONSUMED", "message": "consumed"}},
        {},
    )
    result = _invoke(config_path, "register", "--headless")
    assert result.exit_code == 5
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "E_CONFLICT"
    assert "already consumed" in payload["error"]["message"]
    assert "orphan" in payload["error"]["message"]
    assert len(fake_registration.operations("exchange")) == 1
    assert not credential_path.exists()
    assert DEVICE_SECRET not in result.output


def test_cli_register_invalid_exchange_url_fails_closed(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration, states=["ready"])
    fake_registration.handlers["exchange"] = lambda headers, body: (
        200,
        _exchange_payload(server_url="https://evil.example.com/api"),
        {},
    )
    result = _invoke(config_path, "register", "--headless")
    assert result.exit_code == 7
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "E_NETWORK"
    assert not credential_path.exists()
    assert DEVICE_SECRET not in result.output


def test_cli_register_invalid_exchange_then_explicit_retry_installs(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration, states=["ready"])
    monkeypatch.setattr(RegistrationClient, "verify_api_key", lambda *args, **kwargs: None)
    exchange_calls = {"count": 0}

    def exchange(headers: dict[str, str], body: dict[str, Any]) -> tuple[int, Any, dict[str, str]]:
        exchange_calls["count"] += 1
        if exchange_calls["count"] == 1:
            return (
                200,
                _exchange_payload(server_url="https://evil.example.com/api"),
                {},
            )
        return (200, _exchange_payload(contract_version="1.2.0"), {})

    fake_registration.handlers["exchange"] = exchange
    pending_path = load_config(config_path).host.state_dir / "registration-pending.json"

    first = _invoke(config_path, "register", "--headless")
    assert first.exit_code == 7
    first_error = json.loads(first.stdout)["error"]
    assert first_error["code"] == "E_NETWORK"
    assert first_error["retryable"] is True
    assert first_error["diagnostic_ref"]
    assert not credential_path.exists()
    assert pending_path.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(pending_path.stat().st_mode) == 0o600
    pending = json.loads(pending_path.read_text(encoding="utf-8"))
    assert pending["state"] == "failed"
    assert pending["exchange_attempts"] == 1
    assert pending["user_code"] == USER_CODE
    assert pending["diagnostic_ref"] == first_error["diagnostic_ref"]
    assert DEVICE_SECRET not in first.output and API_KEY not in first.output

    status_before = len(fake_registration.operations("status"))
    second = _invoke(config_path, "register", "--headless", "--retry-exchange")
    assert second.exit_code == 0, second.output
    data = json.loads(second.stdout)["data"]
    assert data["state"] == "installed"
    assert data["worker_id"] == WORKER_ID
    assert data["contract_version"] == "1.2.0"
    assert credential_path.is_file()
    assert not pending_path.exists()
    assert len(fake_registration.operations("exchange")) == 2
    assert len(fake_registration.operations("status")) > status_before
    assert USER_CODE in second.stderr
    assert DEVICE_SECRET not in second.output and API_KEY not in second.output
    for call in fake_registration.operations("status") + fake_registration.operations("exchange"):
        assert call["headers"]["x-enrollment-secret"] == DEVICE_SECRET
        assert call["body"] == {"enrollment_id": ENROLLMENT_ID}


def test_cli_register_invalid_exchange_attempt_limit_preserves_diagnostics(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration, states=["ready"])
    fake_registration.handlers["exchange"] = lambda headers, body: (
        200,
        _exchange_payload(server_url="https://evil.example.com/api"),
        {},
    )
    pending_path = load_config(config_path).host.state_dir / "registration-pending.json"
    references: list[str] = []
    for attempt in range(1, 4):
        args = ["register", "--headless"]
        if attempt > 1:
            args.append("--retry-exchange")
        result = _invoke(config_path, *args)
        assert result.exit_code == 7
        error = json.loads(result.stdout)["error"]
        assert error["diagnostic_ref"]
        references.append(error["diagnostic_ref"])
        assert DEVICE_SECRET not in result.output
        pending = json.loads(pending_path.read_text(encoding="utf-8"))
        assert pending["state"] == "failed"
        assert pending["exchange_attempts"] == attempt
        assert pending["diagnostic_ref"] == error["diagnostic_ref"]
        if attempt < 3:
            assert error["retryable"] is True
        else:
            assert error["retryable"] is False
            assert pending["device_secret"] == ""
    assert not credential_path.exists()
    assert len(fake_registration.operations("exchange")) == 3

    blocked = _invoke(config_path, "register", "--headless", "--retry-exchange")
    assert blocked.exit_code == 5
    blocked_error = json.loads(blocked.stdout)["error"]
    assert blocked_error["code"] == "E_CONFLICT"
    assert references[-1] in blocked_error["message"]
    assert len(fake_registration.operations("exchange")) == 3


def test_cli_register_lockout_exit_code(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration, states=["pending"])
    fake_registration.handlers["status"] = lambda headers, body: (
        429,
        {"error": {"code": "ENROLLMENT_LOCKED", "message": "locked"}},
        {"Retry-After": "300"},
    )
    result = _invoke(config_path, "register", "--headless")
    assert result.exit_code == 7
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "E_NETWORK"
    assert "locked" in payload["error"]["message"]
    assert len(fake_registration.operations("status")) == 1
    assert not credential_path.exists()


def test_cli_register_concurrent_lock_conflict(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_happy(fake_registration)
    config = load_config(config_path)
    lock = InstanceLock(config.host.state_dir / "registration.lock")
    assert lock.acquire()
    try:
        result = _invoke(config_path, "register", "--headless")
    finally:
        lock.release()
    assert result.exit_code == 5
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "E_CONFLICT"
    assert fake_registration.operations("request") == []
    assert not credential_path.exists()


def _install_credential(config_path: Path, credential_path: Path) -> None:
    assert config_path.is_file()
    CredentialStore(credential_path).write(
        CredentialRecord.model_validate(
            {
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
        )
    )


def test_cli_unregister_202_wipes_local_state(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_credential(config_path, credential_path)
    fake_registration.handlers["unregister"] = lambda headers, body: (
        202,
        {"operation_id": "op-1", "worker_id": WORKER_ID, "state": "revoking"},
        {},
    )
    result = _invoke(config_path, "unregister")
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)["data"]
    assert payload["local_credential_wiped"] is True
    assert payload["operation_id"] == "op-1"
    assert not credential_path.exists()
    assert API_KEY not in result.output
    call = fake_registration.operations("unregister")[0]
    assert call["headers"]["apikey"] == API_KEY
    assert call["headers"]["idempotency-key"]


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (401, {"error": {"code": "UNAUTHENTICATED", "message": "gone"}}),
        (403, {"error": {"code": "WORKER_NOT_ACTIVE", "message": "gone"}}),
    ],
)
def test_cli_unregister_already_gone_wipes_local_state(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    status: int,
    payload: dict[str, Any],
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_credential(config_path, credential_path)
    fake_registration.handlers["unregister"] = lambda headers, body: (status, payload, {})
    result = _invoke(config_path, "unregister")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["already_unregistered"] is True
    assert not credential_path.exists()


def test_cli_unregister_5xx_keeps_local_credential(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_credential(config_path, credential_path)
    fake_registration.handlers["unregister"] = lambda headers, body: (
        503,
        {"error": {"code": "SERVICE_UNAVAILABLE", "message": "down"}},
        {},
    )
    result = _invoke(config_path, "unregister")
    assert result.exit_code == 7
    payload = json.loads(result.stdout)
    assert payload["error"]["code"] == "E_NETWORK"
    assert credential_path.exists()
    assert API_KEY not in result.output


def test_cli_register_rotate_adopts_new_credential_and_status_shows_overlap(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_credential(config_path, credential_path)
    verify_calls: list[tuple[str, str]] = []

    def fake_verify(
        self: RegistrationClient,
        worker_id: str,
        api_key: str,
        *,
        task_type: str | None = None,
    ) -> None:
        verify_calls.append((worker_id, api_key))

    monkeypatch.setattr(RegistrationClient, "verify_api_key", fake_verify)
    fake_registration.handlers = {
        "rotate": lambda headers, body: (
            202,
            {
                "enrollment_id": ENROLLMENT_ID,
                "device_secret": ROTATION_SECRET,
                "kind": "rotation",
                "expires_in": 60,
                "interval": 0,
                "credential_version_expected": 2,
            },
            {},
        ),
        "status": lambda headers, body: (
            200,
            {"state": "ready", "expires_in": 60, "interval": 0},
            {},
        ),
        "exchange": lambda headers, body: (
            200,
            _exchange_payload(api_key=NEW_KEY, credential_version=2),
            {},
        ),
    }
    result = _invoke(config_path, "register", "--rotate", "--headless")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["rotated"] is True
    assert data["credential_version"] == 2
    assert data["previous_credential_version"] == 1
    assert data["fingerprint"] == fingerprint_for(NEW_KEY)
    assert data["previous_fingerprint"] == fingerprint_for(API_KEY)
    assert verify_calls == [(WORKER_ID, NEW_KEY)]
    combined = result.stdout + result.stderr
    assert API_KEY not in combined
    assert NEW_KEY not in combined
    assert ROTATION_SECRET not in combined
    rotate_calls = fake_registration.operations("rotate")
    assert len(rotate_calls) == 1
    assert rotate_calls[0]["headers"]["apikey"] == API_KEY
    assert rotate_calls[0]["headers"]["content-type"] == "application/json"
    exchange_calls = fake_registration.operations("exchange")
    assert len(exchange_calls) == 1
    assert exchange_calls[0]["headers"]["x-enrollment-secret"] == ROTATION_SECRET
    stored = CredentialStore(credential_path).read()
    assert stored is not None
    assert stored.api_key == NEW_KEY
    assert stored.credential_version == 2
    assert stored.previous is not None
    assert stored.previous.api_key == API_KEY
    status_result = _invoke(config_path, "status")
    status_data = _payload(status_result)
    assert status_data["data"]["credential"]["rotation_pending"] is True
    assert status_data["data"]["credential"]["previous_credential_version"] == 1
    assert status_data["data"]["credential"]["fingerprint"] == fingerprint_for(NEW_KEY)
    assert NEW_KEY not in status_result.output
    assert API_KEY not in status_result.output
    human_status = runner.invoke(app, ["status"], env=env_for_config(config_path))
    assert human_status.exit_code == 0, human_status.output
    assert "Rotation pending" in human_status.output
    assert fingerprint_for(NEW_KEY) in human_status.output
    assert NEW_KEY not in human_status.output
    assert API_KEY not in human_status.output


def test_cli_register_rotate_conflict_keeps_old_credential(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_credential(config_path, credential_path)
    original = credential_path.read_bytes()
    fake_registration.handlers["rotate"] = lambda headers, body: (
        409,
        {"error": {"code": "NO_ACTIVE_ROTATION_REQUEST", "message": "none"}},
        {},
    )
    result = _invoke(config_path, "register", "--rotate")
    assert result.exit_code == 5
    payload = json.loads(result.stdout)
    assert "No open admin rotation request" in payload["error"]["message"]
    assert credential_path.read_bytes() == original
    assert API_KEY not in result.output
    assert len(fake_registration.operations("rotate")) == 1
    assert fake_registration.operations("exchange") == []


def test_cli_register_rotate_lost_response_keeps_old_credential(
    tmp_path: Path, fake_registration: FakeRegistrationServer
) -> None:
    config_path, credential_path = _project(tmp_path, fake_registration)
    _install_credential(config_path, credential_path)
    original = credential_path.read_bytes()
    fake_registration.handlers["rotate"] = lambda headers, body: (
        503,
        {"error": {"code": "SERVICE_UNAVAILABLE", "message": "down"}},
        {},
    )
    result = _invoke(config_path, "register", "--rotate")
    assert result.exit_code == 7
    payload = json.loads(result.stdout)
    assert "outcome is unknown" in payload["error"]["message"]
    assert WORKER_ID in payload["error"]["message"]
    assert credential_path.read_bytes() == original
    assert len(fake_registration.operations("rotate")) == 1
    assert API_KEY not in result.output


def test_cli_enrolls_two_workers_and_re_enroll_is_isolated(
    tmp_path: Path,
    fake_registration: FakeRegistrationServer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path, _worker_one = _project(tmp_path, fake_registration)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    second = dict(raw["workers"][0])
    second.update(
        {
            "id": "dev-worker-2",
            "name": "Second Worker",
            "task_types": ["test.enroll_task"],
            "concurrency": 1,
        }
    )
    raw["workers"].append(second)
    raw["supervisor"]["max_sql_connections"] = 8
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")

    base_path = (tmp_path / "credentials" / "credential.json").resolve()
    worker_one = worker_credential_path(base_path, "dev-worker-1")
    worker_two = worker_credential_path(base_path, "dev-worker-2")
    second_worker_id = "33333333-3333-4333-8333-333333333333"
    second_key = "cw_" + "E" * 43
    third_worker_id = "44444444-4444-4444-8444-444444444444"
    third_key = "cw_" + "F" * 43
    exchanges = iter(
        [
            (WORKER_ID, API_KEY),
            (second_worker_id, second_key),
            (third_worker_id, third_key),
        ]
    )
    monkeypatch.setattr(
        RegistrationClient,
        "verify_api_key",
        lambda self, worker_id, api_key, *, task_type=None: None,
    )

    def exchange(headers: dict[str, str], body: dict[str, Any]) -> tuple[int, Any, dict[str, str]]:
        worker_id, api_key = next(exchanges)
        return (
            200,
            _exchange_payload(worker_id=worker_id, api_key=api_key),
            {},
        )

    fake_registration.handlers = {
        "request": lambda headers, body: (201, _request_payload(), {}),
        "status": lambda headers, body: (
            200,
            {"state": "ready", "expires_in": 60, "interval": 0},
            {},
        ),
        "exchange": exchange,
        "unregister": lambda headers, body: (
            202,
            {"operation_id": "op-1", "worker_id": WORKER_ID, "state": "revoking"},
            {},
        ),
    }

    result = _invoke(config_path, "register", "--headless")
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)["data"]
    assert data["enrolled"] is True
    enrolled = data["workers"]
    assert [item["worker"] for item in enrolled] == ["dev-worker-1", "dev-worker-2"]
    assert len(fake_registration.operations("request")) == 2
    request_bodies = [call["body"] for call in fake_registration.operations("request")]
    assert all(
        set(body)
        == {
            "name",
            "hostname",
            "platform",
            "worker_version",
            "requested_task_types",
        }
        for body in request_bodies
    )
    assert len({body["name"] for body in request_bodies}) == 2
    assert request_bodies[1]["requested_task_types"] == ["test.enroll_task"]

    first = CredentialStore(worker_one).read()
    second_credential = CredentialStore(worker_two).read()
    assert first is not None and second_credential is not None
    assert first.worker_id == WORKER_ID
    assert second_credential.worker_id == second_worker_id
    assert first.api_key != second_credential.api_key
    assert not base_path.exists()
    assert load_config(config_path).registration.worker_id is None

    untouched = worker_two.read_bytes()
    unregistered = _invoke(config_path, "unregister", "--worker", "dev-worker-1")
    assert unregistered.exit_code == 0, unregistered.output
    assert not worker_one.exists()
    assert worker_two.read_bytes() == untouched

    re_enrolled = _invoke(config_path, "register", "--worker", "dev-worker-1", "--headless")
    assert re_enrolled.exit_code == 0, re_enrolled.output
    re_data = json.loads(re_enrolled.stdout)["data"]
    assert re_data["worker"] == "dev-worker-1"
    assert re_data["worker_id"] == third_worker_id
    replaced = CredentialStore(worker_one).read()
    assert replaced is not None
    assert replaced.worker_id == third_worker_id
    assert worker_two.read_bytes() == untouched
