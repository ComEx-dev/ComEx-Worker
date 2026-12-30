from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from comex_worker.core.config import load_config
from comex_worker.core.errors import ConfigError
from comex_worker.core.identity import load_or_create_host_identity
from comex_worker.plugins import runner as plugin_runner
from comex_worker.registry.store import Registry
from comex_worker.supervisor.supervisor import Supervisor
from tests.fakes import FakeConductor
from tests.helpers import write_credential, write_project

COMMIT = "a" * 40
PLUGIN_ID = "cw.plugin.helloworld"
REPO = "ComEx-dev/CW.Plugin.HelloWorld"
TASK_NAME = "hello_work"
WORKER_UUID = "11111111-1111-4111-8111-111111111111"
API_KEY = "cw_" + "A" * 43

_ENTRY = (
    "from conductor.client.worker.worker_task import worker_task\n\n"
    '@worker_task(task_definition_name="{task}", register_task_def=True, thread_count={threads})\n'
    "def greet_{function}(name: str) -> dict:\n"
    '    return {{"result": f"Hello {{name}}"}}\n'
)


def _entry_source(*tasks: str, threads: int = 50) -> bytes:
    names = tasks or (TASK_NAME,)
    blocks = [
        _ENTRY.format(
            task=name,
            function=name.replace(".", "_"),
            threads=threads,
        ).rstrip()
        for name in names
    ]
    return ("\n\n".join(blocks) + "\n").encode()


def _api_key_config(
    tmp_path: Path,
    conductor_url: str,
    monkeypatch: Any,
    *,
    mutate: Any = None,
) -> Path:
    credential_base = tmp_path / "credential.json"
    write_credential(
        tmp_path / "workers" / "dev-worker-1" / "credential.json",
        worker_id=WORKER_UUID,
        api_key=API_KEY,
    )
    monkeypatch.setenv("COMEX_WORKER_CREDENTIAL_PATH", str(credential_base))

    def api_mutate(raw: dict[str, Any]) -> None:
        conductor = raw["conductor"]
        conductor["auth_mode"] = "api_key"
        conductor.pop("username", None)
        conductor.pop("password_ref", None)
        conductor["credential_ref"] = f"file:{credential_base.resolve().as_posix()}"
        if mutate is not None:
            mutate(raw)

    return write_project(tmp_path, conductor_url=conductor_url, mutate=api_mutate)


def _install_plugin_files(
    config_path: Path,
    *,
    task: str = TASK_NAME,
    task_types: tuple[str, ...] | None = None,
    decorated: tuple[str, ...] | None = None,
    threads: int = 50,
    required_env: list[str] | None = None,
) -> Path:
    config = load_config(config_path, validate_task_types=False)
    plugins_dir = config.host.state_dir / "plugins"
    plugin_dir = plugins_dir / PLUGIN_ID
    plugin_dir.mkdir(parents=True, exist_ok=True)
    declared = list(task_types) if task_types is not None else [task]
    entry_tasks = list(decorated) if decorated is not None else declared
    manifest = {
        "id": PLUGIN_ID,
        "repo": REPO,
        "task_types": declared,
        "entry_point": "hello_world.py",
        "version": "0.1.0",
        "inputs": ["name: str"],
        "outputs": ["result: dict"],
        "dependencies": ["conductor-python==2.1.0"],
        "required_env": required_env or [],
    }
    (plugin_dir / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (plugin_dir / "hello_world.py").write_bytes(_entry_source(*entry_tasks, threads=threads))
    record = {
        "plugins": {
            PLUGIN_ID: {
                "plugin_id": PLUGIN_ID,
                "repo": REPO,
                "commit": COMMIT,
                "task_types": declared,
                "entry_point": "hello_world.py",
                "version": "0.1.0",
                "inputs": ["name: str"],
                "outputs": ["result: dict"],
                "dependencies": ["conductor-python==2.1.0"],
                "required_env": required_env or [],
            }
        }
    }
    (plugins_dir / "installed.json").write_text(json.dumps(record), encoding="utf-8")
    return plugin_dir


def _runner_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    return env


def test_runner_load_requires_declared_env(tmp_path: Path, monkeypatch: Any) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"].append(TASK_NAME)

    config_path = _api_key_config(tmp_path, "http://127.0.0.1:1/api", monkeypatch, mutate=mutate)
    _install_plugin_files(config_path, required_env=["COMEX_PLUGIN_TEST_TOKEN"])
    config = load_config(config_path)
    records_dir = config.host.state_dir / "plugins"
    record = json.loads((records_dir / "installed.json").read_text(encoding="utf-8"))["plugins"][
        PLUGIN_ID
    ]
    monkeypatch.delenv("COMEX_PLUGIN_TEST_TOKEN", raising=False)
    with pytest.raises(ConfigError) as excinfo:
        plugin_runner.load_plugin_workers(config, record, WORKER_UUID, worker_id="dev-worker-1")
    assert "COMEX_PLUGIN_TEST_TOKEN" in excinfo.value.message
    assert "environment variable(s) that are not set" in excinfo.value.message
    monkeypatch.setenv("COMEX_PLUGIN_TEST_TOKEN", "token-value-must-not-leak")
    workers = plugin_runner.load_plugin_workers(
        config, record, WORKER_UUID, worker_id="dev-worker-1"
    )
    assert workers and workers[0].task_definition_name == TASK_NAME


def test_sdk_configuration_honors_apikey_tls_proxy_and_http1_no_redirects(
    tmp_path: Path, monkeypatch: Any
) -> None:
    ca_bundle = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "comex_worker"
        / "security"
        / "zscaler_root_ca.pem"
    )

    def mutate(raw: dict[str, Any]) -> None:
        raw["conductor"]["proxy"] = "http://127.0.0.1:3128"
        raw["conductor"]["ca_bundle"] = str(ca_bundle)

    config_path = _api_key_config(
        tmp_path,
        "https://worker.hecvncomex.com/api",
        monkeypatch,
        mutate=mutate,
    )
    config = load_config(config_path)
    configuration = plugin_runner.build_sdk_configuration(config, API_KEY)
    client = configuration.http_connection
    try:
        assert configuration.host == config.conductor.base_url
        assert configuration.authentication_settings is None
        assert configuration.verify_ssl is True
        assert configuration.ssl_ca_cert == str(ca_bundle)
        assert configuration.proxy == "http://127.0.0.1:3128"
        assert configuration.register_schema is False
        assert isinstance(client, httpx.Client)
        assert client.headers["apikey"] == API_KEY
        assert client.follow_redirects is False
        assert getattr(client._transport._pool, "_http2", None) is False
        assert bool(client._mounts)
    finally:
        client.close()


