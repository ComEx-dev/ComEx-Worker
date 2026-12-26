from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest

from comex_worker.conductor.client import ConductorClient
from comex_worker.conductor.models import TaskResultPayload
from comex_worker.core.config import ConductorConfig
from comex_worker.core.errors import ConfigError
from comex_worker.core.redaction import redact_text
from comex_worker.credentials.store import CredentialStore, fingerprint_for
from comex_worker.security.secrets import SecretResolver
from tests.helpers import write_credential

WORKER_A = "11111111-1111-4111-8111-111111111111"
WORKER_B = "22222222-2222-4222-8222-222222222222"
API_KEY = "cw_" + "F" * 43
PREVIOUS_KEY = "cw_" + "G" * 43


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


async def test_api_key_transport_never_sends_basic_and_redacts_overlap_key(
    tmp_path: Path,
) -> None:
    path = write_credential(
        tmp_path / "credential.json",
        worker_id=WORKER_A,
        api_key=API_KEY,
        credential_version=2,
        previous={
            "api_key": PREVIOUS_KEY,
            "credential_version": 1,
            "fingerprint": fingerprint_for(PREVIOUS_KEY),
            "valid_until": "2026-12-26T01:00:00Z",
        },
    )
    captured: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["apikey"] = request.headers.get("apikey")
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=[])

    client = ConductorClient(
        _config(path),
        SecretResolver(environ={}),
        transport=httpx.MockTransport(handler),
    )
    await client.poll("comex.sql.query", count=1, timeout_ms=100)
    await client.aclose()
    assert captured["apikey"] == API_KEY
    assert captured["auth"] is None
    assert API_KEY not in repr(client)
    assert PREVIOUS_KEY not in redact_text(f"previous {PREVIOUS_KEY}")
    assert API_KEY not in redact_text(f"current {API_KEY}")


async def test_identity_mismatch_and_foreign_payload_fail_closed(tmp_path: Path) -> None:
    path = write_credential(tmp_path / "credential.json", worker_id=WORKER_A, api_key=API_KEY)
    with pytest.raises(ConfigError, match="worker_id"):
        ConductorClient(
            _config(path),
            SecretResolver(environ={}),
            worker_id=WORKER_B,
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[])),
        )
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(204)

    client = ConductorClient(
        _config(path),
        SecretResolver(environ={}),
        transport=httpx.MockTransport(handler),
    )
    payload = TaskResultPayload(
        workflow_instance_id="wf-1",
        task_id="task-1",
        status="COMPLETED",
        output_data={"ok": True},
        worker_id=WORKER_B,
    )
    with pytest.raises(ConfigError, match="worker_id"):
        await client.update_task(payload)
    await client.aclose()
    assert calls == []


def test_credential_permissions_and_missing_record_fail_closed(tmp_path: Path) -> None:
    path = write_credential(tmp_path / "credential.json", worker_id=WORKER_A, api_key=API_KEY)
    if os.name != "nt":
        os.chmod(path, 0o644)
        with pytest.raises(ConfigError, match="permissions"):
            CredentialStore.from_ref(f"file:{path}").read()
    missing = CredentialStore.from_ref(f"file:{tmp_path / 'missing.json'}")
    assert missing.read() is None
    with pytest.raises(ConfigError, match="not installed"):
        ConductorClient(
            _config(tmp_path / "missing.json"),
            SecretResolver(environ={}),
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[])),
        )
