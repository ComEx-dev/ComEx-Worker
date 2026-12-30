from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from comex_worker.connectors.base import PoolStats, QueryBatch, QueryTimings, SqlConnector
from comex_worker.core.config import SQLPolicyConfig, load_config
from comex_worker.core.errors import (
    DatabaseConnectionError,
    RequestValidationError,
    SqlExecutionError,
    SqlPolicyError,
)
from comex_worker.plugin_api import PluginError
from comex_worker.plugins import runtime as plugin_runtime
from comex_worker.plugins.runtime import RuntimeAdapter
from comex_worker.security.sql_mutation import MutationRequest, build_mutation_plan
from tests.helpers import write_project
from tests.unit.test_plugin_install import WORKER_UUID

PLUGIN_ID = "cw.plugin.tasks"
TABLE = "dbo.demo_sales"


class _FakeConnector(SqlConnector):
    def __init__(self, affected: int = 1) -> None:
        self.resource_id = "demo-sales"
        self.affected = affected
        self.writes: list[tuple[str, list[Any], int]] = []
        self.probes = 0
        self.probe_latency = 4.5
        self.error: Exception | None = None
        self.probe_error: Exception | None = None

    async def probe(self) -> float:
        self.probes += 1
        if self.probe_error is not None:
            raise self.probe_error
        return self.probe_latency

    async def stream(
        self,
        sql: str,
        params: Any,
        *,
        batch_rows: int,
        timeout_seconds: int,
        timings: QueryTimings,
    ) -> Any:
        del sql, params, batch_rows, timeout_seconds, timings
        raise AssertionError("stream is not used by mutation tests")
        yield QueryBatch(columns=[], rows=[])

    def pool_stats(self) -> PoolStats:
        return PoolStats(in_use=0, idle=0, max_connections=1, created=1)

    async def aclose(self) -> None:
        return None

    async def execute_write(
        self,
        sql: str,
        params: Any,
        *,
        timeout_seconds: int,
        timings: QueryTimings | None = None,
    ) -> int:
        del timings
        self.writes.append((sql, list(params), timeout_seconds))
        if self.error is not None:
            raise self.error
        return self.affected


def _adapter(tmp_path: Path, *, mutate: Any = None) -> RuntimeAdapter:
    config_path = write_project(tmp_path, mutate=mutate)
    config = load_config(config_path)
    return RuntimeAdapter(
        config,
        worker_id="dev-worker-1",
        worker_instance_id=WORKER_UUID,
        plugin_id=PLUGIN_ID,
        task_definition_name="comex.sql.update",
    )


def _runtime(adapter: RuntimeAdapter) -> Any:
    return adapter.runtime_for_task(
        task_id="task-1", workflow_id="wf-1", idempotency_key="idem-1", correlation_id=None
    )


def _permissions(**flags: bool) -> Any:
    def mutate(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"].update(
            {"allow_updates": True, "allow_upserts": True, "allow_deletes": True, **flags}
        )

    return mutate


def _install_fake(monkeypatch: Any, connector: SqlConnector) -> list[str]:
    created: list[str] = []

    def factory(resource_id: str, resource: Any, secrets: Any) -> SqlConnector:
        del resource, secrets
        created.append(resource_id)
        return connector

    monkeypatch.setattr(plugin_runtime, "create_connector", factory)
    return created


def _policy(**flags: bool) -> SQLPolicyConfig:
    permissions: dict[str, bool] = {
        "allow_updates": True,
        "allow_upserts": True,
        "allow_deletes": True,
        **flags,
    }
    return SQLPolicyConfig(
        resource_id="sales-db",
        allowed_schemas=["dbo"],
        allowed_tables=["dbo.y"],
        allowed_templates=["t1"],
        **permissions,
    )