def test_runner_imports_entry_point_executes_task_and_caps_poll_count(
    tmp_path: Path, monkeypatch: Any
) -> None:
    with FakeConductor(api_key=API_KEY) as conductor:

        def mutate(raw: dict[str, Any]) -> None:
            raw["workers"][0]["task_types"].append(TASK_NAME)

        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch, mutate=mutate)
        _install_plugin_files(config_path, threads=50)
        proc = subprocess.Popen(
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
        try:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if TASK_NAME in conductor.task_defs and conductor.poll_counts:
                    break
                if proc.poll() is not None:
                    raise AssertionError("Plugin runner exited before registration")
                time.sleep(0.05)
            assert TASK_NAME in conductor.task_defs
            assert max(conductor.poll_counts) <= 10
            assert WORKER_UUID in conductor.worker_ids
            assert any(write["method"] in {"POST", "PUT"} for write in conductor.metadata_writes)
            assert all(
                key == API_KEY
                for path, key in conductor.request_api_keys
                if path.startswith("/api/metadata/") or "/tasks/poll/" in path
            )
            task = conductor.enqueue(TASK_NAME, {"name": "Ada"})
            result = conductor.wait_for_result(task["taskId"], timeout=10.0)
            assert result["status"] == "COMPLETED"
            assert result["outputData"] == {"result": "Hello Ada"}
            assert proc.stdin is not None
            proc.stdin.write(b"STOP\n")
            proc.stdin.flush()
            proc.stdin.close()
            assert proc.wait(timeout=10.0) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)


async def _wait_until(predicate: Any, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not reached")


def test_supervisor_starts_restarts_drains_and_stops_plugin_runner(
    tmp_path: Path, monkeypatch: Any
) -> None:
    with FakeConductor(api_key=API_KEY) as conductor:

        def mutate(raw: dict[str, Any]) -> None:
            raw["workers"][0]["task_types"].append(TASK_NAME)
            raw["supervisor"]["control_enabled"] = False
            raw["supervisor"]["restart_initial_seconds"] = 0.1
            raw["supervisor"]["restart_max_seconds"] = 0.2

        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch, mutate=mutate)
        _install_plugin_files(config_path)
        config = load_config(config_path)
        identity = load_or_create_host_identity(config.host.state_dir, configured_id=config.host.id)
        registry = Registry(config.host.state_dir / "registry.sqlite3")
        registry.ensure_worker(
            "dev-worker-1",
            worker_name=config.workers[0].name,
            host_id=identity.host_id,
            task_types=list(config.workers[0].task_types),
            concurrency=config.workers[0].concurrency,
        )
        supervisor = Supervisor(
            config,
            identity,
            config_path,
            registry=registry,
            credential_loader=lambda: None,
        )
        key = ("dev-worker-1", PLUGIN_ID)

        async def scenario() -> None:
            try:
                await supervisor._ensure_plugin_runners()
                await _wait_until(lambda: key in supervisor._plugin_processes)
                first = supervisor._plugin_processes[key]
                first_pid = first.pid
                await _wait_until(lambda: TASK_NAME in conductor.task_defs)
                first.kill()
                await first.wait()
                await _wait_until(lambda: key not in supervisor._plugin_processes)
                await asyncio.sleep(0.3)
                await supervisor._ensure_plugin_runners()
                await _wait_until(lambda: key in supervisor._plugin_processes)
                second = supervisor._plugin_processes[key]
                assert second.pid != first_pid
                await supervisor.drain_worker("dev-worker-1")
                assert key not in supervisor._plugin_processes
                await supervisor._ensure_plugin_runners()
                assert key not in supervisor._plugin_processes
                registry.set_desired_state("dev-worker-1", "running")
                await supervisor._ensure_plugin_runners()
                await _wait_until(lambda: key in supervisor._plugin_processes)
                await supervisor.stop_worker("dev-worker-1")
                assert key not in supervisor._plugin_processes
                await supervisor._ensure_plugin_runners()
                assert key not in supervisor._plugin_processes
            finally:
                await supervisor._stop_all_processes()

        asyncio.run(scenario())


