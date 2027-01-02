from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from comex_worker.connectors.base import QueryBatch, QueryTimings, SqlConnector
from comex_worker.core.config import (
    AppConfig,
    ProcedurePolicy,
    SQLPolicyConfig,
    StorageDestinationConfig,
)
from comex_worker.core.constants import INLINE_OUTPUT_GUIDANCE
from comex_worker.core.errors import (
    AuthorizationError,
    DataProcessingError,
    QueryTimeoutError,
    RequestValidationError,
    ResourceLimitError,
    SqlPolicyError,
)
from comex_worker.processing.artifacts import ArtifactWriter, json_safe
from comex_worker.processing.models import (
    ArtifactManifest,
    ColumnMeta,
    normalize_columns,
    validate_compression,
)
from comex_worker.registry.store import Registry
from comex_worker.security.sql_policy import validate_sql_policy
from comex_worker.security.templates import QueryTemplate, TemplateRegistry
from comex_worker.storage.manager import StorageManager
from comex_worker.tasks.models import (
    ExecutionLimits,
    SqlExtractRequest,
    SqlProcedureRequest,
    SqlQueryRequest,
)

_NO_VALUE = object()


@dataclass(slots=True)
class EffectiveLimits:
    max_rows: int
    max_bytes: int
    timeout_seconds: int
    batch_rows: int


@dataclass(slots=True)
class SqlPlan:
    mode: Literal["template", "restricted", "procedure"]
    resource_id: str
    policy_id: str
    policy: SQLPolicyConfig
    template: QueryTemplate | None = None
    procedure: ProcedurePolicy | None = None
    parameters: dict[str, Any] = field(default_factory=dict)
    sql: str | None = None
    bound: list[Any] = field(default_factory=list)
    watermark: dict[str, Any] | None = None
    procedure_name: str | None = None


def build_sql_plan(
    request: SqlQueryRequest | SqlExtractRequest,
    *,
    policy: SQLPolicyConfig,
    policy_id: str,
    templates: TemplateRegistry,
) -> SqlPlan:
    if request.template_id is not None:
        template = templates.resolve(request.template_id, request.template_version)
        if template.resource_id != policy.resource_id or template.policy_id != policy_id:
            raise SqlPolicyError("Query template is not authorized by the worker's SQL policy")
        if not policy.template_allowed(template.id, template.version):
            raise SqlPolicyError("Query template is not listed in the SQL policy")
        parameters = dict(request.parameters)
        watermark_meta: dict[str, Any] | None = None
        range_spec = getattr(request, "watermark", None)
        if range_spec is not None:
            if template.watermark is None:
                raise RequestValidationError("Query template does not declare watermark parameters")
            for value, parameter_name, label in (
                (range_spec.since, template.watermark.since_parameter, "since"),
                (range_spec.until, template.watermark.until_parameter, "until"),
            ):
                if value is None:
                    continue
                if parameter_name in parameters:
                    raise RequestValidationError(
                        f"Watermark {label} conflicts with parameter {parameter_name!r}"
                    )
                parameters[parameter_name] = value
            watermark_meta = {
                "column": template.watermark.column,
                "since": range_spec.since,
                "until": range_spec.until,
            }
        resolved = template.validate_parameters(parameters)
        if template.pagination is not None:
            pagination = template.pagination
            if resolved.get(pagination.parameter) is not None:
                raise RequestValidationError("Pagination parameter is managed by the worker")
            resolved[pagination.parameter] = None
            if pagination.limit_parameter is not None:
                if resolved.get(pagination.limit_parameter) is not None:
                    raise RequestValidationError(
                        "Pagination limit parameter is managed by the worker"
                    )
                resolved[pagination.limit_parameter] = None
        return SqlPlan(
            mode="template",
            resource_id=policy.resource_id,
            policy_id=policy_id,
            policy=policy,
            template=template,
            parameters=resolved,
            watermark=watermark_meta,
        )
    if request.sql is None:
        raise RequestValidationError("Provide exactly one of template_id or sql")
    if not policy.allow_restricted_sql:
        raise SqlPolicyError("Restricted read-only SQL mode is disabled by the worker's SQL policy")
    validate_sql_policy(request.sql, policy)
    return SqlPlan(
        mode="restricted",
        resource_id=policy.resource_id,
        policy_id=policy_id,
        policy=policy,
        sql=request.sql,
    )