def test_mutation_plan_builds_parameterized_sql_and_enforces_policy() -> None:
    request = MutationRequest(
        resource_id="sales-db",
        table="dbo.y",
        key={"id": 7},
        values={"name": "north", "amount": 1},
    )
    updated = build_mutation_plan(
        request, operation="update", policy=_policy(), policy_id="sales-read"
    )
    assert updated.sql == "UPDATE [dbo].[y] SET [name] = ?, [amount] = ? WHERE [id] = ?"
    assert updated.bound == ["north", 1, 7]
    assert updated.operation == "update"

    upserted = build_mutation_plan(
        request, operation="upsert", policy=_policy(), policy_id="sales-read"
    )
    assert upserted.sql == (
        "MERGE INTO [dbo].[y] AS target USING (SELECT ? AS [id], ? AS [name], ? AS [amount]) "
        "AS source ON target.[id] = source.[id] WHEN MATCHED THEN UPDATE SET "
        "target.[name] = source.[name], target.[amount] = source.[amount] "
        "WHEN NOT MATCHED THEN INSERT ([id], [name], [amount]) "
        "VALUES (source.[id], source.[name], source.[amount]);"
    )
    assert upserted.bound == [7, "north", 1]

    deleted = build_mutation_plan(
        MutationRequest(resource_id="sales-db", table="dbo.y", key={"id": 7}),
        operation="delete",
        policy=_policy(),
        policy_id="sales-read",
    )
    assert deleted.sql == "DELETE FROM [dbo].[y] WHERE [id] = ?"
    assert deleted.bound == [7]

    for operation, flag in (
        ("update", {"allow_updates": False}),
        ("upsert", {"allow_upserts": False}),
        ("delete", {"allow_deletes": False}),
    ):
        with pytest.raises(SqlPolicyError, match="disabled"):
            build_mutation_plan(
                request
                if operation != "delete"
                else MutationRequest(resource_id="sales-db", table="dbo.y", key={"id": 7}),
                operation=operation,
                policy=_policy(**flag),
                policy_id="sales-read",
            )
    with pytest.raises(SqlPolicyError, match="not authorized"):
        build_mutation_plan(
            MutationRequest(
                resource_id="sales-db", table="dbo.other", key={"id": 7}, values={"a": 1}
            ),
            operation="update",
            policy=_policy(),
            policy_id="sales-read",
        )
    overlapping = MutationRequest(
        resource_id="sales-db", table="dbo.y", key={"id": 7}, values={"id": 8}
    )
    with pytest.raises(RequestValidationError, match="overlap"):
        build_mutation_plan(
            overlapping, operation="upsert", policy=_policy(), policy_id="sales-read"
        )
    with pytest.raises(RequestValidationError, match="scalar"):
        build_mutation_plan(
            MutationRequest(
                resource_id="sales-db", table="dbo.y", key={"id": 7}, values={"a": [1]}
            ),
            operation="update",
            policy=_policy(),
            policy_id="sales-read",
        )
    with pytest.raises(RequestValidationError, match="delete"):
        build_mutation_plan(request, operation="delete", policy=_policy(), policy_id="sales-read")
    with pytest.raises(ValidationError):
        MutationRequest(resource_id="sales-db", table="dbo.y", key={})
    with pytest.raises(ValidationError):
        MutationRequest(resource_id="sales-db", table="dbo.y", key={"bad col": 1})


def test_sql_mutate_executes_allowed_operations_with_bounded_timeout(
    tmp_path: Path, monkeypatch: Any
) -> None:
    adapter = _adapter(tmp_path, mutate=_permissions())
    connector = _FakeConnector(affected=3)
    created = _install_fake(monkeypatch, connector)

    async def scenario() -> None:
        runtime = _runtime(adapter)
        updated = await runtime.sql.mutate(
            operation="update",
            resource_id="demo-sales",
            table=TABLE,
            key={"sale_id": 7},
            values={"territory": "north", "amount": None},
            limits={"timeout_seconds": 30},
        )
        assert updated["operation"] == "update"
        assert updated["table"] == TABLE
        assert updated["resource_id"] == "demo-sales"
        assert updated["affected_rows"] == 3
        assert updated["duration_ms"] >= 0.0
        assert connector.writes[-1] == (
            "UPDATE [dbo].[demo_sales] SET [territory] = ?, [amount] = ? WHERE [sale_id] = ?",
            ["north", None, 7],
            30,
        )
        upserted = await runtime.sql.mutate(
            operation="upsert",
            resource_id="demo-sales",
            table=TABLE,
            key={"sale_id": 7},
            values={"territory": "north"},
            limits={"timeout_seconds": 3600},
        )
        assert upserted["operation"] == "upsert"
        assert connector.writes[-1][0].startswith("MERGE INTO [dbo].[demo_sales] AS target")
        assert connector.writes[-1][1] == [7, "north"]
        assert connector.writes[-1][2] == 120
        deleted = await runtime.sql.mutate(
            operation="delete",
            resource_id="demo-sales",
            table=TABLE,
            key={"sale_id": 7},
        )
        assert deleted["operation"] == "delete"
        assert connector.writes[-1] == (
            "DELETE FROM [dbo].[demo_sales] WHERE [sale_id] = ?",
            [7],
            120,
        )
        assert created == ["demo-sales"]

    asyncio.run(scenario())


