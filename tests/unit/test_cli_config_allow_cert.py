from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.core.config import load_config
from tests.helpers import env_for_config, write_project

runner = CliRunner()


def _expected_insert(original: str, value: str) -> str:
    lines = original.splitlines(keepends=True)
    start = next(index for index, line in enumerate(lines) if line.startswith("conductor:"))
    end = next(
        index
        for index in range(start + 1, len(lines))
        if lines[index].strip() and not lines[index][0].isspace()
    )
    return "".join([*lines[:end], f"  allow_cert: {value}\n", *lines[end:]])


def _expected_insert_in_block(original: str, header: str, value: str, indent: int) -> str:
    lines = original.splitlines(keepends=True)
    header_index = next(index for index, line in enumerate(lines) if line.strip() == header)
    header_indent = len(lines[header_index]) - len(lines[header_index].lstrip())
    block_end = len(lines)
    for index in range(header_index + 1, len(lines)):
        if not lines[index].strip():
            continue
        indent_width = len(lines[index]) - len(lines[index].lstrip())
        if indent_width <= header_indent:
            block_end = index
            break
    insert_at = (
        max(index for index in range(header_index + 1, block_end) if lines[index].strip()) + 1
    )
    return "".join([*lines[:insert_at], f"{' ' * indent}allow_cert: {value}\n", *lines[insert_at:]])


def test_conductor_allow_cert_defaults_to_false(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    assert load_config(config_path).conductor.allow_cert is False


def test_config_allow_cert_persists_without_reformatting(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    original = config_path.read_text(encoding="utf-8")
    original = original.replace("conductor:\n", "conductor:  # conductor block\n", 1)
    original = "# operator comment\n" + original + "\n# trailing comment\n"
    config_path.write_text(original, encoding="utf-8")
    env = env_for_config(config_path)

    enabled = runner.invoke(app, ["config", "--allow-cert", "true"], env=env)
    assert enabled.exit_code == 0, enabled.output
    assert "conductor.allow_cert = true" in enabled.output
    assert config_path.read_text(encoding="utf-8") == _expected_insert(original, "true")
    assert load_config(config_path).conductor.allow_cert is True

    disabled = runner.invoke(app, ["config", "--allow-cert", "false"], env=env)
    assert disabled.exit_code == 0, disabled.output
    assert config_path.read_text(encoding="utf-8") == _expected_insert(original, "false")
    assert load_config(config_path).conductor.allow_cert is False


def test_config_allow_cert_json_envelope(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    env = env_for_config(config_path)
    result = runner.invoke(app, ["--json", "config", "--allow-cert", "true"], env=env)
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload == {
        "ok": True,
        "data": {"config_path": str(config_path), "allow_cert": True},
    }


def test_config_allow_cert_rejects_invalid_value_without_writing(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    original = config_path.read_text(encoding="utf-8")
    env = env_for_config(config_path)
    result = runner.invoke(app, ["config", "--allow-cert", "maybe"], env=env)
    assert result.exit_code == 2
    assert config_path.read_text(encoding="utf-8") == original


def test_config_allow_cert_updates_active_registered_server(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["servers"] = {"prod": dict(raw["conductor"])}
        raw["active_server"] = "prod"

    config_path = write_project(tmp_path, mutate=mutate)
    original = config_path.read_text(encoding="utf-8")
    env = env_for_config(config_path)
    expected_true = _expected_insert_in_block(
        _expected_insert_in_block(original, "conductor:", "true", 2), "prod:", "true", 4
    )

    enabled = runner.invoke(app, ["config", "--allow-cert", "true"], env=env)
    assert enabled.exit_code == 0, enabled.output
    assert config_path.read_text(encoding="utf-8") == expected_true
    loaded = load_config(config_path)
    assert loaded.conductor.allow_cert is True
    assert loaded.servers["prod"].allow_cert is True

    expected_false = _expected_insert_in_block(
        _expected_insert_in_block(original, "conductor:", "false", 2), "prod:", "false", 4
    )
    disabled = runner.invoke(app, ["config", "--allow-cert", "false"], env=env)
    assert disabled.exit_code == 0, disabled.output
    assert config_path.read_text(encoding="utf-8") == expected_false
    loaded = load_config(config_path)
    assert loaded.conductor.allow_cert is False
    assert loaded.servers["prod"].allow_cert is False
