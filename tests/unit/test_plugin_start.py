from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.plugins import start as start_module
from tests.helpers import env_for_cli

runner = CliRunner()

REPO = "ComEx-dev/CW.Plugin.HelloWorld"
PLUGIN_ID = "cw.plugin.helloworld"
ENTRY = "hello_world.py"


def _entry(definition: str) -> str:
    return (
        "from conductor.client.worker.worker_task import worker_task\n"
        "from pathlib import Path\n"
        "from comex_worker.plugin_api import PluginError, get_runtime\n"
        "\n" + definition + "\n"
    )


def _decorated(definition: str, *, task: str = "hello_work", register: bool = True) -> str:
    return (
        f'@worker_task(task_definition_name="{task}", register_task_def={register})\n'
        + definition
        + "\n"
    )


DEFAULT_ENTRY = _entry(
    _decorated('def greet(name: str) -> dict:\n    return {"result": f"Hello {name}"}\n')
)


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
    entry_source: str | None = None,
    manifest: dict[str, Any] | str | None = None,
    entry_name: str = ENTRY,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    data = manifest if manifest is not None else _manifest()
    text = data if isinstance(data, str) else json.dumps(data, indent=2)
    (root / "plugin.json").write_text(text, encoding="utf-8")
    entry = root / entry_name
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(entry_source if entry_source is not None else DEFAULT_ENTRY, encoding="utf-8")
    return root


def _invoke(tmp_path: Path, monkeypatch: Any, *args: str, json_mode: bool = True) -> Any:
    monkeypatch.chdir(tmp_path)
    argv = (["--json"] if json_mode else []) + list(args)
    return runner.invoke(app, list(argv), env=env_for_cli())


def _payload(result: Any) -> dict[str, Any]:
    return json.loads(result.output)


def _error(result: Any) -> dict[str, Any]:
    payload = _payload(result)
    assert payload["ok"] is False
    return payload["error"]


def test_plugin_start_runs_task_locally_with_default_path(tmp_path: Path, monkeypatch: Any) -> None:
    _write_plugin(tmp_path)
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "name=Ada")
    assert result.exit_code == 0, result.output
    assert _payload(result) == {
        "ok": True,
        "data": {"task_type": "hello_work", "result": {"result": "Hello Ada"}},
    }


def test_plugin_start_human_output_is_pretty_json_result(tmp_path: Path, monkeypatch: Any) -> None:
    _write_plugin(tmp_path)
    result = _invoke(
        tmp_path, monkeypatch, "plugin", "start", "--input", "name=Ada", json_mode=False
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"result": "Hello Ada"}
    assert "Ada" in result.stdout


def test_plugin_start_sends_plugin_stdout_to_stderr(tmp_path: Path, monkeypatch: Any) -> None:
    source = _entry(
        _decorated(
            "def greet(name: str) -> dict:\n"
            '    print("plugin noise")\n'
            '    return {"result": f"Hello {name}"}\n'
        )
    )
    _write_plugin(tmp_path, entry_source=source)
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "name=Ada")
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["data"]["result"] == {"result": "Hello Ada"}
    assert "plugin noise" not in result.stdout
    assert "plugin noise" in result.stderr


