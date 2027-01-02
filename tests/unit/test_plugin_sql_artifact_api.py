from __future__ import annotations

import asyncio
import copy
from pathlib import Path
from typing import Any

import pytest
import yaml

from comex_worker.core.config import load_config
from comex_worker.core.errors import AuthorizationError
from comex_worker.plugin_api import PluginError
from comex_worker.plugins.runtime import RuntimeAdapter
from comex_worker.tasks.sql_engine import artifact_id_for, authorize_destination
from tests.helpers import write_project
from tests.unit.test_plugin_install import WORKER_UUID

PLUGIN_ID = "cw.plugin.tasks"
EXTRACT_TASK = "comex.sql.extract"
PROCEDURE_TASK = "comex.sql.procedure"
TEMPLATE_ID = "demo_sales_extract"


def _adapter(tmp_path: Path, *, rows: int = 20, mutate: Any = None) -> RuntimeAdapter:
    config_path = write_project(tmp_path, rows=rows, mutate=mutate)
    config = load_config(config_path)
    return RuntimeAdapter(
        config,
        worker_id="dev-worker-1",
        worker_instance_id=WORKER_UUID,
        plugin_id=PLUGIN_ID,
        task_definition_name=EXTRACT_TASK,
    )


def _runtime(adapter: RuntimeAdapter) -> Any:
    return adapter.runtime_for_task(
        task_id="task-1", workflow_id="wf-1", idempotency_key="idem-1", correlation_id=None
    )


def _unrelated_destination(raw: dict[str, Any]) -> None:
    raw["resources"]["other-resource"] = copy.deepcopy(raw["resources"]["demo-sales"])
    raw["storage"]["destinations"][0]["allowed_resources"] = ["other-resource"]


def _wildcard_destination(raw: dict[str, Any]) -> None:
    raw["storage"]["destinations"][0]["allowed_resources"] = ["*"]


