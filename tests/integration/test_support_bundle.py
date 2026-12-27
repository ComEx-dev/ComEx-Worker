from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from comex_worker.cli.app import app
from tests.helpers import env_for_config, write_project

runner = CliRunner()


def _invoke(config_path: Path, *args: str) -> Any:
    return runner.invoke(app, ["--json", *args], env=env_for_config(config_path))


def test_support_bundle_cli_captures_redacted_network_facts_and_timings(
    tmp_path: Path,
    fake_conductor: Any,
    monkeypatch: Any,
) -> None:
    secret = "super-secret-password-for-bundle"
    fake_conductor.password = secret
    monkeypatch.setenv("COMEX_WORKER_PASSWORD", secret)
    path = write_project(tmp_path, conductor_url=fake_conductor.base_url)
    result = _invoke(path, "support-bundle", "--skip-sql")
    assert result.exit_code == 0, result.output
    assert secret not in result.output
    bundle = json.loads(result.output)["data"]
    assert bundle["schema_version"] == 1
    assert bundle["config"]["conductor"]["password_ref"] == "env:COMEX_WORKER_PASSWORD"
    assert "password" not in bundle["config"]["conductor"]
    doctor = bundle["doctor"]
    assert doctor["network"]["conductor_url"].startswith("http://127.0.0.1:")
    assert doctor["network"]["via_proxy"] is False
    assert doctor["network"]["timings_ms"]["preflight_ms"] >= 0
    assert doctor["network"]["timings_ms"]["total_ms"] >= 0
    assert doctor["healthy"] is True


def test_support_bundle_output_file_is_redacted_and_private(
    tmp_path: Path, dev_project: Any, monkeypatch: Any
) -> None:
    secret = "another-secret-password"
    monkeypatch.setenv("COMEX_WORKER_PASSWORD", secret)
    output = tmp_path / "bundle.json"
    result = _invoke(dev_project.config_path, "support-bundle", "--offline", "-o", str(output))
    assert result.exit_code == 0, result.output
    assert output.is_file()
    raw = output.read_text(encoding="utf-8")
    assert secret not in raw
    assert "another-secret-password" not in raw
    bundle = json.loads(raw)
    assert bundle["doctor"]["network"]["skipped"] is True
    assert bundle["platform"]["python"]
    assert bundle["redaction"]
    if os.name != "nt":
        assert output.stat().st_mode & 0o777 == 0o600
