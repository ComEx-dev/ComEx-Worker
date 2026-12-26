from __future__ import annotations

import socket
import time
from datetime import UTC, datetime
from typing import Any

from comex_worker.core.config import AppConfig
from comex_worker.core.constants import CONTRACT_VERSION, READY_STATES, VERSION, WorkerState
from comex_worker.core.identity import HostIdentity, read_host_identity
from comex_worker.registry.store import Registry
from comex_worker.supervisor.heartbeat import (
    compatibility_summary,
    read_heartbeat_state,
    read_runtime_compatibility_state,
)


def iso_time(epoch: float | None) -> str | None:
    if epoch is None:
        return None
    return datetime.fromtimestamp(float(epoch), UTC).isoformat().replace("+00:00", "Z")


def _worker_row_default(worker_id: str) -> dict[str, Any]:
    return {
        "worker_id": worker_id,
        "service_status": WorkerState.STOPPED.value,
        "process_alive": 0,
        "pid": None,
        "last_heartbeat": None,
        "start_time": None,
        "active_tasks": 0,
        "configured_concurrency": 1,
        "completed_tasks": 0,
        "failed_tasks": 0,
        "cpu_percent": 0.0,
        "memory_mb": 0.0,
        "conductor_connected": 0,
        "pool_stats": {},
        "task_types": [],
        "task_domain": None,
        "version": None,
        "total_rows": 0,
        "total_bytes": 0,
        "error_code": None,
        "restart_count": 0,
        "worker_name": worker_id,
        "host_id": None,
    }


def build_worker_views(
    config: AppConfig,
    registry: Registry,
    *,
    now: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    current = now or time.time()
    controls = registry.controls()
    rows = {row["worker_id"]: row for row in registry.list_workers()}
    views: list[dict[str, Any]] = []
    for worker in config.workers:
        row = rows.get(worker.id, _worker_row_default(worker.id))
        control = controls.get(worker.id, {})
        override = control.get("concurrency_override")
        desired_state = str(control.get("desired_state") or "running")
        effective_concurrency = int(override) if override is not None else worker.concurrency
        process_alive = bool(row.get("process_alive"))
        last_heartbeat = row.get("last_heartbeat")
        age = max(0.0, current - float(last_heartbeat)) if last_heartbeat else None
        stale = bool(process_alive) and (
            age is None or age > config.supervisor.heartbeat_stale_seconds
        )
        reported_status = str(row.get("service_status") or WorkerState.STOPPED.value)
        derived_status = reported_status
        if (
            process_alive
            and stale
            and reported_status
            not in {
                WorkerState.STOPPED.value,
                WorkerState.CRASHED.value,
                WorkerState.DRAINING.value,
                WorkerState.STOPPING.value,
                WorkerState.UNHEALTHY.value,
            }
        ):
            derived_status = WorkerState.UNHEALTHY.value
        if not process_alive and reported_status in READY_STATES:
            derived_status = WorkerState.CRASHED.value
        ready = (
            derived_status in READY_STATES
            and process_alive
            and not stale
            and bool(row.get("conductor_connected"))
        )
        started = row.get("start_time")
        views.append(
            {
                "worker_id": worker.id,
                "name": worker.name or row.get("worker_name") or worker.id,
                "host_id": row.get("host_id") or config.host.id,
                "pid": row.get("pid"),
                "version": row.get("version"),
                "task_types": row.get("task_types") or worker.task_types,
                "task_domain": row.get("task_domain"),
                "status": reported_status,
                "derived_status": derived_status,
                "process_alive": process_alive,
                "ready": ready,
                "stale": stale,
                "heartbeat_age_seconds": round(age, 3) if age is not None else None,
                "start_time": iso_time(float(started)) if started else None,
                "uptime_seconds": round(max(0.0, current - float(started)), 3) if started else None,
                "last_heartbeat": iso_time(float(last_heartbeat)) if last_heartbeat else None,
                "active_tasks": int(row.get("active_tasks") or 0),
                "configured_concurrency": worker.concurrency,
                "concurrency_override": override,
                "effective_concurrency": effective_concurrency,
                "completed_tasks": int(row.get("completed_tasks") or 0),
                "failed_tasks": int(row.get("failed_tasks") or 0),
                "cpu_percent": float(row.get("cpu_percent") or 0.0),
                "memory_mb": float(row.get("memory_mb") or 0.0),
                "conductor_connected": bool(row.get("conductor_connected")),
                "pool_stats": row.get("pool_stats")
                if isinstance(row.get("pool_stats"), dict)
                else {},
                "total_rows": int(row.get("total_rows") or 0),
                "total_bytes": int(row.get("total_bytes") or 0),
                "error_code": row.get("error_code"),
                "restart_count": int(row.get("restart_count") or 0),
                "desired_state": desired_state,
            }
        )
    return views, controls


def build_host_status(
    config: AppConfig,
    registry: Registry,
    *,
    identity: HostIdentity | None = None,
    supervisor_running: bool,
    now: float | None = None,
) -> dict[str, Any]:
    current = now or time.time()
    identity = identity or read_host_identity(config.host.state_dir)
    host_id = identity.host_id if identity is not None else (config.host.id or "uninitialized")
    host_row = registry.get_host(host_id) if identity is not None or config.host.id else None
    workers, _controls = build_worker_views(config, registry, now=current)
    expected_running = [worker for worker in workers if worker["desired_state"] == "running"]
    healthy = (
        supervisor_running
        and bool(expected_running)
        and all(bool(worker["ready"]) for worker in expected_running)
    )
    started = host_row.get("started_at") if host_row else None
    heartbeat = read_heartbeat_state(config)
    host_status = {
        "host_id": host_id,
        "hostname": (identity.hostname if identity else None) or socket.gethostname(),
        "os": (identity.os_name if identity else None) or None,
        "environment": config.host.environment,
        "version": VERSION,
        "contract_version": CONTRACT_VERSION,
        "state_dir": str(config.host.state_dir),
        "supervisor": {
            "running": supervisor_running,
            "pid": host_row.get("pid") if host_row else None,
            "status": host_row.get("status") if host_row else "UNKNOWN",
            "started_at": iso_time(float(started)) if started else None,
            "uptime_seconds": round(max(0.0, current - float(started)), 3) if started else None,
            "last_heartbeat": iso_time(host_row.get("last_heartbeat")) if host_row else None,
            "heartbeat_age_seconds": (
                round(max(0.0, current - float(host_row["last_heartbeat"])), 3)
                if host_row and host_row.get("last_heartbeat")
                else None
            ),
        },
        "capacity": {
            "max_workers": config.supervisor.max_workers,
            "max_concurrent_tasks": config.supervisor.max_concurrent_tasks,
            "max_sql_connections": config.supervisor.max_sql_connections,
            "configured_concurrency_total": sum(
                worker["effective_concurrency"] for worker in workers
            ),
            "configured_connection_pools": sum(
                config.resources[resource_id].pool.max_connections
                for worker in config.workers
                for resource_id in worker.resources
            ),
            "configured_workers": len(workers),
        },
        "workers": workers,
        "pending_updates": registry.pending_update_count(),
        "healthy": healthy,
        "heartbeat": heartbeat,
        "compatibility": compatibility_summary(heartbeat, read_runtime_compatibility_state(config)),
        "generated_at": iso_time(current),
    }
    return host_status