def build_procedure_plan(
    request: SqlProcedureRequest,
    *,
    policy: SQLPolicyConfig,
    policy_id: str,
) -> SqlPlan:
    if not policy.allow_procedures:
        raise SqlPolicyError("Stored procedure mode is disabled by the worker's SQL policy")
    procedure = policy.procedure_allowed(request.procedure)
    if procedure is None:
        raise SqlPolicyError("Stored procedure is not authorized by the SQL policy")
    allowed_names = {param.name for param in procedure.parameters}
    extra = set(request.arguments) - allowed_names
    if extra:
        raise RequestValidationError(
            "Unknown procedure arguments: " + ", ".join(sorted(str(name) for name in extra))
        )
    schema, name = procedure.name.split(".", 1)
    clauses: list[str] = []
    bound: list[Any] = []
    for spec in procedure.parameters:
        if spec.name in request.arguments:
            value = spec.validate_value(request.arguments[spec.name])
        elif spec.default is not None:
            value = spec.validate_value(spec.default)
        elif spec.required:
            raise RequestValidationError(f"Missing required procedure argument {spec.name!r}")
        else:
            continue
        clauses.append(f"@{spec.name} = ?")
        bound.append(value)
    sql = f"EXEC [{schema}].[{name}]"
    if clauses:
        sql += " " + ", ".join(clauses)
    return SqlPlan(
        mode="procedure",
        resource_id=policy.resource_id,
        policy_id=policy_id,
        policy=policy,
        procedure=procedure,
        sql=sql,
        bound=bound,
        procedure_name=procedure.name,
    )


def effective_limits(
    plan: SqlPlan,
    requested: ExecutionLimits,
    config: AppConfig,
    *,
    inline: bool,
) -> EffectiveLimits:
    template_limits = plan.template.limits if plan.template is not None else None
    row_candidates = [
        plan.policy.inline_max_rows if inline else plan.policy.max_rows,
    ]
    byte_candidates = [
        plan.policy.inline_max_bytes if inline else plan.policy.max_bytes,
    ]
    timeout_candidates = [plan.policy.timeout_seconds, config.limits.max_task_seconds]
    batch_candidates = [config.limits.max_batch_rows, plan.policy.max_batch_rows]
    if template_limits is not None:
        if template_limits.max_rows is not None:
            row_candidates.append(template_limits.max_rows)
        if template_limits.max_bytes is not None:
            byte_candidates.append(template_limits.max_bytes)
        if template_limits.timeout_seconds is not None:
            timeout_candidates.append(template_limits.timeout_seconds)
        if template_limits.batch_rows is not None:
            batch_candidates.append(template_limits.batch_rows)
    if requested.max_rows is not None:
        row_candidates.append(requested.max_rows)
    if requested.max_bytes is not None:
        byte_candidates.append(requested.max_bytes)
    if requested.timeout_seconds is not None:
        timeout_candidates.append(requested.timeout_seconds)
    if requested.batch_rows is not None:
        batch_candidates.append(requested.batch_rows)
    max_rows = max(1, min(row_candidates))
    max_bytes = max(1024, min(byte_candidates))
    timeout_seconds = max(1, min(timeout_candidates))
    batch_rows = max(1, min([*batch_candidates, max_rows]))
    return EffectiveLimits(
        max_rows=max_rows,
        max_bytes=max_bytes,
        timeout_seconds=timeout_seconds,
        batch_rows=batch_rows,
    )


def render_statement(
    plan: SqlPlan,
    *,
    after_key: Any = _NO_VALUE,
    page_size: int | None = None,
) -> tuple[str, list[Any]]:
    if plan.mode == "template":
        assert plan.template is not None
        parameters = dict(plan.parameters)
        pagination = plan.template.pagination
        if pagination is not None:
            parameters[pagination.parameter] = None if after_key is _NO_VALUE else after_key
            if pagination.limit_parameter is not None:
                if page_size is None:
                    raise DataProcessingError("Pagination limit parameter requires a page size")
                parameters[pagination.limit_parameter] = page_size
        return plan.template.render(parameters)
    if plan.sql is None:
        raise DataProcessingError("SQL plan has no statement")
    return plan.sql, list(plan.bound)


