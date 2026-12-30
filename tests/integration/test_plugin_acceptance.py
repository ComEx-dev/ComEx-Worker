from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from comex_worker.core.config import load_config
from comex_worker.core.constants import TASK_SQL_HEALTHCHECK
from comex_worker.plugins.scaffold import scaffold_plugin
from comex_worker.registry.store import Registry
from comex_worker.runtime.worker import WorkerRuntime
from tests.fakes import FakeConductor
from tests.helpers import wait_until
from tests.unit.test_plugin_install import (
    API_KEY,
    PLUGIN_ID,
    REPO,
    WORKER_UUID,
    _api_key_config,
    _FakeGitHub,
    _invoke,
    _plugin_files,
    _use_github,
)

BOOTSTRAP = TASK_SQL_HEALTHCHECK
TASK_NAME = "hello_work"


def _bootstrap_mutate(raw: dict[str, Any]) -> None:
    raw["workers"][0]["task_types"] = [BOOTSTRAP]


def _runner_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    return env


async def _stop_runtime(runtime: WorkerRuntime, task: asyncio.Task[None]) -> None:
    runtime.request_drain()
    await asyncio.wait_for(task, timeout=12)


def _start_plugin_runner(config_path: Path) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "comex_worker.plugins.runner",
            str(config_path),
            "--worker-id",
            "dev-worker-1",
            "--plugin-id",
            PLUGIN_ID,
            "--stdin-control",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=_runner_env(),
        cwd=str(config_path.parent),
    )


def test_helloworld_install_registration_execution_policy_and_no_double_claim(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files = _plugin_files()
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(files) as github:
        conductor.task_defs[BOOTSTRAP] = {"name": BOOTSTRAP}
        # Policy gate: the worker is approved only for the bootstrap task type.
        conductor.blocked_poll_task_types.add(TASK_NAME)
        config_path = _api_key_config(
            tmp_path,
            conductor.base_url,
            monkeypatch,
            mutate=_bootstrap_mutate,
        )
        _use_github(monkeypatch, github)

        # Bootstrap enrollment/approval state: only the retained template type is configured.
        bootstrap_config = load_config(config_path)
        assert bootstrap_config.workers[0].task_types == [BOOTSTRAP]

        # Install the fixture plugin through the CLI and fake GitHub.
        result = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert result.exit_code == 0, result.output
        assert conductor.task_defs[TASK_NAME]["name"] == TASK_NAME
        assert any(write["method"] in {"POST", "PUT"} for write in conductor.metadata_writes)
        assert any(
            path.endswith(f"/metadata/taskdefs/{TASK_NAME}") for path in conductor.request_paths
        )

        installed_config = load_config(config_path)
        assert TASK_NAME in installed_config.workers[0].task_types

        async def scenario() -> None:
            registry = Registry(installed_config.host.state_dir / "registry.sqlite3")
            runtime = WorkerRuntime(
                installed_config,
                "dev-worker-1",
                installed_config.host.id or "test-host",
                registry=registry,
            )
            runtime_task = asyncio.create_task(runtime.run())
            await wait_until(
                lambda: (
                    runtime._loop_ready
                    and (registry.get_worker("dev-worker-1") or {}).get("process_alive") == 1
                ),
                timeout=5,
            )
            try:
                assert runtime._poll_task_types == [BOOTSTRAP]
                mark = len(conductor.request_paths)
                plugin_task = conductor.enqueue(TASK_NAME, {"name": "Ada"})
                await wait_until(
                    lambda: any(
                        path.endswith(f"/poll/batch/{BOOTSTRAP}")
                        for path in conductor.request_paths[mark:]
                    ),
                    timeout=5,
                )
                await asyncio.sleep(0.3)
                assert not any(
                    path.endswith(f"/poll/batch/{TASK_NAME}")
                    for path in conductor.request_paths[mark:]
                )
                assert all(claim["taskType"] != TASK_NAME for claim in conductor.claimed)
                assert conductor.results.get(plugin_task["taskId"]) is None
            finally:
                await _stop_runtime(runtime, runtime_task)

            runner_mark = len(conductor.request_paths)
            proc = _start_plugin_runner(config_path)
            try:
                await wait_until(
                    lambda: any(
                        path.endswith(f"/poll/batch/{TASK_NAME}")
                        for path in conductor.request_paths[runner_mark:]
                    ),
                    timeout=10,
                    message="plugin runner did not poll the plugin task type",
                )
                await asyncio.sleep(0.3)
                # Unapproved policy boundary: the denied poll must not claim or execute the task.
                assert conductor.results.get(plugin_task["taskId"]) is None
                assert all(claim["taskId"] != plugin_task["taskId"] for claim in conductor.claimed)

                # Operator approves the plugin task type for the active worker.
                conductor.blocked_poll_task_types.discard(TASK_NAME)
                approved = await asyncio.to_thread(
                    conductor.wait_for_result, plugin_task["taskId"], 10.0
                )
                assert approved["status"] == "COMPLETED"
                assert approved["outputData"] == {"result": "Hello Ada"}
                assert WORKER_UUID in conductor.worker_ids
                assert any(path.endswith("/tasks/update-v2") for path in conductor.request_paths)
                assert all(
                    key == API_KEY
                    for path, key in conductor.request_api_keys
                    if path.startswith("/api/")
                )
                assert proc.stdin is not None
                proc.stdin.write(b"STOP\n")
                proc.stdin.flush()
                proc.stdin.close()
                assert proc.wait(timeout=10.0) == 0
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5.0)

        asyncio.run(scenario())


def test_invalid_fixture_manifest_is_rejected_before_registration(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files = _plugin_files()
    files["plugin.json"] = b"{not-json"
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(files) as github:
        config_path = _api_key_config(
            tmp_path,
            conductor.base_url,
            monkeypatch,
            mutate=_bootstrap_mutate,
        )
        _use_github(monkeypatch, github)
        result = _invoke(config_path, "plugin", "install", PLUGIN_ID)
    assert result.exit_code == 2, result.output
    assert "not valid JSON" in result.output
    assert TASK_NAME not in conductor.task_defs
    assert load_config(config_path).workers[0].task_types == [BOOTSTRAP]
    assert not (tmp_path / "state" / "plugins").exists()


def test_published_example_repo_layout_passes_install_validation(
    tmp_path: Path, monkeypatch: Any
) -> None:
    scaffold_root = tmp_path / "scaffold"
    scaffold_root.mkdir()
    monkeypatch.chdir(scaffold_root)
    scaffold_plugin(REPO)
    root = scaffold_root / REPO.split("/", 1)[1]
    files = {path.name: path.read_bytes() for path in root.iterdir() if path.is_file()}
    assert set(files) == {"plugin.json", "pyproject.toml", "hello_world.py", "README.md"}

    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(files) as github:
        config_path = _api_key_config(
            tmp_path,
            conductor.base_url,
            monkeypatch,
            mutate=_bootstrap_mutate,
        )
        _use_github(monkeypatch, github)
        result = _invoke(config_path, "plugin", "install", PLUGIN_ID)
    assert result.exit_code == 0, result.output
    assert conductor.task_defs[TASK_NAME]["name"] == TASK_NAME
