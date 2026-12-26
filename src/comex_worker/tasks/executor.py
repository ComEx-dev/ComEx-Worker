from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

import structlog
from pydantic import BaseModel, ValidationError

from comex_worker.conductor.models import serialized_output_bytes
from comex_worker.connectors.base import QueryBatch, QueryTimings, SqlConnector
from comex_worker.connectors.factory import create_connector
from comex_worker.core.config import AppConfig, WorkerConfig
from comex_worker.core.constants import (
    INLINE_OUTPUT_GUIDANCE,
    MAX_INLINE_RESULT_BYTES,
    TASK_DATA_EXPORT,
    TASK_DATA_TRANSFORM,
    TASK_SQL_EXTRACT,
    TASK_SQL_HEALTHCHECK,
    TASK_SQL_PROCEDURE,
    TASK_SQL_QUERY,
    TASK_WORKER_HEALTHCHECK,
    VERSION,
)
from comex_worker.core.errors import (
    AuthorizationError,
    ComexError,
    ConfigError,
    DataProcessingError,
    InternalError,
    NotFoundError,
    RequestValidationError,
    ResourceLimitError,
    StorageError,
    WorkerRuntimeError,
)
from comex_worker.processing.artifacts import json_safe
from comex_worker.processing.models import ArtifactManifest, normalize_columns
from comex_worker.registry.store import Registry
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.templates import TemplateRegistry
from comex_worker.storage.manager import StorageManager
from comex_worker.tasks.models import (
    TASK_INPUT_MODELS,
    TASK_OUTPUT_MODELS,
    DataExportRequest,
    DataTransformRequest,
)
from comex_worker.tasks.sql_engine import (
    EffectiveLimits,
    SqlPlan,
    artifact_id_for,
    authorize_destination,
    build_procedure_plan,
    build_sql_plan,
    collect_inline,
    effective_limits,
    effective_ttl,
    iter_plan_batches,
    timed_batches,
    validate_artifact_options,
    write_artifact_from_batches,
)
from comex_worker.tasks.transform import (
    artifact_batches_from_path,
    build_transform_plan,
    export_batches,
    transformed_batches,
)

logger = structlog.get_logger(__name__)


def ensure_inline_output_limit(output: dict[str, Any]) -> None:
    if serialized_output_bytes(output) > MAX_INLINE_RESULT_BYTES:
        raise ResourceLimitError(
            "Inline task result exceeds the 65536-byte serialized output limit; "
            + INLINE_OUTPUT_GUIDANCE
        )


@dataclass(slots=True)
class TaskOutcome:
    output: dict[str, Any]
    rows: int = 0
    bytes: int = 0
    template_id: str | None = None
    artifact_id: str | None = None
    timings: dict[str, float] = field(default_factory=dict)


@dataclass(slots=True)
class _ExecutionContext:
    model: BaseModel
    task_id: str
    workflow_id: str
    correlation_id: str | None
    idempotency_key: str
    timings: dict[str, float]
    started: float


def _format_model_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors(include_url=False, include_input=False):
        location = ".".join(str(part) for part in error.get("loc", ()))
        message = error.get("msg", "invalid value")
        parts.append(f"{location}: {message}" if location else message)
    return "Invalid task input: " + "; ".join(parts)


