from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.plugins import validation
from comex_worker.plugins.validation import validate_plugin_structure
from tests.helpers import env_for_cli

runner = CliRunner()

REPO = "ComEx-dev/CW.Plugin.HelloWorld"
PLUGIN_ID = "cw.plugin.helloworld"
ENTRY = "hello_world.py"

_ENTRY_SOURCE = (
    "from conductor.client.worker.worker_task import worker_task\n\n"
    '@worker_task(task_definition_name="{task}", register_task_def={register})\n'
    "def greet_{function}(name: str) -> dict:\n"
    '    return {{"result": f"Hello {{name}}"}}\n'
)


def _entry_source(*task_names: str, register: bool = True) -> str:
    names = task_names or ("hello_work",)
    blocks = [
        _ENTRY_SOURCE.format(
            task=name,
            function=name.replace(".", "_"),
            register=register,
        ).rstrip()
        for name in names
    ]
    return "\n\n".join(blocks) + "\n"


def _manifest(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": PLUGIN_ID,
        "repo": REPO,
        "task_types": ["hello_work"],
        "entry_point": ENTRY,
        "version": "0.1.0",
        "dependencies": ["conductor-python==2.1.0"],
    }
    data.update(overrides)
    return data


def _write_plugin(
    root: Path,
    *,
    manifest: dict[str, Any] | str | None = None,
    entry_name: str = ENTRY,
    entry_source: str | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if manifest is None:
        manifest = _manifest()
    if isinstance(manifest, str):
        (root / "plugin.json").write_text(manifest, encoding="utf-8")
    else:
        (root / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    entry = root / entry_name
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(
        entry_source if entry_source is not None else _entry_source("hello_work"),
        encoding="utf-8",
    )
    return root


def _invoke(tmp_path: Path, monkeypatch: Any, *args: str) -> Any:
    monkeypatch.chdir(tmp_path)
    return runner.invoke(app, ["--json", *args], env=env_for_cli())


def _payload(result: Any) -> dict[str, Any]:
    return json.loads(result.output)


def _assert_validation_failure(result: Any, message: str | None = None) -> None:
    assert result.exit_code == 2, result.output
    payload = _payload(result)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_VALIDATION"
    if message is not None:
        assert message in payload["error"]["message"]


def _snapshot(root: Path) -> dict[str, tuple[str, bytes]]:
    snapshot: dict[str, tuple[str, bytes]] = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            snapshot[relative] = ("dir", b"")
        elif path.is_file():
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            snapshot[relative] = ("file", digest.encode())
    return snapshot


def test_plugin_validate_defaults_to_current_directory_and_reports_success_data(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _write_plugin(tmp_path)
    result = _invoke(tmp_path, monkeypatch, "plugin", "validate")
    assert result.exit_code == 0, result.output
    assert _payload(result) == {
        "ok": True,
        "data": {
            "path": str(root),
            "plugin_id": PLUGIN_ID,
            "repo": REPO,
            "version": "0.1.0",
            "task_types": ["hello_work"],
            "entry_point": ENTRY,
        },
    }


def test_plugin_validate_accepts_explicit_path_and_human_output(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _write_plugin(tmp_path / "plugin")
    relative = _invoke(tmp_path, monkeypatch, "plugin", "validate", "plugin")
    assert relative.exit_code == 0, relative.output
    assert _payload(relative)["data"]["path"] == str(root)

    absolute = _invoke(tmp_path, monkeypatch, "plugin", "validate", str(root))
    assert absolute.exit_code == 0, absolute.output
    assert _payload(absolute)["data"]["path"] == str(root)

    monkeypatch.chdir(tmp_path)
    human = runner.invoke(app, ["plugin", "validate", "plugin"], env=env_for_cli())
    assert human.exit_code == 0, human.output
    assert PLUGIN_ID in human.output
    assert "".join(str(root).split()) in "".join(human.output.split())


def test_plugin_validate_does_not_require_pyproject_readme_or_git(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _write_plugin(tmp_path / "plugin")
    assert not (root / "pyproject.toml").exists()
    assert not (root / "README.md").exists()
    assert not (root / ".git").exists()
    result = _invoke(tmp_path, monkeypatch, "plugin", "validate", "plugin")
    assert result.exit_code == 0, result.output


def test_plugin_validate_missing_path_is_not_found_exit_4(tmp_path: Path, monkeypatch: Any) -> None:
    result = _invoke(tmp_path, monkeypatch, "plugin", "validate", "missing")
    assert result.exit_code == 4, result.output
    payload = _payload(result)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_NOT_FOUND"
    assert "not found" in payload["error"]["message"]

    file_path = tmp_path / "plugin.txt"
    file_path.write_text("x", encoding="utf-8")
    not_dir = _invoke(tmp_path, monkeypatch, "plugin", "validate", "plugin.txt")
    assert not_dir.exit_code == 4, not_dir.output
    assert _payload(not_dir)["error"]["code"] == "E_NOT_FOUND"


def test_plugin_validate_unreadable_manifest_is_storage_exit_1(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _write_plugin(tmp_path / "plugin")
    (root / "plugin.json").unlink()
    (root / "plugin.json").mkdir()
    result = _invoke(tmp_path, monkeypatch, "plugin", "validate", "plugin")
    assert result.exit_code == 1, result.output
    payload = _payload(result)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_STORAGE"


def test_plugin_validate_manifest_missing_invalid_json_or_non_object(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _write_plugin(tmp_path / "missing")
    (root / "plugin.json").unlink()
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "missing"),
        "plugin.json is missing",
    )

    _write_plugin(tmp_path / "bad_json", manifest="{not-json")
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "bad_json"),
        "not valid JSON",
    )

    _write_plugin(tmp_path / "not_object", manifest='["hello"]')
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "not_object"),
        "JSON object",
    )


@pytest.mark.parametrize(
    ("kind", "overrides", "message"),
    [
        ("missing_field", {"dependencies": None}, "missing required field"),
        ("extra_field", {"description": "extra"}, "unsupported field"),
        ("old_field", {"task_definition_name": "hello_work"}, "unsupported field"),
    ],
)
def test_plugin_validate_manifest_field_set(
    tmp_path: Path, monkeypatch: Any, kind: str, overrides: dict[str, Any], message: str
) -> None:
    manifest = _manifest()
    for key, value in overrides.items():
        if value is None:
            manifest.pop(key)
        else:
            manifest[key] = value
    _write_plugin(tmp_path / kind, manifest=manifest)
    _assert_validation_failure(_invoke(tmp_path, monkeypatch, "plugin", "validate", kind), message)


@pytest.mark.parametrize(
    ("kind", "overrides", "message"),
    [
        ("url_repo", {"repo": "https://github.com/ComEx-dev/CW.Plugin.HelloWorld"}, "owner/name"),
        ("traversal_repo", {"repo": "ComEx-dev/../CW.Plugin.HelloWorld"}, "owner/name"),
        ("missing_prefix", {"repo": "ComEx-dev/HelloWorld", "id": "helloworld"}, "CW.Plugin."),
        ("empty_suffix", {"repo": "ComEx-dev/CW.Plugin.", "id": "cw.plugin."}, "CW.Plugin."),
        ("id_mismatch", {"id": "cw.plugin.other"}, "id must equal"),
        ("id_invalid", {"id": "CW.Plugin.HelloWorld"}, "id must equal"),
    ],
)
def test_plugin_validate_publishing_constraints(
    tmp_path: Path, monkeypatch: Any, kind: str, overrides: dict[str, Any], message: str
) -> None:
    _write_plugin(tmp_path / kind, manifest=_manifest(**overrides))
    _assert_validation_failure(_invoke(tmp_path, monkeypatch, "plugin", "validate", kind), message)


def test_plugin_validate_structural_check_excludes_publishing_constraints(
    tmp_path: Path,
) -> None:
    root = _write_plugin(
        tmp_path / "local",
        manifest=_manifest(repo="local/HelloWorld", id="hello.world"),
    )
    data = validate_plugin_structure(root)
    assert data["plugin_id"] == "hello.world"
    assert data["repo"] == "local/HelloWorld"


@pytest.mark.parametrize(
    ("version", "valid"),
    [
        ("1.2.3", True),
        ("1.2.3-rc.1+build.5", True),
        ("v1", False),
        ("1.0", False),
        ("1.0.0.0", False),
        ("1.0.0-", False),
    ],
)
def test_plugin_validate_semver(
    tmp_path: Path, monkeypatch: Any, version: str, valid: bool
) -> None:
    _write_plugin(tmp_path / "plugin", manifest=_manifest(version=version))
    result = _invoke(tmp_path, monkeypatch, "plugin", "validate", "plugin")
    if valid:
        assert result.exit_code == 0, result.output
    else:
        _assert_validation_failure(result, "semantic version")


@pytest.mark.parametrize(
    ("kind", "task_types", "message"),
    [
        ("invalid_name", ["Hello Work"], "invalid task type"),
        ("empty_list", [], "non-empty list"),
        ("duplicate", ["hello_work", "hello_work"], "unique"),
        ("not_list", "hello_work", "non-empty list"),
    ],
)
def test_plugin_validate_task_types(
    tmp_path: Path, monkeypatch: Any, kind: str, task_types: Any, message: str
) -> None:
    _write_plugin(tmp_path / kind, manifest=_manifest(task_types=task_types))
    _assert_validation_failure(_invoke(tmp_path, monkeypatch, "plugin", "validate", kind), message)


def test_plugin_validate_accepts_custom_task_type(tmp_path: Path, monkeypatch: Any) -> None:
    _write_plugin(
        tmp_path / "plugin",
        manifest=_manifest(task_types=["my.custom_task"]),
        entry_source=_entry_source("my.custom_task"),
    )
    result = _invoke(tmp_path, monkeypatch, "plugin", "validate", "plugin")
    assert result.exit_code == 0, result.output
    assert _payload(result)["data"]["task_types"] == ["my.custom_task"]


@pytest.mark.parametrize(
    ("kind", "entry_point", "message"),
    [
        ("parent", "../escape.py", "repo-relative .py path"),
        ("absolute", "/absolute/escape.py", "repo-relative .py path"),
        ("backslash", "dir\\hello.py", "repo-relative .py path"),
        ("not_python", "hello.txt", "repo-relative .py path"),
        ("drive", "C:/plugin/hello.py", "repo-relative .py path"),
        ("trailing_slash", "hello.py/", "repo-relative .py path"),
        ("missing", "missing.py", "does not exist"),
    ],
)
def test_plugin_validate_entry_point_path_safety_and_existence(
    tmp_path: Path, monkeypatch: Any, kind: str, entry_point: str, message: str
) -> None:
    _write_plugin(tmp_path / kind, manifest=_manifest(entry_point=entry_point))
    _assert_validation_failure(_invoke(tmp_path, monkeypatch, "plugin", "validate", kind), message)


def test_plugin_validate_entry_point_must_be_file_inside_root(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _write_plugin(
        tmp_path / "dir_entry",
        manifest=_manifest(entry_point="tasks.py"),
        entry_name="tasks.py",
    )
    (root / "tasks.py").unlink()
    (root / "tasks.py").mkdir()
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "dir_entry"),
        "does not exist",
    )

    nested = _write_plugin(
        tmp_path / "nested",
        manifest=_manifest(entry_point="entry/tasks.py"),
        entry_name="entry/tasks.py",
    )
    ok = _invoke(tmp_path, monkeypatch, "plugin", "validate", "nested")
    assert ok.exit_code == 0, ok.output
    assert _payload(ok)["data"]["entry_point"] == "entry/tasks.py"
    assert not (nested / "hello_world.py").exists()

    outside = tmp_path / "outside.py"
    outside.write_text(_entry_source("hello_work"), encoding="utf-8")
    link_root = _write_plugin(
        tmp_path / "link", manifest=_manifest(entry_point="link.py"), entry_name="link.py"
    )
    (link_root / "link.py").unlink()
    (link_root / "link.py").symlink_to(outside)
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "link"),
        "inside the plugin project",
    )


