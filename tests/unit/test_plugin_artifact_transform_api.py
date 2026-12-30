from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import pytest

from comex_worker.connectors.base import QueryBatch
from comex_worker.core.config import load_config
from comex_worker.plugin_api import PluginError
from comex_worker.plugins.runtime import RuntimeAdapter
from comex_worker.processing.models import ColumnMeta
from comex_worker.registry.store import Registry
from comex_worker.security.secrets import SecretResolver
from comex_worker.storage.manager import StorageManager
from comex_worker.tasks.sql_engine import (
    EffectiveLimits,
    artifact_id_for,
    write_artifact_from_batches,
)
from tests.helpers import write_project
from tests.unit.test_plugin_install import WORKER_UUID

PLUGIN_ID = "cw.plugin.tasks"
TRANSFORM_TASK = "comex.data.transform"
EXPORT_TASK = "comex.data.export"
SOURCE_ID = "art_source"


def _adapter(tmp_path: Path, *, rows: int = 20, mutate: Any = None) -> RuntimeAdapter:
    config_path = write_project(tmp_path, rows=rows, mutate=mutate)
    config = load_config(config_path)
    return RuntimeAdapter(
        config,
        worker_id="dev-worker-1",
        worker_instance_id=WORKER_UUID,
        plugin_id=PLUGIN_ID,
        task_definition_name=TRANSFORM_TASK,
    )


def _runtime(adapter: RuntimeAdapter) -> Any:
    return adapter.runtime_for_task(
        task_id="task-1", workflow_id="wf-1", idempotency_key="idem-1", correlation_id=None
    )


def _staging_files(adapter: RuntimeAdapter) -> list[Path]:
    root = adapter.config.destination("local-artifacts").root
    assert root is not None
    staging = root / ".staging"
    return list(staging.iterdir()) if staging.exists() else []


