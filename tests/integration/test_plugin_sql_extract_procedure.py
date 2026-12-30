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
from comex_worker.tasks.sql_engine import artifact_id_for
from tests.fakes import FakeConductor
from tests.helpers import env_for_config, wait_until
from tests.unit.test_plugin_install import API_KEY, _api_key_config, _FakeGitHub

runner = CliRunner()
PLUGIN_ID = "cw.plugin.tasks"
REPO_NAME = "CW.Plugin.Tasks"
EXTRACT_TASK = "comex.sql.extract"
PROCEDURE_TASK = "comex.sql.procedure"
_SQL_ENTRY_SOURCE = (
    "from conductor.client.worker.worker_task import worker_task\n"
    "from comex_worker.plugin_api import get_runtime\n\n"
    '@worker_task(task_definition_name="comex.sql.extract", register_task_def=True)\n'
    "async def sql_extract(\n"
    "    request_id: str,\n"
    "    correlation_id: str | None = None,\n"
    "    idempotency_key: str | None = None,\n"
    "    requester: str | None = None,\n"
    "    resource_id: str = '',\n"
    "    template_id: str | None = None,\n"
    "    template_version: int | None = None,\n"
    "    parameters: dict | None = None,\n"
    "    sql: str | None = None,\n"
    "    output_format: str = 'parquet',\n"
    "    compression: str = 'none',\n"
    "    destination_id: str = '',\n"
    "    expires_in_seconds: int | None = None,\n"
    "    watermark: dict | None = None,\n"
    "    limits: dict | None = None,\n"
    ") -> dict:\n"
    "    runtime = get_runtime()\n"
    "    manifest = await runtime.sql.extract(\n"
    "        task_type='comex.sql.extract',\n"
    "        idempotency_key=runtime.context.idempotency_key,\n"
    "        request_id=request_id,\n"
    "        resource_id=resource_id,\n"
    "        destination_id=destination_id,\n"
    "        template_id=template_id,\n"
    "        template_version=template_version,\n"
    "        parameters=parameters,\n"
    "        sql=sql,\n"
    "        output_format=output_format,\n"
    "        compression=compression,\n"
    "        expires_in_seconds=expires_in_seconds,\n"
    "        watermark=watermark,\n"
    "        limits=limits,\n"
    "    )\n"
    "    return runtime.result.report(manifest)\n\n"
    '@worker_task(task_definition_name="comex.sql.procedure", register_task_def=True)\n'
    "async def sql_procedure(\n"
    "    request_id: str,\n"
    "    correlation_id: str | None = None,\n"
    "    idempotency_key: str | None = None,\n"
    "    requester: str | None = None,\n"
    "    resource_id: str = '',\n"
    "    procedure: str = '',\n"
    "    arguments: dict | None = None,\n"
    "    destination_id: str | None = None,\n"
    "    output_format: str = 'json',\n"
    "    compression: str = 'none',\n"
    "    expires_in_seconds: int | None = None,\n"
    "    limits: dict | None = None,\n"
    ") -> dict:\n"
    "    runtime = get_runtime()\n"
    "    result = await runtime.sql.procedure(\n"
    "        task_type='comex.sql.procedure',\n"
    "        idempotency_key=runtime.context.idempotency_key,\n"
    "        request_id=request_id,\n"
    "        resource_id=resource_id,\n"
    "        procedure=procedure,\n"
    "        arguments=arguments,\n"
    "        destination_id=destination_id,\n"
    "        output_format=output_format,\n"
    "        compression=compression,\n"
    "        expires_in_seconds=expires_in_seconds,\n"
    "        limits=limits,\n"
    "    )\n"
    "    if destination_id is not None:\n"
    "        return runtime.result.report(result)\n"
    "    return runtime.result.report(\n"
    "        {\n"
    "            'request_id': request_id,\n"
    "            'correlation_id': correlation_id or runtime.context.correlation_id,\n"
    "            'resource_id': result['resource_id'],\n"
    "            'mode': 'procedure',\n"
    "            'template_id': None,\n"
    "            'template_version': None,\n"
    "            'procedure': result['procedure'],\n"
    "            'columns': result['columns'],\n"
    "            'rows': result['rows'],\n"
    "            'row_count': result['row_count'],\n"
    "            'duration_ms': result['duration_ms'],\n"
    "        }\n"
    "    )\n"
)


def _plugin_files() -> dict[str, bytes]:
    manifest = {
        "id": PLUGIN_ID,
        "repo": f"ComEx-dev/{REPO_NAME}",
        "task_types": [EXTRACT_TASK, PROCEDURE_TASK],
        "entry_point": "tasks.py",
        "version": "0.1.0",
        "inputs": [
            "request_id: str",
            "resource_id: str",
            "destination_id: str | None",
            "procedure: str",
        ],
        "outputs": ["artifact_id: str", "request_id: str", "rows: list[list]"],
        "dependencies": ["conductor-python==2.1.0"],
    }
    return {
        "plugin.json": json.dumps(manifest, indent=2).encode(),
        "tasks.py": _SQL_ENTRY_SOURCE.encode(),
        "README.md": b"# CW.Plugin.Tasks\n",
    }


def _invoke_json(config_path: Path, *args: str) -> Any:
    return runner.invoke(app, ["--json", *args], env=env_for_config(config_path))


