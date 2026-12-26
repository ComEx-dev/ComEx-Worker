from __future__ import annotations

import json
import time
from typing import Any

from comex_worker.core.config import AppConfig
from comex_worker.registry.store import Registry
from comex_worker.supervisor.heartbeat import (
    compatibility_summary,
    read_heartbeat_state,
    read_runtime_compatibility_state,
)

_WINDOWS: tuple[tuple[str, float], ...] = (("5m", 300.0), ("1h", 3600.0))
_LATENCY_WINDOW_SECONDS = 3600.0
_STAGE_KEYS: tuple[tuple[str, str], ...] = (
    ("end_to_end", "e2e_ms"),
    ("queue_wait", "queue_wait_ms"),
    ("poll_delay", "poll_ms"),
    ("validation", "validation_ms"),
    ("db_connect", "db_connect_ms"),
    ("sql_execute", "sql_execute_ms"),
    ("data_fetch", "fetch_ms"),
    ("processing", "artifact_write_ms"),
    ("artifact_upload", "artifact_upload_ms"),
    ("result_report", "report_ms"),
)
_QUANTILES: tuple[tuple[str, float, int], ...] = (
    ("0.5", 0.5, 2),
    ("0.95", 0.95, 20),
    ("0.99", 0.99, 100),
)


