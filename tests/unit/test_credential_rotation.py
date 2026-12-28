from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from comex_worker.conductor.client import ConductorClient
from comex_worker.core.config import ConductorConfig, load_config
from comex_worker.core.errors import AuthenticationError
from comex_worker.credentials.rotate import CredentialProvider
from comex_worker.credentials.store import CredentialStore, fingerprint_for
from comex_worker.observability.diagnostics import run_doctor
from comex_worker.security.secrets import SecretResolver
from comex_worker.supervisor.heartbeat import HeartbeatClient, HeartbeatPayload
from tests.helpers import worker_credential_path, write_credential, write_project

WORKER_ID = "11111111-1111-4111-8111-111111111111"
OLD_KEY = "cw_" + "A" * 43
NEW_KEY = "cw_" + "B" * 43


def _iso(offset_seconds: float) -> str:
    return (
        (datetime.now(UTC) + timedelta(seconds=offset_seconds)).isoformat().replace("+00:00", "Z")
    )


def _config(path: Path) -> ConductorConfig:
    return ConductorConfig.model_validate(
        {
            "base_url": "https://worker.hecvncomex.com/api",
            "auth_mode": "api_key",
            "credential_ref": f"file:{path}",
            "poll_timeout_ms": 1000,
            "read_timeout_seconds": 10.0,
            "update_retries": 0,
            "circuit_failure_threshold": 50,
        }
    )


def _previous(valid_until: str) -> dict[str, Any]:
    return {
        "api_key": OLD_KEY,
        "credential_version": 1,
        "fingerprint": fingerprint_for(OLD_KEY),
        "valid_until": valid_until,
    }


async def test_conductor_client_hot_reloads_rotated_credential(tmp_path: Path) -> None:
    path = write_credential(tmp_path / "credential.json", worker_id=WORKER_ID, api_key=OLD_KEY)
    keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("apikey"))
        return httpx.Response(200, json=[])

    client = ConductorClient(
        _config(path), SecretResolver(environ={}), transport=httpx.MockTransport(handler)
    )
    await client.poll("comex.sql.query", count=1, timeout_ms=100)
    write_credential(
        path,
        worker_id=WORKER_ID,
        api_key=NEW_KEY,
        credential_version=2,
        previous=_previous(_iso(300)),
    )
    await client.poll("comex.sql.query", count=1, timeout_ms=100)
    await client.aclose()
    assert keys == [OLD_KEY, NEW_KEY]
    record = CredentialStore.from_ref(f"file:{path}").read()
    assert record is not None
    assert record.credential_version == 2
    assert record.previous is None


async def test_conductor_client_retries_previous_once_and_reverts(tmp_path: Path) -> None:
    path = write_credential(
        tmp_path / "credential.json",
        worker_id=WORKER_ID,
        api_key=NEW_KEY,
        credential_version=2,
        previous=_previous(_iso(300)),
    )
    keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("apikey"))
        if request.headers.get("apikey") == OLD_KEY:
            return httpx.Response(200, json=[])
        return httpx.Response(401)

    client = ConductorClient(
        _config(path), SecretResolver(environ={}), transport=httpx.MockTransport(handler)
    )
    assert await client.poll("comex.sql.query", count=1, timeout_ms=100) == []
    await client.aclose()
    assert keys == [NEW_KEY, OLD_KEY]
    record = CredentialStore.from_ref(f"file:{path}").read()
    assert record is not None
    assert record.api_key == OLD_KEY
    assert record.credential_version == 1
    assert record.previous is None
    assert NEW_KEY not in repr(client)


async def test_conductor_client_scrubs_previous_after_new_key_success(tmp_path: Path) -> None:
    path = write_credential(
        tmp_path / "credential.json",
        worker_id=WORKER_ID,
        api_key=NEW_KEY,
        credential_version=2,
        previous=_previous(_iso(300)),
    )
    keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("apikey"))
        return httpx.Response(200, json=[])

    client = ConductorClient(
        _config(path), SecretResolver(environ={}), transport=httpx.MockTransport(handler)
    )
    await client.poll("comex.sql.query", count=1, timeout_ms=100)
    await client.aclose()
    assert keys == [NEW_KEY]
    record = CredentialStore.from_ref(f"file:{path}").read()
    assert record is not None
    assert record.previous is None
    assert record.api_key == NEW_KEY


async def test_conductor_client_scrubs_expired_previous_and_fails_without_retry_loop(
    tmp_path: Path,
) -> None:
    path = write_credential(
        tmp_path / "credential.json",
        worker_id=WORKER_ID,
        api_key=NEW_KEY,
        credential_version=2,
        previous=_previous(_iso(-10)),
    )
    keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("apikey"))
        return httpx.Response(401)

    client = ConductorClient(
        _config(path), SecretResolver(environ={}), transport=httpx.MockTransport(handler)
    )
    with pytest.raises(AuthenticationError):
        await client.poll("comex.sql.query", count=1, timeout_ms=100)
    await client.aclose()
    assert keys == [NEW_KEY]
    record = CredentialStore.from_ref(f"file:{path}").read()
    assert record is not None
    assert record.previous is None


