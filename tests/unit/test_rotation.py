from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from structlog.testing import capture_logs

from comex_worker.core.config import load_config
from comex_worker.core.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NetworkError,
    StorageError,
)
from comex_worker.credentials.store import CredentialStore, fingerprint_for
from comex_worker.registration.client import RegistrationClient
from comex_worker.registration.rotate import rotate_worker
from comex_worker.registration.unregister import stop_runtime_if_running, unregister_worker
from tests.unit.test_registration import (
    API_KEY,
    ENROLLMENT_ID,
    WORKER_ID,
    credential_record,
    exchange_payload,
    project_config,
)

NEW_KEY = "cw_" + "E" * 43
ROTATION_SECRET = "es_" + "R" * 43
FIXED_NOW = 1_800_000_000.0


def _rotation_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "enrollment_id": ENROLLMENT_ID,
        "device_secret": ROTATION_SECRET,
        "kind": "rotation",
        "expires_in": 60,
        "interval": 0,
        "credential_version_expected": 2,
    }
    payload.update(overrides)
    return payload


def _client(config: Any, handler: Any) -> RegistrationClient:
    return RegistrationClient(config, transport=httpx.MockTransport(handler), sleep=lambda _s: None)


def _install_old(config_path: Path, cred_path: Path) -> bytes:
    store = CredentialStore(cred_path)
    store.write(credential_record())
    return cred_path.read_bytes()


def test_rotate_worker_adopts_new_credential_with_bounded_overlap(tmp_path: Path) -> None:
    config_path, cred_path = project_config(tmp_path)
    old_bytes = _install_old(config_path, cred_path)
    config = load_config(config_path)
    calls: list[str] = []
    verify_calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[-1]
        calls.append(path)
        if path == "rotate":
            assert request.headers.get("apikey") == API_KEY
            assert "authorization" not in request.headers
            return httpx.Response(202, json=_rotation_payload())
        if path == "status":
            assert request.headers.get("x-enrollment-secret") == ROTATION_SECRET
            return httpx.Response(200, json={"state": "ready", "expires_in": 60, "interval": 0})
        if path == "exchange":
            assert request.headers.get("x-enrollment-secret") == ROTATION_SECRET
            return httpx.Response(
                200,
                json=exchange_payload(api_key=NEW_KEY, credential_version=2),
            )
        return httpx.Response(404)

    result = rotate_worker(
        config,
        client=_client(config, handler),
        verify=lambda worker_id, key: verify_calls.append((worker_id, key)),
        clock=lambda: FIXED_NOW,
    )
    assert result["rotated"] is True
    assert result["credential_version"] == 2
    assert result["previous_credential_version"] == 1
    assert result["fingerprint"] == fingerprint_for(NEW_KEY)
    assert result["previous_fingerprint"] == fingerprint_for(API_KEY)
    assert result["overlap_valid_until"] == "2027-01-15T08:05:00Z"
    assert calls == ["rotate", "status", "exchange"]
    assert verify_calls == [(WORKER_ID, NEW_KEY)]
    stored = CredentialStore(cred_path).read()
    assert stored is not None
    assert stored.api_key == NEW_KEY
    assert stored.credential_version == 2
    assert stored.previous is not None
    assert stored.previous.api_key == API_KEY
    assert stored.previous.credential_version == 1
    assert stored.previous.valid_until == result["overlap_valid_until"]
    serialized = json.dumps(result) + str(
        stored.model_dump(mode="json", exclude={"api_key", "previous"})
    )
    assert API_KEY not in serialized
    assert NEW_KEY not in serialized
    assert API_KEY not in json.dumps(result)
    assert NEW_KEY not in json.dumps(result)
    assert cred_path.read_bytes() != old_bytes


@pytest.mark.parametrize(
    ("status", "payload", "error_type", "fragment"),
    [
        (
            409,
            {"error": {"code": "NO_ACTIVE_ROTATION_REQUEST", "message": "none"}},
            ConflictError,
            "No open admin rotation request",
        ),
        (
            410,
            {"error": {"code": "ROTATION_REQUEST_EXPIRED", "message": "expired"}},
            ConflictError,
            "expired before claim",
        ),
        (
            409,
            {"error": {"code": "ROTATION_IN_PROGRESS", "message": "busy"}},
            ConflictError,
            "already in progress",
        ),
        (
            401,
            {"error": {"code": "UNAUTHENTICATED", "message": "revoked"}},
            AuthenticationError,
            "invalid or revoked",
        ),
        (
            403,
            {"error": {"code": "WORKER_NOT_ACTIVE", "message": "not active"}},
            AuthorizationError,
            "not active",
        ),
    ],
)
def test_rotate_worker_pre_claim_failures_keep_old_credential(
    tmp_path: Path,
    status: int,
    payload: dict[str, Any],
    error_type: type[Exception],
    fragment: str,
) -> None:
    config_path, cred_path = project_config(tmp_path)
    old_bytes = _install_old(config_path, cred_path)
    config = load_config(config_path)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit("/", 1)[-1])
        return httpx.Response(status, json=payload)

    with capture_logs() as logs:
        with pytest.raises(error_type) as exc_info:
            rotate_worker(
                config,
                client=_client(config, handler),
                verify=lambda _w, _k: None,
                clock=lambda: FIXED_NOW,
            )
    assert fragment in exc_info.value.message
    assert calls == ["rotate"]
    assert cred_path.read_bytes() == old_bytes
    assert API_KEY not in json.dumps(logs, default=str)
    assert NEW_KEY not in json.dumps(logs, default=str)


