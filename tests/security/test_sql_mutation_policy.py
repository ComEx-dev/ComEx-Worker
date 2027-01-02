from __future__ import annotations

from decimal import Decimal
from typing import Any

import pytest
from pydantic import ValidationError

from comex_worker.core.config import SQLPolicyConfig
from comex_worker.core.errors import RequestValidationError, SqlPolicyError
from comex_worker.security.sql_mutation import MutationRequest, build_mutation_plan


def policy(**overrides: Any) -> SQLPolicyConfig:
    values: dict[str, Any] = {
        "resource_id": "demo-sales",
        "allowed_schemas": ["dbo"],
        "allowed_tables": ["dbo.orders"],
        "allow_updates": True,
        "allow_upserts": True,
        "allow_deletes": True,
    }
    values.update(overrides)
    return SQLPolicyConfig(**values)


def request(operation: str, **overrides: Any) -> MutationRequest:
    values: dict[str, Any] = {
        "resource_id": "demo-sales",
        "table": "dbo.orders",
        "key": {"order_id": 1},
    }
    if operation != "delete":
        values["values"] = {"status": "open"}
    values.update(overrides)
    return MutationRequest(**values)


@pytest.mark.parametrize("operation", ["update", "upsert", "delete"])
def test_allowed_mutations_parameterize_values_and_use_allowlisted_table(operation: str) -> None:
    key_injection = "7; DROP TABLE dbo.orders; --"
    value_injection = "open'); DELETE FROM dbo.orders; --"
    payload: dict[str, Any] = {"key": {"order_id": key_injection}}
    if operation != "delete":
        payload["values"] = {"status": value_injection}

    plan = build_mutation_plan(
        request(operation, **payload),
        operation=operation,  # type: ignore[arg-type]
        policy=policy(),
        policy_id="write-policy",
    )

    assert plan.operation == operation
    assert plan.table == "dbo.orders"
    assert "[dbo].[orders]" in plan.sql
    assert key_injection not in plan.sql
    assert value_injection not in plan.sql
    assert plan.sql.count("?") == len(plan.bound)
    assert key_injection in plan.bound
    if operation != "delete":
        assert value_injection in plan.bound


@pytest.mark.parametrize(
    ("operation", "permission"),
    [
        ("update", "allow_updates"),
        ("upsert", "allow_upserts"),
        ("delete", "allow_deletes"),
    ],
)
def test_disabled_mutation_permission_fails_closed(operation: str, permission: str) -> None:
    with pytest.raises(SqlPolicyError, match=f"SQL {operation} is disabled"):
        build_mutation_plan(
            request(operation),
            operation=operation,  # type: ignore[arg-type]
            policy=policy(**{permission: False}),
            policy_id="write-policy",
        )


@pytest.mark.parametrize("table", ["dbo.other", "dbo.Orders", "sys.tables"])
def test_unauthorized_mutation_table_fails_closed(table: str) -> None:
    with pytest.raises(SqlPolicyError, match="Table is not authorized"):
        build_mutation_plan(
            request("update", table=table),
            operation="update",
            policy=policy(),
            policy_id="write-policy",
        )


def test_mutation_resource_mismatch_fails_closed() -> None:
    with pytest.raises(SqlPolicyError, match="resource is not authorized"):
        build_mutation_plan(
            request("update", resource_id="other-sales"),
            operation="update",
            policy=policy(),
            policy_id="write-policy",
        )


def test_wildcard_allowlists_mutation_obeys_allowed_schema_and_system_denial() -> None:
    schema_scoped = policy(allowed_schemas=["sales"], allowed_tables=["*"])
    plan = build_mutation_plan(
        request("update", table="sales.orders"),
        operation="update",
        policy=schema_scoped,
        policy_id="write-policy",
    )
    assert plan.table == "sales.orders"
    for table in ("dbo.orders", "sys.objects", "INFORMATION_SCHEMA.TABLES"):
        with pytest.raises(SqlPolicyError, match="Table is not authorized"):
            build_mutation_plan(
                request("update", table=table),
                operation="update",
                policy=schema_scoped,
                policy_id="write-policy",
            )
    any_schema = policy(allowed_schemas=["*"], allowed_tables=["*"])
    with pytest.raises(SqlPolicyError, match="Table is not authorized"):
        build_mutation_plan(
            request("update", table="sys.objects"),
            operation="update",
            policy=any_schema,
            policy_id="write-policy",
        )


@pytest.mark.parametrize(
    "table",
    [
        "dbo.orders; DROP TABLE dbo.orders --",
        "dbo.orders WHERE 1 = 1 --",
        "otherdb.dbo.orders",
        "dbo.[orders]",
        "sys.tables;--",
    ],
)
def test_invalid_mutation_table_identifiers_rejected_by_model(table: str) -> None:
    with pytest.raises(ValidationError):
        request("update", table=table)


@pytest.mark.parametrize(
    "columns",
    [
        {"order_id; DROP TABLE dbo.orders --": 1},
        {"order id": 1},
        {"order_id]": 1},
    ],
)
def test_injected_mutation_column_identifiers_rejected_by_model(columns: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        request("update", key=columns)


def test_mutation_request_rejects_extra_sql_field() -> None:
    with pytest.raises(ValidationError):
        request("update", sql="DROP TABLE dbo.orders")


@pytest.mark.parametrize(
    ("operation", "overrides", "message"),
    [
        ("update", {"key": {"order_id": None}}, "key values must not be null"),
        ("update", {"values": {"status": ["open"]}}, "must be a scalar SQL parameter"),
        ("update", {"values": {"status": {"nested": 1}}}, "must be a scalar SQL parameter"),
        ("update", {"values": {"status": float("nan")}}, "must be a finite SQL parameter"),
        ("upsert", {"values": {"status": Decimal("NaN")}}, "must be a finite SQL parameter"),
        ("delete", {"values": {"status": "open"}}, "values are not valid for delete"),
        ("update", {"values": None}, "values are required"),
        ("upsert", {"values": {"order_id": 2}}, "key and values columns must not overlap"),
    ],
)
def test_invalid_mutation_payloads_fail_closed(
    operation: str, overrides: dict[str, Any], message: str
) -> None:
    payload = request(operation, **overrides)
    with pytest.raises(RequestValidationError, match=message):
        build_mutation_plan(
            payload,
            operation=operation,  # type: ignore[arg-type]
            policy=policy(),
            policy_id="write-policy",
        )
