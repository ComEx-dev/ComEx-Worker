from __future__ import annotations

import json
import socket
import subprocess
from pathlib import Path
from typing import Any

import pytest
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
        "task_schemas": {"hello_work": {"input_keys": ["name"], "output_keys": ["result"]}},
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


@pytest.mark.parametrize(
    "repo",
    [
        "ComEx-dev/CW.Plugin.HelloWorld",
        "https://github.com/ComEx-dev/CW.Plugin.HelloWorld",
        "https://github.com/ComEx-dev/CW.Plugin.HelloWorld.git",
        "git@github.com:ComEx-dev/CW.Plugin.HelloWorld",
        "git@github.com:ComEx-dev/CW.Plugin.HelloWorld.git",
        "https://github.com/ComEx-dev/CW.Plugin.HelloWorld.git/",
    ],
)
def test_plugin_init_accepts_repo_forms_and_parses_canonical_repo(
    tmp_path: Path, monkeypatch: Any, repo: str
) -> None:
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        repo,
        "--task-type",
        "hello_work",
    )
    assert result.exit_code == 0, result.output
    data = _json_output(result)["data"]
    assert data["repo"] == "ComEx-dev/CW.Plugin.HelloWorld"
    assert data["plugin_id"] == "cw.plugin.helloworld"
    assert data["root"] == str(tmp_path / "CW.Plugin.HelloWorld")


@pytest.mark.parametrize(
    "repo",
    [
        "",
        "owner/",
        "owner/repo/extra",
        "../evil",
        "owner/..",
        "owner/repo with space",
        "owner/repo\\evil",
        "owner/repo\x00evil",
        "https://gitlab.com/owner/repo",
        "git@gitlab.com:owner/repo",
        "https://github.com/owner",
    ],
)
def test_plugin_init_rejects_invalid_repo_values(
    tmp_path: Path, monkeypatch: Any, repo: str
) -> None:
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        repo,
        "--task-type",
        "hello_work",
    )
    assert result.exit_code == 2, result.output
    assert _json_output(result)["error"]["code"] == "E_VALIDATION"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("task_type", ["", "Bad", "1task", "bad-task", "a" * 65, "a b"])
def test_plugin_init_rejects_invalid_task_types(
    tmp_path: Path, monkeypatch: Any, task_type: str
) -> None:
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        task_type,
    )
    assert result.exit_code == 2, result.output
    assert _json_output(result)["error"]["code"] == "E_VALIDATION"
    assert list(tmp_path.iterdir()) == []


def test_plugin_init_rejects_duplicate_task_types(tmp_path: Path, monkeypatch: Any) -> None:
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        "hello_work",
        "--task-type",
        "hello_work",
    )
    assert result.exit_code == 2, result.output
    assert _json_output(result)["error"]["code"] == "E_VALIDATION"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("repo_name", [".hidden", "-leading", "_leading", "a" * 129])
def test_plugin_init_validates_derived_plugin_id_before_writing_files(
    tmp_path: Path, monkeypatch: Any, repo_name: str
) -> None:
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        f"ComEx-dev/{repo_name}",
        "--task-type",
        "hello_work",
    )
    assert result.exit_code == 2, result.output
    assert _json_output(result)["error"]["code"] == "E_VALIDATION"
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    "entry_point",
    [
        "",
        "/abs.py",
        "../escape.py",
        "dir/../../escape.py",
        "dir\\tasks.py",
        "hello\x00.py",
        "hello.py/",
        "C:/abs.py",
        "tasks.txt",
    ],
)
def test_plugin_init_rejects_unsafe_entry_points(
    tmp_path: Path, monkeypatch: Any, entry_point: str
) -> None:
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        "hello_work",
        "--entry-point",
        entry_point,
    )
    assert result.exit_code == 2, result.output
    assert _json_output(result)["error"]["code"] == "E_VALIDATION"
    assert list(tmp_path.iterdir()) == []