def percentile(values: list[float], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * quantile
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    fraction = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * fraction


def latency_from_executions(executions: list[dict[str, Any]]) -> dict[str, Any]:
    stages: dict[str, list[float]] = {name: [] for name, _ in _STAGE_KEYS}
    for execution in executions:
        timings = execution.get("timings")
        if not isinstance(timings, dict):
            timings = {}
        for stage, key in _STAGE_KEYS:
            raw = timings.get(key)
            if raw is None and stage == "end_to_end":
                raw = execution.get("duration_ms")
            if isinstance(raw, (int, float)):
                stages[stage].append(float(raw))
    result: dict[str, Any] = {}
    for stage, values in stages.items():
        entry: dict[str, Any] = {"samples": len(values)}
        for _label, quantile, minimum in _QUANTILES:
            if len(values) >= minimum:
                value = percentile(values, quantile)
                if value is not None:
                    entry[f"p{int(quantile * 1000) / 10:g}_ms"] = round(value, 3)
        if entry["samples"]:
            result[stage] = entry
    return result


def _window_summary(executions: list[dict[str, Any]], seconds: float) -> dict[str, Any]:
    completed = sum(1 for item in executions if item.get("status") == "completed")
    failed = sum(1 for item in executions if item.get("status") == "failed")
    canceled = sum(1 for item in executions if item.get("status") == "canceled")
    finished = completed + failed + canceled
    terminal = completed + failed
    retried = sum(1 for item in executions if int(item.get("retry_count") or 0) > 0)
    return {
        "window_seconds": seconds,
        "completed": completed,
        "failed": failed,
        "canceled": canceled,
        "finished": finished,
        "throughput_per_second": round(finished / seconds, 6) if seconds > 0 else 0.0,
        "success_rate": round(completed / terminal, 6) if terminal else None,
        "failure_rate": round(failed / terminal, 6) if terminal else None,
        "retry_rate": round(retried / finished, 6) if finished else 0.0,
        "rows": sum(int(item.get("rows") or 0) for item in executions),
        "bytes": sum(int(item.get("bytes") or 0) for item in executions),
    }


def compute_metrics(
    config: AppConfig,
    registry: Registry,
    workers: list[dict[str, Any]],
    *,
    now: float | None = None,
) -> dict[str, Any]:
    current = now or time.time()
    running_states = {
        "STARTING",
        "IDLE",
        "BUSY",
        "DRAINING",
        "STOPPING",
        "DEGRADED",
        "UNHEALTHY",
    }
    running = sum(1 for worker in workers if worker.get("status") in running_states)
    healthy = sum(1 for worker in workers if worker.get("ready"))
    active = sum(int(worker.get("active_tasks") or 0) for worker in workers)
    states: dict[str, int] = {}
    for worker in workers:
        state = str(worker.get("status") or "UNKNOWN")
        states[state] = states.get(state, 0) + 1
    windows: dict[str, Any] = {}
    for label, seconds in _WINDOWS:
        windows[label] = _window_summary(
            registry.executions_between(current - seconds, current), seconds
        )
    hour_executions = registry.executions_between(current - _LATENCY_WINDOW_SECONDS, current)
    pools: list[dict[str, Any]] = []
    for worker in workers:
        pool_stats = worker.get("pool_stats") or {}
        if not isinstance(pool_stats, dict):
            continue
        for resource_id, stats in pool_stats.items():
            if not isinstance(stats, dict):
                continue
            pools.append(
                {
                    "worker_id": worker["worker_id"],
                    "resource_id": resource_id,
                    "in_use": int(stats.get("in_use") or 0),
                    "idle": int(stats.get("idle") or 0),
                    "max_connections": int(stats.get("max_connections") or 0),
                    "utilization": float(stats.get("utilization") or 0.0),
                }
            )
    return {
        "generated_at": current,
        "compatibility": compatibility_summary(
            read_heartbeat_state(config), read_runtime_compatibility_state(config)
        ),
        "workers": {
            "running": running,
            "healthy": healthy,
            "total": len(workers),
            "active_tasks": active,
            "states": states,
        },
        "windows": windows,
        "latency_ms": latency_from_executions(hour_executions),
        "pools": pools,
        "pending_updates": registry.pending_update_count(),
        "per_worker": [
            {
                "worker_id": worker["worker_id"],
                "status": worker.get("status"),
                "ready": bool(worker.get("ready")),
                "active_tasks": int(worker.get("active_tasks") or 0),
                "heartbeat_age_seconds": worker.get("heartbeat_age_seconds"),
                "cpu_percent": worker.get("cpu_percent"),
                "memory_mb": worker.get("memory_mb"),
                "rows": int(worker.get("total_rows") or 0),
                "bytes": int(worker.get("total_bytes") or 0),
            }
            for worker in workers
        ],
    }


def _escape_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _labels(**labels: Any) -> str:
    if not labels:
        return ""
    parts = [f'{key}="{_escape_label(str(value))}"' for key, value in labels.items()]
    return "{" + ",".join(parts) + "}"


def _line(name: str, value: float | int, **labels: Any) -> str:
    return f"{name}{_labels(**labels)} {float(value):.6g}"


def render_prometheus(snapshot: dict[str, Any]) -> str:
    lines: list[str] = []

    def metric(name: str, help_text: str, kind: str, samples: list[str]) -> None:
        lines.append(f"# HELP {name} {help_text}")
        lines.append(f"# TYPE {name} {kind}")
        lines.extend(samples)

    workers = snapshot["workers"]
    metric(
        "comex_worker_running_workers",
        "Worker processes currently alive in a non-terminal state.",
        "gauge",
        [_line("comex_worker_running_workers", workers["running"])],
    )
    metric(
        "comex_worker_healthy_workers",
        "Workers with fresh heartbeat, live process and Conductor readiness.",
        "gauge",
        [_line("comex_worker_healthy_workers", workers["healthy"])],
    )
    metric(
        "comex_worker_active_tasks",
        "Tasks currently executing across workers.",
        "gauge",
        [_line("comex_worker_active_tasks", workers["active_tasks"])],
    )
    state_lines = [
        _line("comex_worker_workers", count, state=state)
        for state, count in sorted(workers["states"].items())
    ]
    metric(
        "comex_worker_workers",
        "Workers by reported service state.",
        "gauge",
        state_lines,
    )
    throughput_lines: list[str] = []
    success_lines: list[str] = []
    failure_lines: list[str] = []
    retry_lines: list[str] = []
    for label in ("5m", "1h"):
        window = snapshot["windows"][label]
        throughput_lines.append(
            _line(
                "comex_worker_task_throughput_per_second",
                window["throughput_per_second"],
                window=label,
            )
        )
        if window["success_rate"] is not None:
            success_lines.append(
                _line("comex_worker_task_success_rate", window["success_rate"], window=label)
            )
            failure_lines.append(
                _line("comex_worker_task_failure_rate", window["failure_rate"], window=label)
            )
        retry_lines.append(
            _line("comex_worker_task_retry_rate", window["retry_rate"], window=label)
        )
    metric(
        "comex_worker_task_throughput_per_second",
        "Finished tasks per second.",
        "gauge",
        throughput_lines,
    )
    metric(
        "comex_worker_task_success_rate",
        "Completed share of terminal tasks.",
        "gauge",
        success_lines,
    )
    metric(
        "comex_worker_task_failure_rate",
        "Failed share of terminal tasks.",
        "gauge",
        failure_lines,
    )
    metric(
        "comex_worker_task_retry_rate",
        "Share of finished tasks that were retries.",
        "gauge",
        retry_lines,
    )
    metric(
        "comex_worker_rows_processed_total",
        "Rows processed in the current worker sessions.",
        "counter",
        [
            _line(
                "comex_worker_rows_processed_total", worker["rows"], worker_id=worker["worker_id"]
            )
            for worker in snapshot["per_worker"]
        ],
    )
    metric(
        "comex_worker_bytes_processed_total",
        "Bytes processed in the current worker sessions.",
        "counter",
        [
            _line(
                "comex_worker_bytes_processed_total", worker["bytes"], worker_id=worker["worker_id"]
            )
            for worker in snapshot["per_worker"]
        ],
    )
    metric(
        "comex_worker_worker_active_tasks",
        "Active tasks per worker.",
        "gauge",
        [
            _line(
                "comex_worker_worker_active_tasks",
                worker["active_tasks"],
                worker_id=worker["worker_id"],
            )
            for worker in snapshot["per_worker"]
        ],
    )
    metric(
        "comex_worker_heartbeat_age_seconds",
        "Age of the latest worker heartbeat.",
        "gauge",
        [
            _line(
                "comex_worker_heartbeat_age_seconds",
                worker["heartbeat_age_seconds"]
                if worker["heartbeat_age_seconds"] is not None
                else -1,
                worker_id=worker["worker_id"],
            )
            for worker in snapshot["per_worker"]
        ],
    )
    metric(
        "comex_worker_cpu_percent",
        "Worker process CPU utilization percentage.",
        "gauge",
        [
            _line(
                "comex_worker_cpu_percent",
                worker["cpu_percent"] or 0.0,
                worker_id=worker["worker_id"],
            )
            for worker in snapshot["per_worker"]
        ],
    )
    metric(
        "comex_worker_memory_bytes",
        "Worker process resident memory in bytes.",
        "gauge",
        [
            _line(
                "comex_worker_memory_bytes",
                (worker["memory_mb"] or 0.0) * 1024 * 1024,
                worker_id=worker["worker_id"],
            )
            for worker in snapshot["per_worker"]
        ],
    )
    metric(
        "comex_worker_ready",
        "1 when a worker is live, fresh and conductor-ready.",
        "gauge",
        [
            _line("comex_worker_ready", 1 if worker["ready"] else 0, worker_id=worker["worker_id"])
            for worker in snapshot["per_worker"]
        ],
    )
    metric(
        "comex_worker_sql_pool_in_use",
        "SQL connections currently in use.",
        "gauge",
        [
            _line(
                "comex_worker_sql_pool_in_use",
                pool["in_use"],
                worker_id=pool["worker_id"],
                resource_id=pool["resource_id"],
            )
            for pool in snapshot["pools"]
        ],
    )
    metric(
        "comex_worker_sql_pool_max_connections",
        "Configured maximum SQL connections for the pool.",
        "gauge",
        [
            _line(
                "comex_worker_sql_pool_max_connections",
                pool["max_connections"],
                worker_id=pool["worker_id"],
                resource_id=pool["resource_id"],
            )
            for pool in snapshot["pools"]
        ],
    )
    metric(
        "comex_worker_sql_pool_utilization",
        "SQL connection pool utilization ratio.",
        "gauge",
        [
            _line(
                "comex_worker_sql_pool_utilization",
                pool["utilization"],
                worker_id=pool["worker_id"],
                resource_id=pool["resource_id"],
            )
            for pool in snapshot["pools"]
        ],
    )
    latency_lines: list[str] = []
    for stage, values in sorted(snapshot["latency_ms"].items()):
        for key, value in values.items():
            if not key.endswith("_ms"):
                continue
            # keys are p50_ms, p95_ms, p99_ms -> 0.5, 0.95, 0.99
            q = {"p50": "0.5", "p95": "0.95", "p99": "0.99"}.get(key[:-3], key[:-3])
            latency_lines.append(
                _line(
                    "comex_worker_stage_duration_seconds",
                    float(value) / 1000.0,
                    stage=stage,
                    quantile=q,
                    window="1h",
                )
            )
    metric(
        "comex_worker_stage_duration_seconds",
        "Task lifecycle stage latency quantiles (emitted only with sufficient samples).",
        "gauge",
        latency_lines,
    )
    metric(
        "comex_worker_pending_updates",
        "Task results waiting in the local outbox for Conductor delivery.",
        "gauge",
        [_line("comex_worker_pending_updates", snapshot["pending_updates"])],
    )
    compatibility = snapshot.get("compatibility") or {}
    denied = bool(
        compatibility.get("upgrade_required")
        or compatibility.get("runtime_denied")
        or compatibility.get("contract_version_compatibility") == "refuse"
    )
    metric(
        "comex_worker_compatibility_denied",
        "1 when the platform compatibility gate denies task claiming.",
        "gauge",
        [_line("comex_worker_compatibility_denied", 1 if denied else 0)],
    )
    return "\n".join(lines) + "\n"


def compact_metrics_json(snapshot: dict[str, Any]) -> dict[str, Any]:
    """JSON-safe copy without internal epoch formatting surprises."""
    return json.loads(json.dumps(snapshot, default=str))
