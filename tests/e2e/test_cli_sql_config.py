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


def test_sql_enable_flag_updates_resource_and_disables_probe(tmp_path: Path) -> None:
    config_path = _writable_project(tmp_path)
    disabled = _invoke(config_path, "sql", "--enable", "false")
    assert disabled.exit_code == 0, disabled.output
    payload = json.loads(disabled.output)["data"]
    assert payload["resource_id"] == "demo-sales"
    assert payload["enabled"] is False
    assert payload["resource"]["enabled"] is False
    assert payload["validated"] is True
    assert payload["live_workers_changed"] is False
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["resources"]["demo-sales"]["enabled"] is False
    validate = _invoke(config_path, "config", "validate")
    assert validate.exit_code == 0, validate.output
    probe = _invoke(config_path, "sql", "probe", "--resource-id", "demo-sales")
    assert probe.exit_code == 3, probe.output
    error = json.loads(probe.output)["error"]
    assert error["code"] == "E_AUTHORIZATION"
    assert "disabled" in error["message"].lower()
    task_payload = {
        "request_id": "req-disabled",
        "idempotency_key": "idem-disabled",
        "resource_id": "demo-sales",
        "template_id": "demo_sales_extract",
    }
    task_validate = _invoke(
        config_path,
        "task",
        "validate",
        "--task-type",
        "comex.sql.query",
        "--input",
        json.dumps(task_payload),
    )
    assert task_validate.exit_code == 3, task_validate.output
    task_error = json.loads(task_validate.output)["error"]
    assert task_error["code"] == "E_AUTHORIZATION"
    assert "not enabled" in task_error["message"].lower()

    enabled = _invoke(config_path, "sql", "--enable", "TRUE")
    assert enabled.exit_code == 0, enabled.output
    assert json.loads(enabled.output)["data"]["enabled"] is True
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["resources"]["demo-sales"]["enabled"] is True
    human = runner.invoke(app, ["sql", "--enable", "false"], env=env_for_config(config_path))
    assert human.exit_code == 0, human.output
    assert "enabled=false" in human.output


def test_sql_enable_rejects_invalid_boolean_without_writing(tmp_path: Path) -> None:
    config_path = _writable_project(tmp_path)
    before = config_path.read_text(encoding="utf-8")
    result = _invoke(config_path, "sql", "--enable", "maybe")
    assert result.exit_code == 2
    payload = json.loads(result.output)
    assert payload["error"]["code"] == "E_VALIDATION"
    assert "true or false" in payload["error"]["message"]
    assert config_path.read_text(encoding="utf-8") == before


def test_sql_config_creates_missing_resource_with_reference_only(
    tmp_path: Path, monkeypatch: Any
) -> None:
    secret_value = "very-secret-sql-password-value"
    monkeypatch.setenv("COMEX_SQL_PASSWORD", secret_value)
    config_path = _writable_project(tmp_path)
    created = _invoke(
        config_path,
        "sql",
        "config",
        "--resource-id",
        "sales-db",
        "--server",
        "sql.corp.example",
        "--port",
        "1433",
        "--database",
        "Reporting",
        "--authentication",
        "sql",
        "--username",
        "comex_worker_ro",
        "--password-ref",
        "env:COMEX_SQL_PASSWORD",
        "--enable",
        "true",
    )
    assert created.exit_code == 0, created.output
    assert secret_value not in created.output
    payload = json.loads(created.output)["data"]
    assert payload["resource_id"] == "sales-db"
    assert payload["created"] is True
    assert payload["enabled"] is True
    assert payload["validated"] is True
    assert payload["live_workers_changed"] is False
    assert payload["resource"]["password_ref"] == "env:COMEX_SQL_PASSWORD"
    assert "password" not in payload["resource"]
    text = config_path.read_text(encoding="utf-8")
    assert secret_value not in text
    saved = yaml.safe_load(text)
    resource = saved["resources"]["sales-db"]
    assert resource["password_ref"] == "env:COMEX_SQL_PASSWORD"
    assert resource["enabled"] is True
    assert resource["type"] == "mssql"
    assert "synthetic" not in resource
    validate = _invoke(config_path, "config", "validate")
    assert validate.exit_code == 0, validate.output
    human = runner.invoke(
        app,
        [
            "sql",
            "config",
            "--resource-id",
            "sales-db",
            "--password-ref",
            "env:COMEX_SQL_PASSWORD",
        ],
        env=env_for_config(config_path),
    )
    assert human.exit_code == 0, human.output
    assert secret_value not in human.output


