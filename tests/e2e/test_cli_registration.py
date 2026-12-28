from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from rich.text import Text
from typer.testing import CliRunner

from comex_worker.cli.app import app
from tests.helpers import env_for_config, write_project

pytestmark = pytest.mark.usefixtures("no_supervisor")
runner = CliRunner()


def _invoke(config_path: Path, *args: str) -> Any:
    return runner.invoke(app, ["--json", *args], env=env_for_config(config_path))


def _payload(result: Any) -> dict[str, Any]:
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def test_register_switch_and_add_worker_end_to_end(tmp_path: Path) -> None:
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

    worker = _payload(_invoke(config_path, "worker", "add", "worker-a"))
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

    no_active = _invoke(config_path, "worker", "add", "worker-a")
    assert no_active.exit_code == 2
    assert "No active Conductor server" in json.loads(no_active.output)["error"]["message"]
    assert config_path.read_text(encoding="utf-8") == before

    invalid_worker = _invoke(config_path, "worker", "add", "Bad Worker")
    assert invalid_worker.exit_code == 2
    assert "worker id" in json.loads(invalid_worker.output)["error"]["message"]
    assert config_path.read_text(encoding="utf-8") == before


@pytest.mark.parametrize(
    ("group", "active", "inactive"),
    [
        ((), {"register", "unregister", "status", "list", "doctor"}, {"start", "stop", "restart"}),
        (("worker",), {"add", "start", "stop", "restart"}, {"register"}),
    ],
)
def test_help_lists_active_commands_not_compatibility_stubs(
    group: tuple[str, ...], active: set[str], inactive: set[str]
) -> None:
    """The registered-worker CLI audit found inactive commands in command discovery."""
    result = runner.invoke(app, [*group, "--help"], env={"FORCE_COLOR": "1"})
    assert result.exit_code == 0, result.output
    plain_help = Text.from_ansi(result.stdout).plain
    commands = set(re.findall(r"(?m)^[ \t]*[|│] ([a-z][a-z-]*)[ \t]+", plain_help))
    assert active <= commands
    assert commands.isdisjoint(inactive)


def test_reserved_top_level_commands_fail_without_side_effects(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    before = config_path.read_text(encoding="utf-8")
    commands = (
        ("start",),
        ("start", "--instance", "worker-a"),
        ("stop",),
        ("restart",),
    )
    for args in commands:
        result = _invoke(config_path, *args)
        assert result.exit_code == 5, result.output
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "E_WORKER_RUNTIME"
        assert "not active yet" in payload["error"]["message"]
        assert "No credential or configuration was changed" in payload["error"]["message"]
        assert config_path.read_text(encoding="utf-8") == before


def test_retired_worker_register_does_not_touch_config(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    before = config_path.read_text(encoding="utf-8")
    result = _invoke(config_path, "worker", "register", "worker-a")
    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_VALIDATION"
    message = payload["error"]["message"]
    assert "use 'comex-worker worker add worker-a' for the local list" in message
    assert "retired" in message
    assert "use 'comex-worker register' for server enrollment" in message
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
    worker = _payload(_invoke(config_path, "worker", "add", "dev-worker-1"))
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
    duplicate_worker = _invoke(config_path, "worker", "add", "dev-worker-1")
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
