from __future__ import annotations

import asyncio
import json
import random
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from comex_worker.core.config import load_config
from comex_worker.core.constants import VERSION
from comex_worker.core.errors import ConfigError
from comex_worker.core.identity import read_host_identity
from comex_worker.credentials.store import CredentialRecord, CredentialStore, fingerprint_for
from comex_worker.observability.diagnostics import run_doctor
from comex_worker.observability.metrics import compute_metrics, render_prometheus
from comex_worker.supervisor.heartbeat import (
    HeartbeatLoop,
    HeartbeatPayload,
    HeartbeatResponse,
    InstanceSnapshot,
    build_instance_snapshot,
    detect_platform,
    load_instance_credential,
    read_heartbeat_state,
)
from comex_worker.supervisor.status import build_host_status
from comex_worker.supervisor.supervisor import Supervisor
from tests.heartbeat_fakes import FakeHeartbeatServer, make_credential, utc_now_iso
from tests.helpers import wait_until, write_project


def _bind(config: Any, server: FakeHeartbeatServer) -> Any:
    config.conductor.heartbeat_url = server.heartbeat_url
    return make_credential(server)


def _snapshot(**overrides: Any) -> InstanceSnapshot:
    values: dict[str, Any] = {
        "state": "running",
        "active_tasks": 2,
        "capacity": 4,
        "instance_id": "inst-01",
        "host_id": "CORP-PC-01",
        "service_name": "comex-worker-sql-01",
    }
    values.update(overrides)
    return InstanceSnapshot(**values)


async def test_heartbeat_payload_shape_header_and_response_validation(dev_project: Any) -> None:
    config = dev_project.config
    with FakeHeartbeatServer() as server:
        loop = HeartbeatLoop(
            config,
            _bind(config, server),
            lambda: _snapshot(state="running", active_tasks=2, capacity=4),
            platform_fn=lambda: "docker",
            rng=random.Random(0),
        )
        delay = await loop.run_once()
        await loop.aclose()
    assert delay == 30.0
    assert len(server.requests) == 1
    request = server.requests[0]
    assert request["method"] == "POST"
    assert request["path"] == "/heartbeat/v1"
    assert request["headers"]["apikey"] == server.api_key
    assert "authorization" not in request["headers"]
    body = request["json"]
    assert set(body) == {
        "worker_version",
        "platform",
        "state",
        "active_tasks",
        "capacity",
        "instance_id",
        "host_id",
        "service_name",
    }
    assert body["worker_version"] == VERSION
    assert body["platform"] == "docker"
    assert body["state"] == "running"
    assert body["active_tasks"] == 2
    assert body["capacity"] == 4
    assert body["instance_id"] == "inst-01"
    assert body["host_id"] == "CORP-PC-01"
    assert body["service_name"] == "comex-worker-sql-01"
    assert server.api_key not in request["body"].decode("utf-8")
    state = read_heartbeat_state(config)
    assert state is not None
    assert state["present"] is True
    assert state["worker_id"] == server.worker_id
    assert state["state"] == "running"
    assert state["heartbeat_interval_seconds"] == 30
    assert state["offline_after_seconds"] == 90
    assert state["rotation_requested"] is False
    assert state["upgrade_required"] is False
    assert state["contract_version"] == "1.0.0"
    assert state["contract_version_supported"] is True
    assert state["consecutive_failures"] == 0
    assert state["last_success_at"]
    assert server.api_key not in json.dumps(state)


async def test_heartbeat_omits_optional_metadata_and_rejects_invalid_counts(
    dev_project: Any,
) -> None:
    config = dev_project.config
    with FakeHeartbeatServer() as server:
        loop = HeartbeatLoop(
            config,
            _bind(config, server),
            lambda: _snapshot(instance_id=None, host_id=None, service_name=None),
            platform_fn=lambda: "linux",
        )
        await loop.run_once()
        await loop.aclose()
    body = server.requests[0]["json"]
    assert set(body) == {"worker_version", "platform", "state", "active_tasks", "capacity"}
    with pytest.raises(ValidationError):
        HeartbeatPayload(
            worker_version=VERSION,
            platform="linux",
            state="running",
            active_tasks=5,
            capacity=4,
        )
    with pytest.raises(ValidationError):
        HeartbeatPayload(
            platform="linux",
            state="running",
            active_tasks=0,
            capacity=1,
        )
    complete_response = {
        "worker_id": "11111111-1111-4111-8111-111111111111",
        "server_time": utc_now_iso(),
        "heartbeat_interval_seconds": 30,
        "offline_after_seconds": 90,
        "rotation_requested": False,
        "min_worker_version": "0.2.0",
        "contract_version": "1.0.0",
        "upgrade_required": False,
    }
    for field in ("min_worker_version", "contract_version"):
        incomplete = dict(complete_response)
        incomplete.pop(field)
        with pytest.raises(ValidationError):
            HeartbeatResponse.model_validate(incomplete)