def test_plugin_start_accepts_explicit_path_and_skips_publishing_constraints(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _write_plugin(
        tmp_path / "plugin",
        manifest=_manifest(id="local.dev", repo="someone/local.dev"),
    )
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", "plugin", "--input", "name=Ada")
    assert result.exit_code == 0, result.output
    assert _payload(result)["data"]["task_type"] == "hello_work"
    assert root.is_dir()


def test_plugin_start_multiple_task_types_require_task_type(
    tmp_path: Path, monkeypatch: Any
) -> None:
    source = _entry(
        _decorated('def greet(name: str) -> dict:\n    return {"result": f"Hello {name}"}\n')
        + "\n"
        + _decorated(
            'def other(name: str) -> dict:\n    return {"result": f"Other {name}"}\n',
            task="other_work",
        )
    )
    _write_plugin(
        tmp_path,
        entry_source=source,
        manifest=_manifest(task_types=["hello_work", "other_work"]),
    )
    missing = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "name=Ada")
    assert missing.exit_code == 2
    assert _error(missing)["code"] == "E_VALIDATION"
    assert "task-type" in _error(missing)["message"]

    selected = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "start",
        "--task-type",
        "other_work",
        "--input",
        "name=Ada",
    )
    assert selected.exit_code == 0, selected.output
    assert _payload(selected)["data"] == {
        "task_type": "other_work",
        "result": {"result": "Other Ada"},
    }

    unknown = _invoke(
        tmp_path, monkeypatch, "plugin", "start", "--task-type", "nope", "--input", "name=Ada"
    )
    assert unknown.exit_code == 2
    assert _error(unknown)["code"] == "E_VALIDATION"


def test_plugin_start_rejects_ambiguous_task_functions(tmp_path: Path, monkeypatch: Any) -> None:
    for name, source in (
        (
            "different_domain",
            _entry(
                _decorated('def greet(name: str) -> dict:\n    return {"result": name}\n')
                + "\n"
                + "@worker_task(task_definition_name='hello_work', register_task_def=True, domain='d')\n"
                + 'def greet_again(name: str) -> dict:\n    return {"result": name}\n'
            ),
        ),
        (
            "same_domain",
            _entry(
                _decorated('def greet(name: str) -> dict:\n    return {"result": name}\n')
                + "\n"
                + _decorated('def greet_again(name: str) -> dict:\n    return {"result": name}\n'),
            ),
        ),
    ):
        _write_plugin(tmp_path / name, entry_source=source)
        result = _invoke(tmp_path, monkeypatch, "plugin", "start", name, "--input", "name=Ada")
        assert result.exit_code == 2, result.output
        assert _error(result)["code"] == "E_VALIDATION"
        assert "multiple" in _error(result)["message"]


@pytest.mark.parametrize(
    ("kind", "definition", "message", "tasks"),
    [
        (
            "positional_only",
            _decorated('def greet(name: str, /) -> dict:\n    return {"result": name}\n'),
            "positional-only",
            ["--input", "name=Ada"],
        ),
        (
            "varargs",
            _decorated('def greet(*args: str) -> dict:\n    return {"result": list(args)}\n'),
            "*args",
            ["--input", "name=Ada"],
        ),
        (
            "varkw",
            _decorated(
                'def greet(**kwargs: str) -> dict:\n    return {"result": sorted(kwargs)}\n'
            ),
            "**kwargs",
            ["--input", "name=Ada"],
        ),
    ],
)
def test_plugin_start_rejects_unsupported_signatures(
    tmp_path: Path, monkeypatch: Any, kind: str, definition: str, message: str, tasks: list[str]
) -> None:
    _write_plugin(tmp_path / kind, entry_source=_entry(definition))
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", kind, *tasks)
    assert result.exit_code == 2
    assert _error(result)["code"] == "E_VALIDATION"
    assert message in _error(result)["message"]


def test_plugin_start_supports_keyword_only_parameters(tmp_path: Path, monkeypatch: Any) -> None:
    source = _entry(
        _decorated('def greet(*, name: str) -> dict:\n    return {"result": f"Hello {name}"}\n')
    )
    _write_plugin(tmp_path, entry_source=source)
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "name=Ada")
    assert result.exit_code == 0, result.output
    assert _payload(result)["data"]["result"] == {"result": "Hello Ada"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("123", 123),
        ("true", True),
        ('{"a": 1}', {"a": 1}),
        ("[1, 2]", [1, 2]),
        ("null", None),
        ('"123"', "123"),
        ("Ada", "Ada"),
        ("{not-json", "{not-json"),
    ],
)
def test_plugin_start_decodes_inputs_as_json_or_string(
    tmp_path: Path, monkeypatch: Any, raw: str, expected: Any
) -> None:
    source = _entry(
        _decorated(
            "def greet(value: str) -> dict:\n"
            '    return {"value": value, "kind": type(value).__name__}\n'
        )
    )
    _write_plugin(tmp_path, entry_source=source)
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", f"value={raw}")
    assert result.exit_code == 0, result.output
    data = _payload(result)["data"]["result"]
    assert data["value"] == expected
    assert data["kind"] == type(expected).__name__


