from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from comex_worker.core.constants import WorkerState
from comex_worker.registry.store import Registry


def _registry(tmp_path: Path) -> Registry:
    return Registry(tmp_path / "registry.sqlite3")


def test_host_and_worker_registration_persist(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.upsert_host(
        "host-1", hostname="node", os_name="linux", pid=123, version="0.1.0", status="RUNNING"
    )
    started = registry.get_host("host-1")
    assert started and started["status"] == "RUNNING"
    registry.heartbeat_host("host-1")
    assert registry.get_host("host-1")["last_heartbeat"] >= started["last_heartbeat"]
    registry.upsert_host(
        "host-1", hostname="node", os_name="linux", pid=456, version="0.1.0", status="STARTING"
    )
    assert registry.get_host("host-1")["started_at"] == pytest.approx(started["started_at"])
    registry.ensure_worker(
        "w1",
        worker_name="Worker 1",
        host_id="host-1",
        task_types=["comex.sql.query"],
        concurrency=2,
    )
    registry.register_worker(
        "w1",
        worker_name="Worker 1",
        host_id="host-1",
        pid=999,
        version="0.1.0",
        task_types=["comex.sql.query", "comex.sql.extract"],
        task_domain="sales",
        concurrency=2,
    )
    row = registry.get_worker("w1")
    assert row is not None
    assert row["process_alive"] == 1
    assert row["service_status"] == WorkerState.STARTING.value
    assert row["task_types"] == ["comex.sql.query", "comex.sql.extract"]
    assert row["task_domain"] == "sales"
    registry.heartbeat_worker(
        "w1",
        service_status=WorkerState.BUSY.value,
        active_tasks=1,
        completed_tasks=3,
        failed_tasks=1,
        cpu_percent=12.5,
        memory_mb=64.0,
        conductor_connected=True,
        pool_stats={"sales-db": {"in_use": 1, "max_connections": 2}},
        total_rows=100,
        total_bytes=2048,
        error_code=None,
    )
    row = registry.get_worker("w1")
    assert row["service_status"] == "BUSY"
    assert row["pool_stats"]["sales-db"]["in_use"] == 1
    assert row["conductor_connected"] == 1
    registry.set_worker_status("w1", "STOPPED", process_alive=False, clear_error=True)
    row = registry.get_worker("w1")
    assert row["process_alive"] == 0 and row["error_code"] is None


def test_controls_default_and_override(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    assert registry.get_desired_state("w1") == "running"
    registry.set_desired_state("w1", "stopped")
    assert registry.get_desired_state("w1") == "stopped"
    registry.set_concurrency_override("w1", 5)
    controls = registry.controls()
    assert controls["w1"]["desired_state"] == "stopped"
    assert controls["w1"]["concurrency_override"] == 5


def test_execution_lifecycle_and_retention(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.start_execution(
        "ex1",
        request_id="req1",
        workflow_id="wf1",
        task_id="task1",
        worker_id="w1",
        task_type="comex.sql.query",
        template_id="t1",
        correlation_id="corr1",
        idempotency_key="idem1",
        retry_count=0,
        started_at=time.time(),
    )
    registry.finish_execution(
        "ex1",
        status="completed",
        duration_ms=12.5,
        rows=5,
        bytes=100,
        error_code=None,
        retryable=None,
        timings={"e2e_ms": 15.0, "queue_wait_ms": 2.0},
    )
    row = registry.get_execution("ex1")
    assert row and row["status"] == "completed"
    assert row["timings"]["queue_wait_ms"] == 2.0
    assert registry.recent_executions(worker_id="w1")[0]["execution_id"] == "ex1"
    assert registry.executions_between(time.time() - 60)[0]["rows"] == 5
    assert registry.prune_executions(older_than_days=0) in {0, 1}


def test_idempotency_reserve_complete_conflict_takeover(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    first = registry.reserve_idempotency(
        "idem",
        payload_hash="a" * 64,
        worker_id="w1",
        execution_id="ex1",
        token="tok1",
        stale_seconds=600,
    )
    assert first.status == "acquired"
    running = registry.reserve_idempotency(
        "idem",
        payload_hash="a" * 64,
        worker_id="w2",
        execution_id="ex2",
        token="tok2",
        stale_seconds=600,
    )
    assert running.status == "in_progress"
    conflict = registry.reserve_idempotency(
        "idem",
        payload_hash="b" * 64,
        worker_id="w2",
        execution_id="ex2",
        token="tok2",
        stale_seconds=600,
    )
    assert conflict.status == "conflict"
    assert registry.complete_idempotency(
        "idem", token="tok1", result={"row_count": 1, "ok": True}, artifact_id="art_1"
    )
    assert not registry.complete_idempotency("idem", token="tok2", result={"wrong": True})
    completed = registry.reserve_idempotency(
        "idem",
        payload_hash="a" * 64,
        worker_id="w2",
        execution_id="ex3",
        token="tok3",
        stale_seconds=600,
    )
    assert completed.status == "completed"
    assert completed.result == {"row_count": 1, "ok": True}
    assert registry.get_idempotency("idem")["artifact_id"] == "art_1"

    # Failed attempts release the key; stale running attempts may be taken over.
    registry.reserve_idempotency(
        "idem2",
        payload_hash="c" * 64,
        worker_id="w1",
        execution_id="ex4",
        token="tok4",
        stale_seconds=0.0001,
    )
    time.sleep(0.002)
    takeover = registry.reserve_idempotency(
        "idem2",
        payload_hash="c" * 64,
        worker_id="w2",
        execution_id="ex5",
        token="tok5",
        stale_seconds=0.0001,
    )
    assert takeover.status == "acquired"
    registry.fail_idempotency("idem2", token="tok4")
    assert registry.get_idempotency("idem2")["worker_id"] == "w2"
    registry.fail_idempotency("idem2", token="tok5")
    assert registry.get_idempotency("idem2") is None


def test_artifact_metadata_expiry_and_pending_updates(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    expires = (datetime.now(UTC) + timedelta(seconds=60)).isoformat()
    manifest = {
        "artifact_id": "art_1",
        "format": "parquet",
        "row_count": 10,
        "size_bytes": 100,
        "sha256": "a" * 64,
        "expires_at": expires,
    }
    registry.register_artifact(
        manifest, destination_id="local", object_key="scope/art_1.parquet", worker_id="w1"
    )
    record = registry.get_artifact("art_1")
    assert record and record["object_key"] == "scope/art_1.parquet"
    assert record["manifest"]["row_count"] == 10
    assert registry.expired_artifacts() == []
    registry.register_artifact(
        {
            **manifest,
            "artifact_id": "art_old",
            "expires_at": (datetime.now(UTC) - timedelta(seconds=5)).isoformat(),
        },
        destination_id="local",
        object_key="scope/art_old.parquet",
        worker_id="w1",
    )
    expired = registry.expired_artifacts()
    assert [item["artifact_id"] for item in expired] == ["art_old"]
    registry.delete_artifact_record("art_old")

    registry.upsert_pending_update(
        worker_id="w1",
        task_id="task1",
        workflow_id="wf1",
        payload={"taskId": "task1", "status": "COMPLETED"},
        error_code="E_NETWORK",
    )
    pending = registry.pending_updates(worker_id="w1")
    assert len(pending) == 1 and pending[0]["payload"]["taskId"] == "task1"
    assert registry.pending_update_count() == 1
    registry.mark_pending_attempt(pending[0]["id"], error_code="E_NETWORK")
    assert registry.pending_updates(worker_id="w1")[0]["attempts"] == 1
    registry.delete_pending_update(pending[0]["id"])
    assert registry.pending_update_count() == 0
    registry.upsert_pending_update(
        worker_id="w1", task_id="task2", workflow_id="wf2", payload={"x": 1}, error_code=None
    )
    registry.delete_pending_for_task("w1", "task2")
    assert registry.pending_update_count() == 0


def test_registry_survives_reopen(tmp_path: Path) -> None:
    registry = _registry(tmp_path)
    registry.upsert_host(
        "host-persist", hostname="node", os_name="linux", pid=1, version="0.1.0", status="RUNNING"
    )
    reopened = _registry(tmp_path)
    assert reopened.get_host("host-persist") is not None