def _with_watermark_tracking(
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


class TaskExecutor:
    def __init__(
        self,
        config: AppConfig,
        worker: WorkerConfig,
        host_id: str,
        registry: Registry,
        templates: TemplateRegistry,
        storage: StorageManager,
        *,
        secrets: SecretResolver | None = None,
        connectors: dict[str, SqlConnector] | None = None,
        connector_factory: Callable[[str, Any], SqlConnector] | None = None,
        runtime_status: dict[str, Any] | None = None,
    ) -> None:
        self.config = config
        self.worker = worker
        self.host_id = host_id
        self.registry = registry
        self.templates = templates
        self.storage = storage
        self.secrets = secrets or SecretResolver()
        self.runtime_status: dict[str, Any] = (
            runtime_status
            if runtime_status is not None
            else {
                "status": "STARTING",
                "conductor_connected": False,
            }
        )
        self.connectors: dict[str, SqlConnector] = {}
        if connectors is not None:
            self.connectors = dict(connectors)
        else:
            for resource_id in worker.resources:
                resource = config.resource(resource_id)
                if connector_factory is not None:
                    self.connectors[resource_id] = connector_factory(resource_id, resource)
                else:
                    self.connectors[resource_id] = create_connector(
                        resource_id, resource, self.secrets
                    )

    def _connector(self, resource_id: str) -> SqlConnector:
        connector = self.connectors.get(resource_id)
        if connector is None:
            raise AuthorizationError("Resource is not enabled on this worker")
        return connector

    def _policy(self, resource_id: str) -> tuple[Any, str]:
        try:
            return self.config.policy_for(self.worker.id, resource_id)
        except ConfigError as exc:
            raise AuthorizationError("Resource is not authorized for this worker") from exc

    async def execute(
        self,
        task_type: str,
        input_data: dict[str, Any],
        *,
        task_id: str,
        workflow_id: str,
        correlation_id: str | None,
        idempotency_key: str,
    ) -> TaskOutcome:
        if task_type not in self.worker.task_types:
            raise AuthorizationError("Task type is not enabled on this worker")
        input_model = TASK_INPUT_MODELS.get(task_type)
        if input_model is None:
            raise ConfigError("Task type is not registered in this worker version")
        started = time.perf_counter()
        timings: dict[str, float] = {}
        try:
            validated = input_model.model_validate(input_data)
        except ValidationError as exc:
            raise RequestValidationError(_format_model_error(exc)) from exc
        timings["validation_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
        context = _ExecutionContext(
            model=validated,
            task_id=task_id,
            workflow_id=workflow_id,
            correlation_id=correlation_id or getattr(validated, "correlation_id", None),
            idempotency_key=idempotency_key,
            timings=timings,
            started=started,
        )
        try:
            if task_type == TASK_SQL_QUERY:
                outcome = await self._sql_query(context)
            elif task_type == TASK_SQL_EXTRACT:
                outcome = await self._sql_extract(context)
            elif task_type == TASK_SQL_PROCEDURE:
                outcome = await self._sql_procedure(context)
            elif task_type == TASK_SQL_HEALTHCHECK:
                outcome = await self._sql_healthcheck(context)
            elif task_type == TASK_DATA_TRANSFORM:
                outcome = await self._data_transform(context)
            elif task_type == TASK_DATA_EXPORT:
                outcome = await self._data_export(context)
            elif task_type == TASK_WORKER_HEALTHCHECK:
                outcome = await self._worker_healthcheck(context)
            else:  # pragma: no cover - guarded by config validation
                raise ConfigError("Task type is not implemented")
        except ComexError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(
                "task_executor_unexpected_error",
                error_type=type(exc).__name__,
                task_type=task_type,
                task_id=task_id,
            )
            raise InternalError("Unexpected task execution error") from exc
        timings["total_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
        outcome.timings = timings
        output_model = TASK_OUTPUT_MODELS[task_type]
        try:
            validated_output = output_model.model_validate(outcome.output)
        except ValidationError as exc:
            logger.error(
                "task_output_contract_violation",
                task_type=task_type,
                task_id=task_id,
                detail=_format_model_error(exc),
            )
            raise WorkerRuntimeError("Task produced an output that violates its contract") from exc
        outcome.output = validated_output.model_dump(mode="json", by_alias=True)
        ensure_inline_output_limit(outcome.output)
        return outcome

    # ---- SQL query / procedure helpers -----------------------------------
    async def _collect_sql_result(
        self, context: _ExecutionContext, plan: SqlPlan, limits: EffectiveLimits
    ) -> tuple[list[Any], list[list[Any]], int, int]:
        connector = self._connector(plan.resource_id)
        query_timings = QueryTimings()
        started = time.perf_counter()
        columns, rows, row_count = await collect_inline(plan, limits, connector, query_timings)
        context.timings["query_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
        context.timings["db_connect_ms"] = round(query_timings.db_connect_ms, 3)
        context.timings["sql_execute_ms"] = round(query_timings.sql_execute_ms, 3)
        context.timings["fetch_ms"] = round(query_timings.fetch_ms, 3)
        payload_bytes = len(
            json.dumps(rows, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
                "utf-8"
            )
        )
        return columns, rows, row_count, payload_bytes

    async def _sql_query(self, context: _ExecutionContext) -> TaskOutcome:
        request = cast(Any, context.model)
        policy, policy_id = self._policy(request.resource_id)
        plan = build_sql_plan(request, policy=policy, policy_id=policy_id, templates=self.templates)
        limits = effective_limits(plan, request.limits, self.config, inline=True)
        columns, rows, row_count, payload_bytes = await self._collect_sql_result(
            context, plan, limits
        )
        template = plan.template
        duration_ms = round((time.perf_counter() - context.started) * 1000.0, 3)
        output = {
            "request_id": request.request_id,
            "correlation_id": context.correlation_id,
            "resource_id": request.resource_id,
            "mode": plan.mode,
            "template_id": template.id if template else None,
            "template_version": template.version if template else None,
            "procedure": None,
            "columns": [column.model_dump(mode="json") for column in columns],
            "rows": rows,
            "row_count": row_count,
            "duration_ms": duration_ms,
        }
        return TaskOutcome(
            output=output,
            rows=row_count,
            bytes=payload_bytes,
            template_id=template.id if template else None,
        )

    async def _sql_extract(self, context: _ExecutionContext) -> TaskOutcome:
        request = cast(Any, context.model)
        policy, policy_id = self._policy(request.resource_id)
        plan = build_sql_plan(request, policy=policy, policy_id=policy_id, templates=self.templates)
        limits = effective_limits(plan, request.limits, self.config, inline=False)
        validate_artifact_options(request.output_format, request.compression)
        destination = authorize_destination(
            self.config,
            destination_id=request.destination_id,
            resource_id=request.resource_id,
            format_name=request.output_format,
        )
        ttl = effective_ttl(destination, request.expires_in_seconds)
        artifact_id = artifact_id_for(TASK_SQL_EXTRACT, context.idempotency_key)
        connector = self._connector(request.resource_id)
        query_timings = QueryTimings()
        template = plan.template
        manifest_fields: dict[str, Any] = {
            "mode": plan.mode,
            "template_id": template.id if template else None,
            "template_version": template.version if template else None,
            "procedure": None,
            "watermark": plan.watermark,
            "request_id": request.request_id,
            "source_artifacts": [],
            "operation": "extract",
        }
        batches: AsyncIterator[QueryBatch] = iter_plan_batches(
            plan, limits, connector, query_timings
        )
        if plan.watermark is not None:
            batches = _with_watermark_tracking(
                batches, str(plan.watermark["column"]), plan.watermark
            )
        started_query = time.perf_counter()
        try:
            manifest = await write_artifact_from_batches(
                batches=timed_batches(batches, limits.timeout_seconds),
                limits=limits,
                storage=self.storage,
                registry=self.registry,
                destination=destination,
                artifact_id=artifact_id,
                format_name=request.output_format,
                compression=request.compression,
                ttl_seconds=ttl,
                resource_id=request.resource_id,
                worker_id=self.worker.id,
                manifest_fields=manifest_fields,
                timings=context.timings,
                total_started=context.started,
            )
        finally:
            context.timings["query_ms"] = round((time.perf_counter() - started_query) * 1000.0, 3)
            context.timings["db_connect_ms"] = round(query_timings.db_connect_ms, 3)
            context.timings["sql_execute_ms"] = round(query_timings.sql_execute_ms, 3)
            context.timings["fetch_ms"] = round(query_timings.fetch_ms, 3)
        return TaskOutcome(
            output=manifest.model_dump(mode="json", by_alias=True),
            rows=manifest.row_count,
            bytes=manifest.size_bytes,
            template_id=template.id if template else None,
            artifact_id=artifact_id,
        )

    async def _sql_procedure(self, context: _ExecutionContext) -> TaskOutcome:
        request = cast(Any, context.model)
        policy, policy_id = self._policy(request.resource_id)
        plan = build_procedure_plan(request, policy=policy, policy_id=policy_id)
        inline = request.destination_id is None
        if inline:
            limits = effective_limits(plan, request.limits, self.config, inline=True)
            columns, rows, row_count, payload_bytes = await self._collect_sql_result(
                context, plan, limits
            )
            duration_ms = round((time.perf_counter() - context.started) * 1000.0, 3)
            output = {
                "request_id": request.request_id,
                "correlation_id": context.correlation_id,
                "resource_id": request.resource_id,
                "mode": "procedure",
                "template_id": None,
                "template_version": None,
                "procedure": plan.procedure_name,
                "columns": [column.model_dump(mode="json") for column in columns],
                "rows": rows,
                "row_count": row_count,
                "duration_ms": duration_ms,
            }
            return TaskOutcome(output=output, rows=row_count, bytes=payload_bytes)
        limits = effective_limits(plan, request.limits, self.config, inline=False)
        validate_artifact_options(request.output_format, request.compression)
        destination = authorize_destination(
            self.config,
            destination_id=request.destination_id,
            resource_id=request.resource_id,
            format_name=request.output_format,
        )
        ttl = effective_ttl(destination, request.expires_in_seconds)
        artifact_id = artifact_id_for(TASK_SQL_PROCEDURE, context.idempotency_key)
        connector = self._connector(request.resource_id)
        query_timings = QueryTimings()
        manifest_fields: dict[str, Any] = {
            "mode": "procedure",
            "template_id": None,
            "template_version": None,
            "procedure": plan.procedure_name,
            "watermark": None,
            "request_id": request.request_id,
            "source_artifacts": [],
            "operation": "extract",
        }
        started_query = time.perf_counter()
        try:
            manifest = await write_artifact_from_batches(
                batches=timed_batches(
                    iter_plan_batches(plan, limits, connector, query_timings),
                    limits.timeout_seconds,
                ),
                limits=limits,
                storage=self.storage,
                registry=self.registry,
                destination=destination,
                artifact_id=artifact_id,
                format_name=request.output_format,
                compression=request.compression,
                ttl_seconds=ttl,
                resource_id=request.resource_id,
                worker_id=self.worker.id,
                manifest_fields=manifest_fields,
                timings=context.timings,
                total_started=context.started,
            )
        finally:
            context.timings["query_ms"] = round((time.perf_counter() - started_query) * 1000.0, 3)
            context.timings["db_connect_ms"] = round(query_timings.db_connect_ms, 3)
            context.timings["sql_execute_ms"] = round(query_timings.sql_execute_ms, 3)
            context.timings["fetch_ms"] = round(query_timings.fetch_ms, 3)
        return TaskOutcome(
            output=manifest.model_dump(mode="json", by_alias=True),
            rows=manifest.row_count,
            bytes=manifest.size_bytes,
            artifact_id=artifact_id,
        )

    async def _sql_healthcheck(self, context: _ExecutionContext) -> TaskOutcome:
        request = cast(Any, context.model)
        self._policy(request.resource_id)
        connector = self._connector(request.resource_id)
        started = time.perf_counter()
        latency_ms = await connector.probe()
        context.timings["probe_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
        output = {
            "request_id": request.request_id,
            "resource_id": request.resource_id,
            "sql_ok": True,
            "latency_ms": round(latency_ms, 3),
        }
        return TaskOutcome(output=output, rows=0, bytes=0)

    async def _worker_healthcheck(self, context: _ExecutionContext) -> TaskOutcome:
        request = cast(Any, context.model)
        output = {
            "request_id": request.request_id,
            "worker_id": self.worker.id,
            "host_id": self.host_id,
            "version": VERSION,
            "status": str(self.runtime_status.get("status", "UNKNOWN")),
            "task_types": list(self.worker.task_types),
            "concurrency": int(self.worker.concurrency),
            "resources": list(self.worker.resources),
            "conductor_connected": bool(self.runtime_status.get("conductor_connected", False)),
        }
        return TaskOutcome(output=output)

    # ---- Artifact transform/export ---------------------------------------
    async def _load_artifact(self, artifact_id: str) -> tuple[dict[str, Any], ArtifactManifest]:
        record = await asyncio.to_thread(self.registry.get_artifact, artifact_id)
        if record is None or record.get("manifest") is None:
            raise NotFoundError("Artifact was not found")
        try:
            manifest = ArtifactManifest.model_validate(record["manifest"])
        except Exception as exc:
            raise DataProcessingError("Stored artifact manifest is invalid") from exc
        if manifest.expires_at <= datetime.now(UTC):
            raise NotFoundError("Artifact has expired")
        return record, manifest

    async def _artifact_source(
        self, manifest: ArtifactManifest, record: dict[str, Any]
    ) -> tuple[Any, Any]:
        source_destination = self.config.destination(manifest.destination_id)
        if source_destination.type != "local":
            raise StorageError("Only artifacts stored locally can be read by transform/export")
        if manifest.resource_id is None:
            raise AuthorizationError("Artifact has no authorized resource scope")
        path = await asyncio.to_thread(
            self.storage.local_path_for_read, manifest.destination_id, record["object_key"]
        )
        return path, source_destination

    def _host_limits(self, request: Any, destination: Any) -> EffectiveLimits:
        max_rows = min(
            request.limits.max_rows or 100_000_000,
            100_000_000,
        )
        max_bytes = min(
            request.limits.max_bytes or self.config.limits.max_artifact_bytes,
            self.config.limits.max_artifact_bytes,
        )
        timeout_seconds = min(
            request.limits.timeout_seconds or self.config.limits.max_task_seconds,
            self.config.limits.max_task_seconds,
        )
        batch_rows = min(
            request.limits.batch_rows or self.config.limits.max_batch_rows,
            self.config.limits.max_batch_rows,
            max_rows,
        )
        if destination.max_object_bytes is not None:
            max_bytes = min(max_bytes, destination.max_object_bytes)
        return EffectiveLimits(
            max_rows=max_rows,
            max_bytes=max_bytes,
            timeout_seconds=timeout_seconds,
            batch_rows=batch_rows,
        )

    async def _write_data_artifact(
        self,
        context: _ExecutionContext,
        request: DataTransformRequest | DataExportRequest,
        *,
        operation: str,
    ) -> TaskOutcome:
        record, source = await self._load_artifact(request.artifact_id)
        path, _source_destination = await self._artifact_source(source, record)
        if source.resource_id is None:
            raise AuthorizationError("Artifact has no authorized resource scope")
        target_destination_id = request.destination_id or source.destination_id
        target_format = request.output_format or source.format
        if request.compression is not None:
            target_compression = request.compression
        elif target_format == source.format:
            target_compression = source.compression
        else:
            target_compression = "none"
        validate_artifact_options(target_format, target_compression)
        destination = authorize_destination(
            self.config,
            destination_id=target_destination_id,
            resource_id=source.resource_id,
            format_name=target_format,
        )
        limits = self._host_limits(request, destination)
        ttl = effective_ttl(destination, request.expires_in_seconds)
        task_type = TASK_DATA_TRANSFORM if operation == "transform" else TASK_DATA_EXPORT
        artifact_id = artifact_id_for(task_type, context.idempotency_key)
        source_batches = artifact_batches_from_path(path, source, batch_rows=limits.batch_rows)
        if isinstance(request, DataTransformRequest):
            plan = build_transform_plan(source.schema_metadata.columns, request.operations)
            batches = transformed_batches(
                source_batches, plan, timeout_seconds=limits.timeout_seconds
            )
            transform_ops = [operation.op for operation in request.operations]
        else:
            batches = export_batches(
                source_batches,
                output_columns=source.schema_metadata.columns,
                timeout_seconds=limits.timeout_seconds,
            )
            transform_ops = []
        manifest_fields = {
            "mode": operation,
            "template_id": None,
            "template_version": None,
            "procedure": None,
            "watermark": None,
            "request_id": request.request_id,
            "source_artifacts": [source.artifact_id],
            "operation": operation,
            "transform_operations": transform_ops,
        }
        manifest = await write_artifact_from_batches(
            batches=batches,
            limits=limits,
            storage=self.storage,
            registry=self.registry,
            destination=destination,
            artifact_id=artifact_id,
            format_name=target_format,
            compression=target_compression,
            ttl_seconds=ttl,
            resource_id=source.resource_id,
            worker_id=self.worker.id,
            manifest_fields=manifest_fields,
            timings=context.timings,
            total_started=context.started,
        )
        return TaskOutcome(
            output=manifest.model_dump(mode="json", by_alias=True),
            rows=manifest.row_count,
            bytes=manifest.size_bytes,
            artifact_id=artifact_id,
        )

    async def _data_transform(self, context: _ExecutionContext) -> TaskOutcome:
        return await self._write_data_artifact(
            context, cast(DataTransformRequest, context.model), operation="transform"
        )

    async def _data_export(self, context: _ExecutionContext) -> TaskOutcome:
        return await self._write_data_artifact(
            context, cast(DataExportRequest, context.model), operation="export"
        )

    async def aclose(self) -> None:
        for connector in self.connectors.values():
            try:
                await connector.aclose()
            except Exception as exc:
                logger.debug("connector_close_failed", error_type=type(exc).__name__)
                continue