def test_plugin_start_duplicate_input_key_uses_last_value(tmp_path: Path, monkeypatch: Any) -> None:
    source = _entry(_decorated('def greet(value: str) -> dict:\n    return {"value": value}\n'))
    _write_plugin(tmp_path, entry_source=source)
    result = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "start",
        "--input",
        "value=1",
        "--input",
        "value=2",
    )
    assert result.exit_code == 0, result.output
    assert _payload(result)["data"]["result"] == {"value": 2}


def test_plugin_start_optional_defaults_apply_unless_supplied(
    tmp_path: Path, monkeypatch: Any
) -> None:
    source = _entry(
        _decorated(
            'def greet(name: str, greeting: str = "Hello", punctuation: str = "!") -> dict:\n'
            '    return {"result": f"{greeting} {name}{punctuation}"}\n'
        )
    )
    _write_plugin(tmp_path, entry_source=source)
    defaulted = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "name=Ada")
    assert defaulted.exit_code == 0, defaulted.output
    assert _payload(defaulted)["data"]["result"] == {"result": "Hello Ada!"}

    supplied = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "start",
        "--input",
        "name=Ada",
        "--input",
        "greeting=Hi",
    )
    assert supplied.exit_code == 0, supplied.output
    assert _payload(supplied)["data"]["result"] == {"result": "Hi Ada!"}


def test_plugin_start_rejects_unknown_input_keys_before_execution(
    tmp_path: Path, monkeypatch: Any
) -> None:
    marker = tmp_path / "called.txt"
    source = _entry(
        _decorated(
            "def greet(name: str) -> dict:\n"
            f"    Path({str(marker)!r}).write_text('called', encoding='utf-8')\n"
            '    return {"result": name}\n'
        )
    )
    _write_plugin(tmp_path, entry_source=source)
    unknown = _invoke(
        tmp_path,
        monkeypatch,
        "plugin",
        "start",
        "--input",
        "name=Ada",
        "--input",
        "bogus=1",
    )
    assert unknown.exit_code == 2
    assert _error(unknown)["code"] == "E_VALIDATION"
    assert "bogus" in _error(unknown)["message"]
    assert not marker.exists()

    malformed = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "noequals")
    assert malformed.exit_code == 2
    assert _error(malformed)["code"] == "E_VALIDATION"
    assert not marker.exists()


def test_plugin_start_missing_required_input_without_tty_fails(
    tmp_path: Path, monkeypatch: Any
) -> None:
    marker = tmp_path / "called.txt"
    source = _entry(
        _decorated(
            "def greet(name: str) -> dict:\n"
            f"    Path({str(marker)!r}).write_text('called', encoding='utf-8')\n"
            '    return {"result": name}\n'
        )
    )
    _write_plugin(tmp_path, entry_source=source)
    json_result = _invoke(tmp_path, monkeypatch, "plugin", "start")
    assert json_result.exit_code == 2
    assert _error(json_result)["code"] == "E_VALIDATION"
    assert "name" in _error(json_result)["message"]

    human = _invoke(tmp_path, monkeypatch, "plugin", "start", json_mode=False)
    assert human.exit_code == 2
    assert "E_VALIDATION" in human.stderr
    assert not marker.exists()


