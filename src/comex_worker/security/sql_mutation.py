from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from comex_worker.core.config import SQLPolicyConfig
from comex_worker.core.constants import SYSTEM_SCHEMAS
from comex_worker.core.errors import RequestValidationError, SqlPolicyError
from comex_worker.core.parameters import validate_schema_table, validate_sql_identifier

MutationOperation = Literal["update", "upsert", "delete"]
_SCALAR_TYPES = (str, int, float, bool, bytes, Decimal, date, datetime)
_RESOURCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")


class MutationLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timeout_seconds: int | None = Field(default=None, ge=1, le=3600)


class MutationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_id: str
    table: str
    key: dict[str, Any] = Field(min_length=1, max_length=64)
    values: dict[str, Any] | None = Field(default=None, max_length=64)
    limits: MutationLimits = Field(default_factory=MutationLimits)

    @field_validator("resource_id")
    @classmethod
    def validate_resource_id(cls, value: str) -> str:
        if not _RESOURCE_ID_RE.fullmatch(value):
            raise ValueError("resource_id is invalid")
        return value

    @field_validator("table")
    @classmethod
    def validate_table(cls, value: str) -> str:
        if not validate_schema_table(value):
            raise ValueError("table must be schema.name")
        return value

    @field_validator("key", "values")
    @classmethod
    def validate_columns(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        if value is None:
            return None
        for column in value:
            if not isinstance(column, str) or not validate_sql_identifier(column):
                raise ValueError("mutation column identifier is invalid")
        return value


@dataclass(slots=True)
class MutationPlan:
    operation: MutationOperation
    resource_id: str
    policy_id: str
    table: str
    sql: str
    bound: list[Any]


def _quote(name: str) -> str:
    return f"[{name}]"


def _validate_scalar(value: Any, label: str) -> None:
    if value is None:
        return
    if isinstance(value, float) and not math.isfinite(value):
        raise RequestValidationError(f"{label} must be a finite SQL parameter")
    if isinstance(value, Decimal) and not value.is_finite():
        raise RequestValidationError(f"{label} must be a finite SQL parameter")
    if not isinstance(value, _SCALAR_TYPES):
        raise RequestValidationError(f"{label} must be a scalar SQL parameter")


def build_mutation_plan(
    request: MutationRequest,
    *,
    operation: MutationOperation,
    policy: SQLPolicyConfig,
    policy_id: str,
) -> MutationPlan:
    if policy.resource_id != request.resource_id:
        raise SqlPolicyError("Mutation resource is not authorized by the SQL policy")
    permissions = {
        "update": policy.allow_updates,
        "upsert": policy.allow_upserts,
        "delete": policy.allow_deletes,
    }
    if not permissions[operation]:
        raise SqlPolicyError(f"SQL {operation} is disabled by the worker's SQL policy")
    table = request.table
    schema = table.split(".", 1)[0]
    table_allowed = table in policy.allowed_tables or (
        "*" in policy.allowed_tables
        and schema.lower() not in SYSTEM_SCHEMAS
        and (schema in policy.allowed_schemas or "*" in policy.allowed_schemas)
    )
    if not table_allowed:
        raise SqlPolicyError("Table is not authorized for mutation by the SQL policy")
    key = request.key
    values = request.values
    key_columns = list(key)
    for column in key_columns:
        if key[column] is None:
            raise RequestValidationError("key values must not be null")
        _validate_scalar(key[column], "key value")
    name = table.split(".", 1)[1]
    table_sql = f"[{schema}].[{name}]"
    if operation == "delete":
        if values is not None:
            raise RequestValidationError("values are not valid for delete")
        where = " AND ".join(f"{_quote(column)} = ?" for column in key_columns)
        return MutationPlan(
            operation=operation,
            resource_id=request.resource_id,
            policy_id=policy_id,
            table=table,
            sql=f"DELETE FROM {table_sql} WHERE {where}",  # noqa: S608
            bound=[key[column] for column in key_columns],
        )
    if not values:
        raise RequestValidationError("values are required for update and upsert")
    value_columns = list(values)
    for column in value_columns:
        _validate_scalar(values[column], "value")
    if operation == "update":
        set_clause = ", ".join(f"{_quote(column)} = ?" for column in value_columns)
        where = " AND ".join(f"{_quote(column)} = ?" for column in key_columns)
        return MutationPlan(
            operation=operation,
            resource_id=request.resource_id,
            policy_id=policy_id,
            table=table,
            sql=f"UPDATE {table_sql} SET {set_clause} WHERE {where}",  # noqa: S608
            bound=[values[column] for column in value_columns]
            + [key[column] for column in key_columns],
        )
    overlap = set(key_columns) & set(value_columns)
    if overlap:
        raise RequestValidationError("upsert key and values columns must not overlap")
    insert_columns = key_columns + value_columns
    source = ", ".join(f"? AS {_quote(column)}" for column in insert_columns)
    on_clause = " AND ".join(
        f"target.{_quote(column)} = source.{_quote(column)}" for column in key_columns
    )
    update_clause = ", ".join(
        f"target.{_quote(column)} = source.{_quote(column)}" for column in value_columns
    )
    insert_list = ", ".join(_quote(column) for column in insert_columns)
    insert_values = ", ".join(f"source.{_quote(column)}" for column in insert_columns)
    # Identifiers are validated allowlist names and all values are bound parameters.
    sql = (
        f"MERGE INTO {table_sql} AS target USING (SELECT {source}) AS source "  # noqa: S608
        f"ON {on_clause} WHEN MATCHED THEN UPDATE SET {update_clause} "
        f"WHEN NOT MATCHED THEN INSERT ({insert_list}) VALUES ({insert_values});"
    )
    return MutationPlan(
        operation=operation,
        resource_id=request.resource_id,
        policy_id=policy_id,
        table=table,
        sql=sql,
        bound=[key[column] for column in key_columns]
        + [values[column] for column in value_columns],
    )
