from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from comex_worker.cli.app import app
from tests.helpers import env_for_cli

runner = CliRunner()


def _invoke(tmp_path: Path, monkeypatch: Any, *args: str) -> Any:
    monkeypatch.chdir(tmp_path)
    return runner.invoke(app, ["--json", *args], env=env_for_cli())


def _json_output(result: Any) -> dict[str, Any]:
    return json.loads(result.output)


def test_plugin_init_defaults_scaffold_standard_template(tmp_path: Path, monkeypatch: Any) -> None:
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        "hello_work",
    )
    assert result.exit_code == 0, result.output
    payload = _json_output(result)
    assert payload["ok"] is True
    data = payload["data"]
    root = tmp_path / "CW.Plugin.HelloWorld"
    assert data == {
        "root": str(root),
        "repo": "ComEx-dev/CW.Plugin.HelloWorld",
        "plugin_id": "cw.plugin.helloworld",
        "task_types": ["hello_work"],
        "entry_point": "hello_world.py",
        "files": ["plugin.json", "pyproject.toml", "hello_world.py", "README.md"],
    }
    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    assert manifest == {
        "id": "cw.plugin.helloworld",
        "repo": "ComEx-dev/CW.Plugin.HelloWorld",
        "task_types": ["hello_work"],
        "entry_point": "hello_world.py",
        "version": "0.1.0",
        "task_schemas": {
            "hello_work": {"input_keys": ["name"], "output_keys": ["result"]}
        },
        "dependencies": ["conductor-python==2.1.0"],
    }
    assert list(manifest) == [
        "id",
        "repo",
        "task_types",
        "entry_point",
        "version",
        "task_schemas",
        "dependencies",
    ]
    pyproject = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'name = "cw-plugin-helloworld"' in pyproject
    assert 'version = "0.1.0"' in pyproject
    assert 'dependencies = ["conductor-python==2.1.0"]' in pyproject
    assert (root / "hello_world.py").read_text(encoding="utf-8") == (
        "from conductor.client.worker.worker_task import worker_task\n"
        "\n"
        '@worker_task(task_definition_name="hello_work", register_task_def=True)\n'
        "def greet(name: str) -> dict:\n"
        '    return {"result": f"Hello {name}"}\n'
    )
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "comex-worker plugin install cw.plugin.helloworld" in readme
    assert "uv sync" in readme
    assert "uv run python" in readme
    assert "module.greet('Ada')" in readme
    assert '{"result": "Hello Ada"}' in readme


def test_plugin_init_flags_override_name_entry_point_and_derive_id(
    tmp_path: Path, monkeypatch: Any
) -> None:
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.MyTasks",
        "--task-type",
        "my.custom_task",
        "--entry-point",
        "entry/tasks.py",
    )
    assert result.exit_code == 0, result.output
    data = _json_output(result)["data"]
    assert data["plugin_id"] == "cw.plugin.mytasks"
    assert data["task_types"] == ["my.custom_task"]
    assert data["entry_point"] == "entry/tasks.py"
    root = tmp_path / "CW.Plugin.MyTasks"
    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["id"] == "cw.plugin.mytasks"
    assert manifest["entry_point"] == "entry/tasks.py"
    assert manifest["task_types"] == ["my.custom_task"]
    entry = (root / "entry" / "tasks.py").read_text(encoding="utf-8")
    assert 'task_definition_name="my.custom_task"' in entry
    readme = (root / "README.md").read_text(encoding="utf-8")
    assert "comex-worker plugin install cw.plugin.mytasks" in readme
    assert "'entry/tasks.py'" in readme


def test_plugin_init_refuses_non_empty_directory_without_force(
    tmp_path: Path, monkeypatch: Any
) -> None:
    first = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        "hello_work",
    )
    assert first.exit_code == 0, first.output
    root = tmp_path / "CW.Plugin.HelloWorld"
    (root / "plugin.json").write_text("sentinel", encoding="utf-8")
    (root / "extra.txt").write_text("keep", encoding="utf-8")
    second = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        "hello_work",
    )
    assert second.exit_code == 5
    payload = _json_output(second)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_CONFLICT"
    assert (root / "plugin.json").read_text(encoding="utf-8") == "sentinel"
    assert (root / "extra.txt").read_text(encoding="utf-8") == "keep"
    forced = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        "hello_work",
        "--force",
    )
    assert forced.exit_code == 0, forced.output
    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["id"] == "cw.plugin.helloworld"
    assert (root / "extra.txt").read_text(encoding="utf-8") == "keep"


def test_plugin_init_accepts_multiple_task_types(tmp_path: Path, monkeypatch: Any) -> None:
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.Multi",
        "--task-type",
        "hello_work",
        "--task-type",
        "second_task",
    )
    assert result.exit_code == 0, result.output
    data = _json_output(result)["data"]
    assert data["task_types"] == ["hello_work", "second_task"]
    root = tmp_path / "CW.Plugin.Multi"
    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["task_types"] == ["hello_work", "second_task"]
    entry = (root / "hello_world.py").read_text(encoding="utf-8")
    assert 'task_definition_name="hello_work"' in entry
    assert 'task_definition_name="second_task"' in entry
    assert "def greet(" in entry
    assert "def greet_second_task(" in entry


def test_plugin_init_requires_at_least_one_task_type(tmp_path: Path, monkeypatch: Any) -> None:
    result = _invoke(tmp_path, monkeypatch, "plugin", "init", "ComEx-dev/CW.Plugin.HelloWorld")
    assert result.exit_code == 2, result.output
    assert _json_output(result)["error"]["code"] == "E_VALIDATION"
