from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.connectors.base import QueryBatch
from comex_worker.core.config import load_config
from comex_worker.core.identity import load_or_create_host_identity
from comex_worker.processing.models import ColumnMeta
from comex_worker.registry.store import Registry
from comex_worker.security.secrets import SecretResolver
from comex_worker.storage.manager import StorageManager
from comex_worker.supervisor.supervisor import Supervisor
from comex_worker.tasks.sql_engine import (
    EffectiveLimits,
    artifact_id_for,
    write_artifact_from_batches,
)
from tests.fakes import FakeConductor
from tests.helpers import env_for_config, wait_until
from tests.unit.test_plugin_install import API_KEY, _api_key_config, _FakeGitHub

runner = CliRunner()
PLUGIN_ID = "cw.plugin.tasks"
REPO_NAME = "CW.Plugin.Tasks"
TRANSFORM_TASK = "comex.data.transform"
EXPORT_TASK = "comex.data.export"
SOURCE_ID = "art_source"
_ENTRY_SOURCE = (
    "from conductor.client.worker.worker_task import worker_task\n"
    "from comex_worker.plugin_api import get_runtime\n\n"
    '@worker_task(task_definition_name="comex.data.transform", register_task_def=True)\n'
    "async def data_transform(\n"
    "    request_id: str,\n"
    "    correlation_id: str | None = None,\n"
    "    idempotency_key: str | None = None,\n"
    "    requester: str | None = None,\n"
    "    artifact_id: str = '',\n"
    "    operations: object = None,\n"
    "    output_format: str | None = None,\n"
    "    compression: str | None = None,\n"
    "    destination_id: str | None = None,\n"
    "    expires_in_seconds: int | None = None,\n"
    "    limits: dict | None = None,\n"
    ") -> dict:\n"
    "    runtime = get_runtime()\n"
    "    manifest = await runtime.artifacts.transform(\n"
    "        task_type='comex.data.transform',\n"
    "        idempotency_key=runtime.context.idempotency_key,\n"
    "        request_id=request_id,\n"
    "        artifact_id=artifact_id,\n"
    "        operations=operations,\n"
    "        output_format=output_format,\n"
    "        compression=compression,\n"
    "        destination_id=destination_id,\n"
    "        expires_in_seconds=expires_in_seconds,\n"
    "        limits=limits,\n"
    "    )\n"
    "    return runtime.result.report(manifest)\n\n"
    '@worker_task(task_definition_name="comex.data.export", register_task_def=True)\n'
    "async def data_export(\n"
    "    request_id: str,\n"
    "    correlation_id: str | None = None,\n"
    "    idempotency_key: str | None = None,\n"
    "    requester: str | None = None,\n"
    "    artifact_id: str = '',\n"
    "    destination_id: str = '',\n"
    "    output_format: str | None = None,\n"
    "    compression: str | None = None,\n"
    "    expires_in_seconds: int | None = None,\n"
    "    limits: dict | None = None,\n"
    ") -> dict:\n"
    "    runtime = get_runtime()\n"
    "    manifest = await runtime.artifacts.export(\n"
    "        task_type='comex.data.export',\n"
    "        idempotency_key=runtime.context.idempotency_key,\n"
    "        request_id=request_id,\n"
    "        artifact_id=artifact_id,\n"
    "        destination_id=destination_id,\n"
    "        output_format=output_format,\n"
    "        compression=compression,\n"
    "        expires_in_seconds=expires_in_seconds,\n"
    "        limits=limits,\n"
    "    )\n"
    "    return runtime.result.report(manifest)\n"
)


def _plugin_files() -> dict[str, bytes]:
    manifest = {
        "id": PLUGIN_ID,
        "repo": f"ComEx-dev/{REPO_NAME}",
        "task_types": [TRANSFORM_TASK, EXPORT_TASK],
        "entry_point": "tasks.py",
        "version": "0.1.0",
        "inputs": ["request_id: str", "artifact_id: str", "operations: list[dict]"],
        "outputs": ["artifact_id: str", "source_artifacts: list[str]", "mode: str"],
        "dependencies": ["conductor-python==2.1.0"],
    }
    return {
        "plugin.json": json.dumps(manifest, indent=2).encode(),
        "tasks.py": _ENTRY_SOURCE.encode(),
        "README.md": b"# CW.Plugin.Tasks\n",
    }


def _invoke_json(config_path: Path, *args: str) -> Any:
    return runner.invoke(app, ["--json", *args], env=env_for_config(config_path))