def test_aggregate_snapshot_uses_one_heartbeat_for_local_workers(dev_project: Any) -> None:
    config = dev_project.config
    views = [
        {
            "status": "BUSY",
            "derived_status": "BUSY",
            "desired_state": "running",
            "process_alive": True,
            "active_tasks": 2,
            "effective_concurrency": 4,
        },
        {
            "status": "IDLE",
            "derived_status": "IDLE",
            "desired_state": "running",
            "process_alive": True,
            "active_tasks": 1,
            "effective_concurrency": 2,
        },
    ]
    snapshot = build_instance_snapshot(config, views, host_id="host-1")
    assert snapshot.state == "running"
    assert snapshot.active_tasks == 3
    assert snapshot.capacity == 6
    assert snapshot.instance_id == "default"
    assert snapshot.host_id == "host-1"
    draining_views = [dict(views[0], desired_state="stopped"), views[1]]
    draining = build_instance_snapshot(config, draining_views, host_id="host-1")
    assert draining.state == "draining"
    assert draining.active_tasks == 3
    assert draining.capacity == 6
    stopped_views = [
        dict(
            view,
            status="STOPPED",
            derived_status="STOPPED",
            desired_state="stopped",
            process_alive=False,
            active_tasks=0,
        )
        for view in views
    ]
    stopped = build_instance_snapshot(config, stopped_views, host_id="host-1")
    assert stopped.state == "stopped"
    assert stopped.active_tasks == 0
    assert stopped.capacity == 0


async def test_heartbeat_transient_backoff_is_bounded_and_resets(
    dev_project: Any,
) -> None:
    config = dev_project.config
    with FakeHeartbeatServer() as server:
        loop = HeartbeatLoop(
            config,
            _bind(config, server),
            _snapshot,
            platform_fn=lambda: "linux",
            rng=random.Random(7),
        )
        server.push_response(
            429,
            {"error": {"code": "RATE_LIMITED"}},
            headers={"Retry-After": "7"},
        )
        delay = await loop.run_once()
        assert delay is not None
        assert 7.0 <= delay <= 8.4
        server.push_response(
            429,
            {"error": {"code": "RATE_LIMITED"}},
            headers={"Retry-After": "7"},
        )
        second_delay = await loop.run_once()
        assert second_delay is not None
        assert second_delay > delay
        state = read_heartbeat_state(config)
        assert state is not None
        assert state["last_error_code"] == "RATE_LIMITED"
        assert state["consecutive_failures"] == 2
        delays: list[float] = []
        for _ in range(3):
            server.push_response(503, {"error": {"code": "SERVICE_UNAVAILABLE"}})
            next_delay = await loop.run_once()
            assert next_delay is not None
            delays.append(next_delay)
        assert delays[0] < delays[1] < delays[2]
        assert max(delays) <= 300.0
        server.push_success(heartbeat_interval_seconds=45)
        success_delay = await loop.run_once()
        await loop.aclose()
    assert success_delay == 45.0
    state = read_heartbeat_state(config)
    assert state is not None
    assert state["consecutive_failures"] == 0
    assert state["last_error_code"] is None
    assert state["heartbeat_interval_seconds"] == 45
    assert server.api_key not in json.dumps(state)