def test_plugin_start_prompts_required_inputs_in_order_on_stderr(
    tmp_path: Path, monkeypatch: Any
) -> None:
    source = _entry(
        _decorated(
            'def greet(first: str, second: int, optional: str = "default") -> dict:\n'
            '    return {"first": first, "second": second, "optional": optional}\n'
        )
    )
    _write_plugin(tmp_path, entry_source=source)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(start_module, "_stdin_is_tty", lambda: True)
    result = runner.invoke(
        app,
        ["plugin", "start"],
        input="Ada\n5\n",
        env=env_for_cli(),
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"first": "Ada", "second": 5, "optional": "default"}
    assert result.stderr.index("first:") < result.stderr.index("second:")
    assert "optional:" not in result.stderr
    assert "first:" not in result.stdout


def test_plugin_start_json_mode_never_prompts_even_on_tty(tmp_path: Path, monkeypatch: Any) -> None:
    _write_plugin(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(start_module, "_stdin_is_tty", lambda: True)
    result = runner.invoke(
        app,
        ["--json", "plugin", "start"],
        input="Ada\n",
        env=env_for_cli(),
    )
    assert result.exit_code == 2
    assert _error(result)["code"] == "E_VALIDATION"
    assert "Ada" not in result.output


def test_plugin_start_interrupted_prompt_reports_cancelled_exit_8(
    tmp_path: Path, monkeypatch: Any
) -> None:
    marker = tmp_path / "called.txt"
    source = _entry(
        _decorated(
            "def greet(name: str) -> dict:\n"
            f"    Path({str(marker)!r}).write_text('called', encoding='utf-8')\n"
            '    return {"result": name}\n'
        )
    )
    _write_plugin(tmp_path, entry_source=source)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(start_module, "_stdin_is_tty", lambda: True)

    def interrupt() -> str:
        raise KeyboardInterrupt

    monkeypatch.setattr("builtins.input", interrupt)
    result = runner.invoke(app, ["plugin", "start"], env=env_for_cli())
    assert result.exit_code == 8, result.output
    assert "E_CANCELLED" in result.stderr
    assert not marker.exists()


def test_plugin_start_get_runtime_fails_with_no_runtime_context(
    tmp_path: Path, monkeypatch: Any
) -> None:
    source = _entry(
        _decorated(
            "def greet(name: str) -> dict:\n"
            "    runtime = get_runtime()\n"
            '    return {"result": runtime}\n'
        )
    )
    _write_plugin(tmp_path, entry_source=source)
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "name=Ada")
    assert result.exit_code == 5
    error = _error(result)
    assert error["code"] == "E_WORKER_RUNTIME"
    assert "NO_RUNTIME_CONTEXT" in error["message"]
    assert "Plugin runtime is only available inside a plugin task invocation" in error["message"]


def test_plugin_start_calls_task_once_with_keyword_arguments(
    tmp_path: Path, monkeypatch: Any
) -> None:
    marker = tmp_path / "calls.txt"
    source = _entry(
        _decorated(
            "def greet(name: str) -> dict:\n"
            f"    path = Path({str(marker)!r})\n"
            '    with path.open("a", encoding="utf-8") as handle:\n'
            '        handle.write(name + "\\n")\n'
            '    return {"result": name}\n'
        )
    )
    _write_plugin(tmp_path, entry_source=source)
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "name=Ada")
    assert result.exit_code == 0, result.output
    assert marker.read_text(encoding="utf-8") == "Ada\n"


def test_plugin_start_plugin_error_shows_code_and_message_safely(
    tmp_path: Path, monkeypatch: Any
) -> None:
    source = _entry(
        _decorated(
            "def greet(name: str) -> dict:\n"
            '    raise PluginError("INVALID_INPUT", "safe message")\n'
        )
    )
    _write_plugin(tmp_path, entry_source=source)
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "name=SUPERSECRET")
    assert result.exit_code == 5
    error = _error(result)
    assert error["code"] == "E_WORKER_RUNTIME"
    assert "INVALID_INPUT" in error["message"]
    assert "safe message" in error["message"]
    assert "SUPERSECRET" not in result.output
    assert "Traceback" not in result.output