def _source_artifact(config: Any) -> None:
    registry = Registry(config.host.state_dir / "registry.sqlite3")
    storage = StorageManager(config, SecretResolver())
    destination = config.destination("local-artifacts")
    columns = [
        ColumnMeta(name="sale_id", type="int64", nullable=False),
        ColumnMeta(name="territory", type="string", nullable=True),
    ]

    async def batches() -> Any:
        yield QueryBatch(columns=columns, rows=[(1, "North"), (2, "South")])

    asyncio.run(
        write_artifact_from_batches(
            batches=batches(),
            limits=EffectiveLimits(
                max_rows=1000, max_bytes=1_000_000, timeout_seconds=30, batch_rows=10
            ),
            storage=storage,
            registry=registry,
            destination=destination,
            artifact_id=SOURCE_ID,
            format_name="jsonl",
            compression="none",
            ttl_seconds=3600,
            resource_id="demo-sales",
            worker_id="dev-worker-1",
            manifest_fields={
                "mode": "transform",
                "request_id": "src-1",
                "source_artifacts": [],
                "operation": "transform",
                "transform_operations": [],
            },
            timings={},
            total_started=time.perf_counter(),
        )
    )


def test_data_transform_and_export_plugin_validate_and_supervisor_dispatch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = [
            task
            for task in raw["workers"][0]["task_types"]
            if task not in {TRANSFORM_TASK, EXPORT_TASK}
        ]
        raw["supervisor"]["control_enabled"] = False

    with (
        FakeConductor(api_key=API_KEY) as conductor,
        _FakeGitHub(_plugin_files(), repo_name=REPO_NAME) as github,
    ):
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch, mutate=mutate)
        monkeypatch.setattr("comex_worker.plugins.install.GITHUB_API_URL", github.url)
        install = _invoke_json(config_path, "plugin", "install", PLUGIN_ID)
        assert install.exit_code == 0, install.output
        installed = load_config(config_path)
        assert TRANSFORM_TASK in installed.worker("dev-worker-1").task_types
        assert EXPORT_TASK in installed.worker("dev-worker-1").task_types
        validation_inputs = {
            TRANSFORM_TASK: {
                "request_id": "req-transform-1",
                "artifact_id": SOURCE_ID,
                "operations": [{"op": "limit", "count": 1}],
            },
            EXPORT_TASK: {
                "request_id": "req-export-1",
                "artifact_id": SOURCE_ID,
                "destination_id": "local-artifacts",
            },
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
        _source_artifact(config)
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
                transform_task = conductor.enqueue(
                    TRANSFORM_TASK,
                    {
                        "request_id": "req-transform-1",
                        "idempotency_key": "idem-transform",
                        "artifact_id": SOURCE_ID,
                        "operations": [
                            {"op": "select", "columns": ["sale_id", "territory"]},
                            {"op": "limit", "count": 1},
                        ],
                        "output_format": "jsonl",
                        "compression": "none",
                        "destination_id": "local-artifacts",
                    },
                )
                transform_result = conductor.wait_for_result(transform_task["taskId"], timeout=20.0)
                assert transform_result["status"] == "COMPLETED"
                transform_output = transform_result["outputData"]
                assert transform_output["artifact_id"] == artifact_id_for(
                    TRANSFORM_TASK, "idem-transform"
                )
                assert transform_output["mode"] == "transform"
                assert transform_output["operation"] == "transform"
                assert transform_output["source_artifacts"] == [SOURCE_ID]
                assert transform_output["transform_operations"] == ["select", "limit"]
                assert transform_output["row_count"] == 1
                assert transform_output["format"] == "jsonl"
                assert transform_output["compression"] == "none"
                assert transform_output["resource_id"] == "demo-sales"
                assert registry.get_artifact(transform_output["artifact_id"]) is not None

                export_task = conductor.enqueue(
                    EXPORT_TASK,
                    {
                        "request_id": "req-export-1",
                        "idempotency_key": "idem-export",
                        "artifact_id": SOURCE_ID,
                        "destination_id": "local-artifacts",
                        "output_format": "csv",
                        "compression": "none",
                    },
                )
                export_result = conductor.wait_for_result(export_task["taskId"], timeout=20.0)
                assert export_result["status"] == "COMPLETED"
                export_output = export_result["outputData"]
                assert export_output["artifact_id"] == artifact_id_for(EXPORT_TASK, "idem-export")
                assert export_output["mode"] == "export"
                assert export_output["operation"] == "export"
                assert export_output["source_artifacts"] == [SOURCE_ID]
                assert export_output["transform_operations"] == []
                assert export_output["row_count"] == 2
                assert export_output["format"] == "csv"
                assert export_output["resource_id"] == "demo-sales"
                assert registry.get_artifact(export_output["artifact_id"]) is not None

                denied_task = conductor.enqueue(
                    TRANSFORM_TASK,
                    {
                        "request_id": "req-transform-denied",
                        "artifact_id": SOURCE_ID,
                        "operations": [{"op": "select", "columns": ["missing"]}],
                        "destination_id": "local-artifacts",
                    },
                )
                denied_result = conductor.wait_for_result(denied_task["taskId"], timeout=20.0)
                assert denied_result["status"] == "FAILED"
                assert "Selected column 'missing' is not present" in str(
                    denied_result.get("reasonForIncompletion", "")
                )
            finally:
                await supervisor._stop_all_processes()

        asyncio.run(scenario())
