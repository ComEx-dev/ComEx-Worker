from __future__ import annotations

import getpass
import re
import socket
from pathlib import Path
from typing import Any

import yaml

from comex_worker.core.config import SupervisorConfig
from comex_worker.core.constants import CANONICAL_SERVER_URL, default_config_path
from comex_worker.core.errors import ConflictError
from comex_worker.core.identity import load_or_create_host_identity
from comex_worker.core.paths import comex_home

_WORKER_NAME_INVALID_RE = re.compile(r"[^A-Za-z0-9._ -]+")
_WORKER_ID_INVALID_RE = re.compile(r"[^a-z0-9._-]+")


def default_worker_identity() -> tuple[str, str]:
    """Derive the scaffold worker identity from the current OS user.

    Assumption: when no worker name is configured, the OS user account is the
    worker identity and one configured worker is enough for that user.
    """
    raw = getpass.getuser() or socket.gethostname() or "worker"
    name = _WORKER_NAME_INVALID_RE.sub("-", raw).strip()[:128] or "worker"
    if not name[0].isalnum():
        name = "worker"
    slug = _WORKER_ID_INVALID_RE.sub("-", name.lower()).strip("._-")
    if len(slug) < 2:
        slug = "worker" if not slug else f"{slug}-worker"
    worker_id = slug[:32].rstrip("._-")
    if len(worker_id) < 2:
        worker_id = "worker"
    return worker_id, name


def dev_config(
    root: Path,
    *,
    environment: str = "development",
    worker_id: str | None = None,
    worker_name: str | None = None,
) -> dict[str, Any]:
    state_dir = (root / "state").resolve()
    queries_dir = (root / "queries").resolve()
    artifacts_root = (root / "artifacts").resolve()
    log_dir = (root / "logs").resolve()
    identity = load_or_create_host_identity(state_dir)
    default_id, default_name = default_worker_identity()
    configured_worker_id = worker_id or default_id
    configured_worker_name = worker_name or (configured_worker_id if worker_id else default_name)
    supervisor_defaults = SupervisorConfig()
    return {
        "schema_version": 1,
        "host": {
            "id": identity.host_id,
            "name": identity.hostname,
            "environment": environment,
            "state_dir": str(state_dir),
            "queries_dir": str(queries_dir),
        },
        "supervisor": {
            "max_workers": supervisor_defaults.max_workers,
            "max_concurrent_tasks": supervisor_defaults.max_concurrent_tasks,
            "max_sql_connections": supervisor_defaults.max_sql_connections,
            "heartbeat_interval_seconds": 2.0,
            "heartbeat_stale_seconds": 10.0,
            "shutdown_timeout_seconds": 30.0,
            "restart_initial_seconds": 1.0,
            "restart_max_seconds": 30.0,
            "stable_seconds": 30.0,
            "control_enabled": True,
            "control_host": "127.0.0.1",
            "control_port": 8765,
        },
        "limits": {
            "max_artifact_bytes": 5 * 1024**3,
            "max_temp_bytes": 5 * 1024**3,
            "max_task_seconds": 900,
            "max_batch_rows": 5000,
            "min_free_disk_bytes": 128 * 1024**2,
            "idempotency_stale_seconds": 1800.0,
            "cleanup_interval_seconds": 300.0,
            "execution_retention_days": 30,
        },
        "conductor": {
            "base_url": CANONICAL_SERVER_URL,
            "auth_mode": "basic",
            "username": configured_worker_id,
            "password_ref": "env:COMEX_WORKER_PASSWORD",
            "verify": True,
            "http2": False,
            "poll_timeout_ms": 1000,
            "read_timeout_seconds": 30.0,
            "connect_timeout_seconds": 10.0,
            "update_retries": 3,
            "backoff_initial_seconds": 1.0,
            "backoff_max_seconds": 30.0,
        },
        "resources": {
            "demo-sales": {
                "type": "synthetic",
                "synthetic": {
                    "rows": 1000,
                    "start_id": 1,
                    "columns": [
                        {"name": "sale_id", "type": "int64"},
                        {"name": "territory", "type": "string"},
                        {"name": "amount", "type": "decimal", "precision": 12, "scale": 2},
                        {"name": "sold_at", "type": "timestamp"},
                    ],
                },
            }
        },
        "sql_policies": {
            "demo-read": {
                "resource_id": "demo-sales",
                "allowed_schemas": ["dbo"],
                "allowed_tables": ["dbo.demo_sales"],
                "allowed_templates": ["demo_sales_extract"],
                "allow_restricted_sql": False,
                "allow_procedures": False,
                "max_rows": 1_000_000,
                "max_bytes": 268_435_456,
                "timeout_seconds": 120,
                "max_batch_rows": 5000,
                "inline_max_rows": 100,
                "inline_max_bytes": 32_768,
            }
        },
        "storage": {
            "destinations": [
                {
                    "id": "local-artifacts",
                    "type": "local",
                    "allowed_resources": ["demo-sales"],
                    "allowed_formats": ["jsonl", "csv", "parquet"],
                    "default_ttl_seconds": 86_400,
                    "max_ttl_seconds": 604_800,
                    "root": str(artifacts_root),
                }
            ]
        },
        "workers": [
            {
                "id": configured_worker_id,
                "name": configured_worker_name,
                "task_types": [
                    "comex.sql.query",
                    "comex.sql.extract",
                    "comex.sql.healthcheck",
                    "comex.data.transform",
                    "comex.data.export",
                    "comex.worker.healthcheck",
                ],
                "concurrency": 2,
                "poll_interval_ms": 500,
                "max_poll_interval_ms": 10_000,
                "resources": ["demo-sales"],
                "policies": {"demo-sales": "demo-read"},
            }
        ],
        "logging": {
            "level": "INFO",
            "file": str((log_dir / "comex-worker.log").resolve()),
            "rotation_mb": 10,
            "backup_count": 5,
            "event_log": False,
        },
        "tracing": {
            "enabled": False,
            "service_name": "comex-worker",
            "sample_ratio": 0.1,
        },
    }


