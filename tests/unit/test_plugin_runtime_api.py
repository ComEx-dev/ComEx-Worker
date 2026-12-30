from __future__ import annotations

import ast
import asyncio
import inspect
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.connectors.base import QueryBatch
from comex_worker.core.config import load_config
from comex_worker.core.constants import VERSION
from comex_worker.plugin_api import PluginError
from comex_worker.plugins.runtime import RuntimeAdapter, wrap_plugin_function
from comex_worker.processing.models import ColumnMeta
from comex_worker.registry.store import Registry
from comex_worker.security.secrets import SecretResolver
from comex_worker.storage.manager import StorageManager
from comex_worker.tasks.sql_engine import (
    EffectiveLimits,
    artifact_id_for,
    write_artifact_from_batches,
)
from tests.fakes import FakeConductor
from tests.helpers import env_for_config, write_project
from tests.unit.test_plugin_install import (
    API_KEY,
    WORKER_UUID,
    _api_key_config,
    _FakeGitHub,
)

runner = CliRunner()
REFERENCE_PLUGIN_ID = "cw.plugin.dataexport"
REFERENCE_REPO_NAME = "CW.Plugin.DataExport"
SECRET = "fixture" + "-secret-value"


def _example_plugin_files() -> dict[str, bytes]:
    directory = (
        Path(__file__).resolve().parents[2] / "examples" / "plugins" / "cw.plugin.dataexport"
    )
    return {path.name: path.read_bytes() for path in sorted(directory.iterdir()) if path.is_file()}


def _invoke_json(config_path: Path, *args: str) -> Any:
    return runner.invoke(app, ["--json", *args], env=env_for_config(config_path))


def _source_artifact(config_path: Path) -> None:
    config = load_config(config_path)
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
                max_rows=100, max_bytes=1_000_000, timeout_seconds=30, batch_rows=10
            ),
            storage=storage,
            registry=registry,
            destination=destination,
            artifact_id="art_source",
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


