from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from comex_worker.cli.app import app
from tests.helpers import env_for_config, write_project

runner = CliRunner()


def _invoke(config_path: Path | None, *args: str, json_output: bool = True) -> Any:
    command: list[str] = []
    if json_output:
        command.append("--json")
    command.extend(args)
    env = env_for_config(config_path) if config_path is not None else None
    return runner.invoke(app, command, env=env)


def _json_output(result: Any) -> dict[str, Any]:
    try:
        payload = json.loads(result.output)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"Not JSON (exit={result.exit_code}): {result.output!r} exc={result.exception!r}"
        ) from exc
    assert payload["ok"] is True
    return payload["data"]


@pytest.mark.skipif(sys.platform != "linux", reason="systemd commands are Linux-only")
def test_service_start_stop_restart_dry_run_json(dev_project: Any) -> None:
    for action in ("start", "stop", "restart"):
        result = _invoke(dev_project.config_path, "service", action, "--dry-run")
        assert result.exit_code == 0, result.output
        data = _json_output(result)
        assert data["action"] == action
        assert data["unit_name"] == "comex-worker@default.service"
        assert data["dry_run"] is True
        assert data["commands"] == [f"systemctl {action} comex-worker@default.service"]


@pytest.mark.skipif(sys.platform != "linux", reason="systemd commands are Linux-only")
def test_service_status_uses_config_instance_and_rejects_invalid_instance(
    dev_project: Any,
) -> None:
    status = _invoke(dev_project.config_path, "service", "status")
    assert status.exit_code == 0, status.output
    data = _json_output(status)
    assert data["platform"] == "linux"
    assert data["unit"] == "comex-worker@default.service"
    invalid = _invoke(None, "service", "status", "--instance", "Bad_ID")
    assert invalid.exit_code == 5
    payload = json.loads(invalid.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_WORKER_RUNTIME"


@pytest.mark.skipif(sys.platform != "linux", reason="systemd commands are Linux-only")
def test_service_uninstall_dry_run_uses_instance(tmp_path: Path) -> None:
    config_path = write_project(
        tmp_path, mutate=lambda raw: raw["host"].__setitem__("instance_id", "sales-a")
    )
    result = _invoke(config_path, "service", "uninstall", "--dry-run")
    assert result.exit_code == 0, result.output
    data = _json_output(result)
    assert data["unit_name"] == "comex-worker@sales-a.service"
    assert data["dry_run"] is True