@pytest.mark.parametrize("status_code", [401, 403])
async def test_heartbeat_auth_failure_stops_without_retry_storm(
    dev_project: Any,
    status_code: int,
) -> None:
    config = dev_project.config
    sleeper_calls: list[float] = []

    async def sleeper(delay: float) -> None:
        sleeper_calls.append(delay)
        raise AssertionError("auth failure must not schedule a retry")

    with FakeHeartbeatServer() as server:
        server.push_response(status_code, "Unauthorized", headers={"Content-Type": "text/plain"})
        loop = HeartbeatLoop(
            config,
            _bind(config, server),
            _snapshot,
            platform_fn=lambda: "linux",
            sleeper=sleeper,
        )
        await loop.run()
        await loop.aclose()
    assert len(server.requests) == 1
    assert sleeper_calls == []
    state = read_heartbeat_state(config)
    assert state is not None
    assert state["auth_failed"] is True
    assert state["last_error_code"] == f"http_{status_code}"
    assert state["last_error_status"] == status_code
    assert state["consecutive_failures"] == 1
    assert server.api_key not in json.dumps(state)


async def test_heartbeat_surfaces_hints_in_logs_status_and_doctor(dev_project: Any) -> None:
    config = dev_project.config
    with FakeHeartbeatServer() as server:
        server.push_success(
            rotation_requested=True,
            min_worker_version="0.9.0",
            upgrade_required=True,
            contract_version="2.0.0",
            server_time=utc_now_iso(-120),
        )
        loop = HeartbeatLoop(
            config,
            _bind(config, server),
            _snapshot,
            platform_fn=lambda: "linux",
        )
        with capture_logs() as logs:
            await loop.run_once()
        await loop.aclose()
    events = {str(entry.get("event")): entry for entry in logs}
    assert "heartbeat.sent" in events
    assert "heartbeat.rotation_requested" in events
    assert "heartbeat.upgrade_required" in events
    assert "heartbeat.contract_version_mismatch" in events
    assert "heartbeat.compatibility_denied" in events
    assert "heartbeat.clock_skew" in events
    assert server.api_key not in json.dumps(logs, default=str)
    state = read_heartbeat_state(config)
    assert state is not None
    assert state["rotation_requested"] is True
    assert state["upgrade_required"] is True
    assert state["min_worker_version"] == "0.9.0"
    assert state["contract_version"] == "2.0.0"
    assert state["contract_version_supported"] is False
    assert state["contract_version_compatibility"] == "refuse"
    assert state["claiming_allowed"] is False
    assert abs(float(state["clock_skew_seconds"])) > 60
    status = build_host_status(
        config,
        dev_project.registry,
        identity=None,
        supervisor_running=True,
    )
    assert status["heartbeat"]["rotation_requested"] is True
    assert status["heartbeat"]["upgrade_required"] is True
    assert status["heartbeat"]["min_worker_version"] == "0.9.0"
    assert status["heartbeat"]["contract_version"] == "2.0.0"
    assert status["contract_version"] == "1.0.0"
    assert status["version"] == VERSION
    assert status["compatibility"]["upgrade_required"] is True
    assert status["compatibility"]["claiming_allowed"] is False
    assert "Upgrade" in status["compatibility"]["guidance"]
    doctor = await run_doctor(config, offline=True)
    checks = {check["name"]: check for check in doctor["checks"]}
    assert checks["heartbeat"]["status"] == "fail"
    assert "rotation_requested=True" in checks["heartbeat"]["detail"]
    assert "upgrade_required=True" in checks["heartbeat"]["detail"]
    assert "min_worker_version=0.9.0" in checks["heartbeat"]["detail"]
    assert "contract_version=2.0.0" in checks["heartbeat"]["detail"]
    assert "Upgrade comex-worker" in checks["heartbeat"]["remediation"]
    assert "comex-worker=" in checks["runtime"]["detail"]
    assert "contract_version=1.0.0" in checks["runtime"]["detail"]
    assert doctor["healthy"] is False
    assert doctor["heartbeat"]["rotation_requested"] is True
    metrics = compute_metrics(config, dev_project.registry, [])
    assert metrics["compatibility"]["claiming_allowed"] is False
    assert "comex_worker_compatibility_denied 1" in render_prometheus(metrics)
    assert server.api_key not in json.dumps(doctor, default=str)
    assert server.api_key not in json.dumps(status, default=str)