def test_rotate_worker_lost_rotate_response_keeps_old_and_does_not_retry(tmp_path: Path) -> None:
    config_path, cred_path = project_config(tmp_path)
    old_bytes = _install_old(config_path, cred_path)
    config = load_config(config_path)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit("/", 1)[-1])
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(NetworkError) as exc_info:
        rotate_worker(
            config,
            client=_client(config, handler),
            verify=lambda _w, _k: None,
        )
    message = exc_info.value.message
    assert "outcome is unknown" in message
    assert WORKER_ID in message
    assert "response was not received" in message
    assert calls == ["rotate"]
    assert cred_path.read_bytes() == old_bytes
    assert API_KEY not in message


def test_rotate_worker_lost_exchange_response_keeps_old_and_does_not_retry(tmp_path: Path) -> None:
    config_path, cred_path = project_config(tmp_path)
    old_bytes = _install_old(config_path, cred_path)
    config = load_config(config_path)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[-1]
        calls.append(path)
        if path == "rotate":
            return httpx.Response(202, json=_rotation_payload())
        if path == "status":
            return httpx.Response(200, json={"state": "ready", "expires_in": 60, "interval": 0})
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(NetworkError) as exc_info:
        rotate_worker(
            config,
            client=_client(config, handler),
            verify=lambda _w, _k: None,
        )
    message = exc_info.value.message
    assert "outcome is unknown" in message
    assert "orphan" in message
    assert WORKER_ID in message
    assert ENROLLMENT_ID in message
    assert ROTATION_SECRET not in message
    assert NEW_KEY not in message
    assert calls.count("exchange") == 1
    assert cred_path.read_bytes() == old_bytes


def test_rotate_worker_expired_before_exchange_keeps_old(tmp_path: Path) -> None:
    config_path, cred_path = project_config(tmp_path)
    old_bytes = _install_old(config_path, cred_path)
    config = load_config(config_path)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[-1]
        if path == "rotate":
            return httpx.Response(202, json=_rotation_payload())
        return httpx.Response(200, json={"state": "expired", "expires_in": 0, "interval": 0})

    with pytest.raises(ConflictError) as exc_info:
        rotate_worker(
            config,
            client=_client(config, handler),
            verify=lambda _w, _k: None,
        )
    assert "expired" in exc_info.value.message
    assert cred_path.read_bytes() == old_bytes


def test_rotate_worker_verification_failure_keeps_old(tmp_path: Path) -> None:
    config_path, cred_path = project_config(tmp_path)
    old_bytes = _install_old(config_path, cred_path)
    config = load_config(config_path)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[-1]
        if path == "rotate":
            return httpx.Response(202, json=_rotation_payload())
        if path == "status":
            return httpx.Response(200, json={"state": "ready", "expires_in": 60, "interval": 0})
        return httpx.Response(200, json=exchange_payload(api_key=NEW_KEY, credential_version=2))

    def reject(_worker_id: str, _key: str) -> None:
        raise AuthenticationError("New API key rejected; current credential kept")

    with pytest.raises(AuthenticationError):
        rotate_worker(config, client=_client(config, handler), verify=reject)
    assert cred_path.read_bytes() == old_bytes