def test_plugin_validate_task_schemas_json_object_and_yaml_string(
    tmp_path: Path, monkeypatch: Any
) -> None:
    schema = {"hello_work": {"input_keys": ["name"], "output_keys": ["result"]}}
    _write_plugin(tmp_path / "json_schema", manifest=_manifest(task_schemas=schema))
    json_result = _invoke(tmp_path, monkeypatch, "plugin", "validate", "json_schema")
    assert json_result.exit_code == 0, json_result.output

    yaml_schema = "hello_work:\n  input_keys:\n    - name\n  output_keys:\n    - result\n"
    _write_plugin(tmp_path / "yaml_schema", manifest=_manifest(task_schemas=yaml_schema))
    yaml_result = _invoke(tmp_path, monkeypatch, "plugin", "validate", "yaml_schema")
    assert yaml_result.exit_code == 0, yaml_result.output


@pytest.mark.parametrize(
    ("kind", "task_schemas", "message"),
    [
        ("bad_yaml", "hello_work: [unclosed", "not valid YAML"),
        ("not_mapping", ["hello_work"], "must be a mapping"),
        (
            "missing_type",
            {"other_task": {"input_keys": ["name"], "output_keys": ["result"]}},
            "missing task type",
        ),
        (
            "extra_type",
            {
                "hello_work": {"input_keys": ["name"], "output_keys": ["result"]},
                "other": {"input_keys": [], "output_keys": []},
            },
            "unexpected task type",
        ),
        (
            "missing_keys",
            {"hello_work": {"input_keys": ["name"]}},
            "must contain input_keys and output_keys",
        ),
        (
            "extra_keys",
            {"hello_work": {"input_keys": ["name"], "output_keys": ["result"], "extra": []}},
            "must contain input_keys and output_keys",
        ),
        (
            "bad_identifier",
            {"hello_work": {"input_keys": ["bad-key"], "output_keys": ["result"]}},
            "invalid input_keys",
        ),
        (
            "duplicate_key",
            {"hello_work": {"input_keys": ["name", "name"], "output_keys": ["result"]}},
            "duplicate input_keys",
        ),
    ],
)
def test_plugin_validate_task_schemas_invalid(
    tmp_path: Path, monkeypatch: Any, kind: str, task_schemas: Any, message: str
) -> None:
    _write_plugin(tmp_path / kind, manifest=_manifest(task_schemas=task_schemas))
    _assert_validation_failure(_invoke(tmp_path, monkeypatch, "plugin", "validate", kind), message)


