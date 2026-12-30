from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.core.config import load_config
from comex_worker.core.constants import VERSION
from comex_worker.core.identity import load_or_create_host_identity
from comex_worker.registry.store import Registry
from comex_worker.supervisor.supervisor import Supervisor
from tests.fakes import FakeConductor
from tests.helpers import env_for_config, wait_until
from tests.unit.test_plugin_install import API_KEY, _api_key_config, _FakeGitHub

runner = CliRunner()
HEALTH_PLUGIN_ID = "cw.plugin.tasks"
HEALTH_REPO_NAME = "CW.Plugin.Tasks"
HEALTH_TASK = "comex.worker.healthcheck"
_HEALTH_ENTRY_SOURCE = (
    "from conductor.client.worker.worker_task import worker_task\n"
    "from comex_worker.plugin_api import get_runtime\n\n"
    '@worker_task(task_definition_name="comex.worker.healthcheck", register_task_def=True)\n'
    "def worker_healthcheck(request_id: str) -> dict:\n"
    "    runtime = get_runtime()\n"
    "    facts = runtime.health.facts()\n"
    '    return runtime.result.report({"request_id": request_id, **facts})\n'
)
_HEALTH_OUTPUTS = [
    "request_id: str",
    "worker_id: str",
    "host_id: str",
    "version: str",
    "status: str",
    "task_types: list[str]",
    "concurrency: int",
    "resources: list[str]",
    "conductor_connected: bool",
]


def _health_plugin_files() -> dict[str, bytes]:
    manifest = {
        "id": HEALTH_PLUGIN_ID,
        "repo": f"ComEx-dev/{HEALTH_REPO_NAME}",
        "task_types": [HEALTH_TASK],
        "entry_point": "tasks.py",
        "version": "0.1.0",
        "inputs": ["request_id: str"],
        "outputs": _HEALTH_OUTPUTS,
        "dependencies": ["conductor-python==2.1.0"],
    }
    return {
        "plugin.json": json.dumps(manifest, indent=2).encode(),
        "tasks.py": _HEALTH_ENTRY_SOURCE.encode(),
        "README.md": b"# CW.Plugin.Tasks\n",
    }


def _invoke_json(config_path: Path, *args: str) -> Any:
    return runner.invoke(app, ["--json", *args], env=env_for_config(config_path))


def test_healthcheck_plugin_install_validate_and_supervisor_dispatch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = []
        raw["supervisor"]["control_enabled"] = False

    with (
        FakeConductor(api_key=API_KEY) as conductor,
        _FakeGitHub(_health_plugin_files(), repo_name=HEALTH_REPO_NAME) as github,
    ):
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch, mutate=mutate)
        assert load_config(config_path).worker("dev-worker-1").task_types == []
        monkeypatch.setattr("comex_worker.plugins.install.GITHUB_API_URL", github.url)
        install = _invoke_json(config_path, "plugin", "install", HEALTH_PLUGIN_ID)
        assert install.exit_code == 0, install.output
        assert conductor.task_defs[HEALTH_TASK]["name"] == HEALTH_TASK
        installed = load_config(config_path)
        assert HEALTH_TASK in installed.worker("dev-worker-1").task_types

        validate = _invoke_json(
            config_path,
            "task",
            "validate",
            "--task-type",
            HEALTH_TASK,
            "--input",
            json.dumps({"request_id": "req-health-1"}),
            "--worker-id",
            "dev-worker-1",
        )
        assert validate.exit_code == 0, validate.output
        data = json.loads(validate.output)["data"]
        assert data["plugin_id"] == HEALTH_PLUGIN_ID
        assert data["task_type"] == HEALTH_TASK
        assert data["worker_id"] == "dev-worker-1"
        assert data["mode"] == "plugin"

        uninstalled = _invoke_json(
            config_path,
            "task",
            "validate",
            "--task-type",
            "comex.not_installed",
            "--input",
            json.dumps({"request_id": "req-uninstalled"}),
        )
        assert uninstalled.exit_code == 2, uninstalled.output
        assert json.loads(uninstalled.output)["error"]["code"] == "E_VALIDATION"
        assert "No installed plugin" in json.loads(uninstalled.output)["error"]["message"]

        import importlib.util
        from pathlib import Path as _Path

        import comex_worker.tasks.models as task_models
        from comex_worker.tasks import __file__ as tasks_init_file

        assert not hasattr(task_models, "TASK_INPUT_MODELS")
        assert not hasattr(task_models, "TASK_OUTPUT_MODELS")
        assert importlib.util.find_spec("comex_worker.tasks.executor") is None
        schema_dir = _Path(tasks_init_file).resolve().parents[1] / "schemas"
        assert list(schema_dir.glob("task.*.schema.json")) == []

        config = load_config(config_path)
        identity = load_or_create_host_identity(config.host.state_dir, configured_id=config.host.id)
        registry = Registry(config.host.state_dir / "registry.sqlite3")
        worker = config.worker("dev-worker-1")
        registry.ensure_worker(
            worker.id,
            worker_name=worker.name,
            host_id=identity.host_id,
            task_types=list(worker.task_types),
            concurrency=worker.concurrency,
        )
        supervisor = Supervisor(
            config,
            identity,
            config_path,
            registry=registry,
            credential_loader=lambda: None,
        )
        key = ("dev-worker-1", HEALTH_PLUGIN_ID)

        async def scenario() -> None:
            try:
                await supervisor._ensure_plugin_runners()
                await wait_until(lambda: key in supervisor._plugin_processes)
                task = conductor.enqueue(HEALTH_TASK, {"request_id": "req-health-1"})
                result = conductor.wait_for_result(task["taskId"], timeout=20.0)
                assert result["status"] == "COMPLETED"
                assert result["outputData"] == {
                    "request_id": "req-health-1",
                    "worker_id": worker.id,
                    "host_id": config.host.id,
                    "version": VERSION,
                    "status": "BUSY",
                    "task_types": list(worker.task_types),
                    "concurrency": worker.concurrency,
                    "resources": list(worker.resources),
                    "conductor_connected": True,
                }
            finally:
                await supervisor._stop_all_processes()

        asyncio.run(scenario())
