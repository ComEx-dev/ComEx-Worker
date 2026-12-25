from __future__ import annotations

import json
import os
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from comex_worker.core.constants import WorkerState
from comex_worker.core.errors import WorkerRuntimeError

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hosts (
    host_id TEXT PRIMARY KEY,
    hostname TEXT NOT NULL,
    os TEXT NOT NULL,
    pid INTEGER,
    version TEXT,
    started_at REAL,
    last_heartbeat REAL,
    status TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS workers (
    worker_id TEXT PRIMARY KEY,
    worker_name TEXT,
    host_id TEXT,
    pid INTEGER,
    version TEXT,
    task_types TEXT NOT NULL DEFAULT '[]',
    task_domain TEXT,
    service_status TEXT NOT NULL DEFAULT 'STOPPED',
    process_alive INTEGER NOT NULL DEFAULT 0,
    start_time REAL,
    last_heartbeat REAL,
    active_tasks INTEGER NOT NULL DEFAULT 0,
    configured_concurrency INTEGER NOT NULL DEFAULT 1,
    completed_tasks INTEGER NOT NULL DEFAULT 0,
    failed_tasks INTEGER NOT NULL DEFAULT 0,
    cpu_percent REAL NOT NULL DEFAULT 0,
    memory_mb REAL NOT NULL DEFAULT 0,
    conductor_connected INTEGER NOT NULL DEFAULT 0,
    pool_stats TEXT NOT NULL DEFAULT '{}',
    total_rows INTEGER NOT NULL DEFAULT 0,
    total_bytes INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    restart_count INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS worker_controls (
    worker_id TEXT PRIMARY KEY,
    desired_state TEXT NOT NULL DEFAULT 'running',
    concurrency_override INTEGER,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS executions (
    execution_id TEXT PRIMARY KEY,
    request_id TEXT,
    workflow_id TEXT,
    task_id TEXT,
    worker_id TEXT NOT NULL,
    task_type TEXT NOT NULL,
    template_id TEXT,
    correlation_id TEXT,
    idempotency_key TEXT,
    status TEXT NOT NULL,
    retry_count INTEGER NOT NULL DEFAULT 0,
    started_at REAL NOT NULL,
    finished_at REAL,
    duration_ms REAL,
    rows INTEGER NOT NULL DEFAULT 0,
    bytes INTEGER NOT NULL DEFAULT 0,
    error_code TEXT,
    retryable INTEGER,
    timings_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT
);
CREATE INDEX IF NOT EXISTS executions_started_idx ON executions(started_at);
CREATE INDEX IF NOT EXISTS executions_finished_idx ON executions(finished_at);
CREATE INDEX IF NOT EXISTS executions_worker_idx ON executions(worker_id);
CREATE TABLE IF NOT EXISTS idempotency (
    key TEXT PRIMARY KEY,
    payload_hash TEXT NOT NULL,
    state TEXT NOT NULL,
    worker_id TEXT,
    execution_id TEXT,
    result_json TEXT,
    artifact_id TEXT,
    token TEXT,
    started_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id TEXT PRIMARY KEY,
    destination_id TEXT NOT NULL,
    object_key TEXT NOT NULL,
    format TEXT NOT NULL,
    row_count INTEGER NOT NULL,
    size_bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    expires_at REAL NOT NULL,
    manifest_json TEXT NOT NULL,
    worker_id TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS artifacts_expires_idx ON artifacts(expires_at);
CREATE TABLE IF NOT EXISTS pending_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    worker_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error_code TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(worker_id, task_id)
);
"""

_JSON_WORKER_FIELDS = ("task_types", "pool_stats")


@dataclass(slots=True)
class Reservation:
    status: str  # acquired | completed | in_progress | conflict
    result: dict[str, Any] | None = None


def _decode_row(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for field in _JSON_WORKER_FIELDS:
        if field in data and isinstance(data[field], str):
            try:
                data[field] = json.loads(data[field])
            except json.JSONDecodeError:
                data[field] = {} if field == "pool_stats" else []
    return data


class Registry:
    """Process-safe local registry over SQLite/WAL. Never used as a task queue."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._initialize()
            if os.name != "nt":
                try:
                    path.chmod(0o600)
                except OSError:
                    pass
        except (OSError, sqlite3.Error) as exc:
            raise WorkerRuntimeError("Cannot initialize the local worker registry") from exc

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            conn = sqlite3.connect(self.path, timeout=10.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 10000")
            conn.execute("PRAGMA foreign_keys = ON")
        except sqlite3.Error as exc:
            raise WorkerRuntimeError("Cannot open the local worker registry") from exc
        try:
            yield conn
        except sqlite3.Error as exc:
            raise WorkerRuntimeError("Local worker registry operation failed") from exc
        finally:
            conn.close()

    def _initialize(self) -> None:
        with self._connection() as conn:
            conn.executescript(_SCHEMA)
            row = conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO schema_meta(key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            elif int(row["value"]) != SCHEMA_VERSION:
                raise sqlite3.DatabaseError("unsupported registry schema version")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")

    # ---- Host -------------------------------------------------------------
    def upsert_host(
        self,
        host_id: str,
        *,
        hostname: str,
        os_name: str,
        pid: int,
        version: str,
        status: str,
        started_at: float | None = None,
    ) -> None:
        now = time.time()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO hosts(host_id, hostname, os, pid, version, started_at, last_heartbeat,
                                  status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(host_id) DO UPDATE SET
                    hostname=excluded.hostname, os=excluded.os, pid=excluded.pid,
                    version=excluded.version,
                    started_at=COALESCE(started_at, excluded.started_at),
                    last_heartbeat=excluded.last_heartbeat, status=excluded.status,
                    updated_at=excluded.updated_at
                """,
                (host_id, hostname, os_name, pid, version, started_at or now, now, status, now),
            )

    def heartbeat_host(self, host_id: str, *, status: str = "RUNNING") -> None:
        now = time.time()
        with self._connection() as conn:
            conn.execute(
                "UPDATE hosts SET last_heartbeat = ?, status = ?, updated_at = ? WHERE host_id = ?",
                (now, status, now, host_id),
            )

    def set_host_status(self, host_id: str, *, status: str, pid: int | None = None) -> None:
        now = time.time()
        with self._connection() as conn:
            if pid is None:
                conn.execute(
                    "UPDATE hosts SET status = ?, updated_at = ? WHERE host_id = ?",
                    (status, now, host_id),
                )
            else:
                conn.execute(
                    "UPDATE hosts SET status = ?, pid = ?, updated_at = ? WHERE host_id = ?",
                    (status, pid, now, host_id),
                )

    def get_host(self, host_id: str | None = None) -> dict[str, Any] | None:
        with self._connection() as conn:
            if host_id is None:
                row = conn.execute(
                    "SELECT * FROM hosts ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
            else:
                row = conn.execute("SELECT * FROM hosts WHERE host_id = ?", (host_id,)).fetchone()
        return dict(row) if row is not None else None

    # ---- Workers ----------------------------------------------------------
    def ensure_worker(
        self,
        worker_id: str,
        *,
        worker_name: str | None,
        host_id: str,
        task_types: list[str],
        concurrency: int,
    ) -> None:
        now = time.time()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO workers(worker_id, worker_name, host_id, task_types,
                                    configured_concurrency, service_status, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    worker_name=excluded.worker_name, host_id=excluded.host_id,
                    task_types=excluded.task_types,
                    configured_concurrency=excluded.configured_concurrency,
                    updated_at=excluded.updated_at
                """,
                (
                    worker_id,
                    worker_name or worker_id,
                    host_id,
                    json.dumps(task_types),
                    concurrency,
                    WorkerState.STOPPED.value,
                    now,
                ),
            )

    def register_worker(
        self,
        worker_id: str,
        *,
        worker_name: str | None,
        host_id: str,
        pid: int,
        version: str,
        task_types: list[str],
        task_domain: str | None,
        concurrency: int,
    ) -> None:
        now = time.time()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO workers(worker_id, worker_name, host_id, pid, version, task_types,
                                    task_domain, service_status, process_alive, start_time,
                                    last_heartbeat, active_tasks, configured_concurrency,
                                    completed_tasks, failed_tasks, cpu_percent, memory_mb,
                                    conductor_connected, pool_stats, total_rows, total_bytes,
                                    error_code, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 0, ?, 0, 0, 0, 0, 0, '{}', 0, 0, NULL, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    worker_name=excluded.worker_name, host_id=excluded.host_id,
                    pid=excluded.pid, version=excluded.version, task_types=excluded.task_types,
                    task_domain=excluded.task_domain, service_status=excluded.service_status,
                    process_alive=1, start_time=excluded.start_time,
                    last_heartbeat=excluded.last_heartbeat, active_tasks=0,
                    configured_concurrency=excluded.configured_concurrency,
                    completed_tasks=0, failed_tasks=0, cpu_percent=0, memory_mb=0,
                    conductor_connected=0, pool_stats='{}', total_rows=0, total_bytes=0,
                    error_code=NULL, updated_at=excluded.updated_at
                """,
                (
                    worker_id,
                    worker_name or worker_id,
                    host_id,
                    pid,
                    version,
                    json.dumps(task_types),
                    task_domain,
                    WorkerState.STARTING.value,
                    now,
                    now,
                    concurrency,
                    now,
                ),
            )

    def prepare_worker_launch(self, worker_id: str, *, pid: int, concurrency: int) -> None:
        now = time.time()
        with self._connection() as conn:
            conn.execute(
                """
                UPDATE workers SET pid = ?, configured_concurrency = ?, service_status = ?,
                    process_alive = 1, start_time = ?, last_heartbeat = ?, active_tasks = 0,
                    conductor_connected = 0, error_code = NULL, updated_at = ?
                WHERE worker_id = ?
                """,
                (pid, concurrency, WorkerState.STARTING.value, now, now, now, worker_id),
            )

    def heartbeat_worker(
        self,
        worker_id: str,
        *,
        service_status: str,
        active_tasks: int,
        completed_tasks: int,
        failed_tasks: int,
        cpu_percent: float,
        memory_mb: float,
        conductor_connected: bool,
        pool_stats: dict[str, Any],
        total_rows: int,
        total_bytes: int,
        error_code: str | None,
    ) -> None:
        now = time.time()
        with self._connection() as conn:
            conn.execute(
                """
                UPDATE workers SET service_status = ?, active_tasks = ?, completed_tasks = ?,
                    failed_tasks = ?, cpu_percent = ?, memory_mb = ?,
                    conductor_connected = ?, pool_stats = ?, total_rows = ?, total_bytes = ?,
                    error_code = ?, last_heartbeat = ?, updated_at = ?
                WHERE worker_id = ?
                """,
                (
                    service_status,
                    active_tasks,
                    completed_tasks,
                    failed_tasks,
                    round(cpu_percent, 3),
                    round(memory_mb, 3),
                    1 if conductor_connected else 0,
                    json.dumps(pool_stats),
                    total_rows,
                    total_bytes,
                    error_code,
                    now,
                    now,
                    worker_id,
                ),
            )

    def set_worker_status(
        self,
        worker_id: str,
        status: str,
        *,
        process_alive: bool | None = None,
        pid: int | None = None,
        error_code: str | None = None,
        clear_error: bool = False,
        restart_count: int | None = None,
        last_heartbeat: float | None = None,
    ) -> None:
        now = time.time()
        fields = ["service_status = ?", "updated_at = ?"]
        params: list[Any] = [status, now]
        if process_alive is not None:
            fields.append("process_alive = ?")
            params.append(1 if process_alive else 0)
        if pid is not None:
            fields.append("pid = ?")
            params.append(pid)
        if clear_error:
            fields.append("error_code = NULL")
        elif error_code is not None:
            fields.append("error_code = ?")
            params.append(error_code)
        if restart_count is not None:
            fields.append("restart_count = ?")
            params.append(restart_count)
        if last_heartbeat is not None:
            fields.append("last_heartbeat = ?")
            params.append(last_heartbeat)
        params.append(worker_id)
        with self._connection() as conn:
            conn.execute(f"UPDATE workers SET {', '.join(fields)} WHERE worker_id = ?", params)

    def list_workers(self, host_id: str | None = None) -> list[dict[str, Any]]:
        with self._connection() as conn:
            if host_id is None:
                rows = conn.execute("SELECT * FROM workers ORDER BY worker_id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM workers WHERE host_id = ? ORDER BY worker_id", (host_id,)
                ).fetchall()
        return [decoded for row in rows if (decoded := _decode_row(row)) is not None]

    def get_worker(self, worker_id: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM workers WHERE worker_id = ?", (worker_id,)).fetchone()
        return _decode_row(row)

    # ---- Controls ---------------------------------------------------------
    def set_desired_state(self, worker_id: str, desired_state: str) -> None:
        now = time.time()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO worker_controls(worker_id, desired_state, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    desired_state = excluded.desired_state, updated_at = excluded.updated_at
                """,
                (worker_id, desired_state, now),
            )

    def set_concurrency_override(self, worker_id: str, concurrency: int | None) -> None:
        now = time.time()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO worker_controls(worker_id, desired_state, concurrency_override, updated_at)
                VALUES (?, 'running', ?, ?)
                ON CONFLICT(worker_id) DO UPDATE SET
                    concurrency_override = excluded.concurrency_override,
                    updated_at = excluded.updated_at
                """,
                (worker_id, concurrency, now),
            )

    def get_desired_state(self, worker_id: str) -> str:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT desired_state FROM worker_controls WHERE worker_id = ?", (worker_id,)
            ).fetchone()
        return str(row["desired_state"]) if row is not None else "running"

    def controls(self) -> dict[str, dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute("SELECT * FROM worker_controls").fetchall()
        return {str(row["worker_id"]): dict(row) for row in rows}

    # ---- Executions -------------------------------------------------------
    def start_execution(
        self,
        execution_id: str,
        *,
        request_id: str | None,
        workflow_id: str,
        task_id: str,
        worker_id: str,
        task_type: str,
        template_id: str | None,
        correlation_id: str | None,
        idempotency_key: str | None,
        retry_count: int,
        started_at: float,
    ) -> None:
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO executions(execution_id, request_id, workflow_id, task_id, worker_id,
                    task_type, template_id, correlation_id, idempotency_key, status, retry_count,
                    started_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)
                """,
                (
                    execution_id,
                    request_id,
                    workflow_id,
                    task_id,
                    worker_id,
                    task_type,
                    template_id,
                    correlation_id,
                    idempotency_key,
                    retry_count,
                    started_at,
                ),
            )

    def finish_execution(
        self,
        execution_id: str,
        *,
        status: str,
        duration_ms: float,
        rows: int,
        bytes: int,
        error_code: str | None,
        retryable: bool | None,
        timings: dict[str, Any],
        error_message: str | None = None,
        finished_at: float | None = None,
    ) -> None:
        with self._connection() as conn:
            conn.execute(
                """
                UPDATE executions SET status = ?, finished_at = ?, duration_ms = ?, rows = ?,
                    bytes = ?, error_code = ?, retryable = ?, timings_json = ?, error_message = ?
                WHERE execution_id = ?
                """,
                (
                    status,
                    finished_at or time.time(),
                    round(duration_ms, 3),
                    rows,
                    bytes,
                    error_code,
                    None if retryable is None else (1 if retryable else 0),
                    json.dumps(timings),
                    error_message,
                    execution_id,
                ),
            )

    def get_execution(self, execution_id: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM executions WHERE execution_id = ?", (execution_id,)
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["timings"] = _safe_json_load(data.pop("timings_json", "{}"), {})
        return data

    def recent_executions(
        self, *, worker_id: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        bounded = min(max(limit, 1), 200)
        with self._connection() as conn:
            if worker_id is None:
                rows = conn.execute(
                    "SELECT * FROM executions ORDER BY started_at DESC LIMIT ?", (bounded,)
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM executions WHERE worker_id = ? ORDER BY started_at DESC LIMIT ?",
                    (worker_id, bounded),
                ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            data["timings"] = _safe_json_load(data.pop("timings_json", "{}"), {})
            result.append(data)
        return result

    def executions_between(self, since: float, until: float | None = None) -> list[dict[str, Any]]:
        end = until or time.time()
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM executions
                WHERE finished_at IS NOT NULL AND finished_at >= ? AND finished_at <= ?
                ORDER BY finished_at
                """,
                (since, end),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            data["timings"] = _safe_json_load(data.pop("timings_json", "{}"), {})
            result.append(data)
        return result

    def prune_executions(self, *, older_than_days: int) -> int:
        cutoff = time.time() - older_than_days * 86400
        with self._connection() as conn:
            cursor = conn.execute(
                "DELETE FROM executions WHERE finished_at IS NOT NULL AND finished_at < ?",
                (cutoff,),
            )
            return int(cursor.rowcount)

    # ---- Idempotency ------------------------------------------------------
    def reserve_idempotency(
        self,
        key: str,
        *,
        payload_hash: str,
        worker_id: str,
        execution_id: str,
        token: str,
        stale_seconds: float,
    ) -> Reservation:
        now = time.time()
        with self._connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                existing = conn.execute(
                    "SELECT * FROM idempotency WHERE key = ?", (key,)
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO idempotency(key, payload_hash, state, worker_id,
                            execution_id, token, started_at, updated_at)
                        VALUES (?, ?, 'running', ?, ?, ?, ?, ?)
                        """,
                        (key, payload_hash, worker_id, execution_id, token, now, now),
                    )
                    conn.execute("COMMIT")
                    return Reservation(status="acquired")
                if existing["payload_hash"] != payload_hash:
                    conn.execute("COMMIT")
                    return Reservation(status="conflict")
                if existing["state"] == "completed":
                    result = _safe_json_load(existing["result_json"], None)
                    conn.execute("COMMIT")
                    return Reservation(status="completed", result=result)
                if now - float(existing["updated_at"]) > stale_seconds:
                    conn.execute(
                        """
                        UPDATE idempotency SET worker_id = ?, execution_id = ?, token = ?,
                            updated_at = ?, started_at = ?
                        WHERE key = ? AND state = 'running'
                        """,
                        (worker_id, execution_id, token, now, now, key),
                    )
                    conn.execute("COMMIT")
                    return Reservation(status="acquired")
                conn.execute("COMMIT")
                return Reservation(status="in_progress")
            except Exception:
                conn.execute("ROLLBACK")
                raise

    def complete_idempotency(
        self,
        key: str,
        *,
        token: str,
        result: dict[str, Any],
        artifact_id: str | None = None,
    ) -> bool:
        now = time.time()
        with self._connection() as conn:
            cursor = conn.execute(
                """
                UPDATE idempotency SET state = 'completed', result_json = ?, artifact_id = ?,
                    updated_at = ?
                WHERE key = ? AND token = ? AND state = 'running'
                """,
                (json.dumps(result, default=str), artifact_id, now, key, token),
            )
            return cursor.rowcount == 1

    def fail_idempotency(self, key: str, *, token: str) -> None:
        with self._connection() as conn:
            conn.execute(
                "DELETE FROM idempotency WHERE key = ? AND token = ? AND state = 'running'",
                (key, token),
            )

    def get_idempotency(self, key: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute("SELECT * FROM idempotency WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["result"] = _safe_json_load(data.pop("result_json", None), None)
        return data

    # ---- Artifacts --------------------------------------------------------
    def register_artifact(
        self,
        manifest: dict[str, Any],
        *,
        destination_id: str,
        object_key: str,
        worker_id: str | None,
    ) -> None:
        artifact_id = str(manifest["artifact_id"])
        expires_at = _parse_iso_epoch(manifest["expires_at"])
        now = time.time()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO artifacts(artifact_id, destination_id, object_key, format, row_count,
                    size_bytes, sha256, expires_at, manifest_json, worker_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(artifact_id) DO UPDATE SET
                    destination_id=excluded.destination_id, object_key=excluded.object_key,
                    format=excluded.format, row_count=excluded.row_count,
                    size_bytes=excluded.size_bytes, sha256=excluded.sha256,
                    expires_at=excluded.expires_at, manifest_json=excluded.manifest_json,
                    worker_id=excluded.worker_id, created_at=excluded.created_at
                """,
                (
                    artifact_id,
                    destination_id,
                    object_key,
                    manifest["format"],
                    manifest["row_count"],
                    manifest["size_bytes"],
                    manifest["sha256"],
                    expires_at,
                    json.dumps(manifest),
                    worker_id,
                    now,
                ),
            )

    def get_artifact(self, artifact_id: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT * FROM artifacts WHERE artifact_id = ?", (artifact_id,)
            ).fetchone()
        if row is None:
            return None
        data = dict(row)
        data["manifest"] = _safe_json_load(data.pop("manifest_json"), None)
        return data

    def expired_artifacts(self, *, limit: int = 100) -> list[dict[str, Any]]:
        now = time.time()
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT artifact_id, destination_id, object_key, expires_at FROM artifacts "
                "WHERE expires_at <= ? ORDER BY expires_at LIMIT ?",
                (now, min(max(limit, 1), 1000)),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_artifact_record(self, artifact_id: str) -> None:
        with self._connection() as conn:
            conn.execute("DELETE FROM artifacts WHERE artifact_id = ?", (artifact_id,))

    # ---- Pending task updates (outbox) -----------------------------------
    def upsert_pending_update(
        self,
        *,
        worker_id: str,
        task_id: str,
        workflow_id: str,
        payload: dict[str, Any],
        error_code: str | None,
    ) -> None:
        now = time.time()
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO pending_updates(worker_id, task_id, workflow_id, payload_json,
                    last_error_code, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(worker_id, task_id) DO UPDATE SET
                    workflow_id=excluded.workflow_id, payload_json=excluded.payload_json,
                    last_error_code=excluded.last_error_code, updated_at=excluded.updated_at
                """,
                (
                    worker_id,
                    task_id,
                    workflow_id,
                    json.dumps(payload, default=str),
                    error_code,
                    now,
                    now,
                ),
            )

    def pending_updates(
        self, *, worker_id: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self._connection() as conn:
            if worker_id is None:
                rows = conn.execute(
                    "SELECT * FROM pending_updates ORDER BY created_at LIMIT ?",
                    (min(max(limit, 1), 500),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM pending_updates WHERE worker_id = ? ORDER BY created_at LIMIT ?",
                    (worker_id, min(max(limit, 1), 500)),
                ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            data = dict(row)
            data["payload"] = _safe_json_load(data.pop("payload_json"), None)
            result.append(data)
        return result

    def pending_update_count(self, worker_id: str | None = None) -> int:
        with self._connection() as conn:
            if worker_id is None:
                row = conn.execute("SELECT COUNT(*) AS n FROM pending_updates").fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS n FROM pending_updates WHERE worker_id = ?", (worker_id,)
                ).fetchone()
        return int(row["n"]) if row is not None else 0

    def mark_pending_attempt(self, pending_id: int, *, error_code: str | None) -> None:
        with self._connection() as conn:
            conn.execute(
                """
                UPDATE pending_updates SET attempts = attempts + 1, last_error_code = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (error_code, time.time(), pending_id),
            )

    def delete_pending_update(self, pending_id: int) -> None:
        with self._connection() as conn:
            conn.execute("DELETE FROM pending_updates WHERE id = ?", (pending_id,))

    def delete_pending_for_task(self, worker_id: str, task_id: str) -> None:
        with self._connection() as conn:
            conn.execute(
                "DELETE FROM pending_updates WHERE worker_id = ? AND task_id = ?",
                (worker_id, task_id),
            )


def _safe_json_load(value: Any, fallback: Any) -> Any:
    if not isinstance(value, str) or not value:
        return fallback
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return fallback


def _parse_iso_epoch(value: Any) -> float:
    from datetime import UTC, datetime

    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.fromisoformat(raw)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.timestamp()
    return time.time()