def test_sql_config_updates_existing_connection_and_credentials(tmp_path: Path) -> None:
    config_path = _writable_project(tmp_path)
    created = _invoke(
        config_path,
        "sql",
        "config",
        "--resource-id",
        "sales-db",
        "--server",
        "sql.corp.example",
        "--database",
        "Reporting",
        "--authentication",
        "sql",
        "--username",
        "old_user",
        "--password-ref",
        "env:OLD_SQL_PASSWORD",
    )
    assert created.exit_code == 0, created.output
    updated = _invoke(
        config_path,
        "sql",
        "config",
        "--resource-id",
        "sales-db",
        "--server",
        "sql2.corp.example",
        "--port",
        "1434",
        "--username",
        "new_user",
        "--password-ref",
        "env:NEW_SQL_PASSWORD",
    )
    assert updated.exit_code == 0, updated.output
    assert json.loads(updated.output)["data"]["created"] is False
    resource = yaml.safe_load(config_path.read_text(encoding="utf-8"))["resources"]["sales-db"]
    assert resource["server"] == "sql2.corp.example"
    assert resource["port"] == 1434
    assert resource["database"] == "Reporting"
    assert resource["authentication"] == "sql"
    assert resource["username"] == "new_user"
    assert resource["password_ref"] == "env:NEW_SQL_PASSWORD"

    integrated = _invoke(
        config_path,
        "sql",
        "config",
        "--resource-id",
        "sales-db",
        "--authentication",
        "integrated",
    )
    assert integrated.exit_code == 0, integrated.output
    resource = yaml.safe_load(config_path.read_text(encoding="utf-8"))["resources"]["sales-db"]
    assert resource["authentication"] == "integrated"
    assert "password_ref" not in resource
    assert "username" not in resource


def test_sql_config_rejects_incomplete_or_invalid_values_without_writing(
    tmp_path: Path,
) -> None:
    config_path = _writable_project(tmp_path)
    before = config_path.read_text(encoding="utf-8")
    missing = _invoke(
        config_path,
        "sql",
        "config",
        "--resource-id",
        "new-sql",
        "--server",
        "sql.corp.example",
    )
    assert missing.exit_code == 2
    error = json.loads(missing.output)["error"]
    assert error["code"] == "E_VALIDATION"
    assert "--database" in error["message"]
    assert config_path.read_text(encoding="utf-8") == before

    bad_auth = _invoke(
        config_path,
        "sql",
        "config",
        "--resource-id",
        "new-sql",
        "--server",
        "sql.corp.example",
        "--database",
        "Reporting",
        "--authentication",
        "kerberos",
    )
    assert bad_auth.exit_code == 2
    assert json.loads(bad_auth.output)["error"]["code"] == "E_VALIDATION"
    assert config_path.read_text(encoding="utf-8") == before

    raw_secret = "super-secret-raw-password"
    invalid = _invoke(
        config_path,
        "sql",
        "config",
        "--resource-id",
        "new-sql",
        "--server",
        "sql.corp.example",
        "--database",
        "Reporting",
        "--authentication",
        "sql",
        "--username",
        "u",
        "--password-ref",
        raw_secret,
    )
    assert invalid.exit_code == 2
    payload = json.loads(invalid.output)
    assert payload["error"]["code"] == "E_CONFIG"
    assert "password_ref" in payload["error"]["message"]
    assert raw_secret not in invalid.output
    assert config_path.read_text(encoding="utf-8") == before


def test_sql_enable_requires_resource_id_when_multiple_resources(tmp_path: Path) -> None:
    config_path = _writable_project(tmp_path)
    for resource_id in ("sales-db", "sales-db-2"):
        created = _invoke(
            config_path,
            "sql",
            "config",
            "--resource-id",
            resource_id,
            "--server",
            "sql.corp.example",
            "--database",
            "Reporting",
        )
        assert created.exit_code == 0, created.output
    before = config_path.read_text(encoding="utf-8")
    ambiguous = _invoke(config_path, "sql", "--enable", "false")
    assert ambiguous.exit_code == 2
    error = json.loads(ambiguous.output)["error"]
    assert error["code"] == "E_VALIDATION"
    assert "--resource-id" in error["message"]
    assert config_path.read_text(encoding="utf-8") == before

    targeted = _invoke(config_path, "sql", "--enable", "false", "--resource-id", "sales-db")
    assert targeted.exit_code == 0, targeted.output
    saved = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert saved["resources"]["sales-db"]["enabled"] is False
    assert saved["resources"]["demo-sales"].get("enabled", True) is True
