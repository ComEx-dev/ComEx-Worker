from __future__ import annotations

import json
import os
import platform
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import psutil
import pytest

from comex_worker.core.config import load_config
from comex_worker.core.constants import (
    TASK_SQL_QUERY,
    TASK_WORKER_HEALTHCHECK,
)
from comex_worker.supervisor.control import control_request
from tests.fakes import FakeConductor
from tests.helpers import env_for_cli, free_port, write_project


def _run_cli(
    config_path: Path, *args: str, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "comex_worker", "--config", str(config_path), "--json", *args],
        env=env_for_cli(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _run_cli_text(
    config_path: Path, *args: str, timeout: float = 30.0
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "comex_worker", "--config", str(config_path), *args],
        env=env_for_cli(),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _cli_data(result: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"CLI did not return JSON (rc={result.returncode}): stdout={result.stdout!r} stderr={result.stderr!r}"
        ) from exc
    assert payload.get("ok") is True, payload
    return payload["data"]


def _wait_cli_healthy(config_path: Path, timeout: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: tuple[int, str] | None = None
    while time.monotonic() < deadline:
        result = _run_cli(config_path, "host", "status", "--check")
        last = (result.returncode, result.stdout + result.stderr)
        if result.returncode == 0:
            return _cli_data(result)
        time.sleep(0.25)
    raise AssertionError(f"Supervisor did not become healthy: {last}")


def _wait_worker_ready(config_path: Path, worker_id: str, timeout: float = 10.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = _run_cli(config_path, "worker", "list")
        if result.returncode == 0:
            data = _cli_data(result)
            worker = next((w for w in data["workers"] if w["worker_id"] == worker_id), None)
            if worker is not None and worker["ready"] is True:
                return worker
        time.sleep(0.25)
    raise AssertionError(f"Worker {worker_id} did not become ready")


@pytest.mark.e2e
@pytest.mark.integration
@pytest.mark.skipif(
    os.name == "nt", reason="POSIX subprocess signal path; Windows service covered separately"
)
def test_supervisor_multiworker_lifecycle_scale_recovery_and_shutdown(tmp_path: Path) -> None:
    fake = FakeConductor().start()
    log_path = tmp_path / "supervisor-e2e.log"
    process: subprocess.Popen[bytes] | None = None
    try:

        def mutate(raw: dict[str, Any]) -> None:
            raw["supervisor"]["max_workers"] = 2
            raw["supervisor"]["max_sql_connections"] = 8
            raw["supervisor"]["control_port"] = free_port()
            raw["supervisor"]["shutdown_timeout_seconds"] = 6.0
            raw["workers"].append(
                {
                    "id": "dev-worker-2",
                    "name": "Development Worker 2",
                    "task_types": [
                        "comex.sql.query",
                        "comex.worker.healthcheck",
                    ],
                    "concurrency": 1,
                    "poll_interval_ms": 100,
                    "max_poll_interval_ms": 500,
                    "resources": ["demo-sales"],
                    "policies": {"demo-sales": "demo-read"},
                }
            )

        config_path = write_project(
            tmp_path,
            rows=20,
            conductor_url=fake.base_url,
            control_port=free_port(),
            mutate=mutate,
        )
        # control_port is set both in mutate and writer arg; keep the writer's explicit one.
        config = load_config(config_path)
        with log_path.open("wb") as log_handle:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "comex_worker",
                    "--config",
                    str(config_path),
                    "supervisor",
                    "run",
                ],
                env=env_for_cli(),
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
            )
            status = _wait_cli_healthy(config_path, timeout=20)
            assert len(status["workers"]) == 2
            assert platform.system()
            worker1 = _wait_worker_ready(config_path, "dev-worker-1")
            worker2 = _wait_worker_ready(config_path, "dev-worker-2")
            pid1 = worker1["pid"]
            pid2 = worker2["pid"]
            assert pid1 and pid2 and pid1 != pid2
            assert worker1["ready"] and worker2["ready"]

            # Both configured workers poll the same task type; worker identity is per process.
            listed = _cli_data(_run_cli(config_path, "worker", "list"))
            assert {worker["worker_id"] for worker in listed["workers"]} == {
                "dev-worker-1",
                "dev-worker-2",
            }

            # Stop worker 2 so worker 1 must consume the shared task type.
            stop2 = _run_cli(config_path, "worker", "stop", "dev-worker-2")
            assert stop2.returncode == 0, stop2.stdout + stop2.stderr
            _wait_worker_ready(config_path, "dev-worker-1")
            task1 = fake.enqueue(
                TASK_SQL_QUERY,
                {
                    "request_id": "e2e-q1",
                    "idempotency_key": "e2e-q1",
                    "resource_id": "demo-sales",
                    "template_id": "demo_sales_extract",
                    "parameters": {},
                },
            )
            result1 = fake.wait_for_result(task1["taskId"], timeout=10)
            assert result1["status"] == "COMPLETED"
            execs = _cli_data(_run_cli(config_path, "host", "inspect"))["recent_executions"]
            assert execs[0]["worker_id"] == "dev-worker-1"

            # Start worker 2 and stop worker 1 so worker 2 consumes the same task type.
            assert _run_cli(config_path, "worker", "start", "dev-worker-2").returncode == 0
            _wait_worker_ready(config_path, "dev-worker-2")
            assert _run_cli(config_path, "worker", "stop", "dev-worker-1").returncode == 0
            task2 = fake.enqueue(TASK_WORKER_HEALTHCHECK, {"request_id": "e2e-h2"})
            result2 = fake.wait_for_result(task2["taskId"], timeout=10)
            assert result2["status"] == "COMPLETED"
            execs = _cli_data(_run_cli(config_path, "host", "inspect"))["recent_executions"]
            assert execs[0]["worker_id"] == "dev-worker-2"

            # Start worker 1, scale it down, and verify the PID changes.
            assert _run_cli(config_path, "worker", "start", "dev-worker-1").returncode == 0
            before = _wait_worker_ready(config_path, "dev-worker-1")
            scaled = _cli_data(_run_cli(config_path, "worker", "scale", "dev-worker-1", "1"))
            worker = scaled["workers"][0] if "workers" in scaled else scaled["worker"]
            assert worker["concurrency_override"] == 1
            after = _wait_worker_ready(config_path, "dev-worker-1")
            assert after["pid"] != before["pid"]
            assert after["effective_concurrency"] == 1

            # Kill the worker process; supervisor must restart it with backoff.
            old_pid = after["pid"]
            psutil.Process(old_pid).kill()
            deadline = time.monotonic() + 12.0
            restarted: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                listed = _cli_data(_run_cli(config_path, "worker", "list"))
                candidate = next(w for w in listed["workers"] if w["worker_id"] == "dev-worker-1")
                if candidate["ready"] and candidate["pid"] and candidate["pid"] != old_pid:
                    restarted = candidate
                    break
                time.sleep(0.25)
            assert restarted is not None, "Worker was not restarted after kill"
            assert restarted["restart_count"] >= 1
            task3 = fake.enqueue(TASK_WORKER_HEALTHCHECK, {"request_id": "e2e-after-restart"})
            assert fake.wait_for_result(task3["taskId"], timeout=10)["status"] == "COMPLETED"

            # Drain/stop all workers through the control plane, then shut down gracefully.
            assert _run_cli(config_path, "worker", "drain").returncode == 0
            metrics = _run_cli_text(config_path, "metrics")
            assert metrics.returncode == 0
            assert "comex_worker_running_workers" in metrics.stdout
            shutdown = control_request(config, "POST", "/shutdown")
            assert shutdown.get("stopping") is True
            code = process.wait(timeout=20)
            assert code == 0, log_path.read_text(errors="replace")[-3000:]
            process = None

            status_after = _run_cli(config_path, "host", "status")
            assert status_after.returncode == 0
            final = _cli_data(status_after)
            assert final["supervisor"]["running"] is False
            assert all(not worker["process_alive"] for worker in final["workers"])
    finally:
        if process is not None and process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        fake.stop()