async def test_heartbeat_below_minimum_blocks_claiming_even_without_server_flag(
    dev_project: Any,
) -> None:
    config = dev_project.config
    with FakeHeartbeatServer(min_worker_version="0.3.0") as server:
        loop = HeartbeatLoop(
            config,
            _bind(config, server),
            _snapshot,
            platform_fn=lambda: "linux",
        )
        with capture_logs() as logs:
            await loop.run_once()
        await loop.aclose()
    state = read_heartbeat_state(config)
    assert state is not None
    assert state["upgrade_required"] is True
    assert state["min_worker_version"] == "0.3.0"
    assert state["claiming_allowed"] is False
    events = {str(entry.get("event")): entry for entry in logs}
    assert "heartbeat.upgrade_required" in events
    assert events["heartbeat.upgrade_required"]["server_upgrade_required"] is False
    assert "heartbeat.compatibility_denied" in events
    doctor = await run_doctor(config, offline=True)
    checks = {check["name"]: check for check in doctor["checks"]}
    assert checks["heartbeat"]["status"] == "fail"
    assert checks["runtime"]["status"] == "pass"
    assert "no-max" in checks["runtime"]["detail"]


async def test_heartbeat_same_major_contract_drift_warns_but_allows_claiming(
    dev_project: Any,
) -> None:
    config = dev_project.config
    with FakeHeartbeatServer(contract_version="1.1.0") as server:
        loop = HeartbeatLoop(
            config,
            _bind(config, server),
            _snapshot,
            platform_fn=lambda: "linux",
        )
        with capture_logs() as logs:
            await loop.run_once()
        await loop.aclose()
    state = read_heartbeat_state(config)
    assert state is not None
    assert state["contract_version_compatibility"] == "warn"
    assert state["contract_version_supported"] is True
    assert state["upgrade_required"] is False
    assert state["claiming_allowed"] is True
    events = {str(entry.get("event")): entry for entry in logs}
    assert "heartbeat.contract_version_mismatch" in events
    assert events["heartbeat.contract_version_mismatch"]["compatibility"] == "warn"
    assert "heartbeat.compatibility_denied" not in events
    doctor = await run_doctor(config, offline=True)
    checks = {check["name"]: check for check in doctor["checks"]}
    assert checks["heartbeat"]["status"] == "pass"


async def test_heartbeat_response_mismatch_and_invalid_payloads_are_recorded(
    dev_project: Any,
) -> None:
    config = dev_project.config
    other_worker_id = "00000000-0000-4000-8000-000000000000"
    with FakeHeartbeatServer() as server:
        loop = HeartbeatLoop(
            config,
            _bind(config, server),
            _snapshot,
            platform_fn=lambda: "linux",
        )
        server.push_success(worker_id=other_worker_id)
        await loop.run_once()
        state = read_heartbeat_state(config)
        assert state is not None
        assert state["last_error_code"] == "worker_id_mismatch"
        server.push_response(200, {"unexpected": "shape"})
        await loop.run_once()
        state = read_heartbeat_state(config)
        assert state is not None
        assert state["last_error_code"] == "invalid_response"
        server.push_response(200, "not-json", headers={"Content-Type": "application/json"})
        await loop.run_once()
        await loop.aclose()
    state = read_heartbeat_state(config)
    assert state is not None
    assert state["last_error_code"] == "invalid_response"
    assert state["auth_failed"] is False
    assert state["consecutive_failures"] == 3


async def test_heartbeat_loop_uses_server_interval_and_wakes_on_state_change(
    dev_project: Any,
) -> None:
    config = dev_project.config
    holder: dict[str, Any] = {"state": "running", "active_tasks": 1, "capacity": 4}
    with FakeHeartbeatServer(interval=1) as server:
        sleeps: list[float] = []

        async def sleeper(delay: float) -> None:
            sleeps.append(delay)
            loop.stop()

        loop = HeartbeatLoop(
            config,
            _bind(config, server),
            lambda: InstanceSnapshot(**holder),
            platform_fn=lambda: "linux",
            sleeper=sleeper,
        )
        await loop.run()
        await loop.aclose()
        assert sleeps == [1.0]
        assert len(server.requests) == 1
    with FakeHeartbeatServer(interval=30) as server:
        loop = HeartbeatLoop(
            config,
            _bind(config, server),
            lambda: InstanceSnapshot(**holder),
            platform_fn=lambda: "linux",
        )
        task = asyncio.create_task(loop.run())
        await wait_until(lambda: len(server.requests) >= 1, timeout=5.0)
        holder["state"] = "draining"
        loop.notify_state_change()
        await wait_until(lambda: len(server.requests) >= 2, timeout=5.0)
        assert server.requests[1]["json"]["state"] == "draining"
        loop.stop()
        await asyncio.wait_for(task, timeout=5.0)
        await loop.aclose()


