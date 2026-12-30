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
UPDATE_TASK = "comex.sql.update"
UPSERT_TASK = "comex.sql.upsert"
DELETE_TASK = "comex.sql.delete"
HEALTH_TASK = "comex.sql.healthcheck"
_MUTATION_ENTRY = (
    "async def _mutation(operation, request_id, correlation_id, idempotency_key, "
    "requester, resource_id, table, key, values, limits):\n"
    "    del idempotency_key, requester\n"
    "    runtime = get_runtime()\n"
    "    result = await runtime.sql.mutate(\n"
    "        operation=operation,\n"
    "        resource_id=resource_id,\n"
    "        table=table,\n"
    "        key=key,\n"
    "        values=values,\n"
    "        limits=limits,\n"
    "    )\n"
    "    return runtime.result.report(\n"
    "        {\n"
    "            'request_id': request_id,\n"
    "            'correlation_id': correlation_id or runtime.context.correlation_id,\n"
    "            'resource_id': result['resource_id'],\n"
    "            'operation': result['operation'],\n"
    "            'table': result['table'],\n"
    "            'affected_rows': result['affected_rows'],\n"
    "            'duration_ms': result['duration_ms'],\n"
    "        }\n"
    "    )\n\n"
)
_SQL_ENTRY_SOURCE = (
    "from conductor.client.worker.worker_task import worker_task\n"
    "from comex_worker.plugin_api import get_runtime\n\n"
    + _MUTATION_ENTRY
    + '@worker_task(task_definition_name="comex.sql.update", register_task_def=True)\n'
    "async def sql_update(\n"
    "    request_id: str,\n"
    "    correlation_id: str | None = None,\n"
    "    idempotency_key: str | None = None,\n"
    "    requester: str | None = None,\n"
    "    resource_id: str = '',\n"
    "    table: str = '',\n"
    "    key: dict | None = None,\n"
    "    values: dict | None = None,\n"
    "    limits: dict | None = None,\n"
    ") -> dict:\n"
    "    return await _mutation('update', request_id, correlation_id, idempotency_key, "
    "requester, resource_id, table, key, values, limits)\n\n"
    '@worker_task(task_definition_name="comex.sql.upsert", register_task_def=True)\n'
    "async def sql_upsert(\n"
    "    request_id: str,\n"
    "    correlation_id: str | None = None,\n"
    "    idempotency_key: str | None = None,\n"
    "    requester: str | None = None,\n"
    "    resource_id: str = '',\n"
    "    table: str = '',\n"
    "    key: dict | None = None,\n"
    "    values: dict | None = None,\n"
    "    limits: dict | None = None,\n"
    ") -> dict:\n"
    "    return await _mutation('upsert', request_id, correlation_id, idempotency_key, "
    "requester, resource_id, table, key, values, limits)\n\n"
    '@worker_task(task_definition_name="comex.sql.delete", register_task_def=True)\n'
    "async def sql_delete(\n"
    "    request_id: str,\n"
    "    correlation_id: str | None = None,\n"
    "    idempotency_key: str | None = None,\n"
    "    requester: str | None = None,\n"
    "    resource_id: str = '',\n"
    "    table: str = '',\n"
    "    key: dict | None = None,\n"
    "    limits: dict | None = None,\n"
    ") -> dict:\n"
    "    return await _mutation('delete', request_id, correlation_id, idempotency_key, "
    "requester, resource_id, table, key, None, limits)\n\n"
    '@worker_task(task_definition_name="comex.sql.healthcheck", register_task_def=True)\n'
    "async def sql_healthcheck(request_id: str, resource_id: str = '') -> dict:\n"
    "    runtime = get_runtime()\n"
    "    result = await runtime.sql.healthcheck(resource_id)\n"
    "    return runtime.result.report({'request_id': request_id, **result})\n"
)


def _plugin_files() -> dict[str, bytes]:
    manifest = {
        "id": PLUGIN_ID,
        "repo": f"ComEx-dev/{REPO_NAME}",
        "task_types": [UPDATE_TASK, UPSERT_TASK, DELETE_TASK, HEALTH_TASK],
        "entry_point": "tasks.py",
        "version": "0.1.0",
        "inputs": [
            "request_id: str",
            "resource_id: str",
            "table: str",
            "key: dict",
            "values: dict",
        ],
        "outputs": ["operation: str", "affected_rows: int", "sql_ok: bool"],
        "dependencies": ["conductor-python==2.1.0"],
    }
    return {
        "plugin.json": json.dumps(manifest, indent=2).encode(),
        "tasks.py": _SQL_ENTRY_SOURCE.encode(),
        "README.md": b"# CW.Plugin.Tasks\n",
    }


def _invoke_json(config_path: Path, *args: str) -> Any:
    return runner.invoke(app, ["--json", *args], env=env_for_config(config_path))


