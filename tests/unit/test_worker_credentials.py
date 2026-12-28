from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml

from comex_worker.core.config import load_config
from comex_worker.credentials.store import CredentialStore
from comex_worker.runtime.worker import WorkerRuntime
from comex_worker.supervisor.heartbeat import HeartbeatStateStore, read_heartbeat_state
from tests.helpers import worker_credential_path, write_credential, write_project


def _two_worker_config(tmp_path: Path) -> tuple[Path, Path]:
    base = (tmp_path / "credentials" / "credential.json").resolve()

    def mutate(raw: dict[str, Any]) -> None:
        raw["conductor"]["auth_mode"] = "api_key"
        raw["conductor"]["credential_ref"] = f"file:{base}"
        second = dict(raw["workers"][0])
        second.update(
            {
                "id": "dev-worker-2",
                "name": "Second Worker",
                "task_types": ["comex.sql.query"],
                "concurrency": 1,
            }
        )
        raw["workers"].append(second)
        raw["supervisor"]["max_sql_connections"] = 8

    config_path = write_project(tmp_path, mutate=mutate)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    for key in ("username", "password_ref"):
        raw["conductor"].pop(key, None)
    raw["conductor"]["auth_mode"] = "api_key"
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return config_path, base


def test_existing_worker_credential_directory_still_resolves(tmp_path: Path) -> None:
    base = (tmp_path / "credentials" / "credential.json").resolve()

    def mutate(raw: dict) -> None:
        raw["conductor"]["auth_mode"] = "api_key"
        raw["conductor"]["credential_ref"] = f"file:{base}"
        for key in ("username", "password_ref"):
            raw["conductor"].pop(key, None)

    config_path = write_project(tmp_path, mutate=mutate)
    config = load_config(config_path)
    worker = config.workers[0]
    assert worker.id == "dev-worker-1"
    expected = worker_credential_path(base, worker.id)
    write_credential(expected, worker_id="11111111-1111-4111-8111-111111111111")
    store = CredentialStore.default(config, worker_id=worker.id)
    assert store.path == expected
    record = store.read()
    assert record is not None and record.worker_id == "11111111-1111-4111-8111-111111111111"


@pytest.mark.asyncio
async def test_workers_load_own_credentials_and_heartbeat_identity(
    tmp_path: Path,
) -> None:
    config_path, base = _two_worker_config(tmp_path)
    config = load_config(config_path)
    identities = {
        "dev-worker-1": ("11111111-1111-4111-8111-111111111111", "cw_" + "A" * 43),
        "dev-worker-2": ("22222222-2222-4222-8222-222222222222", "cw_" + "B" * 43),
    }
    for worker_id, (server_worker_id, api_key) in identities.items():
        write_credential(
            worker_credential_path(base, worker_id),
            worker_id=server_worker_id,
            api_key=api_key,
        )

    for worker_id, (server_worker_id, _api_key) in identities.items():
        runtime = WorkerRuntime(config, worker_id, "test-host")
        try:
            assert runtime.conductor.worker_id == server_worker_id
            runtime._start_conductor_heartbeat()
            loop = runtime._conductor_heartbeat_loop
            assert loop is not None
            assert loop._client.current_credential().worker_id == server_worker_id
            snapshot = runtime._heartbeat_snapshot()
            assert snapshot.service_name == worker_id
            assert snapshot.capacity == config.worker(worker_id).concurrency
        finally:
            task = runtime._conductor_heartbeat_task
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            if runtime._conductor_heartbeat_loop is not None:
                await runtime._conductor_heartbeat_loop.aclose()
            await runtime.conductor.aclose()

    first = HeartbeatStateStore(config, worker_id="dev-worker-1")
    second = HeartbeatStateStore(config, worker_id="dev-worker-2")
    assert first.path != second.path
    first.write({"present": True, "claiming_allowed": False})
    assert read_heartbeat_state(config, worker_id="dev-worker-1") is not None
    assert read_heartbeat_state(config, worker_id="dev-worker-2") is None
