from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from comex_worker.cli.app import app


@pytest.mark.parametrize(
    ("args", "option", "redacted_input"),
    [
        (["list", "--registered", "--limit", "0"], "--limit", None),
        (["list", "--registered", "--limit", "placeholder-key"], "--limit", "placeholder-key"),
        (["config", "validate", "unexpected-value"], None, "unexpected-value"),
        (["not-a-command"], None, "not-a-command"),
        (["--unknown-root-option"], None, "--unknown-root-option"),
    ],
    ids=["range", "invalid-type", "nested-extra-argument", "unknown-command", "root-option"],
)
def test_json_usage_errors_use_the_validation_envelope(
    args: list[str], option: str | None, redacted_input: str | None, tmp_path: Path
) -> None:
    # The Windows CLI audit found that documented script mode returned human usage on bad input.
    runner = CliRunner()
    env = {"HOME": str(tmp_path), "USERPROFILE": str(tmp_path)}
    result = runner.invoke(app, ["--json", *args], env=env)

    assert result.exit_code == 2
    assert result.stderr == ""
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_VALIDATION"
    assert payload["error"]["retryable"] is False
    assert "--help" in payload["error"]["message"]
    if option is not None:
        assert option in payload["error"]["message"]
    if redacted_input is not None:
        assert redacted_input not in result.stdout

    human = runner.invoke(app, args, env=env)
    assert human.exit_code == 2
    assert human.stdout == ""
    assert "Usage:" in human.stderr