def _heartbeat_ok_response() -> dict[str, Any]:
    return {
        "worker_id": WORKER_ID,
        "server_time": "2026-12-26T00:00:00Z",
        "heartbeat_interval_seconds": 30,
        "offline_after_seconds": 90,
        "rotation_requested": False,
        "min_worker_version": "0.2.0",
        "contract_version": "1.0.0",
        "upgrade_required": False,
    }


def _heartbeat_config(tmp_path: Path, path: Path) -> Any:
    def mutate(raw: dict[str, Any]) -> None:
        raw["conductor"]["auth_mode"] = "api_key"
        raw["conductor"].pop("username", None)
        raw["conductor"].pop("password_ref", None)
        raw["conductor"]["credential_ref"] = f"file:{path}"
        raw.setdefault("registration", {})["worker_id"] = WORKER_ID

    return load_config(write_project(tmp_path, mutate=mutate))


async def test_heartbeat_client_hot_reloads_and_scrubs_overlap(tmp_path: Path) -> None:
    path = write_credential(tmp_path / "credential.json", worker_id=WORKER_ID, api_key=OLD_KEY)
    config = _heartbeat_config(tmp_path / "project", path)
    store = CredentialStore.from_ref(f"file:{path}")
    provider = CredentialProvider.from_store(store, expected_worker_id=WORKER_ID)
    keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("apikey"))
        return httpx.Response(200, json=_heartbeat_ok_response())

    client = HeartbeatClient(config, provider, transport=httpx.MockTransport(handler))
    payload = HeartbeatPayload(
        worker_version="0.2.0",
        platform="linux",
        state="running",
        active_tasks=0,
        capacity=1,
    )
    await client.send(payload)
    write_credential(
        path,
        worker_id=WORKER_ID,
        api_key=NEW_KEY,
        credential_version=2,
        previous=_previous(_iso(300)),
    )
    await client.send(payload)
    await client.aclose()
    assert keys == [OLD_KEY, NEW_KEY]
    record = store.read()
    assert record is not None
    assert record.api_key == NEW_KEY
    assert record.previous is None
    assert OLD_KEY not in repr(client)
    assert NEW_KEY not in repr(client)


async def test_heartbeat_client_reverts_to_previous_on_overlap_auth_failure(
    tmp_path: Path,
) -> None:
    path = write_credential(
        tmp_path / "credential.json",
        worker_id=WORKER_ID,
        api_key=NEW_KEY,
        credential_version=2,
        previous=_previous(_iso(300)),
    )
    config = _heartbeat_config(tmp_path / "project", path)
    store = CredentialStore.from_ref(f"file:{path}")
    provider = CredentialProvider.from_store(store, expected_worker_id=WORKER_ID)
    keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("apikey")
        keys.append(key)
        if key == OLD_KEY:
            return httpx.Response(200, json=_heartbeat_ok_response())
        return httpx.Response(401)

    client = HeartbeatClient(config, provider, transport=httpx.MockTransport(handler))
    payload = HeartbeatPayload(
        worker_version="0.2.0",
        platform="linux",
        state="running",
        active_tasks=0,
        capacity=1,
    )
    response = await client.send(payload)
    await client.aclose()
    assert response.worker_id == WORKER_ID
    assert keys == [NEW_KEY, OLD_KEY]
    record = store.read()
    assert record is not None
    assert record.api_key == OLD_KEY
    assert record.credential_version == 1
    assert record.previous is None


async def test_doctor_includes_credential_metadata_without_raw_key(tmp_path: Path) -> None:
    base_path = tmp_path / "credential.json"
    write_credential(
        worker_credential_path(base_path),
        worker_id=WORKER_ID,
        api_key=NEW_KEY,
        credential_version=2,
        previous=_previous(_iso(300)),
    )

    def mutate(raw: dict[str, Any]) -> None:
        raw["conductor"]["credential_ref"] = f"file:{base_path}"

    config = load_config(write_project(tmp_path / "project", mutate=mutate))
    result = await run_doctor(config, offline=True, include_sql=False)
    credential = result["credential"]
    assert credential["present"] is True
    assert credential["credential_version"] == 2
    assert credential["fingerprint"] == fingerprint_for(NEW_KEY)
    assert credential["rotation_pending"] is True
    assert credential["previous_credential_version"] == 1
    assert NEW_KEY not in str(result)
    assert OLD_KEY not in str(result)


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_credential_write_updates_metadata_without_secret(tmp_path: Path) -> None:
    path = write_credential(
        tmp_path / "credential.json",
        worker_id=WORKER_ID,
        api_key=NEW_KEY,
        credential_version=2,
        previous=_previous(_iso(300)),
    )
    store = CredentialStore.from_ref(f"file:{path}")
    metadata = store.metadata()
    assert metadata["rotation_pending"] is True
    assert metadata["previous_credential_version"] == 1
    assert metadata["previous_fingerprint"] == fingerprint_for(OLD_KEY)
    assert NEW_KEY not in str(metadata)
    assert OLD_KEY not in str(metadata)