def test_platform_detection_prefers_docker_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    import comex_worker.supervisor.heartbeat as heartbeat

    class _Marker:
        def __init__(self, exists: bool) -> None:
            self._exists = exists

        def exists(self) -> bool:
            return self._exists

    original_path = heartbeat.Path

    def fake_path(value: str) -> Any:
        if value == "/.dockerenv":
            return _Marker(True)
        return original_path(value)

    monkeypatch.setattr(heartbeat, "Path", fake_path)
    assert detect_platform() == "docker"


async def test_supervisor_runs_one_heartbeat_loop_and_sends_final_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_path = write_project(
        tmp_path,
        mutate=lambda raw: raw["supervisor"].update({"control_enabled": False}),
    )
    config = load_config(config_path)
    identity = read_host_identity(config.host.state_dir)
    assert identity is not None
    with FakeHeartbeatServer(interval=30) as server:
        credential = _bind(config, server)

        async def no_spawn(self: Supervisor, worker: Any) -> None:
            del self, worker
            return None

        async def no_ensure(self: Supervisor) -> None:
            del self
            return None

        monkeypatch.setattr(Supervisor, "_spawn_worker", no_spawn)
        monkeypatch.setattr(Supervisor, "_ensure_workers", no_ensure)
        supervisor = Supervisor(
            config,
            identity,
            config_path,
            credential_loader=lambda: credential,
        )
        task = asyncio.create_task(supervisor.run())
        await wait_until(lambda: len(server.requests) >= 1, timeout=5.0)
        first = server.requests[0]["json"]
        assert first["platform"] == detect_platform()
        assert first["capacity"] == sum(worker.concurrency for worker in config.workers)
        assert first["worker_version"] == VERSION
        assert "instance_id" in first
        assert first["instance_id"] == "default"
        supervisor.request_shutdown()
        await asyncio.wait_for(task, timeout=10.0)
        await wait_until(lambda: len(server.requests) >= 2, timeout=2.0)
        assert server.requests[-1]["json"]["state"] == "stopped"
        assert len(server.requests) == 2
        for request in server.requests:
            assert request["headers"]["apikey"] == server.api_key
            assert "authorization" not in request["headers"]
    state = read_heartbeat_state(config)
    assert state is not None
    assert state["state"] == "stopped"


async def test_default_credential_loader_integrates_with_store_and_heartbeat(
    dev_project: Any,
    tmp_path: Path,
) -> None:
    config = dev_project.config
    api_key = "cw_" + "B" * 43
    worker_id = "11111111-1111-4111-8111-111111111111"
    record = CredentialRecord(
        worker_id=worker_id,
        server_url="https://worker.hecvncomex.com/api",
        heartbeat_url="https://worker.hecvncomex.com/heartbeat/v1",
        registration_url="https://worker.hecvncomex.com/registration",
        consumer_name=f"worker-{worker_id}-v1",
        credential_version=1,
        api_key=api_key,
        fingerprint=fingerprint_for(api_key),
        contract_version="1.0.0",
        installed_at=utc_now_iso(),
    )
    path = tmp_path / "credential.json"
    CredentialStore(path).write(record)
    config.conductor.credential_ref = f"file:{path}"
    config.registration.worker_id = worker_id
    with FakeHeartbeatServer(worker_id=worker_id, api_key=api_key) as server:
        config.conductor.heartbeat_url = server.heartbeat_url
        credential = load_instance_credential(config)
        assert credential is not None
        assert credential.worker_id == worker_id
        loop = HeartbeatLoop(
            config,
            credential,
            _snapshot,
            platform_fn=lambda: "linux",
        )
        await loop.run_once()
        await loop.aclose()
        assert server.requests[0]["headers"]["apikey"] == api_key
    state = read_heartbeat_state(config)
    assert state is not None
    assert state["worker_id"] == worker_id
    assert api_key not in json.dumps(state)
    config.registration.worker_id = "22222222-2222-4222-8222-222222222222"
    with pytest.raises(ConfigError):
        load_instance_credential(config)