def test_plugin_start_other_exception_shows_only_class(tmp_path: Path, monkeypatch: Any) -> None:
    source = _entry(
        _decorated('def greet(name: str) -> dict:\n    raise ValueError("secret detail " + name)\n')
    )
    _write_plugin(tmp_path, entry_source=source)
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "name=SUPERSECRET")
    assert result.exit_code == 5
    error = _error(result)
    assert error["code"] == "E_WORKER_RUNTIME"
    assert "ValueError" in error["message"]
    assert "secret detail" not in result.output
    assert "SUPERSECRET" not in result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize(
    "value_source",
    [
        '"nan": float("nan")',
        '"inf": float("inf")',
        '"object": object()',
        '"set": {1, 2}',
    ],
)
def test_plugin_start_rejects_non_json_results(
    tmp_path: Path, monkeypatch: Any, value_source: str
) -> None:
    source = _entry(_decorated(f"def greet(name: str) -> dict:\n    return {{{value_source}}}\n"))
    _write_plugin(tmp_path, entry_source=source)
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "name=Ada")
    assert result.exit_code == 5
    error = _error(result)
    assert error["code"] == "E_WORKER_RUNTIME"
    assert "JSON" in error["message"]
    assert "Traceback" not in result.output


def test_plugin_start_nonzero_exit_from_plugin_fails(tmp_path: Path, monkeypatch: Any) -> None:
    source = _entry(_decorated("def greet(name: str) -> dict:\n    raise SystemExit(3)\n"))
    _write_plugin(tmp_path, entry_source=source)
    result = _invoke(tmp_path, monkeypatch, "plugin", "start", "--input", "name=Ada")
    assert result.exit_code == 5
    assert _error(result)["code"] == "E_WORKER_RUNTIME"


def test_plugin_start_import_failure_hints_uv_sync_and_hides_details(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _write_plugin(tmp_path / "missing_dep", entry_source="import module_that_does_not_exist_xyz\n")
    missing = _invoke(tmp_path, monkeypatch, "plugin", "start", "missing_dep")
    assert missing.exit_code == 2
    error = _error(missing)
    assert error["code"] == "E_VALIDATION"
    assert "uv sync" in error["message"]

    _write_plugin(
        tmp_path / "top_error",
        entry_source="raise RuntimeError('secret top level')\n",
    )
    failed = _invoke(tmp_path, monkeypatch, "plugin", "start", "top_error")
    assert failed.exit_code == 2
    assert _error(failed)["code"] == "E_VALIDATION"
    assert "secret top level" not in failed.output


def test_plugin_start_path_errors_and_invalid_manifest(tmp_path: Path, monkeypatch: Any) -> None:
    missing = _invoke(tmp_path, monkeypatch, "plugin", "start", "missing")
    assert missing.exit_code == 4
    assert _error(missing)["code"] == "E_NOT_FOUND"

    file_path = tmp_path / "plugin.txt"
    file_path.write_text("x", encoding="utf-8")
    not_dir = _invoke(tmp_path, monkeypatch, "plugin", "start", "plugin.txt")
    assert not_dir.exit_code == 4
    assert _error(not_dir)["code"] == "E_NOT_FOUND"

    _write_plugin(tmp_path / "bad", manifest="{not-json")
    invalid = _invoke(tmp_path, monkeypatch, "plugin", "start", "bad")
    assert invalid.exit_code == 2
    assert _error(invalid)["code"] == "E_VALIDATION"


def test_plugin_start_does_not_leak_decorator_registrations_across_runs(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _write_plugin(tmp_path / "one")
    first = _invoke(tmp_path, monkeypatch, "plugin", "start", "one", "--input", "name=Ada")
    assert first.exit_code == 0, first.output
    _write_plugin(tmp_path / "two")
    second = _invoke(tmp_path, monkeypatch, "plugin", "start", "two", "--input", "name=Grace")
    assert second.exit_code == 0, second.output
    assert _payload(second)["data"]["result"] == {"result": "Hello Grace"}
