from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.core.config import load_config
from tests.helpers import env_for_cli, write_installed_plugins, write_project

pytestmark = pytest.mark.usefixtures("no_supervisor")
runner = CliRunner()


def _invoke(
    config_path: Path | None,
    *args: str,
    json_output: bool = True,
    home: Path | None = None,
) -> Any:
    command: list[str] = []
    if json_output:
        command.append("--json")
    command.extend(args)
    env = env_for_cli()
    resolved_home = home or (config_path.parent.parent if config_path is not None else None)
    if resolved_home is not None:
        env["HOME"] = str(resolved_home)
        env["USERPROFILE"] = str(resolved_home)
    return runner.invoke(app, command, env=env)


def _json_output(result: Any) -> dict[str, Any]:
    try:
        payload = json.loads(result.output)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"Not JSON (exit={result.exit_code}): {result.output!r} exc={result.exception!r}"
        ) from exc
    return payload


def test_version_json_and_human() -> None:
    result = _invoke(None, "version")
    assert result.exit_code == 0
    payload = _json_output(result)
    assert payload["ok"] is True
    assert payload["data"]["name"] == "comex-worker"
    assert payload["data"]["version"] == "0.6.2"
    assert payload["data"]["contract_version"] == "1.0.0"
    assert payload["data"]["supported_worker_versions"] == {
        "minimum": "0.2.0",
        "maximum": None,
    }
    human = _invoke(None, "version", json_output=False)
    assert human.exit_code == 0
    assert "comex-worker 0.6.2 (contract 1.0.0" in human.output


def test_init_scaffold_and_config_validate(tmp_path: Path) -> None:
    result = _invoke(None, "init", home=tmp_path)
    assert result.exit_code == 0, result.output
    payload = _json_output(result)
    config_path = Path(payload["data"]["config"])
    assert config_path.is_file()
    assert config_path == tmp_path / ".comex" / "config.yaml"
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert raw["conductor"]["base_url"] == "https://worker.hecvncomex.com/api"
    capacity = {"max_workers": 8, "max_concurrent_tasks": 32, "max_sql_connections": 32}
    assert {key: raw["supervisor"][key] for key in capacity} == capacity
    text = config_path.read_text(encoding="utf-8")
    assert text.startswith(
        "# ComEx-Worker scaffold. Resources, templates and secrets are managed through Worker Management.\n"
    )
    assert "password" not in text.lower()
    assert raw["worker_management"] == {
        "base_url": "https://worker.hecvncomex.com/api/worker/v1",
        "ca_bundle": None,
        "allow_cert": False,
        "client_cert": None,
        "client_key": None,
        "proxy": None,
        "trust_env": True,
    }
    assert list(raw["worker_management"]) == [
        "base_url",
        "ca_bundle",
        "allow_cert",
        "client_cert",
        "client_key",
        "proxy",
        "trust_env",
    ]
    assert list(raw).index("conductor") < list(raw).index("worker_management")
    loaded = load_config(config_path)
    effective = loaded.resolved_worker_management()
    assert effective.base_url == "https://worker.hecvncomex.com/api/worker/v1"
    assert effective.ca_bundle is None
    assert effective.allow_cert is False
    assert effective.client_cert is None
    assert effective.client_key is None
    assert effective.proxy is None
    assert effective.trust_env is True
    assert not (tmp_path / ".comex" / "queries" / "demo_sales_extract.yaml").exists()
    assert "workers" not in raw
    for legacy in (
        "comex.sql.query",
        "comex.sql.extract",
        "comex.sql.healthcheck",
        "comex.data.transform",
        "comex.data.export",
        "comex.worker.healthcheck",
    ):
        assert legacy not in config_path.read_text(encoding="utf-8")
    assert "resources" not in raw
    assert "sql_policies" not in raw
    assert raw["host"]["template_source"] == "worker_management"
    assert (tmp_path / ".comex" / "state" / "host.json").is_file()
    validate = _invoke(config_path, "config", "validate")
    assert validate.exit_code == 0, validate.output
    validated = _json_output(validate)
    assert validated["data"]["valid"] is True
    assert validated["data"]["templates"] == []
    assert payload["data"]["next_steps"] == [
        "Run: comex-worker register --name <worker name>, then install a plugin: "
        "comex-worker plugin install <repo-or-plugin-id>",
        "Run: comex-worker config validate",
        "Run: comex-worker doctor --offline",
    ]
    env_example = tmp_path / ".comex" / ".env.example"
    assert env_example.is_file()
    assert env_example.read_text(encoding="utf-8") == (
        "HTTP_PROXY=\nHTTPS_PROXY=\nNO_PROXY=127.0.0.1,localhost\nSSL_CERT_FILE=\n"
    )
    # Refusing to overwrite without --force is a stable conflict exit code.
    again = _invoke(None, "init", home=tmp_path)
    assert again.exit_code == 5
    assert _json_output(again)["error"]["code"] == "E_CONFLICT"
    forced = _invoke(None, "init", "--force", home=tmp_path)
    assert forced.exit_code == 0


