from __future__ import annotations

import asyncio
import json
import os
import socket
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import yaml

from comex_worker.core.scaffold import dev_config, dev_template

PASSWORD = "test-worker-password"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def write_project(
    root: Path,
    *,
    rows: int = 20,
    conductor_url: str = "http://127.0.0.1:8080/api",
    control_port: int | None = None,
    mutate: Callable[[dict[str, Any]], None] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    raw = dev_config(root)
    raw["conductor"]["username"] = "dev-worker-1"
    raw["workers"][0]["id"] = "dev-worker-1"
    raw["workers"][0]["name"] = "Development Worker"
    raw["conductor"].update(
        {
            "base_url": conductor_url,
            "poll_timeout_ms": 100,
            "read_timeout_seconds": 10.0,
            "update_retries": 0,
            "backoff_initial_seconds": 0.05,
            "backoff_max_seconds": 0.2,
            "circuit_failure_threshold": 50,
        }
    )
    raw["supervisor"].update(
        {
            "heartbeat_interval_seconds": 0.5,
            "heartbeat_stale_seconds": 2.0,
            "shutdown_timeout_seconds": 8.0,
            "restart_initial_seconds": 0.1,
            "restart_max_seconds": 0.5,
            "stable_seconds": 30.0,
        }
    )
    if control_port is not None:
        raw["supervisor"]["control_port"] = control_port
    raw["resources"]["demo-sales"]["synthetic"]["rows"] = rows
    raw["sql_policies"]["demo-read"]["inline_max_rows"] = 1000
    raw["sql_policies"]["demo-read"]["inline_max_bytes"] = 32_768
    raw["workers"][0]["poll_interval_ms"] = 100
    raw["workers"][0]["max_poll_interval_ms"] = 500
    if mutate is not None:
        mutate(raw)
    config_path = root / ".comex" / "config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    queries_dir = Path(raw["host"]["queries_dir"])
    queries_dir.mkdir(parents=True, exist_ok=True)
    template_path = queries_dir / "demo_sales_extract.yaml"
    template_path.write_text(yaml.safe_dump(dev_template(), sort_keys=False), encoding="utf-8")
    return config_path


def write_installed_plugins(state_dir: Path, plugins: dict[str, list[str]]) -> None:
    path = state_dir / "plugins" / "installed.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    records = {
        plugin_id: {
            "plugin_id": plugin_id,
            "repo": f"ComEx-dev/{plugin_id}",
            "commit": "a" * 40,
            "task_types": task_types,
            "entry_point": "hello_world.py",
        }
        for plugin_id, task_types in plugins.items()
    }
    path.write_text(json.dumps({"plugins": records}, sort_keys=True) + "\n", encoding="utf-8")


def set_worker_password(monkeypatch: Any) -> None:
    monkeypatch.setenv("COMEX_WORKER_PASSWORD", PASSWORD)
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    monkeypatch.delenv("NO_PROXY", raising=False)


async def wait_until(
    predicate: Callable[[], bool],
    *,
    timeout: float = 8.0,
    interval: float = 0.05,
    message: str = "condition not reached",
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(interval)
    raise AssertionError(message)


def wait_worker_ready(config: Any, worker_id: str = "dev-worker-1") -> bool:
    from comex_worker.registry.store import Registry

    registry = Registry(config.host.state_dir / "registry.sqlite3")
    row = registry.get_worker(worker_id)
    return bool(
        row
        and row.get("process_alive")
        and row.get("conductor_connected")
        and row.get("service_status") in {"IDLE", "BUSY"}
    )


def wait_worker_status(config: Any, statuses: set[str], worker_id: str = "dev-worker-1") -> bool:
    from comex_worker.registry.store import Registry

    registry = Registry(config.host.state_dir / "registry.sqlite3")
    row = registry.get_worker(worker_id)
    return bool(row and row.get("service_status") in statuses)


def env_for_cli() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("COMEX_WORKER_PASSWORD", PASSWORD)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "SSL_CERT_FILE"):
        env.pop(key, None)
    return env


def env_for_config(config_path: Path) -> dict[str, str]:
    env = env_for_cli()
    if config_path.parent.name == ".comex" and config_path.name == "config.yaml":
        home = config_path.parent.parent
        env["HOME"] = str(home)
        env["USERPROFILE"] = str(home)
    return env


def write_credential(
    path: Path,
    *,
    worker_id: str = "11111111-1111-4111-8111-111111111111",
    api_key: str = "cw_" + "A" * 43,
    credential_version: int = 1,
    previous: dict[str, Any] | None = None,
) -> Path:
    from comex_worker.core.constants import (
        CANONICAL_HEARTBEAT_URL,
        CANONICAL_REGISTRATION_URL,
        CANONICAL_SERVER_URL,
        CONTRACT_VERSION,
    )
    from comex_worker.credentials.store import (
        CredentialRecord,
        CredentialStore,
        PreviousCredential,
        fingerprint_for,
    )

    record: dict[str, Any] = {
        "schema_version": 1,
        "worker_id": worker_id,
        "server_url": CANONICAL_SERVER_URL,
        "heartbeat_url": CANONICAL_HEARTBEAT_URL,
        "registration_url": CANONICAL_REGISTRATION_URL,
        "consumer_name": f"worker-{worker_id}-v{credential_version}",
        "credential_version": credential_version,
        "api_key": api_key,
        "fingerprint": fingerprint_for(api_key),
        "contract_version": CONTRACT_VERSION,
        "installed_at": "2026-12-26T00:00:00Z",
    }
    if previous is not None:
        record["previous"] = PreviousCredential.model_validate(previous)
    store = CredentialStore(path)
    store.write(CredentialRecord.model_validate(record))
    return path


def worker_credential_path(base: Path, worker_id: str = "dev-worker-1") -> Path:
    return base.parent / "workers" / worker_id / base.name