def test_mutation_and_healthcheck_plugin_validate_and_supervisor_dispatch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = [
            task
            for task in raw["workers"][0]["task_types"]
            if task not in {UPDATE_TASK, UPSERT_TASK, DELETE_TASK, HEALTH_TASK}
        ]
        raw["supervisor"]["control_enabled"] = False
        raw["sql_policies"]["demo-read"].update(
            {"allow_updates": True, "allow_upserts": True, "allow_deletes": True}
        )

    with (
        FakeConductor(api_key=API_KEY) as conductor,
        _FakeGitHub(_plugin_files(), repo_name=REPO_NAME) as github,
    ):
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch, mutate=mutate)
        monkeypatch.setattr("comex_worker.plugins.install.GITHUB_API_URL", github.url)
        install = _invoke_json(config_path, "plugin", "install", PLUGIN_ID)
        assert install.exit_code == 0, install.output
        installed = load_config(config_path)
        for task_type in (UPDATE_TASK, UPSERT_TASK, DELETE_TASK, HEALTH_TASK):
            assert task_type in installed.worker("dev-worker-1").task_types
        validation_inputs = {
            UPDATE_TASK: {
                "request_id": "req-update-1",
                "resource_id": "demo-sales",
                "table": "dbo.demo_sales",
                "key": {"sale_id": 1},
                "values": {"territory": "north"},
            },
            UPSERT_TASK: {
                "request_id": "req-upsert-1",
                "resource_id": "demo-sales",
                "table": "dbo.demo_sales",
                "key": {"sale_id": 1},
                "values": {"territory": "north"},
            },
            DELETE_TASK: {
                "request_id": "req-delete-1",
                "resource_id": "demo-sales",
                "table": "dbo.demo_sales",
                "key": {"sale_id": 1},
            },
            HEALTH_TASK: {"request_id": "req-health-1", "resource_id": "demo-sales"},
        }
        for task_type, payload in validation_inputs.items():
            validate = _invoke_json(
                config_path,
                "task",
                "validate",
                "--task-type",
                task_type,
                "--input",
                json.dumps(payload),
                "--worker-id",
                "dev-worker-1",
            )
            assert validate.exit_code == 0, validate.output
            data = json.loads(validate.output)["data"]
            assert data["plugin_id"] == PLUGIN_ID
            assert data["task_type"] == task_type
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
                for operation, task_type, request_id, after in (
                    ("update", UPDATE_TASK, "req-update-1", {"territory": "north"}),
                    ("upsert", UPSERT_TASK, "req-upsert-1", {"territory": "south"}),
                ):
                    task = conductor.enqueue(
                        task_type,
                        {
                            "request_id": request_id,
                            "resource_id": "demo-sales",
                            "table": "dbo.demo_sales",
                            "key": {"sale_id": 7},
                            "values": after,
                            "limits": {"timeout_seconds": 20},
                        },
                        correlation_id=f"corr-{operation}-1",
                    )
                    result = conductor.wait_for_result(task["taskId"], timeout=20.0)
                    assert result["status"] == "COMPLETED"
                    output = result["outputData"]
                    assert output["request_id"] == request_id
                    assert output["correlation_id"] == f"corr-{operation}-1"
                    assert output["resource_id"] == "demo-sales"
                    assert output["operation"] == operation
                    assert output["table"] == "dbo.demo_sales"
                    assert output["affected_rows"] == 1
                    assert output["duration_ms"] >= 0.0

                delete_task = conductor.enqueue(
                    DELETE_TASK,
                    {
                        "request_id": "req-delete-1",
                        "resource_id": "demo-sales",
                        "table": "dbo.demo_sales",
                        "key": {"sale_id": 7},
                    },
                    correlation_id="corr-delete-1",
                )
                delete_result = conductor.wait_for_result(delete_task["taskId"], timeout=20.0)
                assert delete_result["status"] == "COMPLETED"
                delete_output = delete_result["outputData"]
                assert delete_output["operation"] == "delete"
                assert delete_output["affected_rows"] == 1
                assert delete_output["correlation_id"] == "corr-delete-1"

                health_task = conductor.enqueue(
                    HEALTH_TASK,
                    {"request_id": "req-health-1", "resource_id": "demo-sales"},
                )
                health_result = conductor.wait_for_result(health_task["taskId"], timeout=20.0)
                assert health_result["status"] == "COMPLETED"
                health_output = health_result["outputData"]
                assert health_output["request_id"] == "req-health-1"
                assert health_output["resource_id"] == "demo-sales"
                assert health_output["sql_ok"] is True
                assert health_output["latency_ms"] >= 0.0

                denied_table = conductor.enqueue(
                    UPDATE_TASK,
                    {
                        "request_id": "req-update-denied",
                        "resource_id": "demo-sales",
                        "table": "dbo.other",
                        "key": {"sale_id": 1},
                        "values": {"territory": "north"},
                    },
                )
                denied_table_result = conductor.wait_for_result(
                    denied_table["taskId"], timeout=20.0
                )
                assert denied_table_result["status"] == "FAILED"
                assert "Table is not authorized for mutation" in str(
                    denied_table_result.get("reasonForIncompletion", "")
                )

                denied_resource = conductor.enqueue(
                    HEALTH_TASK,
                    {"request_id": "req-health-denied", "resource_id": "other-resource"},
                )
                denied_resource_result = conductor.wait_for_result(
                    denied_resource["taskId"], timeout=20.0
                )
                assert denied_resource_result["status"] == "FAILED"
                assert "Resource is not authorized for this worker" in str(
                    denied_resource_result.get("reasonForIncompletion", "")
                )
            finally:
                await supervisor._stop_all_processes()

        asyncio.run(scenario())