def test_config_validate_accepts_plugin_task_type(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = ["hello_work"]

    config_path = write_project(tmp_path, mutate=mutate)
    write_installed_plugins(tmp_path / "state", {"cw.plugin.helloworld": ["hello_work"]})
    result = _invoke(config_path, "config", "validate")
    assert result.exit_code == 0, result.output

    def unserve(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = ["missed_plugin_task"]

    unserved_path = write_project(tmp_path / "unserved", mutate=unserve)
    rejected = _invoke(unserved_path, "config", "validate")
    assert rejected.exit_code == 2, rejected.output
    assert _json_output(rejected)["error"]["code"] == "E_CONFIG"
    assert "not served by any installed plugin" in rejected.output


def test_init_scaffold_uses_current_user_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("comex_worker.core.scaffold.getpass.getuser", lambda: "Alice Admin")
    result = _invoke(None, "init", home=tmp_path)
    assert result.exit_code == 0, result.output
    config_path = Path(_json_output(result)["data"]["config"])
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert "workers" not in raw
    assert raw["conductor"]["auth_mode"] == "api_key"
    assert "username" not in raw["conductor"]


def test_config_show_never_resolves_or_leaks_secrets(
    dev_project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "super-secret-resolved-password"
    monkeypatch.setenv("COMEX_WORKER_PASSWORD", secret)
    result = _invoke(dev_project.config_path, "config", "show")
    assert result.exit_code == 0
    assert "env:COMEX_WORKER_PASSWORD" in result.output
    assert secret not in result.output
    payload = _json_output(result)
    assert payload["data"]["conductor"]["password_ref"] == "env:COMEX_WORKER_PASSWORD"
    assert "password" not in payload["data"]["conductor"]
    human = _invoke(dev_project.config_path, "config", "show", json_output=False)
    assert human.exit_code == 0
    assert secret not in human.output
    assert "password_ref: env:COMEX_WORKER_PASSWORD" in human.output


def test_config_validate_errors_and_check_files(tmp_path: Path) -> None:
    result = _invoke(tmp_path / "missing.yaml", "config", "validate")
    assert result.exit_code == 2
    assert _json_output(result)["error"]["code"] == "E_CONFIG"
    path = write_project(tmp_path, mutate=lambda raw: raw["conductor"].__setitem__("verify", False))
    result = _invoke(path, "config", "validate")
    assert result.exit_code == 2
    assert "verify" in _json_output(result)["error"]["message"]


def test_sql_validate_template_and_restricted(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    valid = _invoke(path, "sql", "validate", "--template-id", "demo_sales_extract")
    assert valid.exit_code == 0, valid.output
    payload = _json_output(valid)["data"]
    assert payload["valid"] is True
    assert payload["mode"] == "template"
    assert payload["tables"] == ["dbo.demo_sales"]
    restricted_off = _invoke(
        path,
        "sql",
        "validate",
        "--resource-id",
        "demo-sales",
        "--sql",
        "SELECT sale_id FROM dbo.demo_sales",
    )
    assert restricted_off.exit_code == 3
    assert _json_output(restricted_off)["error"]["code"] == "E_SQL_POLICY"

    path2 = write_project(
        tmp_path / "restricted",
        mutate=lambda raw: raw["sql_policies"]["demo-read"].__setitem__(
            "allow_restricted_sql", True
        ),
    )
    valid_sql = _invoke(
        path2,
        "sql",
        "validate",
        "--resource-id",
        "demo-sales",
        "--sql",
        "SELECT sale_id FROM dbo.demo_sales",
    )
    assert valid_sql.exit_code == 0, valid_sql.output
    assert _json_output(valid_sql)["data"]["mode"] == "restricted"
    bad_sql = _invoke(
        path2,
        "sql",
        "validate",
        "--resource-id",
        "demo-sales",
        "--sql",
        "DELETE FROM dbo.demo_sales",
    )
    assert bad_sql.exit_code == 3
    assert _json_output(bad_sql)["error"]["code"] == "E_SQL_POLICY"
    injected = _invoke(
        path2,
        "sql",
        "validate",
        "--resource-id",
        "demo-sales",
        "--sql",
        "SELECT sale_id FROM dbo.demo_sales; DROP TABLE dbo.demo_sales",
    )
    assert injected.exit_code == 3


def test_task_validate_and_benchmark(dev_project: Any) -> None:
    raw = yaml.safe_load(dev_project.config_path.read_text(encoding="utf-8"))
    raw["workers"][0]["task_types"] = ["plugin.extract"]
    dev_project.config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    write_installed_plugins(dev_project.root / "state", {"cw.plugin.extract": ["plugin.extract"]})
    payload = {
        "request_id": "req-cli",
        "idempotency_key": "idem-cli",
        "resource_id": "demo-sales",
        "template_id": "demo_sales_extract",
        "destination_id": "local-artifacts",
        "output_format": "parquet",
        "compression": "zstd",
    }
    result = _invoke(
        dev_project.config_path,
        "task",
        "validate",
        "--task-type",
        "plugin.extract",
        "--input",
        json.dumps(payload),
    )
    assert result.exit_code == 0, result.output
    data = _json_output(result)["data"]
    assert data["valid"] is True
    assert data["mode"] == "plugin"
    assert data["plugin_id"] == "cw.plugin.extract"
    assert data["worker_id"] == "dev-worker-1"
    invalid = _invoke(
        dev_project.config_path,
        "task",
        "validate",
        "--task-type",
        "plugin.extract",
        "--input",
        "not-json",
    )
    assert invalid.exit_code == 2
    assert _json_output(invalid)["error"]["code"] == "E_VALIDATION"
    uninstalled = _invoke(
        dev_project.config_path,
        "task",
        "validate",
        "--task-type",
        "plugin.missing",
        "--input",
        json.dumps(payload),
    )
    assert uninstalled.exit_code == 2
    assert _json_output(uninstalled)["error"]["code"] == "E_VALIDATION"
    benchmark = _invoke(
        None, "benchmark", "--profile", "small-query", "--rows", "100", "--batch-rows", "50"
    )
    assert benchmark.exit_code == 0, benchmark.output
    result_data = _json_output(benchmark)["data"]
    assert result_data["profiles"][0]["profile"] == "small-query"
    assert result_data["profiles"][0]["rows_processed"] == 100


def test_host_worker_metrics_and_inspect_without_supervisor(dev_project: Any) -> None:
    status = _invoke(dev_project.config_path, "host", "status")
    assert status.exit_code == 0
    data = _json_output(status)["data"]
    assert data["healthy"] is False
    assert data["supervisor"]["running"] is False
    checked = _invoke(dev_project.config_path, "host", "status", "--check")
    assert checked.exit_code == 5
    assert _json_output(checked)["data"]["healthy"] is False
    workers = _invoke(dev_project.config_path, "worker", "list")
    assert workers.exit_code == 0
    assert _json_output(workers)["data"]["workers"][0]["status"] == "STOPPED"
    human = _invoke(dev_project.config_path, "host", "status", json_output=False)
    assert human.exit_code == 0
    assert "Host" in human.output
    metrics = _invoke(dev_project.config_path, "metrics")
    assert metrics.exit_code == 0
    assert _json_output(metrics)["data"]["workers"]["running"] == 0
    inspect = _invoke(dev_project.config_path, "host", "inspect")
    assert inspect.exit_code == 0, inspect.output
    inspected = _json_output(inspect)["data"]
    assert inspected["config"]["host"]["id"] == dev_project.config.host.id
    assert "recent_executions" in inspected and "metrics" in inspected
    worker_inspect = _invoke(dev_project.config_path, "worker", "inspect", "dev-worker-1")
    assert worker_inspect.exit_code == 0
    assert _json_output(worker_inspect)["data"]["worker"]["worker_id"] == "dev-worker-1"
    missing = _invoke(dev_project.config_path, "worker", "inspect", "no-such-worker")
    assert missing.exit_code == 4


def test_metrics_prometheus_text_without_json(dev_project: Any) -> None:
    result = _invoke(dev_project.config_path, "metrics", json_output=False)
    assert result.exit_code == 0
    assert "# HELP comex_worker_running_workers" in result.output
    assert "comex_worker_running_workers 0" in result.output
    assert "comex_worker_pending_updates 0" in result.output


def test_logs_command_filters_and_json(dev_project: Any) -> None:
    log_file = dev_project.config.logging.file
    assert log_file is not None
    records = [
        {
            "timestamp": "2026-01-01T00:00:00Z",
            "level": "info",
            "event": "task.completed",
            "worker_id": "dev-worker-1",
            "request_id": "r1",
        },
        {
            "timestamp": "2026-01-01T00:00:01Z",
            "level": "error",
            "event": "task.failed",
            "worker_id": "dev-worker-1",
            "request_id": "r2",
            "error_code": "E_NETWORK",
        },
        {
            "timestamp": "2026-01-01T00:00:02Z",
            "level": "warning",
            "event": "supervisor.worker_crashed",
            "worker_id": None,
        },
    ]
    log_file.parent.mkdir(parents=True, exist_ok=True)
    log_file.write_text(
        "\n".join(json.dumps(record) for record in records) + "\nnot-json\n", encoding="utf-8"
    )
    worker_log = log_file.with_name(log_file.stem + "-dev-worker-1.log")
    worker_log.write_text(
        json.dumps(
            {
                "timestamp": "2026-01-01T00:00:03Z",
                "level": "info",
                "event": "worker.starting",
                "worker_id": "dev-worker-1",
            }
        )
        + "\n",
        encoding="utf-8",
    )
    result = _invoke(dev_project.config_path, "logs", "--lines", "10")
    assert result.exit_code == 0, result.output
    lines = _json_output(result)["data"]["lines"]
    assert len(lines) == 4
    assert [line["event"] for line in lines] == [
        "task.completed",
        "task.failed",
        "supervisor.worker_crashed",
        "worker.starting",
    ]
    filtered = _invoke(dev_project.config_path, "logs", "--level", "error", "--request-id", "r2")
    assert filtered.exit_code == 0
    assert len(_json_output(filtered)["data"]["lines"]) == 1
    worker_only = _invoke(dev_project.config_path, "logs", "--worker", "dev-worker-1")
    assert worker_only.exit_code == 0
    assert [line["event"] for line in _json_output(worker_only)["data"]["lines"]] == [
        "worker.starting"
    ]
    human = _invoke(dev_project.config_path, "logs", "--lines", "2", json_output=False)
    assert human.exit_code == 0
    assert "worker.starting" in human.output


def test_sql_probe_synthetic(dev_project: Any) -> None:
    result = _invoke(dev_project.config_path, "sql", "probe", "--resource-id", "demo-sales")
    assert result.exit_code == 0, result.output
    data = _json_output(result)["data"]
    assert data["sql_ok"] is True and data["probe"].startswith("read-only")
    missing = _invoke(dev_project.config_path, "sql", "probe", "--resource-id", "missing")
    assert missing.exit_code == 4


def test_service_install_dry_run_and_status(dev_project: Any) -> None:
    if sys.platform not in {"linux", "win32"}:
        pytest.skip("service integration not available")
    result = _invoke(dev_project.config_path, "service", "install", "--dry-run", "--no-start")
    assert result.exit_code == 0, result.output
    data = _json_output(result)["data"]
    assert data["dry_run"] is True
    if sys.platform == "linux":
        assert "ExecStart=" in data["unit_content"]
        assert "[Service]" in data["unit_content"]
        assert "NoNewPrivileges=true" in data["unit_content"]
    uninstall = _invoke(dev_project.config_path, "service", "uninstall", "--dry-run")
    assert uninstall.exit_code == 0
    status = _invoke(None, "service", "status")
    assert status.exit_code == 0
    assert _json_output(status)["data"]["platform"] == "linux" if sys.platform == "linux" else True


def test_doctor_offline_and_error_envelope(dev_project: Any) -> None:
    result = _invoke(dev_project.config_path, "doctor", "--offline")
    assert result.exit_code == 0, result.output
    data = _json_output(result)["data"]
    assert data["healthy"] is True
    assert all(check["status"] in {"pass", "skip"} for check in data["checks"])
    assert any(check["name"] == "network" and check["status"] == "skip" for check in data["checks"])
    human = _invoke(dev_project.config_path, "doctor", "--offline", json_output=False)
    assert human.exit_code == 0
    assert "healthy=True" in human.output


def test_doctor_flags_identity_mismatch(tmp_path: Path) -> None:
    path = write_project(
        tmp_path,
        mutate=lambda raw: raw["host"].__setitem__("service_account", "some-other-account"),
    )
    result = _invoke(path, "doctor", "--offline")
    assert result.exit_code == 1
    data = _json_output(result)["data"]
    assert data["healthy"] is False
    identity = next(check for check in data["checks"] if check["name"] == "service_account")
    assert identity["status"] == "fail"
    assert "some-other-account" in identity["detail"]


def test_doctor_reports_unserved_configured_task_type(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = ["missing.plugin_task"]

    config_path = write_project(tmp_path, mutate=mutate)
    result = _invoke(config_path, "doctor", "--offline")
    assert result.exit_code == 1, result.output
    data = _json_output(result)["data"]
    checks = {check["name"]: check for check in data["checks"]}
    assert checks["task_types"]["status"] == "fail"
    assert "missing.plugin_task" in checks["task_types"]["detail"]