def test_plugin_validate_accepts_empty_dependencies(tmp_path: Path, monkeypatch: Any) -> None:
    _write_plugin(tmp_path / "plugin", manifest=_manifest(dependencies=[]))
    result = _invoke(tmp_path, monkeypatch, "plugin", "validate", "plugin")
    assert result.exit_code == 0, result.output


def test_plugin_validate_accepts_valid_dependencies_and_required_env(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _write_plugin(
        tmp_path / "plugin",
        manifest=_manifest(
            dependencies=[
                "conductor-python==2.1.0",
                "requests>=2,<3",
                "pkg[extra]>=1.0; python_version >= '3.12'",
            ],
            required_env=["MY_TOKEN", "_X1"],
        ),
    )
    result = _invoke(tmp_path, monkeypatch, "plugin", "validate", "plugin")
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize(
    ("kind", "overrides", "message"),
    [
        ("bad_dependency", {"dependencies": ["not a requirement"]}, "PEP 508"),
        ("empty_dependency", {"dependencies": [""]}, "dependencies"),
        (
            "duplicate_dependency",
            {"dependencies": ["conductor-python==2.1.0", "conductor-python==2.1.0"]},
            "unique",
        ),
        ("non_list_dependency", {"dependencies": "conductor-python==2.1.0"}, "dependencies"),
        ("bad_env", {"required_env": ["BAD-NAME"]}, "required_env"),
        ("duplicate_env", {"required_env": ["MY_TOKEN", "MY_TOKEN"]}, "required_env"),
        ("non_list_env", {"required_env": "MY_TOKEN"}, "required_env"),
    ],
)
def test_plugin_validate_dependencies_and_env_invalid(
    tmp_path: Path, monkeypatch: Any, kind: str, overrides: dict[str, Any], message: str
) -> None:
    _write_plugin(tmp_path / kind, manifest=_manifest(**overrides))
    _assert_validation_failure(_invoke(tmp_path, monkeypatch, "plugin", "validate", kind), message)


def test_plugin_validate_import_failure_and_timeout(tmp_path: Path, monkeypatch: Any) -> None:
    _write_plugin(
        tmp_path / "import_error",
        entry_source="raise RuntimeError('secret detail')\n",
    )
    failed = _invoke(tmp_path, monkeypatch, "plugin", "validate", "import_error")
    _assert_validation_failure(failed, "could not be imported")
    assert "secret detail" not in failed.output

    _write_plugin(
        tmp_path / "module_error",
        entry_source="import module_that_does_not_exist_xyz\n",
    )
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "module_error"),
        "could not be imported",
    )

    _write_plugin(
        tmp_path / "slow",
        entry_source="import time\ntime.sleep(5)\n",
    )
    monkeypatch.setattr(validation, "IMPORT_TIMEOUT_SECONDS", 0.4)
    start = time.monotonic()
    timed_out = _invoke(tmp_path, monkeypatch, "plugin", "validate", "slow")
    elapsed = time.monotonic() - start
    _assert_validation_failure(timed_out, "timed out")
    assert elapsed < 5