def _columns_key(columns: list[ColumnMeta]) -> tuple[tuple[Any, ...], ...]:
    return tuple((column.name, column.type, column.precision, column.scale) for column in columns)


async def _close_stream(stream: Any) -> None:
    aclose = getattr(stream, "aclose", None)
    if callable(aclose):
        try:
            await aclose()
        except Exception:
            pass


async def _single_stream(
    plan: SqlPlan,
    limits: EffectiveLimits,
    connector: SqlConnector,
    timings: QueryTimings,
    *,
    after_key: Any = _NO_VALUE,
    page_size: int | None = None,
) -> AsyncIterator[QueryBatch]:
    sql, bound = render_statement(plan, after_key=after_key, page_size=page_size)
    stream = connector.stream(
        sql,
        bound,
        batch_rows=limits.batch_rows,
        timeout_seconds=limits.timeout_seconds,
        timings=timings,
    )
    columns: list[ColumnMeta] | None = None
    key: tuple[tuple[Any, ...], ...] | None = None
    saw_batch = False
    try:
        async for batch in stream:
            saw_batch = True
            normalized = normalize_columns(batch.columns)
            batch_key = _columns_key(normalized)
            if columns is None:
                columns = normalized
                key = batch_key
            elif key != batch_key:
                raise DataProcessingError("SQL result schema changed between batches")
            for row in batch.rows:
                if len(row) != len(columns):
                    raise DataProcessingError("SQL result row width changed between batches")
            yield QueryBatch(columns=normalized, rows=list(batch.rows))
    finally:
        await _close_stream(stream)
    if not saw_batch or columns is None:
        raise DataProcessingError("SQL connector returned no result schema")


def _find_key_index(columns: list[ColumnMeta], key_column: str) -> int:
    for index, column in enumerate(columns):
        if column.name == key_column:
            return index
    raise DataProcessingError(
        f"Keyset pagination key column {key_column!r} is not present in the SQL result"
    )


async def _keyset_batches(
    plan: SqlPlan,
    limits: EffectiveLimits,
    connector: SqlConnector,
    timings: QueryTimings,
) -> AsyncIterator[QueryBatch]:
    assert plan.template is not None and plan.template.pagination is not None
    pagination = plan.template.pagination
    page_size = max(1, min(pagination.page_size, limits.max_rows))
    batch_rows = max(1, min(limits.batch_rows, page_size))
    columns: list[ColumnMeta] | None = None
    columns_key: tuple[tuple[Any, ...], ...] | None = None
    key_index: int | None = None
    after_key: Any = None
    yielded_schema = False
    total_yielded = 0
    while True:
        page_start_key = after_key
        sql, bound = render_statement(plan, after_key=after_key, page_size=page_size)
        stream = connector.stream(
            sql,
            bound,
            batch_rows=batch_rows,
            timeout_seconds=limits.timeout_seconds,
            timings=timings,
        )
        page_rows = 0
        saw_batch = False
        try:
            async for batch in stream:
                saw_batch = True
                normalized = normalize_columns(batch.columns)
                batch_key = _columns_key(normalized)
                if columns is None:
                    columns = normalized
                    columns_key = batch_key
                    key_index = _find_key_index(columns, pagination.key_column)
                elif columns_key != batch_key:
                    raise DataProcessingError("SQL result schema changed between pages")
                if key_index is None:
                    raise DataProcessingError("Keyset pagination key column is unavailable")
                rows = list(batch.rows)
                if not rows:
                    continue
                remaining = page_size - page_rows
                if remaining <= 0:
                    break
                if len(rows) > remaining:
                    rows = rows[:remaining]
                for row in rows:
                    if len(row) != len(columns):
                        raise DataProcessingError("SQL result row width changed between pages")
                last_key = rows[-1][key_index]
                if last_key is None:
                    raise DataProcessingError("Keyset pagination key value is null")
                after_key = last_key
                yield QueryBatch(columns=columns, rows=rows)
                yielded_schema = True
                page_rows += len(rows)
                total_yielded += len(rows)
                if page_rows >= page_size:
                    break
            if not saw_batch:
                raise DataProcessingError("SQL connector returned no result schema")
        finally:
            await _close_stream(stream)
        if columns is None:
            raise DataProcessingError("SQL connector returned no result schema")
        if not yielded_schema:
            yield QueryBatch(columns=columns, rows=[])
            yielded_schema = True
            break
        if page_rows < page_size:
            break
        if total_yielded >= limits.max_rows:
            break
        if after_key == page_start_key:
            raise DataProcessingError("Keyset pagination key did not advance")