def dev_template() -> dict[str, Any]:
    return {
        "id": "demo_sales_extract",
        "version": 1,
        "title": "Demo sales extraction",
        "description": "Development-only query template over the synthetic demo dataset.",
        "resource_id": "demo-sales",
        "policy_id": "demo-read",
        "sql": (
            "SELECT sale_id, territory, amount, sold_at\n"
            "FROM dbo.demo_sales\n"
            "WHERE (:territory IS NULL OR territory = :territory)\n"
            "ORDER BY sale_id\n"
        ),
        "parameters": [
            {
                "name": "territory",
                "type": "string",
                "required": False,
                "default": None,
                "max_length": 64,
            }
        ],
        "limits": {"max_rows": 5000, "max_bytes": 67_108_864, "timeout_seconds": 60},
    }


def init_project(*, force: bool = False) -> dict[str, Any]:
    config_path = default_config_path()
    root = comex_home()
    query_path = root / "queries" / "demo_sales_extract.yaml"
    env_path = root / ".env.example"
    if not force:
        existing = [path for path in (config_path, query_path, env_path) if path.exists()]
        if existing:
            raise ConflictError(
                "Refusing to overwrite existing scaffold files without --force: "
                + ", ".join(str(path) for path in existing)
            )
    for directory in (
        root,
        root / "queries",
        root / "state",
        root / "artifacts",
        root / "logs",
    ):
        directory.mkdir(parents=True, exist_ok=True)
    config = dev_config(root)
    config["host"]["id"] = load_or_create_host_identity(root / "state").host_id
    template = dev_template()
    config_path.write_text(
        "# ComEx-Worker development scaffold. Replace the synthetic resource with MSSQL before production.\n"
        + yaml.safe_dump(config, sort_keys=False),
        encoding="utf-8",
    )
    query_path.write_text(
        "# Development-only query template. Table and parameter allowlists remain enforced.\n"
        + yaml.safe_dump(template, sort_keys=False),
        encoding="utf-8",
    )
    if force or not env_path.exists():
        env_path.write_text(
            "COMEX_WORKER_PASSWORD=replace_with_gateway_password\n"
            "HTTP_PROXY=\n"
            "HTTPS_PROXY=\n"
            "NO_PROXY=127.0.0.1,localhost\n"
            "SSL_CERT_FILE=\n",
            encoding="utf-8",
        )
    return {
        "root": str(root),
        "config": str(config_path),
        "template": str(query_path),
        "env_example": str(env_path),
        "host_id": config["host"]["id"],
        "environment": config["host"]["environment"],
        "next_steps": [
            "Set COMEX_WORKER_PASSWORD to the worker gateway credential (never commit it).",
            "Run: comex-worker config validate",
            "Run: comex-worker doctor --offline",
        ],
    }
