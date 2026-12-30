from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from comex_worker.core.config import load_config
from comex_worker.plugins.install import installed_plugins_path
from comex_worker.registration.enroll import build_enrollment_request
from comex_worker.registry.store import Registry
from comex_worker.runtime.worker import WorkerRuntime
from tests.fakes import FakeConductor
from tests.helpers import wait_until, write_project


def _write_installed(state_dir: Path, *plugins: tuple[str, str]) -> None:
    path = installed_plugins_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    records = {
        plugin_id: {
            "plugin_id": plugin_id,
            "repo": f"ComEx-dev/{plugin_id}",
            "commit": "a" * 40,
            "task_types": [task_definition_name],
            "entry_point": "entry.py",
        }
        for plugin_id, task_definition_name in plugins
    }
    path.write_text(json.dumps({"plugins": records}, sort_keys=True) + "\n", encoding="utf-8")


def _config(tmp_path: Path, fake: FakeConductor, task_types: list[str]) -> Any:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = list(task_types)

    config_path = write_project(tmp_path, conductor_url=fake.base_url, mutate=mutate)
    return config_path


async def _start_runtime(config: Any) -> tuple[WorkerRuntime, asyncio.Task[None]]:
    registry = Registry(config.host.state_dir / "registry.sqlite3")
    runtime = WorkerRuntime(
        config,
        "dev-worker-1",
        config.host.id or "test-host",
        registry=registry,
    )
    task = asyncio.create_task(runtime.run())
    await wait_until(
        lambda: (
            runtime._loop_ready
            and (registry.get_worker("dev-worker-1") or {}).get("process_alive") == 1
        ),
        timeout=5,
    )
    return runtime, task


async def _stop_runtime(runtime: WorkerRuntime, task: asyncio.Task[None]) -> None:
    runtime.request_drain()
    await asyncio.wait_for(task, timeout=12)


def _poll_paths(fake: FakeConductor) -> list[str]:
    return [path for path in fake.request_paths if "/poll/batch/" in path]


async def test_worker_runtime_never_polls_or_claims_plugin_task_types(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    task_types = ["plugin.task_one", "plugin.task_two"]
    _write_installed(
        tmp_path / "state",
        ("cw.plugin.one", "plugin.task_one"),
        ("cw.plugin.two", "plugin.task_two"),
    )
    config_path = _config(tmp_path, fake_conductor, task_types)
    config = load_config(config_path)
    runtime, task = await _start_runtime(config)
    try:
        first = fake_conductor.enqueue("plugin.task_one", {"name": "Ada"})
        second = fake_conductor.enqueue("plugin.task_two", {"name": "Grace"})
        await asyncio.sleep(1.2)
        assert _poll_paths(fake_conductor) == []
        assert fake_conductor.claimed == []
        assert fake_conductor.results.get(first["taskId"]) is None
        assert fake_conductor.results.get(second["taskId"]) is None
        assert runtime.runtime_status["status"] in {"IDLE", "DEGRADED"}
    finally:
        await _stop_runtime(runtime, task)


async def test_worker_with_no_task_types_runs_no_task_poller(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config_path = write_project(tmp_path, conductor_url=fake_conductor.base_url)
    config = load_config(config_path)
    assert config.workers[0].task_types == []
    runtime, task = await _start_runtime(config)
    try:
        fake_conductor.enqueue("anything", {"request_id": "req-no-poller"})
        await asyncio.sleep(0.8)
        assert _poll_paths(fake_conductor) == []
        assert fake_conductor.claimed == []
    finally:
        await _stop_runtime(runtime, task)


def test_enrollment_request_keeps_installed_plugin_task_type(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = ["plugin.task_one", "plugin.task_two"]

    config_path = write_project(tmp_path, mutate=mutate)
    _write_installed(
        tmp_path / "state",
        ("cw.plugin.one", "plugin.task_one"),
        ("cw.plugin.two", "plugin.task_two"),
    )
    config = load_config(config_path)
    request = build_enrollment_request(config)
    assert request.requested_task_types == ["plugin.task_one", "plugin.task_two"]