async def iter_plan_batches(
    plan: SqlPlan,
    limits: EffectiveLimits,
    connector: SqlConnector,
    timings: QueryTimings,
) -> AsyncIterator[QueryBatch]:
    if plan.template is not None and plan.template.pagination is not None:
        if not connector.supports_pagination:
            raise DataProcessingError("Keyset pagination is not supported by this connector")
        async for batch in _keyset_batches(plan, limits, connector, timings):
            yield batch
        return
    async for batch in _single_stream(plan, limits, connector, timings):
        yield batch


def with_watermark_tracking(
    batches: AsyncIterator[QueryBatch], column: str, meta: dict[str, Any]
) -> AsyncIterator[QueryBatch]:
    async def tracked() -> AsyncIterator[QueryBatch]:
        best: Any = None
        async for batch in batches:
            columns = normalize_columns(batch.columns)
            try:
                index = next(i for i, item in enumerate(columns) if item.name == column)
            except StopIteration:
                index = -1
            if index >= 0:
                for row in batch.rows:
                    value = row[index]
                    if value is None:
                        continue
                    try:
                        if best is None or value > best:
                            best = value
                    except TypeError:
                        continue
            yield batch
        meta["max_value"] = json_safe(best) if best is not None else None

    return tracked()


async def collect_inline(
    plan: SqlPlan,
    limits: EffectiveLimits,
    connector: SqlConnector,
    timings: QueryTimings,
) -> tuple[list[ColumnMeta], list[list[Any]], int]:
    columns: list[ColumnMeta] | None = None
    rows: list[list[Any]] = []
    row_count = 0
    approx_bytes = 0
    try:
        async with asyncio.timeout(limits.timeout_seconds):
            async for batch in iter_plan_batches(plan, limits, connector, timings):
                normalized = normalize_columns(batch.columns)
                if columns is None:
                    columns = normalized
                for row in batch.rows:
                    if len(row) != len(columns):
                        raise DataProcessingError("SQL result row width changed between batches")
                    if row_count + 1 > limits.max_rows:
                        raise ResourceLimitError(
                            "Query result exceeded the inline row limit; " + INLINE_OUTPUT_GUIDANCE
                        )
                    safe_row = [json_safe(value) for value in row]
                    approx_bytes += (
                        len(
                            json.dumps(
                                safe_row,
                                ensure_ascii=False,
                                separators=(",", ":"),
                                allow_nan=False,
                            ).encode("utf-8")
                        )
                        + 2
                    )
                    if approx_bytes > limits.max_bytes:
                        raise ResourceLimitError(
                            "Query result exceeded the inline byte limit; " + INLINE_OUTPUT_GUIDANCE
                        )
                    rows.append(safe_row)
                    row_count += 1
    except TimeoutError as exc:
        raise QueryTimeoutError("SQL execution exceeded the configured time limit") from exc
    if columns is None:
        raise DataProcessingError("SQL connector returned no result schema")
    exact_bytes = len(
        json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    )
    if exact_bytes > limits.max_bytes:
        raise ResourceLimitError(
            "Query result exceeded the inline byte limit; " + INLINE_OUTPUT_GUIDANCE
        )
    return columns, rows, row_count


def artifact_id_for(task_type: str, idempotency_key: str) -> str:
    digest = hashlib.sha256(f"{task_type}:{idempotency_key}".encode()).hexdigest()[:24]
    return f"art_{digest}"


def effective_ttl(destination: StorageDestinationConfig, requested_seconds: int | None) -> int:
    ttl = requested_seconds if requested_seconds is not None else destination.default_ttl_seconds
    return max(60, min(ttl, destination.max_ttl_seconds))


def authorize_destination(
    config: AppConfig,
    *,
    destination_id: str,
    resource_id: str,
    format_name: str,
) -> StorageDestinationConfig:
    destination = config.destination(destination_id)
    wildcard = "*" in destination.allowed_resources and resource_id in config.resources
    if resource_id not in destination.allowed_resources and not wildcard:
        raise AuthorizationError("Storage destination is not authorized for this resource")
    if format_name not in destination.allowed_formats:
        raise AuthorizationError("Output format is not allowed for this storage destination")
    return destination


