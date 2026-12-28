from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import yaml
from typer.testing import CliRunner

from comex_worker.cli.app import app
from tests.helpers import env_for_config, write_project

runner = CliRunner()


def _invoke(config_path: Path, *args: str, **kwargs: Any) -> Any:
    return runner.invoke(app, ["--json", *args], env=env_for_config(config_path), **kwargs)


def _writable_project(tmp_path: Path) -> Path:
    def mutate(raw: dict[str, Any]) -> None:
        raw["supervisor"]["max_workers"] = 4
        raw["supervisor"]["max_concurrent_tasks"] = 8
        raw["supervisor"]["max_sql_connections"] = 8

    return write_project(tmp_path, mutate=mutate)


def test_update_worker_add_with_flags_writes_contract_entry(tmp_path: Path) -> None:
    config_path = _writable_project(tmp_path)
    result = _invoke(
        config_path,
        "update",
        "worker",
        "add",
        "--id",
        "worker-b",
        "--name",
        "Second Worker",
        "--task",
        "comex.worker.healthcheck,comex.sql.healthcheck",
        "--resource",
        "demo-sales",
        "--policy",
        "demo-sales=demo-read",
        "--concurrency",
        "1",
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    entry = payload["data"]["worker"]
    assert list(entry) == [
        "id",
        "name",
        "task_types",
        "concurrency",
        "poll_interval_ms",
        "max_poll_interval_ms",
        "resources",
        "policies",
    ]
    assert entry["id"] == "worker-b"
    assert entry["task_types"] == ["comex.worker.healthcheck", "comex.sql.healthcheck"]
    assert entry["resources"] == ["demo-sales"]
    assert entry["policies"] == {"demo-sales": "demo-read"}
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["workers"][-1] == entry
    validate = _invoke(config_path, "config", "validate")
    assert validate.exit_code == 0, validate.output


def test_update_worker_add_missing_required_fields_does_not_write(tmp_path: Path) -> None:
    config_path = _writable_project(tmp_path)
    before = config_path.read_text(encoding="utf-8")
    result = _invoke(
        config_path,
        "update",
        "worker",
        "add",
        "--id",
        "worker-c",
        "--task",
        "comex.worker.healthcheck",
    )
    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "E_VALIDATION"
    assert "--resource" in payload["error"]["message"]
    assert "--policy" in payload["error"]["message"]
    assert config_path.read_text(encoding="utf-8") == before


def test_update_worker_add_rejects_invalid_and_duplicate_without_write(tmp_path: Path) -> None:
    config_path = _writable_project(tmp_path)
    before = config_path.read_text(encoding="utf-8")
    duplicate = _invoke(
        config_path,
        "update",
        "worker",
        "add",
        "--id",
        "dev-worker-1",
        "--task",
        "comex.worker.healthcheck",
        "--resource",
        "demo-sales",
        "--policy",
        "demo-sales=demo-read",
    )
    assert duplicate.exit_code == 5
    assert json.loads(duplicate.output)["error"]["code"] == "E_CONFLICT"
    assert config_path.read_text(encoding="utf-8") == before

    invalid = _invoke(
        config_path,
        "update",
        "worker",
        "add",
        "--id",
        "worker-d",
        "--name",
        "Invalid Worker",
        "--task",
        "comex.unknown.task",
        "--resource",
        "demo-sales",
        "--policy",
        "demo-sales=demo-read",
    )
    assert invalid.exit_code == 2
    assert "unknown task type" in json.loads(invalid.output)["error"]["message"]
    assert config_path.read_text(encoding="utf-8") == before


def test_update_worker_add_interactive_prompts_each_field(tmp_path: Path) -> None:
    config_path = _writable_project(tmp_path)
    prompts = (
        "\n".join(
            [
                "worker-int",
                "Interactive Worker",
                "comex.worker.healthcheck",
                "",
                "1",
                "1000",
                "10000",
                "demo-sales",
                "demo-sales=demo-read",
            ]
        )
        + "\n"
    )
    result = _invoke(config_path, "update", "worker", "add", "--interactive", input=prompts)
    assert result.exit_code == 0, result.output
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    entry = saved["workers"][-1]
    assert entry["id"] == "worker-int"
    assert entry["name"] == "Interactive Worker"
    assert entry["task_types"] == ["comex.worker.healthcheck"]
    assert entry["resources"] == ["demo-sales"]
    assert entry["policies"] == {"demo-sales": "demo-read"}


def test_worker_add_flags_and_legacy_positional_paths_both_work(tmp_path: Path) -> None:
    config_path = _writable_project(tmp_path)
    legacy = _invoke(config_path, "worker", "add", "server-worker")
    assert legacy.exit_code == 2  # no active server registered; legacy behavior preserved
    entry = _invoke(
        config_path,
        "worker",
        "add",
        "--id",
        "worker-flag",
        "--task",
        "comex.worker.healthcheck",
        "--resource",
        "demo-sales",
        "--policy",
        "demo-sales=demo-read",
    )
    assert entry.exit_code == 0, entry.output
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["workers"][-1]["id"] == "worker-flag"