def test_plugin_init_rejects_entry_point_path_conflicts_before_writing(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = tmp_path / "CW.Plugin.HelloWorld"
    root.mkdir()
    (root / "entry").write_text("keep", encoding="utf-8")
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        "hello_work",
        "--entry-point",
        "entry/tasks.py",
        "--force",
    )
    assert result.exit_code == 5, result.output
    assert _json_output(result)["error"]["code"] == "E_CONFLICT"
    assert (root / "entry").read_text(encoding="utf-8") == "keep"
    assert not (root / "plugin.json").exists()


def test_plugin_init_rejects_entry_point_conflicting_with_scaffold_file(
    tmp_path: Path, monkeypatch: Any
) -> None:
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        "hello_work",
        "--entry-point",
        "plugin.json/tasks.py",
    )
    assert result.exit_code == 5, result.output
    assert _json_output(result)["error"]["code"] == "E_CONFLICT"
    assert not (tmp_path / "CW.Plugin.HelloWorld").exists()


def test_plugin_init_rejects_entry_point_directory(tmp_path: Path, monkeypatch: Any) -> None:
    root = tmp_path / "CW.Plugin.HelloWorld"
    (root / "hello_world.py").mkdir(parents=True)
    (root / "keep.txt").write_text("keep", encoding="utf-8")
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        "hello_work",
        "--force",
    )
    assert result.exit_code == 5, result.output
    assert _json_output(result)["error"]["code"] == "E_CONFLICT"
    assert (root / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert not (root / "plugin.json").exists()


def test_plugin_init_rejects_file_at_target(tmp_path: Path, monkeypatch: Any) -> None:
    target = tmp_path / "CW.Plugin.HelloWorld"
    target.write_text("keep", encoding="utf-8")
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        "hello_work",
        "--force",
    )
    assert result.exit_code == 5, result.output
    assert _json_output(result)["error"]["code"] == "E_CONFLICT"
    assert target.read_text(encoding="utf-8") == "keep"


def test_plugin_init_force_overwrites_scaffold_files_and_preserves_extras(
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
    for name in ("plugin.json", "pyproject.toml", "hello_world.py", "README.md"):
        (root / name).write_text("stale", encoding="utf-8")
    (root / "extra.txt").write_text("keep", encoding="utf-8")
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
    assert (root / "extra.txt").read_text(encoding="utf-8") == "keep"
    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["id"] == "cw.plugin.helloworld"
    assert 'name = "cw-plugin-helloworld"' in (root / "pyproject.toml").read_text(encoding="utf-8")
    assert 'task_definition_name="hello_work"' in (root / "hello_world.py").read_text(
        encoding="utf-8"
    )
    assert "comex-worker plugin install cw.plugin.helloworld" in (root / "README.md").read_text(
        encoding="utf-8"
    )


def test_plugin_init_write_failure_reports_storage_error_and_keeps_user_files(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = tmp_path / "CW.Plugin.HelloWorld"
    (root / "plugin.json").mkdir(parents=True)
    (root / "extra.txt").write_text("keep", encoding="utf-8")
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "--task-type",
        "hello_work",
        "--force",
    )
    assert result.exit_code == 1, result.output
    assert _json_output(result)["error"]["code"] == "E_STORAGE"
    assert (root / "extra.txt").read_text(encoding="utf-8") == "keep"
    assert (root / "plugin.json").is_dir()


def test_plugin_init_is_offline_and_does_not_enforce_publishing_name(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("plugin init must not spawn processes or use the network")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "init",
        "ComEx-dev/plain-plugin",
        "--task-type",
        "hello_work",
    )
    assert result.exit_code == 0, result.output
    data = _json_output(result)["data"]
    assert data["repo"] == "ComEx-dev/plain-plugin"
    assert data["plugin_id"] == "plain-plugin"
    root = tmp_path / "plain-plugin"
    assert not (root / ".git").exists()
    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    assert manifest["repo"] == "ComEx-dev/plain-plugin"
    assert manifest["id"] == "plain-plugin"