def test_runtime_adapter_services_connectors_secrets_storage_and_result(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("PLUGIN_TEST_SECRET", SECRET)
    config_path = write_project(tmp_path)
    config = load_config(config_path)
    adapter = RuntimeAdapter(
        config,
        worker_id="dev-worker-1",
        worker_instance_id=WORKER_UUID,
        plugin_id="cw.plugin.probe",
        task_definition_name="probe_task",
    )
    runtime = adapter.runtime_for_task(
        task_id="task-1", workflow_id="wf-1", idempotency_key="idem-1", correlation_id=None
    )

    async def scenario() -> None:
        assert runtime.context.worker_id == "dev-worker-1"
        assert runtime.context.worker_instance_id == WORKER_UUID
        assert runtime.context.idempotency_key == "idem-1"
        assert runtime.secrets.resolve("env:PLUGIN_TEST_SECRET") == SECRET
        reported = runtime.result.report(
            {"request_id": "req-1", "value": SECRET, "nested": {"token": SECRET}}
        )
        assert reported["value"] == "[REDACTED]"
        assert reported["nested"]["token"] == "[REDACTED]"
        facts = runtime.health.facts()
        worker = config.worker("dev-worker-1")
        assert facts == {
            "worker_id": worker.id,
            "host_id": config.host.id,
            "version": VERSION,
            "status": "BUSY",
            "task_types": list(worker.task_types),
            "concurrency": worker.concurrency,
            "resources": list(worker.resources),
            "conductor_connected": True,
        }
        assert SECRET not in json.dumps(facts)
        handle = await runtime.connectors.open("demo-sales")
        assert await handle.probe() >= 0.0
        batches = [
            batch async for batch in handle.stream("SELECT 1", batch_rows=5, timeout_seconds=10)
        ]
        assert batches
        assert batches[0].columns[0]["name"] == "sale_id"
        assert sum(len(batch.rows) for batch in batches) == 20
        await handle.close()
        description = runtime.storage.describe("local-artifacts")
        assert description["id"] == "local-artifacts"
        assert "access_key_ref" not in description
        reference = await runtime.storage.write_bytes(
            "local-artifacts",
            "plugin-probe/out.jsonl",
            b'{"one": 1}\n',
            format_name="jsonl",
        )
        assert reference.startswith("comex-artifact://")
        root = config.destination("local-artifacts").root
        assert root is not None and (root / "plugin-probe" / "out.jsonl").is_file()
        with pytest.raises(PluginError) as missing_artifact:
            await runtime.artifacts.get("missing-artifact")
        assert missing_artifact.value.code == "ARTIFACT_NOT_FOUND"
        with pytest.raises(PluginError) as missing_resource:
            await runtime.connectors.open("missing-resource")
        assert missing_resource.value.code == "RESOURCE_UNAUTHORIZED"

    asyncio.run(scenario())


def test_runtime_adapter_uses_managed_template_source(tmp_path: Path, monkeypatch: Any) -> None:
    config = load_config(write_project(tmp_path))
    config = config.model_copy(
        update={"host": config.host.model_copy(update={"template_source": "worker_management"})}
    )
    created: list[tuple[Any, str]] = []

    class FakeManagedTemplateSource:
        def __init__(self, source_config: Any, worker_id: str) -> None:
            created.append((source_config, worker_id))
            self.loaded = False

        def load_or_refresh(self) -> None:
            self.loaded = True

    monkeypatch.setattr(
        "comex_worker.plugins.runtime.ManagedTemplateSource", FakeManagedTemplateSource
    )
    adapter = RuntimeAdapter(
        config,
        worker_id="dev-worker-1",
        worker_instance_id=WORKER_UUID,
        plugin_id="cw.plugin.probe",
        task_definition_name="probe_task",
    )
    registry = adapter._template_registry()
    assert isinstance(registry, FakeManagedTemplateSource)
    assert registry.loaded is True
    assert created == [(config, "dev-worker-1")]
    assert adapter._template_registry() is registry


def test_runtime_adapter_shares_connection_budget_and_cache(
    tmp_path: Path, monkeypatch: Any
) -> None:
    config = load_config(write_project(tmp_path))
    created: list[tuple[str, int]] = []
    connector = object()

    def fake_create_connector(resource_id: str, resource: Any, secrets: Any) -> Any:
        created.append((resource_id, resource.pool.max_connections))
        return connector

    monkeypatch.setattr("comex_worker.plugins.runtime.create_connector", fake_create_connector)
    cache: dict[str, Any] = {}
    lock = threading.Lock()
    first = RuntimeAdapter(
        config,
        worker_id="dev-worker-1",
        worker_instance_id=WORKER_UUID,
        plugin_id="cw.plugin.probe",
        task_definition_name="probe_task",
        connector_cache=cache,
        connector_lock=lock,
        connection_shares=2,
    )
    second = RuntimeAdapter(
        config,
        worker_id="dev-worker-1",
        worker_instance_id=WORKER_UUID,
        plugin_id="cw.plugin.probe",
        task_definition_name="second_task",
        connector_cache=cache,
        connector_lock=lock,
        connection_shares=2,
    )
    assert first._connector("demo-sales") is connector
    assert second._connector("demo-sales") is connector
    expected = max(1, config.resource("demo-sales").pool.max_connections // 2)
    assert created == [("demo-sales", expected)]


def test_reference_data_export_plugin_runs_through_install_and_runner(
    tmp_path: Path, monkeypatch: Any
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = [
            task for task in raw["workers"][0]["task_types"] if task != "comex.data.export"
        ]

    with (
        FakeConductor(api_key=API_KEY) as conductor,
        _FakeGitHub(_example_plugin_files(), repo_name=REFERENCE_REPO_NAME) as github,
    ):
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch, mutate=mutate)
        monkeypatch.setattr("comex_worker.plugins.install.GITHUB_API_URL", github.url)
        install = _invoke_json(config_path, "plugin", "install", REFERENCE_PLUGIN_ID)
        assert install.exit_code == 0, install.output
        assert conductor.task_defs["comex.data.export"]["name"] == "comex.data.export"
        _source_artifact(config_path)
        config = load_config(config_path)
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "comex_worker.plugins.runner",
                str(config_path),
                "--worker-id",
                "dev-worker-1",
                "--plugin-id",
                REFERENCE_PLUGIN_ID,
                "--stdin-control",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env,
            cwd=str(config_path.parent),
        )
        try:
            task = conductor.enqueue(
                "comex.data.export",
                {
                    "request_id": "req-export-1",
                    "idempotency_key": "idem-export-1",
                    "artifact_id": "art_source",
                    "destination_id": "local-artifacts",
                    "output_format": "jsonl",
                    "compression": "none",
                },
            )
            result = conductor.wait_for_result(task["taskId"], timeout=20.0)
            assert result["status"] == "COMPLETED"
            output = result["outputData"]
            expected_id = artifact_id_for("comex.data.export", "idem-export-1")
            assert output["artifact_id"] == expected_id
            assert output["row_count"] == 2
            assert output["format"] == "jsonl"
            assert output["resource_id"] == "demo-sales"
            assert output["operation"] == "export"
            assert output["source_artifacts"] == ["art_source"]
            registry = Registry(config.host.state_dir / "registry.sqlite3")
            record = registry.get_artifact(expected_id)
            assert record is not None and record.get("manifest") is not None
            path = StorageManager(config, SecretResolver()).local_path_for_read(
                output["destination_id"], str(record["object_key"])
            )
            assert path.is_file()
            assert proc.stdin is not None
            proc.stdin.write(b"DRAIN\n")
            proc.stdin.flush()
            proc.stdin.close()
            assert proc.wait(timeout=10.0) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)