def validate_artifact_options(format_name: str, compression: str) -> None:
    try:
        validate_compression(format_name, compression)
    except ValueError as exc:
        raise RequestValidationError(str(exc)) from exc


async def timed_batches(
    batches: AsyncIterator[QueryBatch], timeout_seconds: int
) -> AsyncIterator[QueryBatch]:
    try:
        async with asyncio.timeout(timeout_seconds):
            async for batch in batches:
                yield batch
    except TimeoutError as exc:
        raise QueryTimeoutError("SQL execution exceeded the configured time limit") from exc


async def write_artifact_from_batches(
    *,
    batches: AsyncIterator[QueryBatch],
    limits: EffectiveLimits,
    storage: StorageManager,
    registry: Registry,
    destination: StorageDestinationConfig,
    artifact_id: str,
    format_name: str,
    compression: str,
    ttl_seconds: int,
    resource_id: str | None,
    worker_id: str,
    manifest_fields: dict[str, Any],
    timings: dict[str, float],
    total_started: float,
) -> ArtifactManifest:
    validate_artifact_options(format_name, compression)
    scope = resource_id or "data"
    object_key = storage.object_key(destination.id, scope, artifact_id, format_name, compression)
    staging = await asyncio.to_thread(
        storage.prepare_staging, destination.id, artifact_id, format_name, compression
    )
    max_bytes = limits.max_bytes
    if destination.max_object_bytes is not None:
        max_bytes = min(max_bytes, destination.max_object_bytes)
    writer: ArtifactWriter | None = None
    columns: list[ColumnMeta] | None = None
    columns_key: tuple[tuple[Any, ...], ...] | None = None
    cleanup_required = True
    try:
        async for batch in batches:
            normalized = normalize_columns(batch.columns)
            batch_key = _columns_key(normalized)
            if columns is None:
                columns = normalized
                columns_key = batch_key
                writer = ArtifactWriter(
                    staging,
                    format_name,
                    compression,
                    columns,
                    max_rows=limits.max_rows,
                    max_bytes=max_bytes,
                )
            elif columns_key != batch_key:
                raise DataProcessingError("Result schema changed while writing an artifact")
            if batch.rows:
                assert writer is not None
                await asyncio.to_thread(writer.write_rows, list(batch.rows))
        if writer is None or columns is None:
            raise DataProcessingError("No result schema available for artifact output")
        write_started = time.perf_counter()
        stats = await asyncio.to_thread(writer.close)
        timings["artifact_write_ms"] = round((time.perf_counter() - write_started) * 1000.0, 3)
        extracted_at = datetime.now(UTC)
        manifest_payload: dict[str, Any] = dict(manifest_fields)
        manifest_payload.update(
            {
                "artifact_id": artifact_id,
                "artifact_ref": storage.artifact_ref(destination.id, object_key),
                "destination_id": destination.id,
                "format": format_name,
                "compression": compression,
                "row_count": stats.row_count,
                "size_bytes": stats.size_bytes,
                "sha256": stats.sha256,
                "schema": {"columns": [column.model_dump() for column in columns]},
                "extracted_at": extracted_at,
                "processing_duration_ms": round((time.perf_counter() - total_started) * 1000.0, 3),
                "expires_at": extracted_at + timedelta(seconds=ttl_seconds),
                "resource_id": resource_id,
            }
        )
        manifest = ArtifactManifest.model_validate(manifest_payload)
        upload_started = time.perf_counter()
        await asyncio.to_thread(
            storage.commit,
            staging,
            destination.id,
            object_key,
            format_name=format_name,
            sha256=stats.sha256,
        )
        timings["artifact_upload_ms"] = round((time.perf_counter() - upload_started) * 1000.0, 3)
        cleanup_required = False
        await asyncio.to_thread(
            registry.register_artifact,
            manifest.model_dump(mode="json", by_alias=True),
            destination_id=destination.id,
            object_key=object_key,
            worker_id=worker_id,
        )
        return manifest
    except BaseException:
        if writer is not None:
            await asyncio.to_thread(writer.abort)
        if cleanup_required:
            await asyncio.to_thread(storage.abort_staging, staging)
        raise
