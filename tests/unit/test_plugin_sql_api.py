from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
import yaml

from comex_worker.core.config import load_config
from comex_worker.plugin_api import PluginError
from comex_worker.plugins.runtime import RuntimeAdapter
from tests.helpers import write_project
from tests.unit.test_plugin_install import WORKER_UUID

PLUGIN_ID = "cw.plugin.tasks"
TEMPLATE_RESULT_ID = "demo_sales_extract"


def _adapter(tmp_path: Path, *, rows: int = 20, mutate: Any = None) -> RuntimeAdapter:
    config_path = write_project(tmp_path, rows=rows, mutate=mutate)
    config = load_config(config_path)
    return RuntimeAdapter(
        config,
        worker_id="dev-worker-1",
        worker_instance_id=WORKER_UUID,
        plugin_id=PLUGIN_ID,
        task_definition_name="comex.sql.query",
    )


def _runtime(adapter: RuntimeAdapter) -> Any:
    return adapter.runtime_for_task(
        task_id="task-1", workflow_id="wf-1", idempotency_key="idem-1", correlation_id=None
    )


def _restricted(**policy: Any) -> Any:
    def mutate(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"].update({"allow_restricted_sql": True, **policy})

    return mutate


def test_sql_service_runs_template_and_returns_inline_result(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)

    async def scenario() -> dict[str, Any]:
        runtime = _runtime(adapter)
        return await runtime.sql.query(
            "demo-sales",
            template_id=TEMPLATE_RESULT_ID,
            template_version=1,
            parameters={"territory": None},
            limits={"max_rows": 20},
        )

    result = asyncio.run(scenario())
    assert result["resource_id"] == "demo-sales"
    assert result["mode"] == "template"
    assert result["template_id"] == TEMPLATE_RESULT_ID
    assert result["template_version"] == 1
    assert [column["name"] for column in result["columns"]] == [
        "sale_id",
        "territory",
        "amount",
        "sold_at",
    ]
    assert result["row_count"] == 20
    assert len(result["rows"]) == 20
    assert result["duration_ms"] >= 0.0


def test_sql_service_validates_template_parameters_and_versions(tmp_path: Path) -> None:
    def with_required_template(raw: dict[str, Any]) -> None:
        _restricted()(raw)
        raw["sql_policies"]["demo-read"]["allowed_templates"].append("demo_sales_required")

    adapter = _adapter(tmp_path, mutate=with_required_template)
    config = adapter.config
    queries_dir = config.host.queries_dir
    assert queries_dir is not None
    (queries_dir / "demo_sales_required.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "demo_sales_required",
                "version": 1,
                "resource_id": "demo-sales",
                "policy_id": "demo-read",
                "sql": "SELECT sale_id FROM dbo.demo_sales WHERE territory = :territory",
                "parameters": [
                    {
                        "name": "territory",
                        "type": "string",
                        "required": True,
                        "max_length": 64,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    async def scenario() -> None:
        runtime = _runtime(adapter)
        allowed = await runtime.sql.query(
            "demo-sales", template_id="demo_sales_required", parameters={"territory": "north"}
        )
        assert allowed["row_count"] == 20
        cases = [
            ({"template_id": TEMPLATE_RESULT_ID, "template_version": 99}, "E_NOT_FOUND"),
            ({"template_id": "missing_template"}, "E_NOT_FOUND"),
            ({"template_id": "demo_sales_required"}, "E_VALIDATION"),
            (
                {"template_id": "demo_sales_required", "parameters": {"territory": 12}},
                "E_VALIDATION",
            ),
            (
                {
                    "template_id": "demo_sales_required",
                    "parameters": {"territory": "north", "extra": 1},
                },
                "E_VALIDATION",
            ),
        ]
        for kwargs, code in cases:
            with pytest.raises(PluginError) as excinfo:
                await runtime.sql.query("demo-sales", **kwargs)
            assert excinfo.value.code == code

    asyncio.run(scenario())


def test_sql_service_rejects_template_not_allowed_by_policy(tmp_path: Path) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"]["allowed_templates"] = ["other_template"]

    adapter = _adapter(tmp_path, mutate=mutate)

    async def scenario() -> None:
        with pytest.raises(PluginError) as excinfo:
            await _runtime(adapter).sql.query("demo-sales", template_id=TEMPLATE_RESULT_ID)
        assert excinfo.value.code == "E_CONFIG"

    asyncio.run(scenario())


def test_sql_service_requires_authorized_worker_resource(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)

    async def scenario() -> None:
        runtime = _runtime(adapter)
        for resource in ("other-resource", "missing-resource"):
            with pytest.raises(PluginError) as excinfo:
                await runtime.sql.query(resource, template_id=TEMPLATE_RESULT_ID)
            assert excinfo.value.code == "E_AUTHORIZATION"

    asyncio.run(scenario())


def test_sql_service_restricted_mode_disabled_by_default(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)

    async def scenario() -> None:
        with pytest.raises(PluginError) as excinfo:
            await _runtime(adapter).sql.query(
                "demo-sales", sql="SELECT sale_id FROM dbo.demo_sales"
            )
        assert excinfo.value.code == "E_SQL_POLICY"

    asyncio.run(scenario())


def test_sql_service_allows_restricted_select_when_policy_enables_it(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path, mutate=_restricted())

    async def scenario() -> dict[str, Any]:
        return await _runtime(adapter).sql.query(
            "demo-sales",
            sql="SELECT sale_id FROM dbo.demo_sales WHERE territory = ''' OR 1=1; --'",
        )

    result = asyncio.run(scenario())
    assert result["mode"] == "restricted"
    assert result["template_id"] is None
    assert result["template_version"] is None
    assert result["row_count"] == 20


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE dbo.demo_sales SET amount = 0",
        "INSERT INTO dbo.demo_sales(sale_id) VALUES (1)",
        "DELETE FROM dbo.demo_sales",
        "DROP TABLE dbo.demo_sales",
        "CREATE TABLE dbo.copy (id int)",
        "SELECT sale_id FROM otherdb.dbo.demo_sales",
        "SELECT sale_id FROM srv.otherdb.dbo.demo_sales",
        "SELECT name FROM sys.tables",
        "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES",
        "SELECT sale_id FROM dbo.unknown_table",
        "SELECT xp_cmdshell('whoami') FROM dbo.demo_sales",
        "SELECT * FROM dbo.demo_sales; DROP TABLE dbo.demo_sales",
        "SELECT * FROM dbo.demo_sales; SELECT * FROM dbo.demo_sales",
        "SELECT * FROM dbo.demo_sales WHERE sale_id = 1;--; DROP TABLE dbo.demo_sales",
    ],
)
def test_sql_service_restricted_policy_denials_fail_closed(tmp_path: Path, sql: str) -> None:
    adapter = _adapter(tmp_path, mutate=_restricted())

    async def scenario() -> None:
        with pytest.raises(PluginError) as excinfo:
            await _runtime(adapter).sql.query("demo-sales", sql=sql)
        assert excinfo.value.code == "E_SQL_POLICY"

    asyncio.run(scenario())


def test_sql_service_enforces_inline_row_and_byte_limits(tmp_path: Path) -> None:
    def row_limit(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"]["inline_max_rows"] = 5

    adapter = _adapter(tmp_path, rows=20, mutate=row_limit)

    async def row_scenario() -> None:
        with pytest.raises(PluginError) as excinfo:
            await _runtime(adapter).sql.query("demo-sales", template_id=TEMPLATE_RESULT_ID)
        assert excinfo.value.code == "E_RESOURCE_LIMIT"

    asyncio.run(row_scenario())

    def byte_limit(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"]["inline_max_bytes"] = 1024

    byte_adapter = _adapter(tmp_path / "bytes", rows=200, mutate=byte_limit)

    async def byte_scenario() -> None:
        with pytest.raises(PluginError) as excinfo:
            await _runtime(byte_adapter).sql.query(
                "demo-sales",
                template_id=TEMPLATE_RESULT_ID,
                limits={"max_bytes": 10_000_000},
            )
        assert excinfo.value.code == "E_RESOURCE_LIMIT"

    asyncio.run(byte_scenario())


def test_sql_service_requested_limits_cannot_exceed_policy(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path, rows=20)

    async def scenario() -> None:
        with pytest.raises(PluginError) as excinfo:
            await _runtime(adapter).sql.query(
                "demo-sales",
                template_id=TEMPLATE_RESULT_ID,
                parameters={"territory": None},
                limits={"max_rows": 5},
            )
        assert excinfo.value.code == "E_RESOURCE_LIMIT"

    asyncio.run(scenario())


def test_sql_service_rejects_malformed_arguments(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path)

    async def scenario() -> None:
        runtime = _runtime(adapter)
        cases = [
            ({"template_id": TEMPLATE_RESULT_ID, "sql": "SELECT 1"}, "INVALID_INPUT"),
            (
                {"template_id": TEMPLATE_RESULT_ID, "parameters": ["not", "an", "object"]},
                "INVALID_INPUT",
            ),
            (
                {"template_id": TEMPLATE_RESULT_ID, "limits": {"max_rows": 0}},
                "INVALID_INPUT",
            ),
            ({"template_id": "/bad-id"}, "INVALID_INPUT"),
        ]
        for kwargs, code in cases:
            with pytest.raises(PluginError) as excinfo:
                await runtime.sql.query("demo-sales", **kwargs)
            assert excinfo.value.code == code

    asyncio.run(scenario())