def _restricted(**policy: Any) -> Any:
    def mutate(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"].update({"allow_restricted_sql": True, **policy})

    return mutate


def _procedures(extra: dict[str, Any] | None = None) -> Any:
    def mutate(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"].update(
            {
                "allow_procedures": True,
                "allowed_procedures": [
                    {
                        "name": "dbo.demo_proc",
                        "parameters": [
                            {"name": "id", "type": "integer"},
                            {
                                "name": "label",
                                "type": "string",
                                "required": False,
                                "default": "x",
                                "max_length": 32,
                            },
                        ],
                    }
                ],
            }
        )
        if extra:
            raw["sql_policies"]["demo-read"].update(extra)

    return mutate


def _staging_files(adapter: RuntimeAdapter) -> list[Path]:
    root = adapter.config.destination("local-artifacts").root
    assert root is not None
    staging = root / ".staging"
    return list(staging.iterdir()) if staging.exists() else []


async def _round_trip(runtime: Any, artifact_id: str) -> tuple[list[list[Any]], list[str]]:
    batches = [batch async for batch in runtime.artifacts.read_batches(artifact_id, batch_rows=7)]
    rows = [row for batch in batches for row in batch.rows]
    columns = [column["name"] for column in batches[0].columns]
    return rows, columns


def test_sql_extract_writes_artifact_manifest_and_round_trips(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)

    async def scenario() -> dict[str, Any]:
        runtime = _runtime(adapter)
        manifest = await runtime.sql.extract(
            task_type=EXTRACT_TASK,
            idempotency_key="idem-ext-1",
            request_id="req-ext-1",
            resource_id="demo-sales",
            destination_id="local-artifacts",
            template_id=TEMPLATE_ID,
            template_version=1,
            parameters={"territory": None},
            output_format="jsonl",
            compression="gzip",
            expires_in_seconds=3600,
        )
        stored = await runtime.artifacts.get(manifest["artifact_id"])
        assert stored == manifest
        rows, columns = await _round_trip(runtime, manifest["artifact_id"])
        assert columns == ["sale_id", "territory", "amount", "sold_at"]
        assert [row[0] for row in rows] == list(range(1, 21))
        return manifest

    manifest = asyncio.run(scenario())
    assert manifest["artifact_id"] == artifact_id_for(EXTRACT_TASK, "idem-ext-1")
    assert manifest["destination_id"] == "local-artifacts"
    assert manifest["format"] == "jsonl"
    assert manifest["compression"] == "gzip"
    assert manifest["row_count"] == 20
    assert manifest["size_bytes"] > 0
    assert len(manifest["sha256"]) == 64
    assert manifest["resource_id"] == "demo-sales"
    assert manifest["request_id"] == "req-ext-1"
    assert manifest["mode"] == "template"
    assert manifest["template_id"] == TEMPLATE_ID
    assert manifest["template_version"] == 1
    assert manifest["procedure"] is None
    assert manifest["watermark"] is None
    assert manifest["source_artifacts"] == []
    assert manifest["operation"] == "extract"
    assert manifest["expires_at"] > manifest["extracted_at"]
    assert manifest["processing_duration_ms"] >= 0.0


def test_sql_extract_restricted_parquet_and_deterministic_artifact_id(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path, mutate=_restricted())

    async def scenario() -> None:
        runtime = _runtime(adapter)
        first = await runtime.sql.extract(
            task_type=EXTRACT_TASK,
            idempotency_key="idem-restricted",
            request_id="req-ext-2",
            resource_id="demo-sales",
            destination_id="local-artifacts",
            sql="SELECT sale_id, territory FROM dbo.demo_sales",
            output_format="parquet",
            compression="none",
        )
        second = await runtime.sql.extract(
            task_type=EXTRACT_TASK,
            idempotency_key="idem-restricted",
            request_id="req-ext-2",
            resource_id="demo-sales",
            destination_id="local-artifacts",
            sql="SELECT sale_id, territory FROM dbo.demo_sales",
            output_format="parquet",
            compression="none",
        )
        other = await runtime.sql.extract(
            task_type=EXTRACT_TASK,
            idempotency_key="idem-restricted-other",
            request_id="req-ext-3",
            resource_id="demo-sales",
            destination_id="local-artifacts",
            sql="SELECT sale_id, territory FROM dbo.demo_sales",
            output_format="parquet",
            compression="none",
        )
        assert first["artifact_id"] == second["artifact_id"]
        assert first["artifact_id"] == artifact_id_for(EXTRACT_TASK, "idem-restricted")
        assert other["artifact_id"] != first["artifact_id"]
        assert first["mode"] == "restricted"
        assert first["template_id"] is None
        assert first["template_version"] is None
        rows, columns = await _round_trip(runtime, first["artifact_id"])
        assert columns == ["sale_id", "territory", "amount", "sold_at"]
        assert len(rows) == 20

    asyncio.run(scenario())


def test_sql_extract_watermark_is_recorded_in_manifest(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"]["allowed_templates"].append("demo_sales_watermark")

    adapter = _adapter(tmp_path, mutate=mutate)
    queries_dir = adapter.config.host.queries_dir
    assert queries_dir is not None
    (queries_dir / "demo_sales_watermark.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "demo_sales_watermark",
                "version": 1,
                "resource_id": "demo-sales",
                "policy_id": "demo-read",
                "sql": (
                    "SELECT sale_id, sold_at FROM dbo.demo_sales "
                    "WHERE sold_at >= :since AND sold_at <= :until"
                ),
                "parameters": [
                    {"name": "since", "type": "datetime", "required": False, "default": None},
                    {"name": "until", "type": "datetime", "required": False, "default": None},
                ],
                "watermark": {
                    "column": "sold_at",
                    "since_parameter": "since",
                    "until_parameter": "until",
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    async def scenario() -> dict[str, Any]:
        runtime = _runtime(adapter)
        return await runtime.sql.extract(
            task_type=EXTRACT_TASK,
            idempotency_key="idem-watermark",
            request_id="req-ext-4",
            resource_id="demo-sales",
            destination_id="local-artifacts",
            template_id="demo_sales_watermark",
            watermark={"since": "2026-01-01T00:00:00Z"},
            output_format="jsonl",
            compression="none",
        )

    manifest = asyncio.run(scenario())
    watermark = manifest["watermark"]
    assert watermark["column"] == "sold_at"
    assert watermark["since"] == "2026-01-01T00:00:00Z"
    assert watermark["until"] is None
    assert "2026-01-01T00:00:19" in str(watermark["max_value"])


def test_sql_extract_rejects_invalid_destination_format_and_compression(
    tmp_path: Path,
) -> None:
    cases: list[tuple[Any, dict[str, Any], str]] = [
        (
            _unrelated_destination,
            {"output_format": "jsonl"},
            "E_AUTHORIZATION",
        ),
        (
            lambda raw: raw["storage"]["destinations"][0].update({"allowed_formats": ["jsonl"]}),
            {"output_format": "parquet"},
            "E_AUTHORIZATION",
        ),
        (
            lambda raw: None,
            {"output_format": "csv", "compression": "zstd"},
            "E_VALIDATION",
        ),
        (
            lambda raw: None,
            {"output_format": "xml"},
            "INVALID_INPUT",
        ),
        (
            lambda raw: None,
            {"destination_id": "missing-destination"},
            "E_CONFIG",
        ),
    ]
    for index, (mutate, overrides, code) in enumerate(cases):
        adapter = _adapter(tmp_path / str(index), mutate=mutate)

        async def scenario(
            adapter: RuntimeAdapter = adapter,
            overrides: dict[str, Any] = overrides,
            index: int = index,
            code: str = code,
        ) -> None:
            kwargs: dict[str, Any] = {
                "task_type": EXTRACT_TASK,
                "idempotency_key": f"idem-invalid-{index}",
                "request_id": f"req-invalid-{index}",
                "resource_id": "demo-sales",
                "destination_id": "local-artifacts",
                "template_id": TEMPLATE_ID,
                "parameters": {"territory": None},
            }
            kwargs.update(overrides)
            with pytest.raises(PluginError) as excinfo:
                await _runtime(adapter).sql.extract(**kwargs)
            assert excinfo.value.code == code

        asyncio.run(scenario())


def test_wildcard_allowed_resources_authorize_destination_configured_only(tmp_path: Path) -> None:
    config = load_config(write_project(tmp_path, mutate=_wildcard_destination))
    destination = authorize_destination(
        config,
        destination_id="local-artifacts",
        resource_id="demo-sales",
        format_name="csv",
    )
    assert destination.allowed_resources == ["*"]
    with pytest.raises(AuthorizationError):
        authorize_destination(
            config,
            destination_id="local-artifacts",
            resource_id="ghost-resource",
            format_name="csv",
        )
    with pytest.raises(AuthorizationError):
        authorize_destination(
            config,
            destination_id="local-artifacts",
            resource_id="demo-sales",
            format_name="json",
        )


def test_wildcard_allowed_resources_still_enforces_worker_binding(tmp_path: Path) -> None:
    bound = _adapter(tmp_path / "bound", mutate=_wildcard_destination)

    async def allowed() -> dict[str, Any]:
        return await _runtime(bound).sql.extract(
            task_type=EXTRACT_TASK,
            idempotency_key="idem-wildcard-bound",
            request_id="req-wildcard-bound",
            resource_id="demo-sales",
            destination_id="local-artifacts",
            template_id=TEMPLATE_ID,
            parameters={"territory": None},
            output_format="jsonl",
            compression="none",
        )

    assert asyncio.run(allowed())["resource_id"] == "demo-sales"

    def unbound(raw: dict[str, Any]) -> None:
        raw["storage"]["destinations"][0]["allowed_resources"] = ["*"]
        raw["resources"]["other-resource"] = copy.deepcopy(raw["resources"]["demo-sales"])

    adapter = _adapter(tmp_path / "unbound", mutate=unbound)

    async def denied() -> None:
        with pytest.raises(PluginError) as excinfo:
            await _runtime(adapter).sql.extract(
                task_type=EXTRACT_TASK,
                idempotency_key="idem-wildcard-unbound",
                request_id="req-wildcard-unbound",
                resource_id="other-resource",
                destination_id="local-artifacts",
                template_id=TEMPLATE_ID,
                parameters={"territory": None},
                output_format="jsonl",
                compression="none",
            )
        assert excinfo.value.code == "E_AUTHORIZATION"

    asyncio.run(denied())


def test_sql_extract_enforces_row_and_byte_limits_with_cleanup(tmp_path: Path) -> None:
    row_adapter = _adapter(tmp_path / "rows")
    expected_row_id = artifact_id_for(EXTRACT_TASK, "idem-row-limit")

    async def row_scenario() -> None:
        runtime = _runtime(row_adapter)
        with pytest.raises(PluginError) as excinfo:
            await runtime.sql.extract(
                task_type=EXTRACT_TASK,
                idempotency_key="idem-row-limit",
                request_id="req-row-limit",
                resource_id="demo-sales",
                destination_id="local-artifacts",
                template_id=TEMPLATE_ID,
                parameters={"territory": None},
                output_format="jsonl",
                limits={"max_rows": 5},
            )
        assert excinfo.value.code == "E_RESOURCE_LIMIT"
        assert row_adapter.registry.get_artifact(expected_row_id) is None
        assert _staging_files(row_adapter) == []

    asyncio.run(row_scenario())

    def byte_policy(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"].update({"max_bytes": 1024, "inline_max_bytes": 1024})

    byte_adapter = _adapter(tmp_path / "bytes", rows=200, mutate=byte_policy)
    expected_byte_id = artifact_id_for(EXTRACT_TASK, "idem-byte-limit")

    async def byte_scenario() -> None:
        runtime = _runtime(byte_adapter)
        with pytest.raises(PluginError) as excinfo:
            await runtime.sql.extract(
                task_type=EXTRACT_TASK,
                idempotency_key="idem-byte-limit",
                request_id="req-byte-limit",
                resource_id="demo-sales",
                destination_id="local-artifacts",
                template_id=TEMPLATE_ID,
                parameters={"territory": None},
                output_format="jsonl",
                limits={"max_bytes": 10_000_000},
            )
        assert excinfo.value.code == "E_RESOURCE_LIMIT"
        assert byte_adapter.registry.get_artifact(expected_byte_id) is None
        assert _staging_files(byte_adapter) == []

    asyncio.run(byte_scenario())


def test_sql_extract_rejects_watermark_for_non_watermark_template(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)

    async def scenario() -> None:
        with pytest.raises(PluginError) as excinfo:
            await _runtime(adapter).sql.extract(
                task_type=EXTRACT_TASK,
                idempotency_key="idem-watermark-denied",
                request_id="req-watermark-denied",
                resource_id="demo-sales",
                destination_id="local-artifacts",
                template_id=TEMPLATE_ID,
                watermark={"since": "2026-01-01T00:00:00Z"},
                output_format="jsonl",
            )
        assert excinfo.value.code == "E_VALIDATION"

    asyncio.run(scenario())


def test_sql_procedure_inline_and_policy_denials(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path, mutate=_procedures())

    async def scenario() -> None:
        runtime = _runtime(adapter)
        result = await runtime.sql.procedure(
            task_type=PROCEDURE_TASK,
            idempotency_key="idem-proc-inline",
            request_id="req-proc-1",
            resource_id="demo-sales",
            procedure="dbo.demo_proc",
            arguments={"id": 1},
        )
        assert result["mode"] == "procedure"
        assert result["procedure"] == "dbo.demo_proc"
        assert result["template_id"] is None
        assert result["template_version"] is None
        assert result["row_count"] == 20
        assert result["duration_ms"] >= 0.0
        denied = [
            (
                {"procedure": "dbo.other_proc"},
                "E_SQL_POLICY",
            ),
            ({"procedure": "notqualified"}, "INVALID_INPUT"),
            ({"procedure": "dbo.demo_proc", "arguments": {}}, "E_VALIDATION"),
            ({"procedure": "dbo.demo_proc", "arguments": {"id": "abc"}}, "E_VALIDATION"),
            (
                {"procedure": "dbo.demo_proc", "arguments": {"id": 1, "extra": 2}},
                "E_VALIDATION",
            ),
        ]
        for overrides, code in denied:
            kwargs = {
                "task_type": PROCEDURE_TASK,
                "idempotency_key": "idem-proc-denied",
                "request_id": "req-proc-denied",
                "resource_id": "demo-sales",
            }
            kwargs.update(overrides)
            with pytest.raises(PluginError) as excinfo:
                await runtime.sql.procedure(**kwargs)
            assert excinfo.value.code == code

    asyncio.run(scenario())

    default_adapter = _adapter(tmp_path / "disabled")

    async def disabled_scenario() -> None:
        with pytest.raises(PluginError) as excinfo:
            await _runtime(default_adapter).sql.procedure(
                task_type=PROCEDURE_TASK,
                idempotency_key="idem-proc-disabled",
                request_id="req-proc-disabled",
                resource_id="demo-sales",
                procedure="dbo.demo_proc",
            )
        assert excinfo.value.code == "E_SQL_POLICY"

    asyncio.run(disabled_scenario())


def test_sql_procedure_artifact_round_trip_and_validation(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path, mutate=_procedures())

    async def scenario() -> None:
        runtime = _runtime(adapter)
        manifest = await runtime.sql.procedure(
            task_type=PROCEDURE_TASK,
            idempotency_key="idem-proc-artifact",
            request_id="req-proc-2",
            resource_id="demo-sales",
            procedure="dbo.demo_proc",
            arguments={"id": 1},
            destination_id="local-artifacts",
            output_format="jsonl",
            compression="gzip",
            expires_in_seconds=3600,
        )
        assert manifest["artifact_id"] == artifact_id_for(PROCEDURE_TASK, "idem-proc-artifact")
        assert manifest["mode"] == "procedure"
        assert manifest["procedure"] == "dbo.demo_proc"
        assert manifest["template_id"] is None
        assert manifest["template_version"] is None
        assert manifest["watermark"] is None
        assert manifest["request_id"] == "req-proc-2"
        assert manifest["source_artifacts"] == []
        assert manifest["operation"] == "extract"
        assert manifest["row_count"] == 20
        rows, columns = await _round_trip(runtime, manifest["artifact_id"])
        assert columns == ["sale_id", "territory", "amount", "sold_at"]
        assert len(rows) == 20
        with pytest.raises(PluginError) as json_artifact:
            await runtime.sql.procedure(
                task_type=PROCEDURE_TASK,
                idempotency_key="idem-proc-json",
                request_id="req-proc-json",
                resource_id="demo-sales",
                procedure="dbo.demo_proc",
                destination_id="local-artifacts",
                output_format="json",
            )
        assert json_artifact.value.code == "INVALID_INPUT"

    asyncio.run(scenario())

    def unauthorized(raw: dict[str, Any]) -> None:
        _procedures()(raw)
        _unrelated_destination(raw)

    denied_adapter = _adapter(tmp_path / "denied", mutate=unauthorized)

    async def denied_scenario() -> None:
        with pytest.raises(PluginError) as excinfo:
            await _runtime(denied_adapter).sql.procedure(
                task_type=PROCEDURE_TASK,
                idempotency_key="idem-proc-denied-dest",
                request_id="req-proc-denied-dest",
                resource_id="demo-sales",
                procedure="dbo.demo_proc",
                arguments={"id": 1},
                destination_id="local-artifacts",
                output_format="jsonl",
            )
        assert excinfo.value.code == "E_AUTHORIZATION"

    asyncio.run(denied_scenario())

    cleanup_adapter = _adapter(tmp_path / "cleanup", mutate=_procedures())
    expected_id = artifact_id_for(PROCEDURE_TASK, "idem-proc-cleanup")

    async def cleanup_scenario() -> None:
        with pytest.raises(PluginError) as excinfo:
            await _runtime(cleanup_adapter).sql.procedure(
                task_type=PROCEDURE_TASK,
                idempotency_key="idem-proc-cleanup",
                request_id="req-proc-cleanup",
                resource_id="demo-sales",
                procedure="dbo.demo_proc",
                arguments={"id": 1},
                destination_id="local-artifacts",
                output_format="jsonl",
                limits={"max_rows": 5},
            )
        assert excinfo.value.code == "E_RESOURCE_LIMIT"
        assert cleanup_adapter.registry.get_artifact(expected_id) is None
        assert _staging_files(cleanup_adapter) == []

    asyncio.run(cleanup_scenario())


def test_sql_extract_and_procedure_reject_malformed_arguments(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path, mutate=_procedures())

    async def scenario() -> None:
        runtime = _runtime(adapter)
        extract_cases: list[dict[str, Any]] = [
            {"parameters": ["not", "an", "object"]},
            {"limits": {"max_rows": 0}},
            {"watermark": ["not", "an", "object"]},
            {"destination_id": ""},
            {
                "template_id": None,
                "sql": "SELECT 1",
                "watermark": {"since": "2026-01-01"},
            },
        ]
        for overrides in extract_cases:
            kwargs = {
                "task_type": EXTRACT_TASK,
                "idempotency_key": "idem-malformed",
                "request_id": "req-malformed",
                "resource_id": "demo-sales",
                "destination_id": "local-artifacts",
                "template_id": TEMPLATE_ID,
            }
            kwargs.update(overrides)
            with pytest.raises(PluginError) as excinfo:
                await runtime.sql.extract(**kwargs)
            assert excinfo.value.code == "INVALID_INPUT"
        procedure_cases: list[dict[str, Any]] = [
            {"arguments": ["not", "an", "object"]},
            {"limits": {"max_rows": 0}},
            {"compression": "zstd"},
        ]
        for overrides in procedure_cases:
            kwargs = {
                "task_type": PROCEDURE_TASK,
                "idempotency_key": "idem-malformed",
                "request_id": "req-malformed",
                "resource_id": "demo-sales",
                "procedure": "dbo.demo_proc",
            }
            kwargs.update(overrides)
            with pytest.raises(PluginError) as excinfo:
                await runtime.sql.procedure(**kwargs)
            assert excinfo.value.code == "INVALID_INPUT"

    asyncio.run(scenario())
