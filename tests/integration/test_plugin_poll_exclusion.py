from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from comex_worker.core.config import load_config
from comex_worker.core.constants import TASK_WORKER_HEALTHCHECK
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
            "task_definition_name": task_definition_name,
            "entry_point": "entry.py",
        }
        for plugin_id, task_definition_name in plugins
    }
    path.write_text(json.dumps({"plugins": records}, sort_keys=True) + "\n", encoding="utf-8")


def _config(tmp_path: Path, fake: FakeConductor, task_types: list[str]) -> Any:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = list(task_types)

    config_path = write_project(tmp_path, conductor_url=fake.base_url, mutate=mutate)
    return load_config(config_path)


async def _start_runtime(config: Any) -> tuple[WorkerRuntime, Registry, asyncio.Task[None]]:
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
    return runtime, registry, task


async def _stop_runtime(runtime: WorkerRuntime, task: asyncio.Task[None]) -> None:
    runtime.request_drain()
    await asyncio.wait_for(task, timeout=12)


async def _wait_result(fake: FakeConductor, task_id: str, timeout: float = 10.0) -> dict[str, Any]:
    return await asyncio.wait_for(
        asyncio.to_thread(fake.wait_for_result, task_id, timeout), timeout + 3
    )


def _poll_paths(fake: FakeConductor) -> list[str]:
    return [path for path in fake.request_paths if "/poll/batch/" in path]


async def test_installed_plugin_task_type_is_excluded_from_builtin_poll_set(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config = _config(
        tmp_path,
        fake_conductor,
        ["comex.sql.query", TASK_WORKER_HEALTHCHECK, "hello_work"],
    )
    _write_installed(config.host.state_dir, ("cw.plugin.helloworld", "hello_work"))
    runtime, registry, task = await _start_runtime(config)
    try:
        plugin_task = fake_conductor.enqueue("hello_work", {"name": "Ada"})
        health = fake_conductor.enqueue(TASK_WORKER_HEALTHCHECK, {"request_id": "req-poll-set"})
        result = await _wait_result(fake_conductor, health["taskId"])
        assert result["status"] == "COMPLETED"
        await asyncio.sleep(0.5)
        polls = _poll_paths(fake_conductor)
        assert any(path.endswith(f"/{TASK_WORKER_HEALTHCHECK}") for path in polls)
        assert not any(path.endswith("/hello_work") for path in polls)
        assert runtime._poll_task_types == ["comex.sql.query", TASK_WORKER_HEALTHCHECK]
        assert all(claim["taskType"] != "hello_work" for claim in fake_conductor.claimed)
        assert fake_conductor.results.get(plugin_task["taskId"]) is None
        executions = registry.recent_executions(worker_id="dev-worker-1")
        assert all(execution["task_type"] != "hello_work" for execution in executions)
    finally:
        await _stop_runtime(runtime, task)


async def test_multiple_installed_plugins_excluded_and_builtin_still_polled(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config = _config(
        tmp_path,
        fake_conductor,
        ["hello_work", "second_task", TASK_WORKER_HEALTHCHECK],
    )
    _write_installed(
        config.host.state_dir,
        ("cw.plugin.helloworld", "hello_work"),
        ("cw.plugin.second", "second_task"),
    )
    runtime, registry, task = await _start_runtime(config)
    try:
        first = fake_conductor.enqueue("hello_work", {"name": "Ada"})
        second = fake_conductor.enqueue("second_task", {"name": "Grace"})
        health = fake_conductor.enqueue(TASK_WORKER_HEALTHCHECK, {"request_id": "req-multi"})
        result = await _wait_result(fake_conductor, health["taskId"])
        assert result["status"] == "COMPLETED"
        await asyncio.sleep(0.5)
        polls = _poll_paths(fake_conductor)
        assert not any(path.endswith("/hello_work") for path in polls)
        assert not any(path.endswith("/second_task") for path in polls)
        assert any(path.endswith(f"/{TASK_WORKER_HEALTHCHECK}") for path in polls)
        assert runtime._poll_task_types == [TASK_WORKER_HEALTHCHECK]
        assert all(
            claim["taskType"] not in {"hello_work", "second_task"}
            for claim in fake_conductor.claimed
        )
        assert fake_conductor.results.get(first["taskId"]) is None
        assert fake_conductor.results.get(second["taskId"]) is None
        assert all(
            execution["task_type"] not in {"hello_work", "second_task"}
            for execution in registry.recent_executions(worker_id="dev-worker-1")
        )
    finally:
        await _stop_runtime(runtime, task)


async def test_installed_record_refresh_updates_poll_set_without_restart(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config = _config(tmp_path, fake_conductor, [TASK_WORKER_HEALTHCHECK, "late_task"])
    _write_installed(config.host.state_dir, ("cw.plugin.helloworld", "hello_work"))
    runtime, _registry, task = await _start_runtime(config)
    try:
        await wait_until(
            lambda: any(path.endswith("/late_task") for path in _poll_paths(fake_conductor)),
            timeout=5,
            message="built-in runtime did not poll the not-yet-installed configured type",
        )
        _write_installed(
            config.host.state_dir,
            ("cw.plugin.helloworld", "hello_work"),
            ("cw.plugin.late", "late_task"),
        )
        mark = len(fake_conductor.request_paths)
        await wait_until(
            lambda: any(
                path.endswith(f"/{TASK_WORKER_HEALTHCHECK}")
                for path in fake_conductor.request_paths[mark:]
                if "/poll/batch/" in path
            ),
            timeout=5,
            message="built-in runtime did not refresh the poll set after installed-record change",
        )
        await asyncio.sleep(0.4)
        later_polls = [
            path for path in fake_conductor.request_paths[mark:] if "/poll/batch/" in path
        ]
        assert not any(path.endswith("/late_task") for path in later_polls)
        assert later_polls and all(
            path.endswith(f"/{TASK_WORKER_HEALTHCHECK}") for path in later_polls
        )
        assert runtime._poll_task_types == [TASK_WORKER_HEALTHCHECK]
    finally:
        await _stop_runtime(runtime, task)


def test_enrollment_request_keeps_installed_plugin_task_type(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = ["hello_work", TASK_WORKER_HEALTHCHECK]

    config_path = write_project(tmp_path, mutate=mutate)
    config = load_config(config_path)
    _write_installed(config.host.state_dir, ("cw.plugin.helloworld", "hello_work"))
    request = build_enrollment_request(config)
    assert request.requested_task_types == [TASK_WORKER_HEALTHCHECK, "hello_work"]