def _write_source(
    adapter: RuntimeAdapter,
    *,
    artifact_id: str = SOURCE_ID,
    resource_id: str | None = "demo-sales",
    rows: list[tuple[Any, ...]] | None = None,
) -> None:
    config = adapter.config
    registry = Registry(config.host.state_dir / "registry.sqlite3")
    storage = StorageManager(config, SecretResolver())
    destination = config.destination("local-artifacts")
    columns = [
        ColumnMeta(name="sale_id", type="int64", nullable=False),
        ColumnMeta(name="territory", type="string", nullable=True),
    ]
    data = [(1, "North"), (2, "South")] if rows is None else rows

    async def batches() -> Any:
        yield QueryBatch(columns=columns, rows=data)

    asyncio.run(
        write_artifact_from_batches(
            batches=batches(),
            limits=EffectiveLimits(
                max_rows=1000, max_bytes=1_000_000, timeout_seconds=30, batch_rows=10
            ),
            storage=storage,
            registry=registry,
            destination=destination,
            artifact_id=artifact_id,
            format_name="jsonl",
            compression="none",
            ttl_seconds=3600,
            resource_id=resource_id,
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


async def _source_from_sql(runtime: Any, idempotency_key: str) -> str:
    manifest = await runtime.sql.extract(
        task_type="comex.sql.extract",
        idempotency_key=idempotency_key,
        request_id="req-source",
        resource_id="demo-sales",
        destination_id="local-artifacts",
        template_id="demo_sales_extract",
        parameters={"territory": None},
        output_format="jsonl",
        compression="gzip",
    )
    return str(manifest["artifact_id"])


async def _round_trip(runtime: Any, artifact_id: str) -> tuple[list[list[Any]], list[str]]:
    batches = [batch async for batch in runtime.artifacts.read_batches(artifact_id, batch_rows=7)]
    rows = [row for batch in batches for row in batch.rows]
    columns = [column["name"] for column in batches[0].columns]
    return rows, columns


def test_artifact_transform_applies_operations_and_writes_manifest(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)

    async def scenario() -> dict[str, Any]:
        runtime = _runtime(adapter)
        source_id = await _source_from_sql(runtime, "idem-source")
        manifest = await runtime.artifacts.transform(
            task_type=TRANSFORM_TASK,
            idempotency_key="idem-transform",
            request_id="req-transform",
            artifact_id=source_id,
            operations=[
                {"op": "select", "columns": ["sale_id", "territory"]},
                {
                    "op": "filter",
                    "conditions": [{"column": "sale_id", "operator": "lte", "value": 3}],
                },
                {"op": "limit", "count": 2},
                {"op": "rename", "columns": {"territory": "region"}},
            ],
            output_format="csv",
            compression="gzip",
            destination_id="local-artifacts",
            expires_in_seconds=3600,
            limits={"max_rows": 10, "batch_rows": 3},
        )
        stored = await runtime.artifacts.get(manifest["artifact_id"])
        assert stored == manifest
        rows, columns = await _round_trip(runtime, manifest["artifact_id"])
        assert columns == ["sale_id", "region"]
        assert rows == [[1, "territory-0000"], [2, "territory-0001"]]
        assert manifest["source_artifacts"] == [source_id]
        return manifest

    manifest = asyncio.run(scenario())
    assert manifest["artifact_id"] == artifact_id_for(TRANSFORM_TASK, "idem-transform")
    assert manifest["mode"] == "transform"
    assert manifest["operation"] == "transform"
    assert manifest["transform_operations"] == ["select", "filter", "limit", "rename"]
    assert manifest["resource_id"] == "demo-sales"
    assert manifest["format"] == "csv"
    assert manifest["compression"] == "gzip"
    assert manifest["row_count"] == 2
    assert manifest["template_id"] is None
    assert manifest["procedure"] is None
    assert manifest["watermark"] is None
    assert manifest["expires_at"] > manifest["extracted_at"]


def test_artifact_export_reencodes_with_defaults_and_deterministic_id(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)

    async def scenario() -> None:
        runtime = _runtime(adapter)
        source_id = await _source_from_sql(runtime, "idem-source")
        same_format = await runtime.artifacts.export(
            task_type=EXPORT_TASK,
            idempotency_key="idem-export-same",
            request_id="req-export-1",
            artifact_id=source_id,
            destination_id="local-artifacts",
        )
        assert same_format["format"] == "jsonl"
        assert same_format["compression"] == "gzip"
        assert same_format["mode"] == "export"
        assert same_format["operation"] == "export"
        assert same_format["source_artifacts"] == [source_id]
        assert same_format["transform_operations"] == []
        assert same_format["row_count"] == 20
        assert same_format["artifact_id"] == artifact_id_for(EXPORT_TASK, "idem-export-same")
        converted = await runtime.artifacts.export(
            task_type=EXPORT_TASK,
            idempotency_key="idem-export-parquet",
            request_id="req-export-2",
            artifact_id=source_id,
            destination_id="local-artifacts",
            output_format="parquet",
        )
        assert converted["format"] == "parquet"
        assert converted["compression"] == "none"
        rows, columns = await _round_trip(runtime, converted["artifact_id"])
        assert columns == ["sale_id", "territory", "amount", "sold_at"]
        assert len(rows) == 20
        repeated = await runtime.artifacts.export(
            task_type=EXPORT_TASK,
            idempotency_key="idem-export-same",
            request_id="req-export-1",
            artifact_id=source_id,
            destination_id="local-artifacts",
        )
        assert repeated["artifact_id"] == same_format["artifact_id"]

    asyncio.run(scenario())


def test_artifact_transform_rejects_bad_operations_and_schema(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)
    _write_source(adapter)

    async def scenario() -> None:
        runtime = _runtime(adapter)
        cases: list[tuple[list[dict[str, Any]], str]] = [
            ([{"op": "select", "columns": ["missing"]}], "E_DATA_PROCESSING"),
            (
                [
                    {
                        "op": "filter",
                        "conditions": [{"column": "missing", "operator": "eq", "value": 1}],
                    }
                ],
                "E_DATA_PROCESSING",
            ),
            ([{"op": "rename", "columns": {"missing": "other"}}], "E_DATA_PROCESSING"),
            ([{"op": "explode"}], "INVALID_INPUT"),
            ([], "INVALID_INPUT"),
        ]
        for index, (operations, code) in enumerate(cases):
            expected_id = artifact_id_for(TRANSFORM_TASK, f"idem-bad-{index}")
            with pytest.raises(PluginError) as excinfo:
                await runtime.artifacts.transform(
                    task_type=TRANSFORM_TASK,
                    idempotency_key=f"idem-bad-{index}",
                    request_id="req-bad",
                    artifact_id=SOURCE_ID,
                    operations=operations,
                    destination_id="local-artifacts",
                )
            assert excinfo.value.code == code
            assert adapter.registry.get_artifact(expected_id) is None
        assert _staging_files(adapter) == []

    asyncio.run(scenario())


def test_artifact_transform_enforces_source_scope_destination_and_limits(
    tmp_path: Path,
) -> None:
    adapter = _adapter(tmp_path)
    _write_source(adapter)
    _write_source(adapter, artifact_id="art_scope_missing", resource_id=None)

    async def scenario() -> None:
        runtime = _runtime(adapter)
        with pytest.raises(PluginError) as excinfo:
            await runtime.artifacts.transform(
                task_type=TRANSFORM_TASK,
                idempotency_key="idem-missing",
                request_id="req-missing",
                artifact_id="art_missing",
                operations=[{"op": "limit", "count": 1}],
                destination_id="local-artifacts",
            )
        assert excinfo.value.code == "ARTIFACT_NOT_FOUND"
        with pytest.raises(PluginError) as excinfo:
            await runtime.artifacts.transform(
                task_type=TRANSFORM_TASK,
                idempotency_key="idem-scope",
                request_id="req-scope",
                artifact_id="art_scope_missing",
                operations=[{"op": "limit", "count": 1}],
                destination_id="local-artifacts",
            )
        assert excinfo.value.code == "ARTIFACT_SCOPE_MISSING"
        with pytest.raises(PluginError) as excinfo:
            await runtime.artifacts.transform(
                task_type=TRANSFORM_TASK,
                idempotency_key="idem-format",
                request_id="req-format",
                artifact_id=SOURCE_ID,
                operations=[{"op": "limit", "count": 1}],
                output_format="xml",
                destination_id="local-artifacts",
            )
        assert excinfo.value.code == "INVALID_INPUT"
        with pytest.raises(PluginError) as excinfo:
            await runtime.artifacts.transform(
                task_type=TRANSFORM_TASK,
                idempotency_key="idem-compression",
                request_id="req-compression",
                artifact_id=SOURCE_ID,
                operations=[{"op": "limit", "count": 1}],
                output_format="csv",
                compression="zstd",
                destination_id="local-artifacts",
            )
        assert excinfo.value.code == "E_VALIDATION"
        with pytest.raises(PluginError) as excinfo:
            await runtime.artifacts.transform(
                task_type=TRANSFORM_TASK,
                idempotency_key="idem-dest",
                request_id="req-dest",
                artifact_id=SOURCE_ID,
                operations=[{"op": "limit", "count": 1}],
                destination_id="missing-destination",
            )
        assert excinfo.value.code == "E_CONFIG"

    asyncio.run(scenario())


def test_artifact_transform_and_export_cleanup_on_limit_failure(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)
    _write_source(adapter, rows=[(i, f"territory-{i:04d}") for i in range(200)])
    expected_transform = artifact_id_for(TRANSFORM_TASK, "idem-transform-limit")
    expected_export = artifact_id_for(EXPORT_TASK, "idem-export-limit")

    async def scenario() -> None:
        runtime = _runtime(adapter)
        with pytest.raises(PluginError) as excinfo:
            await runtime.artifacts.transform(
                task_type=TRANSFORM_TASK,
                idempotency_key="idem-transform-limit",
                request_id="req-limit",
                artifact_id=SOURCE_ID,
                operations=[{"op": "select", "columns": ["sale_id"]}],
                limits={"max_rows": 1},
                destination_id="local-artifacts",
            )
        assert excinfo.value.code == "E_RESOURCE_LIMIT"
        assert adapter.registry.get_artifact(expected_transform) is None
        with pytest.raises(PluginError) as excinfo:
            await runtime.artifacts.export(
                task_type=EXPORT_TASK,
                idempotency_key="idem-export-limit",
                request_id="req-limit",
                artifact_id=SOURCE_ID,
                destination_id="local-artifacts",
                limits={"max_bytes": 1024},
            )
        assert excinfo.value.code == "E_RESOURCE_LIMIT"
        assert adapter.registry.get_artifact(expected_export) is None
        assert _staging_files(adapter) == []

    asyncio.run(scenario())


def test_artifact_transform_and_export_destination_authorization(tmp_path: Path) -> None:
    import copy

    def mutate(raw: dict[str, Any]) -> None:
        raw["resources"]["other-resource"] = copy.deepcopy(raw["resources"]["demo-sales"])
        raw["storage"]["destinations"][0]["allowed_resources"] = ["other-resource"]

    adapter = _adapter(tmp_path, mutate=mutate)
    _write_source(adapter)

    async def scenario() -> None:
        runtime = _runtime(adapter)
        with pytest.raises(PluginError) as excinfo:
            await runtime.artifacts.transform(
                task_type=TRANSFORM_TASK,
                idempotency_key="idem-transform-auth",
                request_id="req-auth",
                artifact_id=SOURCE_ID,
                operations=[{"op": "limit", "count": 1}],
                destination_id="local-artifacts",
            )
        assert excinfo.value.code == "E_AUTHORIZATION"
        with pytest.raises(PluginError) as excinfo:
            await runtime.artifacts.export(
                task_type=EXPORT_TASK,
                idempotency_key="idem-export-auth",
                request_id="req-auth",
                artifact_id=SOURCE_ID,
                destination_id="local-artifacts",
            )
        assert excinfo.value.code == "E_AUTHORIZATION"
        assert (
            adapter.registry.get_artifact(artifact_id_for(TRANSFORM_TASK, "idem-transform-auth"))
            is None
        )
        assert (
            adapter.registry.get_artifact(artifact_id_for(EXPORT_TASK, "idem-export-auth")) is None
        )

    asyncio.run(scenario())