def test_rotate_worker_atomic_adoption_failure_keeps_old(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, cred_path = project_config(tmp_path)
    old_bytes = _install_old(config_path, cred_path)
    config = load_config(config_path)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[-1]
        if path == "rotate":
            return httpx.Response(202, json=_rotation_payload())
        if path == "status":
            return httpx.Response(200, json={"state": "ready", "expires_in": 60, "interval": 0})
        return httpx.Response(200, json=exchange_payload(api_key=NEW_KEY, credential_version=2))

    def fail_replace(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(StorageError) as exc_info:
        rotate_worker(config, client=_client(config, handler), verify=lambda _w, _k: None)
    assert "existing credential record was kept" in exc_info.value.message
    assert NEW_KEY not in exc_info.value.message
    assert API_KEY not in exc_info.value.message
    assert cred_path.read_bytes() == old_bytes
    assert list(cred_path.parent.glob(".credential-*.tmp")) == []


def test_rotate_worker_rejects_mismatched_exchange_identity_or_version(tmp_path: Path) -> None:
    config_path, cred_path = project_config(tmp_path)
    old_bytes = _install_old(config_path, cred_path)
    config = load_config(config_path)
    exchange_flags = {"version": 2}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[-1]
        if path == "rotate":
            return httpx.Response(202, json=_rotation_payload())
        if path == "status":
            return httpx.Response(200, json={"state": "ready", "expires_in": 60, "interval": 0})
        return httpx.Response(
            200,
            json=exchange_payload(api_key=NEW_KEY, credential_version=exchange_flags["version"]),
        )

    exchange_flags["version"] = 3
    with pytest.raises(ConflictError) as exc_info:
        rotate_worker(config, client=_client(config, handler), verify=lambda _w, _k: None)
    assert "does not match" in exc_info.value.message
    assert cred_path.read_bytes() == old_bytes


def test_unregister_stops_runtime_before_request_and_wipes_only_after_acceptance(
    tmp_path: Path,
) -> None:
    config_path, cred_path = project_config(tmp_path)
    _install_old(config_path, cred_path)
    config = load_config(config_path)
    order: list[str] = []

    def stop(_config: Any) -> bool:
        order.append("stop")
        return True

    def handler(request: httpx.Request) -> httpx.Response:
        order.append("unregister")
        assert request.headers.get("apikey") == API_KEY
        return httpx.Response(
            202, json={"operation_id": "op-1", "worker_id": WORKER_ID, "state": "revoking"}
        )

    result = unregister_worker(
        config,
        client=_client(config, handler),
        stop_runtime=stop,
    )
    assert order == ["stop", "unregister"]
    assert result["runtime_stopped"] is True
    assert result["local_credential_wiped"] is True
    assert not cred_path.exists()
    assert API_KEY not in json.dumps(result)


def test_unregister_lost_response_keeps_credential_and_explains_recovery(tmp_path: Path) -> None:
    config_path, cred_path = project_config(tmp_path)
    _install_old(config_path, cred_path)
    config = load_config(config_path)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path.rsplit("/", 1)[-1])
        raise httpx.ReadTimeout("timeout", request=request)

    with pytest.raises(NetworkError) as exc_info:
        unregister_worker(
            config,
            client=_client(config, handler),
            stop_runtime=lambda _c: False,
        )
    message = exc_info.value.message
    assert "local credential was kept" in message
    assert "already have revoked" in message
    assert "401/403" in message
    assert calls == ["unregister"]
    assert cred_path.exists()
    assert API_KEY not in message


def test_rotation_module_has_no_duplicate_replacement_on_double_invocation(tmp_path: Path) -> None:
    config_path, cred_path = project_config(tmp_path)
    _install_old(config_path, cred_path)
    config = __import__("comex_worker.core.config", fromlist=["load_config"]).load_config(
        config_path
    )
    rotate_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.rsplit("/", 1)[-1]
        if path == "rotate":
            rotate_calls.append(path)
            return httpx.Response(202, json=_rotation_payload())
        if path == "status":
            return httpx.Response(200, json={"state": "ready", "expires_in": 60, "interval": 0})
        return httpx.Response(200, json=exchange_payload(api_key=NEW_KEY, credential_version=2))

    rotate_worker(config, client=_client(config, handler), verify=lambda _w, _k: None)
    second_client = _client(
        config,
        lambda request: httpx.Response(
            401, json={"error": {"code": "UNAUTHENTICATED", "message": "revoked"}}
        ),
    )
    with pytest.raises(AuthenticationError):
        rotate_worker(config, client=second_client, verify=lambda _w, _k: None)
    assert rotate_calls == ["rotate"]


def test_registration_models_rotation_response_validation() -> None:
    from comex_worker.registration.models import RotationResponse

    parsed = RotationResponse.model_validate(_rotation_payload())
    assert parsed.credential_version_expected == 2
    assert ROTATION_SECRET not in repr(parsed)
    with pytest.raises(Exception):
        RotationResponse.model_validate(_rotation_payload(kind="initial"))
    with pytest.raises(Exception):
        RotationResponse.model_validate(_rotation_payload(credential_version_expected=1))


def test_stop_runtime_shuts_down_running_supervisor_and_waits_for_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from comex_worker.registration import unregister as unregister_module

    config_path, _cred_path = project_config(tmp_path)
    config = load_config(config_path)
    state = {"running": True, "calls": []}

    def fake_health(_config: Any, *, timeout: float = 1.0) -> bool:
        return bool(state["running"])

    def fake_control(_config: Any, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        state["calls"].append((method, path))
        state["running"] = False
        return {"stopping": True}

    monkeypatch.setattr(unregister_module, "supervisor_health", fake_health)
    monkeypatch.setattr(unregister_module, "control_request", fake_control)
    assert stop_runtime_if_running(config, timeout=2.0) is True
    assert state["calls"] == [("POST", "/shutdown")]
    assert stop_runtime_if_running(config, timeout=2.0) is False
    assert state["calls"] == [("POST", "/shutdown")]
