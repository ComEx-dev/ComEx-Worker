from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml
from typer.testing import CliRunner

from comex_worker.cli.app import app
from tests.helpers import write_project

runner = CliRunner()


def _invoke(config_path: Path, *args: str) -> Any:
    return runner.invoke(app, ["--config", str(config_path), "--json", *args])


def _payload(result: Any) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_register_switch_and_register_worker_end_to_end(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)

    registered = _payload(
        _invoke(
            config_path,
            "server",
            "register",
            "prod",
            "--base-url",
            "https://conductor.example.com/api",
            "--username",
            "worker-user",
            "--password-ref",
            "env:PROD_WORKER_PASSWORD",
        )
    )
    assert registered["data"]["server"] == "prod"

    switched = _payload(_invoke(config_path, "server", "switch", "prod"))
    assert switched["data"]["active_server"] == "prod"
    assert switched["data"]["base_url"] == "https://conductor.example.com/api"

    worker = _payload(_invoke(config_path, "worker", "register", "worker-a"))
    assert worker["data"] == {"active_server": "prod", "worker_id": "worker-a"}

    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["active_server"] == "prod"
    assert saved["conductor"]["base_url"] == "https://conductor.example.com/api"
    assert saved["conductor"]["username"] == "worker-user"
    assert saved["conductor"]["password_ref"] == "env:PROD_WORKER_PASSWORD"
    assert saved["servers"]["prod"]["base_url"] == "https://conductor.example.com/api"
    assert saved["servers"]["prod"]["workers"] == ["worker-a"]
    assert saved["servers"]["prod"]["password_ref"] == "env:PROD_WORKER_PASSWORD"
    assert _payload(_invoke(config_path, "config", "validate"))["data"]["valid"] is True


def test_registration_validation_does_not_touch_config(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    before = config_path.read_text(encoding="utf-8")

    unknown = _invoke(config_path, "server", "switch", "missing")
    assert unknown.exit_code == 4
    assert "not registered" in json.loads(unknown.output)["error"]["message"]
    assert config_path.read_text(encoding="utf-8") == before

    invalid_url = _invoke(
        config_path,
        "server",
        "register",
        "bad",
        "--base-url",
        "ftp://conductor.example.com/api",
        "--username",
        "worker-user",
    )
    assert invalid_url.exit_code == 2
    assert "base_url" in json.loads(invalid_url.output)["error"]["message"]
    assert config_path.read_text(encoding="utf-8") == before

    no_active = _invoke(config_path, "worker", "register", "worker-a")
    assert no_active.exit_code == 2
    assert "No active Conductor server" in json.loads(no_active.output)["error"]["message"]
    assert config_path.read_text(encoding="utf-8") == before

    invalid_worker = _invoke(config_path, "worker", "register", "Bad Worker")
    assert invalid_worker.exit_code == 2
    assert "worker id" in json.loads(invalid_worker.output)["error"]["message"]
    assert config_path.read_text(encoding="utf-8") == before


def test_worker_onboarding_and_tracking_commands_end_to_end(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)

    registered = _payload(
        _invoke(
            config_path,
            "server",
            "register",
            "hecvn",
            "--base-url",
            "https://worker.hecvncomex.com/api",
            "--username",
            "worker-user",
            "--password-ref",
            "env:COMEX_WORKER_PASSWORD",
        )
    )
    assert registered["data"]["server"] == "hecvn"
    switched = _payload(_invoke(config_path, "server", "switch", "hecvn"))
    assert switched["data"]["base_url"] == "https://worker.hecvncomex.com/api"
    worker = _payload(_invoke(config_path, "worker", "register", "dev-worker-1"))
    assert worker["data"] == {"active_server": "hecvn", "worker_id": "dev-worker-1"}

    duplicate_server = _invoke(
        config_path,
        "server",
        "register",
        "hecvn",
        "--base-url",
        "https://worker.hecvncomex.com/api",
        "--username",
        "worker-user",
    )
    assert duplicate_server.exit_code == 5
    assert json.loads(duplicate_server.output)["error"]["code"] == "E_CONFLICT"
    duplicate_worker = _invoke(config_path, "worker", "register", "dev-worker-1")
    assert duplicate_worker.exit_code == 5
    assert json.loads(duplicate_worker.output)["error"]["code"] == "E_CONFLICT"

    validated = _payload(_invoke(config_path, "config", "validate"))
    assert validated["data"]["valid"] is True

    status = _payload(_invoke(config_path, "host", "status"))
    assert status["data"]["supervisor"]["running"] is False
    assert [item["worker_id"] for item in status["data"]["workers"]] == ["dev-worker-1"]
    assert status["data"]["workers"][0]["ready"] is False

    listed = _payload(_invoke(config_path, "worker", "list"))
    assert [item["worker_id"] for item in listed["data"]["workers"]] == ["dev-worker-1"]

    inspected = _payload(_invoke(config_path, "worker", "inspect", "dev-worker-1"))
    assert inspected["data"]["worker"]["worker_id"] == "dev-worker-1"
    assert inspected["data"]["recent_executions"] == []

    metrics = _payload(_invoke(config_path, "metrics"))
    assert metrics["data"]["workers"]["total"] == 1
    assert metrics["data"]["workers"]["states"]["STOPPED"] == 1

    logs = _payload(_invoke(config_path, "logs", "--lines", "20"))
    assert logs["data"]["lines"] == []
