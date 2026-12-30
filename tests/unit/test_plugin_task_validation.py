from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.core.config import load_config
from comex_worker.plugins.install import installed_plugins_path
from tests.helpers import env_for_config, write_project

runner = CliRunner()


def _invoke(config_path: Path, *args: str, json_output: bool = True) -> Any:
    command = ["--json", *args] if json_output else list(args)
    return runner.invoke(app, command, env=env_for_config(config_path))


def _write_installed(config: Any, plugins: dict[str, list[str]]) -> None:
    path = installed_plugins_path(config.host.state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    records = {
        plugin_id: {
            "plugin_id": plugin_id,
            "repo": f"ComEx-dev/{plugin_id}",
            "commit": "a" * 40,
            "task_types": task_types,
            "entry_point": "hello_world.py",
        }
        for plugin_id, task_types in plugins.items()
    }
    path.write_text(json.dumps({"plugins": records}), encoding="utf-8")


def _prepare(
    tmp_path: Path, task_types: list[str], plugins: dict[str, list[str]]
) -> tuple[Path, Any]:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = list(task_types)

    config_path = write_project(tmp_path, mutate=mutate)
    raw_path = installed_plugins_path(tmp_path / "state")
    raw_path.parent.mkdir(parents=True, exist_ok=True)
    records = {
        plugin_id: {
            "plugin_id": plugin_id,
            "repo": f"ComEx-dev/{plugin_id}",
            "commit": "a" * 40,
            "task_types": types,
            "entry_point": "hello_world.py",
        }
        for plugin_id, types in plugins.items()
    }
    raw_path.write_text(json.dumps({"plugins": records}), encoding="utf-8")
    return config_path, load_config(config_path)


def test_task_validate_accepts_plugin_type_and_reports_owner_worker_mode(
    tmp_path: Path,
) -> None:
    config_path, _config = _prepare(
        tmp_path, ["hello_work"], {"cw.plugin.helloworld": ["hello_work"]}
    )
    result = _invoke(
        config_path,
        "task",
        "validate",
        "--task-type",
        "hello_work",
        "--input",
        json.dumps({"name": "Ada"}),
        "--worker-id",
        "dev-worker-1",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is True
    data = payload["data"]
    assert data["valid"] is True
    assert data["task_type"] == "hello_work"
    assert data["worker_id"] == "dev-worker-1"
    assert data["plugin_id"] == "cw.plugin.helloworld"
    assert data["mode"] == "plugin"
    assert data["normalized"] == {"name": "Ada"}

    inferred = _invoke(
        config_path,
        "task",
        "validate",
        "--task-type",
        "hello_work",
        "--input",
        json.dumps({"name": "Ada"}),
    )
    assert inferred.exit_code == 0, inferred.output
    assert json.loads(inferred.output)["data"]["worker_id"] == "dev-worker-1"

    human = _invoke(
        config_path,
        "task",
        "validate",
        "--task-type",
        "hello_work",
        "--input",
        json.dumps({"name": "Ada"}),
        json_output=False,
    )
    assert human.exit_code == 0, human.output
    assert "task_type=hello_work" in human.output
    assert "worker=dev-worker-1" in human.output
    assert "mode=plugin" in human.output
    assert "plugin_id=cw.plugin.helloworld" in human.output


def test_task_validate_rejects_type_without_installed_plugin_owner(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    config = load_config(config_path)
    _write_installed(config, {"cw.plugin.other": ["other_task"]})
    result = _invoke(
        config_path,
        "task",
        "validate",
        "--task-type",
        "hello_work",
        "--input",
        json.dumps({"name": "Ada"}),
    )
    assert result.exit_code == 2, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_VALIDATION"
    assert "No installed plugin" in payload["error"]["message"]
    assert "Unknown task type" not in payload["error"]["message"]


def test_task_validate_rejects_plugin_type_not_enabled_on_selected_worker(
    tmp_path: Path,
) -> None:
    config_path, _config = _prepare(
        tmp_path,
        ["other_task"],
        {"cw.plugin.helloworld": ["hello_work", "other_task"]},
    )
    result = _invoke(
        config_path,
        "task",
        "validate",
        "--task-type",
        "hello_work",
        "--input",
        json.dumps({"name": "Ada"}),
        "--worker-id",
        "dev-worker-1",
    )
    assert result.exit_code == 3, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_AUTHORIZATION"
    assert "not enabled" in payload["error"]["message"]
    assert "selected worker" in payload["error"]["message"]

    inferred = _invoke(
        config_path,
        "task",
        "validate",
        "--task-type",
        "hello_work",
        "--input",
        json.dumps({"name": "Ada"}),
    )
    assert inferred.exit_code == 3, inferred.output
    assert json.loads(inferred.output)["error"]["code"] == "E_AUTHORIZATION"


def test_task_validate_rejects_malformed_and_non_object_input_before_resolution(
    tmp_path: Path,
) -> None:
    config_path, config = _prepare(
        tmp_path, ["hello_work"], {"cw.plugin.helloworld": ["hello_work"]}
    )
    malformed = _invoke(
        config_path,
        "task",
        "validate",
        "--task-type",
        "hello_work",
        "--input",
        "{not-json",
        "--worker-id",
        "dev-worker-1",
    )
    assert malformed.exit_code == 2
    assert json.loads(malformed.output)["error"]["code"] == "E_VALIDATION"
    non_object = _invoke(
        config_path,
        "task",
        "validate",
        "--task-type",
        "hello_work",
        "--input",
        json.dumps(["Ada"]),
        "--worker-id",
        "dev-worker-1",
    )
    assert non_object.exit_code == 2
    payload = json.loads(non_object.output)
    assert payload["error"]["code"] == "E_VALIDATION"
    assert "JSON object" in payload["error"]["message"]

    assert config.host.state_dir


def test_task_validate_rejects_duplicate_plugin_owners(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    config = load_config(config_path)
    _write_installed(
        config,
        {
            "cw.plugin.first": ["hello_work"],
            "cw.plugin.second": ["hello_work"],
        },
    )
    result = _invoke(
        config_path,
        "task",
        "validate",
        "--task-type",
        "hello_work",
        "--input",
        json.dumps({"name": "Ada"}),
    )
    assert result.exit_code == 5, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_CONFLICT"
    assert "multiple installed plugins" in payload["error"]["message"]