def test_reference_plugin_manifest_and_imports_use_only_documented_api() -> None:
    directory = (
        Path(__file__).resolve().parents[2] / "examples" / "plugins" / "cw.plugin.dataexport"
    )
    manifest = json.loads((directory / "plugin.json").read_text(encoding="utf-8"))
    assert set(manifest) == {
        "id",
        "repo",
        "task_types",
        "entry_point",
        "version",
        "task_schemas",
        "dependencies",
    }
    assert manifest["id"] == REFERENCE_PLUGIN_ID
    assert manifest["repo"] == f"ComEx-dev/{REFERENCE_REPO_NAME}"
    assert manifest["task_types"] == ["comex.data.export"]
    assert manifest["task_schemas"]["comex.data.export"]["input_keys"][:3] == [
        "request_id",
        "artifact_id",
        "destination_id",
    ]
    assert {path.name for path in directory.iterdir() if path.is_file()} == {
        "plugin.json",
        "pyproject.toml",
        "data_export.py",
        "README.md",
    }
    tree = ast.parse((directory / "data_export.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
    assert imported == {
        "conductor.client.worker.worker_task",
        "comex_worker.plugin_api",
    }


def test_secret_is_redacted_from_logs_cli_output_and_task_result(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setenv("COMEX_PLUGIN_TEST_SECRET", SECRET)
    manifest = {
        "id": "cw.plugin.secretprobe",
        "repo": "ComEx-dev/CW.Plugin.SecretProbe",
        "task_types": ["secret_probe"],
        "entry_point": "secret_probe.py",
        "version": "0.1.0",
        "dependencies": ["conductor-python==2.1.0"],
        "required_env": ["COMEX_PLUGIN_TEST_SECRET"],
    }
    entry = (
        "import logging\n"
        "import structlog\n"
        "from conductor.client.worker.worker_task import worker_task\n"
        "from comex_worker.plugin_api import get_runtime\n\n"
        "@worker_task(task_definition_name='secret_probe', register_task_def=True)\n"
        "def secret_probe(request_id: str) -> dict:\n"
        "    runtime = get_runtime()\n"
        "    value = runtime.secrets.resolve('env:COMEX_PLUGIN_TEST_SECRET')\n"
        "    logging.getLogger('plugin.secret_probe').warning('plugin secret value=%s', value)\n"
        "    structlog.get_logger('plugin.secret_probe').warning('plugin_secret', value=value)\n"
        "    return runtime.result.report(\n"
        "        {\n"
        "            'request_id': request_id,\n"
        "            'value': value,\n"
        "            'message': f'contains {value}',\n"
        "        }\n"
        "    )\n"
    )
    files = {
        "plugin.json": json.dumps(manifest).encode(),
        "secret_probe.py": entry.encode(),
        "README.md": b"# secret probe\n",
    }
    with (
        FakeConductor(api_key=API_KEY) as conductor,
        _FakeGitHub(files, repo_name="CW.Plugin.SecretProbe") as github,
    ):
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        monkeypatch.setattr("comex_worker.plugins.install.GITHUB_API_URL", github.url)
        install = _invoke_json(config_path, "plugin", "install", "cw.plugin.secretprobe")
        assert install.exit_code == 0, install.output
        assert SECRET not in install.output
        config = load_config(config_path)
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "comex_worker.plugins.runner",
                str(config_path),
                "--worker-id",
                "dev-worker-1",
                "--plugin-id",
                "cw.plugin.secretprobe",
                "--stdin-control",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            env=env,
            cwd=str(config_path.parent),
        )
        try:
            task = conductor.enqueue("secret_probe", {"request_id": "req-secret"})
            result = conductor.wait_for_result(task["taskId"], timeout=20.0)
            assert result["status"] == "COMPLETED"
            output = result["outputData"]
            assert output["value"] == "[REDACTED]"
            assert output["message"] == "contains [REDACTED]"
            assert SECRET not in json.dumps(result)
            stdout, _ = proc.communicate(input="STOP\n", timeout=10.0)
            assert proc.returncode == 0
            assert SECRET not in stdout
            assert "[REDACTED]" in stdout or "plugin_secret" in stdout
            log_file = config.logging.file
            assert log_file is not None and log_file.exists()
            log_text = log_file.read_text(encoding="utf-8")
            assert SECRET not in log_text
            assert "[REDACTED]" in log_text
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5.0)


def _plugin_sdk_signature_target(
    request_id: str, values: dict[str, Any] | None = None
) -> dict[str, Any]:
    return {"request_id": request_id, "values": values}


def test_wrapped_plugin_function_exposes_plain_sdk_signature() -> None:
    wrapped = wrap_plugin_function(
        _plugin_sdk_signature_target,
        object(),  # type: ignore[arg-type]
    )
    signature = inspect.signature(wrapped)
    assert all(parameter.annotation is str for parameter in signature.parameters.values())
    assert signature.return_annotation is object
    assert signature.parameters["values"].default is None