def test_plugin_validate_requires_decorated_worker_and_register_flag(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _write_plugin(
        tmp_path / "missing_worker",
        entry_source=_entry_source("other_task"),
    )
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "missing_worker"),
        "does not declare a worker",
    )

    _write_plugin(
        tmp_path / "no_decorator",
        entry_source="def greet(name: str) -> dict:\n    return {'result': name}\n",
    )
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "no_decorator"),
        "does not declare a worker",
    )

    _write_plugin(
        tmp_path / "register_false",
        entry_source=_entry_source("hello_work", register=False),
    )
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "register_false"),
        "register_task_def=True",
    )


def test_plugin_validate_checks_first_violation_in_order(tmp_path: Path, monkeypatch: Any) -> None:
    _write_plugin(
        tmp_path / "order_publish",
        manifest=_manifest(
            repo="ComEx-dev/NoPrefix",
            id="noprefix",
            version="v1",
            task_types=["Bad Type"],
            entry_point="../escape.py",
        ),
    )
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "order_publish"),
        "CW.Plugin.",
    )

    _write_plugin(
        tmp_path / "order_version",
        manifest=_manifest(version="v1", task_types=["Bad Type"], entry_point="../escape.py"),
    )
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "order_version"),
        "semantic version",
    )

    _write_plugin(
        tmp_path / "order_entry",
        manifest=_manifest(entry_point="../escape.py", task_schemas=[]),
    )
    _assert_validation_failure(
        _invoke(tmp_path, monkeypatch, "plugin", "validate", "order_entry"),
        "repo-relative .py path",
    )


def test_plugin_validate_makes_no_network_calls_and_does_not_modify_files(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _write_plugin(tmp_path / "plugin")
    before = _snapshot(root)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("network call during validation")

    monkeypatch.setattr("socket.create_connection", forbidden)
    monkeypatch.setattr("httpx.Client", forbidden)
    result = _invoke(tmp_path, monkeypatch, "plugin", "validate", "plugin")
    assert result.exit_code == 0, result.output
    assert _snapshot(root) == before


def test_plugin_validate_has_no_command_specific_flags(tmp_path: Path, monkeypatch: Any) -> None:
    _write_plugin(tmp_path / "plugin")
    result = _invoke(tmp_path, monkeypatch, "plugin", "validate", "plugin", "--task-type", "x")
    assert result.exit_code == 2
    assert _payload(result)["error"]["code"] == "E_VALIDATION"
