from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.core.config import load_config
from comex_worker.core.identity import load_or_create_host_identity
from comex_worker.registry.store import Registry
from comex_worker.supervisor.supervisor import Supervisor
from tests.fakes import FakeConductor
from tests.helpers import env_for_config, wait_until
from tests.unit.test_plugin_install import API_KEY, _api_key_config, _FakeGitHub

runner = CliRunner()
PLUGIN_ID = "cw.plugin.tasks"
REPO_NAME = "CW.Plugin.Tasks"
SQL_TASK = "comex.sql.query"
_SQL_ENTRY_SOURCE = (
    "from conductor.client.worker.worker_task import worker_task\n"
    "from comex_worker.plugin_api import get_runtime\n\n"
    '@worker_task(task_definition_name="comex.sql.query", register_task_def=True)\n'
    "async def sql_query(\n"
    "    request_id: str,\n"
    "    resource_id: str,\n"
    "    template_id: str | None = None,\n"
    "    template_version: int | None = None,\n"
    "    parameters: dict | None = None,\n"
    "    sql: str | None = None,\n"
    "    limits: dict | None = None,\n"
    "    correlation_id: str | None = None,\n"
    ") -> dict:\n"
    "    runtime = get_runtime()\n"
    "    result = await runtime.sql.query(\n"
    "        resource_id,\n"
    "        template_id=template_id,\n"
    "        template_version=template_version,\n"
    "        parameters=parameters,\n"
    "        sql=sql,\n"
    "        limits=limits,\n"
    "    )\n"
    "    return runtime.result.report(\n"
    "        {\n"
    '            "request_id": request_id,\n'
    '            "correlation_id": correlation_id or runtime.context.correlation_id,\n'
    '            "resource_id": result["resource_id"],\n'
    '            "mode": result["mode"],\n'
    '            "template_id": result["template_id"],\n'
    '            "template_version": result["template_version"],\n'
    '            "procedure": None,\n'
    '            "columns": result["columns"],\n'
    '            "rows": result["rows"],\n'
    '            "row_count": result["row_count"],\n'
    '            "duration_ms": result["duration_ms"],\n'
    "        }\n"
    "    )\n"
)


def _sql_plugin_files() -> dict[str, bytes]:
    manifest = {
        "id": PLUGIN_ID,
        "repo": f"ComEx-dev/{REPO_NAME}",
        "task_types": [SQL_TASK],
        "entry_point": "tasks.py",
        "version": "0.1.0",
        "inputs": [
            "request_id: str",
            "resource_id: str",
            "template_id: str | None",
            "template_version: int | None",
            "parameters: dict",
            "sql: str | None",
            "limits: dict",
            "correlation_id: str | None",
        ],
        "outputs": [
            "request_id: str",
            "correlation_id: str | None",
            "resource_id: str",
            "mode: str",
            "template_id: str | None",
            "template_version: int | None",
            "procedure: str | None",
            "columns: list[dict]",
            "rows: list[list]",
            "row_count: int",
            "duration_ms: float",
        ],
        "dependencies": ["conductor-python==2.1.0"],
    }
    return {
        "plugin.json": json.dumps(manifest, indent=2).encode(),
        "tasks.py": _SQL_ENTRY_SOURCE.encode(),
        "README.md": b"# CW.Plugin.Tasks\n",
    }


def _invoke_json(config_path: Path, *args: str) -> Any:
    return runner.invoke(app, ["--json", *args], env=env_for_config(config_path))


def test_sql_query_plugin_install_validate_and_supervisor_dispatch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = [
            task for task in raw["workers"][0]["task_types"] if task != SQL_TASK
        ]
        raw["supervisor"]["control_enabled"] = False

    with (
        FakeConductor(api_key=API_KEY) as conductor,
        _FakeGitHub(_sql_plugin_files(), repo_name=REPO_NAME) as github,
    ):
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch, mutate=mutate)
        monkeypatch.setattr("comex_worker.plugins.install.GITHUB_API_URL", github.url)
        install = _invoke_json(config_path, "plugin", "install", PLUGIN_ID)
        assert install.exit_code == 0, install.output
        assert conductor.task_defs[SQL_TASK]["name"] == SQL_TASK
        installed = load_config(config_path)
        assert SQL_TASK in installed.worker("dev-worker-1").task_types

        validate = _invoke_json(
            config_path,
            "task",
            "validate",
            "--task-type",
            SQL_TASK,
            "--input",
            json.dumps(
                {
                    "request_id": "req-sql-1",
                    "resource_id": "demo-sales",
                    "template_id": "demo_sales_extract",
                    "template_version": 1,
                }
            ),
            "--worker-id",
            "dev-worker-1",
        )
        assert validate.exit_code == 0, validate.output
        data = json.loads(validate.output)["data"]
        assert data["plugin_id"] == PLUGIN_ID
        assert data["task_type"] == SQL_TASK
        assert data["worker_id"] == "dev-worker-1"
        assert data["mode"] == "plugin"

        config = load_config(config_path)
        identity = load_or_create_host_identity(config.host.state_dir, configured_id=config.host.id)
        registry = Registry(config.host.state_dir / "registry.sqlite3")
        worker = config.worker("dev-worker-1")
        registry.ensure_worker(
            worker.id,
            worker_name=worker.name,
            host_id=identity.host_id,
            task_types=list(worker.task_types),
            concurrency=worker.concurrency,
        )
        supervisor = Supervisor(
            config,
            identity,
            config_path,
            registry=registry,
            credential_loader=lambda: None,
        )
        key = ("dev-worker-1", PLUGIN_ID)

        async def scenario() -> None:
            try:
                await supervisor._ensure_plugin_runners()
                await wait_until(lambda: key in supervisor._plugin_processes)
                task = conductor.enqueue(
                    SQL_TASK,
                    {
                        "request_id": "req-sql-1",
                        "resource_id": "demo-sales",
                        "template_id": "demo_sales_extract",
                        "template_version": 1,
                        "parameters": {"territory": None},
                        "limits": {"max_rows": 20},
                    },
                    correlation_id="corr-sql-1",
                )
                result = conductor.wait_for_result(task["taskId"], timeout=20.0)
                assert result["status"] == "COMPLETED"
                output = result["outputData"]
                assert output["request_id"] == "req-sql-1"
                assert output["correlation_id"] == "corr-sql-1"
                assert output["resource_id"] == "demo-sales"
                assert output["mode"] == "template"
                assert output["template_id"] == "demo_sales_extract"
                assert output["template_version"] == 1
                assert output["procedure"] is None
                assert [column["name"] for column in output["columns"]] == [
                    "sale_id",
                    "territory",
                    "amount",
                    "sold_at",
                ]
                assert output["row_count"] == 20
                assert len(output["rows"]) == 20
                assert output["duration_ms"] >= 0.0

                denied = conductor.enqueue(
                    SQL_TASK,
                    {
                        "request_id": "req-sql-2",
                        "resource_id": "demo-sales",
                        "sql": "SELECT sale_id FROM dbo.demo_sales",
                    },
                )
                denied_result = conductor.wait_for_result(denied["taskId"], timeout=20.0)
                assert denied_result["status"] == "FAILED"
                assert "Restricted read-only SQL mode is disabled" in str(
                    denied_result.get("reasonForIncompletion", "")
                )
            finally:
                await supervisor._stop_all_processes()

        asyncio.run(scenario())
