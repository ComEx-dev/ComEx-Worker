from __future__ import annotations

import time
from pathlib import Path

import pytest

from comex_worker.core.config import load_config
from comex_worker.core.errors import ConflictError
from comex_worker.core.identity import load_or_create_host_identity
from comex_worker.registry.store import Registry
from comex_worker.supervisor.lock import InstanceLock
from comex_worker.supervisor.status import build_host_status
from comex_worker.supervisor.supervisor import Supervisor
from tests.helpers import write_project


async def test_duplicate_supervisor_refused(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    config = load_config(config_path)
    identity = load_or_create_host_identity(config.host.state_dir, configured_id=config.host.id)
    guard = InstanceLock(config.host.state_dir / "supervisor.lock")
    assert guard.acquire()
    try:
        supervisor = Supervisor(config, identity, config_path)
        with pytest.raises(ConflictError):
            await supervisor.run()
    finally:
        guard.release()


def test_stale_worker_is_unhealthy_and_not_ready(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    config = load_config(config_path)
    registry = Registry(config.host.state_dir / "registry.sqlite3")
    registry.upsert_host(
        config.host.id or "host-1",
        hostname="node",
        os_name="linux",
        pid=100,
        version="0.1.0",
        status="RUNNING",
    )
    registry.register_worker(
        "dev-worker-1",
        worker_name="Dev",
        host_id=config.host.id or "host-1",
        pid=200,
        version="0.1.0",
        task_types=config.workers[0].task_types,
        task_domain=None,
        concurrency=2,
    )
    registry.heartbeat_worker(
        "dev-worker-1",
        service_status="IDLE",
        active_tasks=0,
        completed_tasks=0,
        failed_tasks=0,
        cpu_percent=0,
        memory_mb=0,
        conductor_connected=True,
        pool_stats={},
        total_rows=0,
        total_bytes=0,
        error_code=None,
    )
    old = time.time() - config.supervisor.heartbeat_stale_seconds - 10
    with registry._connection() as conn:  # test setup shortcut
        conn.execute(
            "UPDATE workers SET last_heartbeat = ? WHERE worker_id = 'dev-worker-1'", (old,)
        )
    status = build_host_status(
        config,
        registry,
        identity=load_or_create_host_identity(config.host.state_dir),
        supervisor_running=False,
    )
    worker = status["workers"][0]
    assert worker["stale"] is True
    assert worker["derived_status"] == "UNHEALTHY"
    assert worker["ready"] is False
    assert status["healthy"] is False
    assert worker["heartbeat_age_seconds"] > config.supervisor.heartbeat_stale_seconds


def test_status_marks_process_dead_while_ready_state_reported(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    config = load_config(config_path)
    registry = Registry(config.host.state_dir / "registry.sqlite3")
    registry.register_worker(
        "dev-worker-1",
        worker_name="Dev",
        host_id=config.host.id or "host-1",
        pid=200,
        version="0.1.0",
        task_types=config.workers[0].task_types,
        task_domain=None,
        concurrency=2,
    )
    registry.set_worker_status(
        "dev-worker-1", "IDLE", process_alive=False, last_heartbeat=time.time()
    )
    status = build_host_status(
        config,
        registry,
        identity=load_or_create_host_identity(config.host.state_dir),
        supervisor_running=True,
    )
    worker = status["workers"][0]
    assert worker["derived_status"] == "CRASHED"
    assert worker["ready"] is False


class _ConfigExitProcess:
    returncode: int | None = None

    async def wait(self) -> int:
        self.returncode = 2
        return 2


async def test_supervisor_stops_retrying_config_crash(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    config = load_config(config_path)
    identity = load_or_create_host_identity(config.host.state_dir, configured_id=config.host.id)
    supervisor = Supervisor(config, identity, config_path)
    worker = config.workers[0]
    supervisor.registry.ensure_worker(
        worker.id,
        worker_name=worker.name,
        host_id=supervisor.host_id,
        task_types=list(worker.task_types),
        concurrency=worker.concurrency,
    )
    proc = _ConfigExitProcess()
    supervisor._processes[worker.id] = proc
    await supervisor._watch_worker(worker, proc, worker.concurrency)
    assert worker.id not in supervisor._next_restart
    assert supervisor._restart_attempts.get(worker.id, 0) == 0
    assert supervisor.registry.get_desired_state(worker.id) == "stopped"
    row = supervisor.registry.get_worker(worker.id)
    assert row is not None
    assert row["service_status"] == "CRASHED"
    assert row["error_code"] == "E_CONFIG"


async def test_supervisor_scale_rejects_capacity(tmp_path: Path) -> None:
    config_path = write_project(
        tmp_path,
        mutate=lambda raw: raw["supervisor"].__setitem__("max_concurrent_tasks", 2),
    )
    config = load_config(config_path)
    identity = load_or_create_host_identity(config.host.state_dir, configured_id=config.host.id)
    supervisor = Supervisor(config, identity, config_path)
    # Do not call run(); control operations only need registry/state. Capacity validation
    # happens before process management, so a request above the host cap is refused.
    with pytest.raises(ConflictError):
        await supervisor.scale_worker("dev-worker-1", 3)