def test_sql_mutate_permission_and_table_denials_fail_before_connecting(
    tmp_path: Path, monkeypatch: Any
) -> None:
    connector = _FakeConnector()
    created = _install_fake(monkeypatch, connector)
    cases: list[tuple[Any, dict[str, Any], str]] = [
        (
            None,
            {
                "operation": "update",
                "resource_id": "demo-sales",
                "table": TABLE,
                "key": {"sale_id": 7},
                "values": {"territory": "north"},
            },
            "E_SQL_POLICY",
        ),
        (
            _permissions(allow_updates=False),
            {
                "operation": "update",
                "resource_id": "demo-sales",
                "table": TABLE,
                "key": {"sale_id": 7},
                "values": {"territory": "north"},
            },
            "E_SQL_POLICY",
        ),
        (
            _permissions(allow_upserts=False),
            {
                "operation": "upsert",
                "resource_id": "demo-sales",
                "table": TABLE,
                "key": {"sale_id": 7},
                "values": {"territory": "north"},
            },
            "E_SQL_POLICY",
        ),
        (
            _permissions(allow_deletes=False),
            {
                "operation": "delete",
                "resource_id": "demo-sales",
                "table": TABLE,
                "key": {"sale_id": 7},
            },
            "E_SQL_POLICY",
        ),
        (
            _permissions(),
            {
                "operation": "update",
                "resource_id": "demo-sales",
                "table": "dbo.other",
                "key": {"sale_id": 7},
                "values": {"territory": "north"},
            },
            "E_SQL_POLICY",
        ),
        (
            _permissions(),
            {
                "operation": "delete",
                "resource_id": "other-resource",
                "table": TABLE,
                "key": {"sale_id": 7},
            },
            "E_AUTHORIZATION",
        ),
        (
            _permissions(),
            {
                "operation": "update",
                "resource_id": "demo-sales",
                "table": TABLE,
                "key": {},
                "values": {"territory": "north"},
            },
            "INVALID_INPUT",
        ),
        (
            _permissions(),
            {
                "operation": "update",
                "resource_id": "demo-sales",
                "table": TABLE,
                "key": {"sale_id": 7},
                "values": {"bad col": "north"},
            },
            "INVALID_INPUT",
        ),
        (
            _permissions(),
            {
                "operation": "update",
                "resource_id": "demo-sales",
                "table": TABLE,
                "key": {"sale_id": None},
                "values": {"territory": "north"},
            },
            "E_VALIDATION",
        ),
        (
            _permissions(),
            {
                "operation": "update",
                "resource_id": "demo-sales",
                "table": TABLE,
                "key": {"sale_id": 7},
                "values": {"territory": {"nested": 1}},
            },
            "E_VALIDATION",
        ),
        (
            _permissions(),
            {
                "operation": "delete",
                "resource_id": "demo-sales",
                "table": TABLE,
                "key": {"sale_id": 7},
                "values": {"territory": "north"},
            },
            "E_VALIDATION",
        ),
        (
            _permissions(),
            {
                "operation": "bogus",
                "resource_id": "demo-sales",
                "table": TABLE,
                "key": {"sale_id": 7},
                "values": {"territory": "north"},
            },
            "INVALID_INPUT",
        ),
        (
            _permissions(),
            {
                "operation": "update",
                "resource_id": "demo-sales",
                "table": TABLE,
                "key": {"sale_id": 7},
                "values": {"territory": "north"},
                "limits": {"max_rows": 5},
            },
            "INVALID_INPUT",
        ),
    ]
    for index, (mutate, kwargs, code) in enumerate(cases):
        adapter = _adapter(tmp_path / str(index), mutate=mutate)

        async def scenario(
            adapter: RuntimeAdapter = adapter,
            kwargs: dict[str, Any] = kwargs,
            code: str = code,
        ) -> None:
            with pytest.raises(PluginError) as excinfo:
                await _runtime(adapter).sql.mutate(**kwargs)
            assert excinfo.value.code == code

        asyncio.run(scenario())
    assert created == []
    assert connector.writes == []


def test_sql_mutate_maps_connector_errors(tmp_path: Path, monkeypatch: Any) -> None:
    adapter = _adapter(tmp_path, mutate=_permissions())
    connector = _FakeConnector()
    _install_fake(monkeypatch, connector)

    async def scenario() -> None:
        runtime = _runtime(adapter)
        kwargs = {
            "operation": "delete",
            "resource_id": "demo-sales",
            "table": TABLE,
            "key": {"sale_id": 7},
        }
        connector.error = SqlExecutionError("SQL execution failed")
        with pytest.raises(PluginError) as excinfo:
            await runtime.sql.mutate(**kwargs)
        assert excinfo.value.code == "E_SQL_EXECUTION"
        connector.error = DatabaseConnectionError("Database connection failed")
        with pytest.raises(PluginError) as excinfo:
            await runtime.sql.mutate(**kwargs)
        assert excinfo.value.code == "E_DB_CONNECTION"
        assert excinfo.value.retryable is True

    asyncio.run(scenario())


def test_sql_healthcheck_probes_authorized_resource(tmp_path: Path, monkeypatch: Any) -> None:
    adapter = _adapter(tmp_path)
    connector = _FakeConnector()
    connector.probe_latency = 12.3456
    created = _install_fake(monkeypatch, connector)

    async def scenario() -> None:
        runtime = _runtime(adapter)
        assert await runtime.sql.healthcheck("demo-sales") == {
            "resource_id": "demo-sales",
            "sql_ok": True,
            "latency_ms": 12.346,
        }
        assert connector.probes == 1
        with pytest.raises(PluginError) as excinfo:
            await runtime.sql.healthcheck("other-resource")
        assert excinfo.value.code == "E_AUTHORIZATION"
        assert connector.probes == 1
        with pytest.raises(PluginError) as excinfo:
            await runtime.sql.healthcheck("")
        assert excinfo.value.code == "INVALID_INPUT"
        connector.probe_error = DatabaseConnectionError("Database connection failed")
        with pytest.raises(PluginError) as excinfo:
            await runtime.sql.healthcheck("demo-sales")
        assert excinfo.value.code == "E_DB_CONNECTION"

    asyncio.run(scenario())
    assert created == ["demo-sales"]