def test_runner_load_serves_declared_types_enabled_on_worker(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def enable(tasks: list[str]) -> Any:
        def mutate(raw: dict[str, Any]) -> None:
            raw["workers"][0]["task_types"] = tasks

        return mutate

    config_path = _api_key_config(
        tmp_path,
        "http://127.0.0.1:1/api",
        monkeypatch,
        mutate=enable([TASK_NAME, "second_runner_task"]),
    )
    _install_plugin_files(config_path, task_types=(TASK_NAME, "second_runner_task"))
    config = load_config(config_path)
    record = json.loads(
        (config.host.state_dir / "plugins" / "installed.json").read_text(encoding="utf-8")
    )["plugins"][PLUGIN_ID]
    workers = plugin_runner.load_plugin_workers(
        config, record, WORKER_UUID, worker_id="dev-worker-1"
    )
    assert {worker.task_definition_name for worker in workers} == {
        TASK_NAME,
        "second_runner_task",
    }


def test_runner_load_ignores_declared_types_not_enabled_on_worker(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = [TASK_NAME]

    config_path = _api_key_config(tmp_path, "http://127.0.0.1:1/api", monkeypatch, mutate=mutate)
    _install_plugin_files(
        config_path,
        task_types=(TASK_NAME, "unused_runner_task"),
        decorated=(TASK_NAME, "unused_runner_task"),
    )
    config = load_config(config_path)
    record = json.loads(
        (config.host.state_dir / "plugins" / "installed.json").read_text(encoding="utf-8")
    )["plugins"][PLUGIN_ID]
    workers = plugin_runner.load_plugin_workers(
        config, record, WORKER_UUID, worker_id="dev-worker-1"
    )
    assert [worker.task_definition_name for worker in workers] == [TASK_NAME]


def test_runner_load_rejects_missing_decorated_task_function(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = [TASK_NAME, "absent_runner_task"]

    config_path = _api_key_config(tmp_path, "http://127.0.0.1:1/api", monkeypatch, mutate=mutate)
    _install_plugin_files(
        config_path,
        task_types=(TASK_NAME, "absent_runner_task"),
        decorated=(TASK_NAME,),
    )
    config = load_config(config_path)
    record = json.loads(
        (config.host.state_dir / "plugins" / "installed.json").read_text(encoding="utf-8")
    )["plugins"][PLUGIN_ID]
    with pytest.raises(ConfigError) as excinfo:
        plugin_runner.load_plugin_workers(config, record, WORKER_UUID, worker_id="dev-worker-1")
    assert "does not declare 'absent_runner_task'" in excinfo.value.message


def test_runner_serves_multiple_declared_task_types_in_one_process(
    tmp_path: Path, monkeypatch: Any
) -> None:
    second = "second_runner_task"
    with FakeConductor(api_key=API_KEY) as conductor:

        def mutate(raw: dict[str, Any]) -> None:
            raw["workers"][0]["task_types"] = [TASK_NAME, second]

        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch, mutate=mutate)
        _install_plugin_files(config_path, task_types=(TASK_NAME, second))
        proc = subprocess.Popen(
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
        try:
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                if TASK_NAME in conductor.task_defs and second in conductor.task_defs:
                    break
                if proc.poll() is not None:
                    raise AssertionError("Plugin runner exited before registration")
                time.sleep(0.05)
            assert TASK_NAME in conductor.task_defs
            assert second in conductor.task_defs
            first_task = conductor.enqueue(TASK_NAME, {"name": "Ada"})
            second_task = conductor.enqueue(second, {"name": "Grace"})
            first_result = conductor.wait_for_result(first_task["taskId"], timeout=10.0)
            second_result = conductor.wait_for_result(second_task["taskId"], timeout=10.0)
            assert first_result["status"] == "COMPLETED"
            assert first_result["outputData"] == {"result": "Hello Ada"}
            assert second_result["status"] == "COMPLETED"
            assert second_result["outputData"] == {"result": "Hello Grace"}
            assert max(conductor.poll_counts) <= 10
            assert proc.stdin is not None
            proc.stdin.write(b"STOP\n")
            proc.stdin.flush()
            proc.stdin.close()
            assert proc.wait(timeout=10.0) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)