def test_sql_extract_and_procedure_plugin_validate_and_supervisor_dispatch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = [
            task
            for task in raw["workers"][0]["task_types"]
            if task not in {EXTRACT_TASK, PROCEDURE_TASK}
        ]
        raw["supervisor"]["control_enabled"] = False
        raw["sql_policies"]["demo-read"].update(
            {
                "allow_procedures": True,
                "allowed_procedures": [
                    {
                        "name": "dbo.demo_proc",
                        "parameters": [{"name": "id", "type": "integer"}],
                    }
                ],
            }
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
        assert EXTRACT_TASK in installed.worker("dev-worker-1").task_types
        assert PROCEDURE_TASK in installed.worker("dev-worker-1").task_types
        for task_type, payload in (
            (
                EXTRACT_TASK,
                {
                    "request_id": "req-ext-1",
                    "resource_id": "demo-sales",
                    "template_id": "demo_sales_extract",
                    "template_version": 1,
                    "destination_id": "local-artifacts",
                    "output_format": "jsonl",
                },
            ),
            (
                PROCEDURE_TASK,
                {
                    "request_id": "req-proc-1",
                    "resource_id": "demo-sales",
                    "procedure": "dbo.demo_proc",
                    "arguments": {"id": 1},
                },
            ),
        ):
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
                extract_task = conductor.enqueue(
                    EXTRACT_TASK,
                    {
                        "request_id": "req-ext-1",
                        "idempotency_key": "idem-ext-1",
                        "resource_id": "demo-sales",
                        "template_id": "demo_sales_extract",
                        "template_version": 1,
                        "parameters": {"territory": None},
                        "destination_id": "local-artifacts",
                        "output_format": "jsonl",
                        "compression": "gzip",
                        "expires_in_seconds": 3600,
                    },
                )
                extract_result = conductor.wait_for_result(extract_task["taskId"], timeout=20.0)
                assert extract_result["status"] == "COMPLETED"
                extract_output = extract_result["outputData"]
                assert extract_output["artifact_id"] == artifact_id_for(EXTRACT_TASK, "idem-ext-1")
                assert extract_output["destination_id"] == "local-artifacts"
                assert extract_output["format"] == "jsonl"
                assert extract_output["compression"] == "gzip"
                assert extract_output["row_count"] == 20
                assert extract_output["mode"] == "template"
                assert extract_output["template_id"] == "demo_sales_extract"
                assert extract_output["template_version"] == 1
                assert extract_output["request_id"] == "req-ext-1"
                assert extract_output["operation"] == "extract"
                extract_record = registry.get_artifact(extract_output["artifact_id"])
                assert extract_record is not None
                assert extract_record["manifest"]["artifact_id"] == extract_output["artifact_id"]

                inline_task = conductor.enqueue(
                    PROCEDURE_TASK,
                    {
                        "request_id": "req-proc-1",
                        "resource_id": "demo-sales",
                        "procedure": "dbo.demo_proc",
                        "arguments": {"id": 1},
                    },
                    correlation_id="corr-proc-1",
                )
                inline_result = conductor.wait_for_result(inline_task["taskId"], timeout=20.0)
                assert inline_result["status"] == "COMPLETED"
                inline_output = inline_result["outputData"]
                assert inline_output["request_id"] == "req-proc-1"
                assert inline_output["correlation_id"] == "corr-proc-1"
                assert inline_output["resource_id"] == "demo-sales"
                assert inline_output["mode"] == "procedure"
                assert inline_output["procedure"] == "dbo.demo_proc"
                assert inline_output["template_id"] is None
                assert inline_output["template_version"] is None
                assert inline_output["row_count"] == 20
                assert inline_output["duration_ms"] >= 0.0
                assert [column["name"] for column in inline_output["columns"]] == [
                    "sale_id",
                    "territory",
                    "amount",
                    "sold_at",
                ]

                artifact_task = conductor.enqueue(
                    PROCEDURE_TASK,
                    {
                        "request_id": "req-proc-2",
                        "idempotency_key": "idem-proc-2",
                        "resource_id": "demo-sales",
                        "procedure": "dbo.demo_proc",
                        "arguments": {"id": 2},
                        "destination_id": "local-artifacts",
                        "output_format": "jsonl",
                        "compression": "none",
                    },
                )
                artifact_result = conductor.wait_for_result(artifact_task["taskId"], timeout=20.0)
                assert artifact_result["status"] == "COMPLETED"
                artifact_output = artifact_result["outputData"]
                assert artifact_output["artifact_id"] == artifact_id_for(
                    PROCEDURE_TASK, "idem-proc-2"
                )
                assert artifact_output["mode"] == "procedure"
                assert artifact_output["procedure"] == "dbo.demo_proc"
                assert artifact_output["template_id"] is None
                assert artifact_output["template_version"] is None
                assert artifact_output["request_id"] == "req-proc-2"
                assert artifact_output["row_count"] == 20
                assert artifact_output["operation"] == "extract"
                artifact_record = registry.get_artifact(artifact_output["artifact_id"])
                assert artifact_record is not None
                assert artifact_record["manifest"]["procedure"] == "dbo.demo_proc"

                denied_task = conductor.enqueue(
                    PROCEDURE_TASK,
                    {
                        "request_id": "req-proc-3",
                        "resource_id": "demo-sales",
                        "procedure": "dbo.other_proc",
                    },
                )
                denied_result = conductor.wait_for_result(denied_task["taskId"], timeout=20.0)
                assert denied_result["status"] == "FAILED"
                assert "Stored procedure is not authorized" in str(
                    denied_result.get("reasonForIncompletion", "")
                )
            finally:
                await supervisor._stop_all_processes()

        asyncio.run(scenario())
