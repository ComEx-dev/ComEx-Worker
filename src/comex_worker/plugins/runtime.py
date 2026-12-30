from __future__ import annotations

import asyncio
import functools
import inspect
import json
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from pydantic import ValidationError

from comex_worker.connectors.base import QueryBatch, QueryTimings, SqlConnector
from comex_worker.connectors.factory import create_connector
from comex_worker.core.config import AppConfig, SQLPolicyConfig, StorageDestinationConfig
from comex_worker.core.constants import VERSION, WorkerState
from comex_worker.core.errors import ComexError
from comex_worker.core.identity import read_host_identity
from comex_worker.core.redaction import redact_value
from comex_worker.plugin_api import (
    PluginBatch,
    PluginError,
    PluginRuntime,
    TaskContext,
    _bind_runtime,
    _reset_runtime,
)
from comex_worker.processing.models import ArtifactManifest, ColumnMeta
from comex_worker.registry.store import Registry
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.sql_mutation import (
    MutationLimits,
    MutationRequest,
    build_mutation_plan,
)
from comex_worker.security.templates import TemplateRegistry, load_templates
from comex_worker.security.worker_management import ManagedTemplateSource
from comex_worker.storage.manager import StorageManager
from comex_worker.tasks.models import (
    DataExportRequest,
    DataTransformRequest,
    ExecutionLimits,
    SqlExtractRequest,
    SqlProcedureRequest,
    SqlQueryRequest,
)
from comex_worker.tasks.sql_engine import (
    EffectiveLimits,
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
    with_watermark_tracking,
    write_artifact_from_batches,
)
from comex_worker.tasks.transform import (
    artifact_batches_from_path,
    build_transform_plan,
    export_batches,
    transformed_batches,
)


def _translate(exc: ComexError) -> PluginError:
    return PluginError(exc.code.value, exc.message, retryable=exc.retryable)


def _validation_error(prefix: str, exc: ValidationError) -> PluginError:
    parts: list[str] = []
    for error in exc.errors(include_url=False, include_input=False):
        location = ".".join(str(part) for part in error.get("loc", ()))
        message = error.get("msg", "invalid value")
        parts.append(f"{location}: {message}" if location else message)
    return PluginError("INVALID_INPUT", f"{prefix} is invalid: " + "; ".join(parts))


def _sql_request_error(exc: ValidationError) -> PluginError:
    return _validation_error("SQL request", exc)


def _plugin_batch(batch: QueryBatch) -> PluginBatch:
    return PluginBatch(
        columns=[column.model_dump(mode="json") for column in batch.columns],
        rows=[list(row) for row in batch.rows],
    )


def _internal_batch(batch: PluginBatch) -> QueryBatch:
    try:
        columns = [ColumnMeta.model_validate(item) for item in batch.columns]
        rows = [tuple(row) for row in batch.rows]
    except Exception as exc:
        raise PluginError("INVALID_BATCH", "Plugin batch is invalid") from exc
    return QueryBatch(columns=columns, rows=rows)


class RuntimeAdapter:
    def __init__(
        self,
        config: AppConfig,
        *,
        worker_id: str,
        worker_instance_id: str,
        plugin_id: str,
        task_definition_name: str,
        templates: TemplateRegistry | None = None,
        connector_cache: dict[str, SqlConnector] | None = None,
        connector_lock: threading.Lock | None = None,
        connection_shares: int = 1,
    ) -> None:
        self.config = config
        self.worker_id = worker_id
        self.worker_instance_id = worker_instance_id
        self.plugin_id = plugin_id
        self.task_definition_name = task_definition_name
        self.worker = config.worker(worker_id)
        self.registry = Registry(config.host.state_dir / "registry.sqlite3")
        self.secrets_resolver = SecretResolver()
        self.secrets_resolver.enable_worker_management(config, worker_id)
        self.storage = StorageManager(config, self.secrets_resolver)
        self._connectors: dict[str, SqlConnector] = (
            connector_cache if connector_cache is not None else {}
        )
        self._connector_lock = connector_lock if connector_lock is not None else threading.Lock()
        self._connection_shares = max(1, int(connection_shares))
        self._templates: TemplateRegistry | None = templates

    def runtime_for_task(
        self,
        *,
        task_id: str,
        workflow_id: str,
        idempotency_key: str,
        correlation_id: str | None,
    ) -> PluginRuntime:
        context = TaskContext(
            plugin_id=self.plugin_id,
            worker_id=self.worker_id,
            worker_instance_id=self.worker_instance_id,
            task_definition_name=self.task_definition_name,
            task_id=task_id,
            workflow_id=workflow_id,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
        return PluginRuntime(self, context)

    def resolve_secret(self, ref: str, *, label: str = "secret") -> str:
        try:
            return self.secrets_resolver.resolve(ref, label=label)
        except ComexError as exc:
            raise _translate(exc) from None

    async def validate_connector(self, resource_id: str) -> None:
        if resource_id not in self.worker.resources:
            raise PluginError("RESOURCE_UNAUTHORIZED", "Resource is not enabled on this worker")
        try:
            self.config.resource(resource_id)
        except ComexError as exc:
            raise _translate(exc) from None
        self._connector(resource_id)

    def _connector(self, resource_id: str) -> SqlConnector:
        if resource_id not in self.worker.resources:
            raise PluginError("RESOURCE_UNAUTHORIZED", "Resource is not enabled on this worker")
        with self._connector_lock:
            connector = self._connectors.get(resource_id)
            if connector is not None:
                return connector
            try:
                resource = self.config.resource(resource_id)
                if self._connection_shares > 1:
                    share = max(1, resource.pool.max_connections // self._connection_shares)
                    resource = resource.model_copy(
                        update={"pool": resource.pool.model_copy(update={"max_connections": share})}
                    )
                connector = create_connector(resource_id, resource, self.secrets_resolver)
            except ComexError as exc:
                raise _translate(exc) from None
            self._connectors[resource_id] = connector
            return connector

    async def connector_probe(self, resource_id: str) -> float:
        connector = self._connector(resource_id)
        try:
            return await connector.probe()
        except ComexError as exc:
            raise _translate(exc) from None

    async def connector_stream(
        self,
        resource_id: str,
        sql: str,
        params: Sequence[Any],
        *,
        batch_rows: int,
        timeout_seconds: int,
    ) -> AsyncIterator[PluginBatch]:
        connector = self._connector(resource_id)
        bounded_rows = max(1, min(int(batch_rows), self.config.limits.max_batch_rows))
        bounded_timeout = max(1, min(int(timeout_seconds), self.config.limits.max_task_seconds))
        timings = QueryTimings()
        try:
            async for batch in connector.stream(
                sql,
                params,
                batch_rows=bounded_rows,
                timeout_seconds=bounded_timeout,
                timings=timings,
            ):
                yield _plugin_batch(batch)
        except ComexError as exc:
            raise _translate(exc) from None

    async def connector_execute(
        self,
        resource_id: str,
        sql: str,
        params: Sequence[Any],
        *,
        timeout_seconds: int,
    ) -> int:
        connector = self._connector(resource_id)
        bounded_timeout = max(1, min(int(timeout_seconds), self.config.limits.max_task_seconds))
        execute = getattr(connector, "execute", None)
        if execute is None:
            raise PluginError(
                "SQL_EXECUTION_ERROR", "SQL connector does not support write operations"
            )
        try:
            return await execute(
                sql, params, timeout_seconds=bounded_timeout, timings=QueryTimings()
            )
        except ComexError as exc:
            raise _translate(exc) from None

    async def connector_close(self, resource_id: str) -> None:
        with self._connector_lock:
            connector = self._connectors.pop(resource_id, None)
        if connector is not None:
            try:
                await connector.aclose()
            except ComexError as exc:
                raise _translate(exc) from None

    def _template_registry(self) -> TemplateRegistry:
        if self._templates is None:
            if self.config.host.template_source == "worker_management":
                source = ManagedTemplateSource(self.config, self.worker_id)
                source.load_or_refresh()
                self._templates = source
            else:
                directory = self.config.host.queries_dir or (self.config.host.state_dir / "queries")
                self._templates = load_templates(directory, self.config.sql_policies)
        return self._templates

    def _policy_and_resource(self, resource_id: str) -> tuple[SQLPolicyConfig, str]:
        try:
            policy, policy_id = self.config.policy_for(self.worker_id, resource_id)
            resource = self.config.resource(resource_id)
        except ComexError as exc:
            raise PluginError(
                "E_AUTHORIZATION", "Resource is not authorized for this worker"
            ) from exc
        if not resource.enabled:
            raise PluginError("E_AUTHORIZATION", "Resource is not enabled on this worker")
        return policy, policy_id

    def _templates_for(self, template_id: str | None) -> TemplateRegistry:
        return self._template_registry() if template_id is not None else TemplateRegistry([])

    @staticmethod
    def _artifact_key(task_type: str, idempotency_key: str) -> str:
        if not isinstance(task_type, str) or not task_type:
            raise PluginError("INVALID_INPUT", "task_type is required")
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise PluginError("INVALID_INPUT", "idempotency_key is required")
        return artifact_id_for(task_type, idempotency_key)

    async def sql_query(
        self,
        resource_id: str,
        *,
        template_id: str | None = None,
        template_version: int | None = None,
        parameters: dict[str, Any] | None = None,
        sql: str | None = None,
        limits: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not isinstance(resource_id, str):
            raise PluginError("INVALID_INPUT", "resource_id is required")
        if parameters is not None and not isinstance(parameters, dict):
            raise PluginError("INVALID_INPUT", "parameters must be an object")
        if limits is not None and not isinstance(limits, dict):
            raise PluginError("INVALID_INPUT", "limits must be an object")
        try:
            request = SqlQueryRequest(
                request_id="plugin-sql-query",
                resource_id=resource_id,
                template_id=template_id,
                template_version=template_version,
                parameters=parameters or {},
                sql=sql,
                limits=ExecutionLimits.model_validate(limits or {}),
            )
        except ValidationError as exc:
            raise _sql_request_error(exc) from None
        policy, policy_id = self._policy_and_resource(resource_id)
        try:
            templates = self._templates_for(template_id)
            plan = build_sql_plan(request, policy=policy, policy_id=policy_id, templates=templates)
        except ComexError as exc:
            raise _translate(exc) from None
        bounded = effective_limits(plan, request.limits, self.config, inline=True)
        connector = self._connector(resource_id)
        timings = QueryTimings()
        started = time.perf_counter()
        try:
            columns, rows, row_count = await collect_inline(plan, bounded, connector, timings)
        except ComexError as exc:
            raise _translate(exc) from None
        duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
        template = plan.template
        return {
            "resource_id": plan.resource_id,
            "mode": plan.mode,
            "template_id": template.id if template else None,
            "template_version": template.version if template else None,
            "columns": [column.model_dump(mode="json") for column in columns],
            "rows": rows,
            "row_count": row_count,
            "duration_ms": duration_ms,
        }

    async def sql_extract(
        self,
        *,
        task_type: str,
        idempotency_key: str,
        request_id: str,
        resource_id: str,
        destination_id: str,
        template_id: str | None = None,
        template_version: int | None = None,
        parameters: dict[str, Any] | None = None,
        sql: str | None = None,
        output_format: str = "parquet",
        compression: str = "none",
        expires_in_seconds: int | None = None,
        watermark: dict[str, Any] | None = None,
        limits: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        artifact_id = self._artifact_key(task_type, idempotency_key)
        if not isinstance(resource_id, str):
            raise PluginError("INVALID_INPUT", "resource_id is required")
        if parameters is not None and not isinstance(parameters, dict):
            raise PluginError("INVALID_INPUT", "parameters must be an object")
        if watermark is not None and not isinstance(watermark, dict):
            raise PluginError("INVALID_INPUT", "watermark must be an object")
        if limits is not None and not isinstance(limits, dict):
            raise PluginError("INVALID_INPUT", "limits must be an object")
        try:
            request = SqlExtractRequest(
                request_id=request_id,
                resource_id=resource_id,
                template_id=template_id,
                template_version=template_version,
                parameters=parameters or {},
                sql=sql,
                output_format=cast(Any, output_format),
                compression=cast(Any, compression),
                destination_id=destination_id,
                expires_in_seconds=expires_in_seconds,
                watermark=cast(Any, watermark),
                limits=ExecutionLimits.model_validate(limits or {}),
            )
        except ValidationError as exc:
            raise _sql_request_error(exc) from None
        policy, policy_id = self._policy_and_resource(request.resource_id)
        try:
            plan = build_sql_plan(
                request,
                policy=policy,
                policy_id=policy_id,
                templates=self._templates_for(request.template_id),
            )
        except ComexError as exc:
            raise _translate(exc) from None
        bounded = effective_limits(plan, request.limits, self.config, inline=False)
        try:
            validate_artifact_options(request.output_format, request.compression)
            destination = authorize_destination(
                self.config,
                destination_id=request.destination_id,
                resource_id=request.resource_id,
                format_name=request.output_format,
            )
            ttl = effective_ttl(destination, request.expires_in_seconds)
        except ComexError as exc:
            raise _translate(exc) from None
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
        batches = iter_plan_batches(plan, bounded, connector, query_timings)
        if plan.watermark is not None:
            batches = with_watermark_tracking(
                batches, str(plan.watermark["column"]), plan.watermark
            )
        try:
            manifest = await write_artifact_from_batches(
                batches=timed_batches(batches, bounded.timeout_seconds),
                limits=bounded,
                storage=self.storage,
                registry=self.registry,
                destination=destination,
                artifact_id=artifact_id,
                format_name=request.output_format,
                compression=request.compression,
                ttl_seconds=ttl,
                resource_id=request.resource_id,
                worker_id=self.worker_id,
                manifest_fields=manifest_fields,
                timings={},
                total_started=time.perf_counter(),
            )
        except ComexError as exc:
            raise _translate(exc) from None
        return manifest.model_dump(mode="json", by_alias=True)

    async def sql_procedure(
        self,
        *,
        task_type: str,
        idempotency_key: str,
        request_id: str,
        resource_id: str,
        procedure: str,
        arguments: dict[str, Any] | None = None,
        destination_id: str | None = None,
        output_format: str = "json",
        compression: str = "none",
        expires_in_seconds: int | None = None,
        limits: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        artifact_id = self._artifact_key(task_type, idempotency_key)
        if not isinstance(resource_id, str):
            raise PluginError("INVALID_INPUT", "resource_id is required")
        if arguments is not None and not isinstance(arguments, dict):
            raise PluginError("INVALID_INPUT", "arguments must be an object")
        if limits is not None and not isinstance(limits, dict):
            raise PluginError("INVALID_INPUT", "limits must be an object")
        try:
            request = SqlProcedureRequest(
                request_id=request_id,
                resource_id=resource_id,
                procedure=procedure,
                arguments=arguments or {},
                destination_id=destination_id,
                output_format=cast(Any, output_format),
                compression=cast(Any, compression),
                expires_in_seconds=expires_in_seconds,
                limits=ExecutionLimits.model_validate(limits or {}),
            )
        except ValidationError as exc:
            raise _sql_request_error(exc) from None
        policy, policy_id = self._policy_and_resource(request.resource_id)
        try:
            plan = build_procedure_plan(request, policy=policy, policy_id=policy_id)
        except ComexError as exc:
            raise _translate(exc) from None
        connector = self._connector(request.resource_id)
        query_timings = QueryTimings()
        if request.destination_id is None:
            bounded = effective_limits(plan, request.limits, self.config, inline=True)
            started = time.perf_counter()
            try:
                columns, rows, row_count = await collect_inline(
                    plan, bounded, connector, query_timings
                )
            except ComexError as exc:
                raise _translate(exc) from None
            duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
            return {
                "resource_id": plan.resource_id,
                "mode": "procedure",
                "template_id": None,
                "template_version": None,
                "procedure": plan.procedure_name,
                "columns": [column.model_dump(mode="json") for column in columns],
                "rows": rows,
                "row_count": row_count,
                "duration_ms": duration_ms,
            }
        bounded = effective_limits(plan, request.limits, self.config, inline=False)
        try:
            validate_artifact_options(request.output_format, request.compression)
            destination = authorize_destination(
                self.config,
                destination_id=request.destination_id,
                resource_id=request.resource_id,
                format_name=request.output_format,
            )
            ttl = effective_ttl(destination, request.expires_in_seconds)
        except ComexError as exc:
            raise _translate(exc) from None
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
        try:
            manifest = await write_artifact_from_batches(
                batches=timed_batches(
                    iter_plan_batches(plan, bounded, connector, query_timings),
                    bounded.timeout_seconds,
                ),
                limits=bounded,
                storage=self.storage,
                registry=self.registry,
                destination=destination,
                artifact_id=artifact_id,
                format_name=request.output_format,
                compression=request.compression,
                ttl_seconds=ttl,
                resource_id=request.resource_id,
                worker_id=self.worker_id,
                manifest_fields=manifest_fields,
                timings={},
                total_started=time.perf_counter(),
            )
        except ComexError as exc:
            raise _translate(exc) from None
        return manifest.model_dump(mode="json", by_alias=True)

    async def sql_mutate(
        self,
        *,
        operation: str,
        resource_id: str,
        table: str,
        key: dict[str, Any],
        values: dict[str, Any] | None = None,
        limits: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if operation not in ("update", "upsert", "delete"):
            raise PluginError("INVALID_INPUT", "operation must be update, upsert or delete")
        if not isinstance(resource_id, str):
            raise PluginError("INVALID_INPUT", "resource_id is required")
        if limits is not None and not isinstance(limits, dict):
            raise PluginError("INVALID_INPUT", "limits must be an object")
        try:
            request = MutationRequest(
                resource_id=resource_id,
                table=table,
                key=key,
                values=values,
                limits=MutationLimits.model_validate(limits or {}),
            )
        except ValidationError as exc:
            raise _sql_request_error(exc) from None
        policy, policy_id = self._policy_and_resource(resource_id)
        try:
            plan = build_mutation_plan(
                request,
                operation=cast(Any, operation),
                policy=policy,
                policy_id=policy_id,
            )
        except ComexError as exc:
            raise _translate(exc) from None
        timeout = max(
            1,
            min(
                request.limits.timeout_seconds or policy.timeout_seconds,
                policy.timeout_seconds,
                self.config.limits.max_task_seconds,
            ),
        )
        connector = self._connector(resource_id)
        timings = QueryTimings()
        started = time.perf_counter()
        try:
            affected = await connector.execute_write(
                plan.sql,
                plan.bound,
                timeout_seconds=timeout,
                timings=timings,
            )
        except ComexError as exc:
            raise _translate(exc) from None
        duration_ms = round((time.perf_counter() - started) * 1000.0, 3)
        return {
            "resource_id": plan.resource_id,
            "operation": plan.operation,
            "table": plan.table,
            "affected_rows": int(affected),
            "duration_ms": duration_ms,
        }

    async def sql_healthcheck(self, resource_id: str) -> dict[str, Any]:
        if not isinstance(resource_id, str) or not resource_id:
            raise PluginError("INVALID_INPUT", "resource_id is required")
        self._policy_and_resource(resource_id)
        connector = self._connector(resource_id)
        try:
            latency_ms = await connector.probe()
        except ComexError as exc:
            raise _translate(exc) from None
        return {
            "resource_id": resource_id,
            "sql_ok": True,
            "latency_ms": round(latency_ms, 3),
        }

    def describe_storage(self, destination_id: str) -> dict[str, Any]:
        try:
            destination = self.config.destination(destination_id)
        except ComexError as exc:
            raise _translate(exc) from None
        return {
            "id": destination.id,
            "type": destination.type,
            "allowed_resources": list(destination.allowed_resources),
            "allowed_formats": list(destination.allowed_formats),
            "default_ttl_seconds": destination.default_ttl_seconds,
            "max_ttl_seconds": destination.max_ttl_seconds,
            "max_object_bytes": destination.max_object_bytes,
        }

    async def write_storage_bytes(
        self,
        destination_id: str,
        object_key: str,
        data: bytes,
        *,
        format_name: str,
        sha256: str | None,
    ) -> str:
        if not isinstance(data, (bytes, bytearray)):
            raise PluginError("INVALID_INPUT", "Storage data must be bytes")
        try:
            validate_artifact_options(format_name, "none")
        except ComexError as exc:
            raise _translate(exc) from None
        try:
            staging = self.storage.prepare_staging(
                destination_id,
                f"plugin-{uuid.uuid4().hex[:12]}",
                format_name,
                "none",
                expected_bytes=len(data),
            )
        except ComexError as exc:
            raise _translate(exc) from None
        try:
            await asyncio.to_thread(staging.write_bytes, bytes(data))
            await asyncio.to_thread(
                self.storage.commit,
                staging,
                destination_id,
                object_key,
                format_name=format_name,
                sha256=sha256,
            )
        except ComexError as exc:
            await asyncio.to_thread(self.storage.abort_staging, staging)
            raise _translate(exc) from None
        except OSError as exc:
            await asyncio.to_thread(self.storage.abort_staging, staging)
            raise PluginError("STORAGE_FAILED", "Failed to write storage object") from exc
        return self.storage.artifact_ref(destination_id, object_key)

    async def _load_artifact(
        self, artifact_id: str
    ) -> tuple[dict[str, Any], ArtifactManifest, Path]:
        try:
            record = await asyncio.to_thread(self.registry.get_artifact, artifact_id)
        except Exception as exc:
            raise PluginError("ARTIFACT_READ_FAILED", "Artifact state is unavailable") from exc
        if record is None or record.get("manifest") is None:
            raise PluginError("ARTIFACT_NOT_FOUND", "Artifact was not found")
        try:
            manifest = ArtifactManifest.model_validate(record["manifest"])
        except Exception as exc:
            raise PluginError("ARTIFACT_INVALID", "Stored artifact manifest is invalid") from exc
        if manifest.expires_at <= datetime.now(UTC):
            raise PluginError("ARTIFACT_EXPIRED", "Artifact has expired")
        if manifest.resource_id is None:
            raise PluginError("ARTIFACT_SCOPE_MISSING", "Artifact has no authorized resource scope")
        try:
            destination = self.config.destination(manifest.destination_id)
        except ComexError as exc:
            raise _translate(exc) from None
        if destination.type != "local":
            raise PluginError(
                "ARTIFACT_NOT_LOCAL", "Only locally stored artifacts can be read by plugins"
            )
        try:
            path = await asyncio.to_thread(
                self.storage.local_path_for_read,
                manifest.destination_id,
                str(record["object_key"]),
            )
        except ComexError as exc:
            raise _translate(exc) from None
        return record, manifest, path

    async def artifact_manifest(self, artifact_id: str) -> dict[str, Any]:
        _record, manifest, _path = await self._load_artifact(artifact_id)
        return manifest.model_dump(mode="json", by_alias=True)

    async def artifact_batches(
        self, artifact_id: str, *, batch_rows: int
    ) -> AsyncIterator[PluginBatch]:
        _record, manifest, path = await self._load_artifact(artifact_id)
        bounded_rows = max(1, min(int(batch_rows), self.config.limits.max_batch_rows))
        async for batch in artifact_batches_from_path(path, manifest, batch_rows=bounded_rows):
            yield _plugin_batch(batch)

    def _artifact_limits(
        self, destination: StorageDestinationConfig, overrides: dict[str, Any] | None
    ) -> EffectiveLimits:
        if overrides is not None and not isinstance(overrides, dict):
            raise PluginError("INVALID_LIMITS", "limits must be an object")
        values = overrides or {}

        def positive(name: str, default: int) -> int:
            value = values.get(name)
            if value is None:
                return default
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise PluginError("INVALID_LIMITS", f"{name} must be a positive integer")
            return value

        max_rows = min(positive("max_rows", 100_000_000), 100_000_000)
        max_bytes = min(
            positive("max_bytes", self.config.limits.max_artifact_bytes),
            self.config.limits.max_artifact_bytes,
        )
        if destination.max_object_bytes is not None:
            max_bytes = min(max_bytes, destination.max_object_bytes)
        timeout_seconds = min(
            positive("timeout_seconds", self.config.limits.max_task_seconds),
            self.config.limits.max_task_seconds,
        )
        batch_rows = min(
            positive("batch_rows", self.config.limits.max_batch_rows),
            self.config.limits.max_batch_rows,
            max_rows,
        )
        return EffectiveLimits(
            max_rows=max_rows,
            max_bytes=max_bytes,
            timeout_seconds=timeout_seconds,
            batch_rows=batch_rows,
        )

    async def write_artifact(
        self,
        *,
        task_type: str,
        idempotency_key: str,
        destination_id: str,
        format_name: str,
        compression: str,
        batches: AsyncIterator[PluginBatch] | Iterable[PluginBatch],
        resource_id: str | None,
        manifest_fields: dict[str, Any] | None,
        ttl_seconds: int | None,
        limits: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if not isinstance(task_type, str) or not task_type:
            raise PluginError("INVALID_INPUT", "task_type is required")
        if not isinstance(idempotency_key, str) or not idempotency_key:
            raise PluginError("INVALID_INPUT", "idempotency_key is required")
        if not isinstance(resource_id, str) or not resource_id:
            raise PluginError("RESOURCE_REQUIRED", "Artifact output requires a resource_id")
        if manifest_fields is not None and not isinstance(manifest_fields, dict):
            raise PluginError("INVALID_INPUT", "manifest_fields must be an object")
        try:
            destination = authorize_destination(
                self.config,
                destination_id=destination_id,
                resource_id=resource_id,
                format_name=format_name,
            )
            validate_artifact_options(format_name, compression)
            ttl = effective_ttl(destination, ttl_seconds)
        except ComexError as exc:
            raise _translate(exc) from None
        effective_limits = self._artifact_limits(destination, limits)
        artifact_id = artifact_id_for(task_type, idempotency_key)
        fields = dict(manifest_fields or {})

        async def internal_batches() -> AsyncIterator[QueryBatch]:
            if hasattr(batches, "__aiter__"):
                iterator: Any = batches
            else:

                async def iterable_batches() -> AsyncIterator[PluginBatch]:
                    for item in batches:
                        yield item

                iterator = iterable_batches()
            async for item in iterator:
                if not isinstance(item, PluginBatch):
                    raise PluginError("INVALID_BATCH", "Plugin batch is invalid")
                yield _internal_batch(item)

        try:
            manifest = await write_artifact_from_batches(
                batches=internal_batches(),
                limits=effective_limits,
                storage=self.storage,
                registry=self.registry,
                destination=destination,
                artifact_id=artifact_id,
                format_name=format_name,
                compression=compression,
                ttl_seconds=ttl,
                resource_id=resource_id,
                worker_id=self.worker_id,
                manifest_fields=fields,
                timings={},
                total_started=time.perf_counter(),
            )
        except ComexError as exc:
            raise _translate(exc) from None
        return manifest.model_dump(mode="json", by_alias=True)

    async def artifact_transform(
        self,
        *,
        task_type: str,
        idempotency_key: str,
        request_id: str,
        artifact_id: str,
        operations: list[dict[str, Any]],
        output_format: str | None = None,
        compression: str | None = None,
        destination_id: str | None = None,
        expires_in_seconds: int | None = None,
        limits: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if limits is not None and not isinstance(limits, dict):
            raise PluginError("INVALID_INPUT", "limits must be an object")
        try:
            request = DataTransformRequest(
                request_id=request_id,
                artifact_id=artifact_id,
                operations=cast(Any, operations),
                output_format=cast(Any, output_format),
                compression=cast(Any, compression),
                destination_id=destination_id,
                expires_in_seconds=expires_in_seconds,
                limits=ExecutionLimits.model_validate(limits or {}),
            )
        except ValidationError as exc:
            raise _validation_error("Transform request", exc) from None
        return await self._write_transformed_artifact(
            request,
            operation="transform",
            task_type=task_type,
            idempotency_key=idempotency_key,
        )

    async def artifact_export(
        self,
        *,
        task_type: str,
        idempotency_key: str,
        request_id: str,
        artifact_id: str,
        destination_id: str,
        output_format: str | None = None,
        compression: str | None = None,
        expires_in_seconds: int | None = None,
        limits: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if limits is not None and not isinstance(limits, dict):
            raise PluginError("INVALID_INPUT", "limits must be an object")
        try:
            request = DataExportRequest(
                request_id=request_id,
                artifact_id=artifact_id,
                destination_id=destination_id,
                output_format=cast(Any, output_format),
                compression=cast(Any, compression),
                expires_in_seconds=expires_in_seconds,
                limits=ExecutionLimits.model_validate(limits or {}),
            )
        except ValidationError as exc:
            raise _validation_error("Export request", exc) from None
        return await self._write_transformed_artifact(
            request,
            operation="export",
            task_type=task_type,
            idempotency_key=idempotency_key,
        )

    async def _write_transformed_artifact(
        self,
        request: DataTransformRequest | DataExportRequest,
        *,
        operation: str,
        task_type: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        artifact_id = self._artifact_key(task_type, idempotency_key)
        _record, source, path = await self._load_artifact(request.artifact_id)
        if source.resource_id is None:
            raise PluginError("ARTIFACT_SCOPE_MISSING", "Artifact has no authorized resource scope")
        resource_id = source.resource_id
        target_destination_id = request.destination_id or source.destination_id
        target_format = request.output_format or source.format
        if request.compression is not None:
            target_compression = request.compression
        elif target_format == source.format:
            target_compression = source.compression
        else:
            target_compression = "none"
        try:
            validate_artifact_options(target_format, target_compression)
            destination = authorize_destination(
                self.config,
                destination_id=target_destination_id,
                resource_id=resource_id,
                format_name=target_format,
            )
            ttl = effective_ttl(destination, request.expires_in_seconds)
            limits = self._artifact_limits(
                destination, request.limits.model_dump(exclude_none=True)
            )
        except ComexError as exc:
            raise _translate(exc) from None
        source_batches = artifact_batches_from_path(path, source, batch_rows=limits.batch_rows)
        if isinstance(request, DataTransformRequest):
            try:
                plan = build_transform_plan(source.schema_metadata.columns, request.operations)
            except ComexError as exc:
                raise _translate(exc) from None
            batches = transformed_batches(
                source_batches, plan, timeout_seconds=limits.timeout_seconds
            )
            transform_operations = [item.op for item in request.operations]
        else:
            batches = export_batches(
                source_batches,
                output_columns=source.schema_metadata.columns,
                timeout_seconds=limits.timeout_seconds,
            )
            transform_operations = []
        manifest_fields: dict[str, Any] = {
            "mode": operation,
            "template_id": None,
            "template_version": None,
            "procedure": None,
            "watermark": None,
            "request_id": request.request_id,
            "source_artifacts": [source.artifact_id],
            "operation": operation,
            "transform_operations": transform_operations,
        }
        try:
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
                resource_id=resource_id,
                worker_id=self.worker_id,
                manifest_fields=manifest_fields,
                timings={},
                total_started=time.perf_counter(),
            )
        except ComexError as exc:
            raise _translate(exc) from None
        return manifest.model_dump(mode="json", by_alias=True)

    def report_result(self, output: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(output, dict):
            raise PluginError("INVALID_RESULT", "Plugin result must be a JSON object")
        try:
            json.dumps(output, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise PluginError("INVALID_RESULT", "Plugin result must be JSON-serializable") from exc
        return redact_value(output)

    def worker_health_facts(self) -> dict[str, Any]:
        try:
            identity = read_host_identity(self.config.host.state_dir)
        except ComexError as exc:
            raise _translate(exc) from None
        worker = self.worker
        return {
            "worker_id": worker.id,
            "host_id": identity.host_id if identity is not None else (self.config.host.id or ""),
            "version": VERSION,
            "status": WorkerState.BUSY.value,
            "task_types": list(worker.task_types),
            "concurrency": int(worker.concurrency),
            "resources": list(worker.resources),
            "conductor_connected": True,
        }


def _current_task_fields() -> tuple[str, str, str, str | None]:
    try:
        from conductor.client.context.task_context import get_task_context

        context = get_task_context()
        task = context.task
    except Exception:
        return "unknown", "unknown", "unknown", None
    task_id = str(getattr(task, "task_id", "") or "unknown")
    workflow_id = str(getattr(task, "workflow_instance_id", "") or "unknown")
    input_data = getattr(task, "input_data", None)
    if not isinstance(input_data, dict):
        input_data = {}
    idempotency = input_data.get("idempotency_key") or input_data.get("request_id") or task_id
    correlation = input_data.get("correlation_id") or getattr(task, "correlation_id", None)
    return (
        task_id,
        workflow_id,
        str(idempotency),
        str(correlation) if isinstance(correlation, str) and correlation else None,
    )


def wrap_plugin_function(func: Callable[..., Any], adapter: RuntimeAdapter) -> Callable[..., Any]:
    # The Conductor SDK introspects wrapper annotations and converts non-simple
    # annotations itself (and treats a single `object` parameter as a Task).
    # Plugin inputs are already JSON values, so expose parameters as `str`
    # (a simple SDK type that passes the raw value through) and let the plugin
    # validate its own contract.
    signature = inspect.signature(func)
    sdk_signature = signature.replace(
        parameters=[
            parameter.replace(annotation=str) for parameter in signature.parameters.values()
        ],
        return_annotation=object,
    )

    def build_runtime() -> PluginRuntime:
        task_id, workflow_id, idempotency_key, correlation_id = _current_task_fields()
        return adapter.runtime_for_task(
            task_id=task_id,
            workflow_id=workflow_id,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )

    if inspect.iscoroutinefunction(func):

        @functools.wraps(func)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            token = _bind_runtime(build_runtime())
            try:
                return await func(*args, **kwargs)
            except ComexError as exc:
                raise _translate(exc) from None
            finally:
                _reset_runtime(token)

        async_wrapper.__signature__ = sdk_signature  # type: ignore[attr-defined]
        return async_wrapper

    @functools.wraps(func)
    def sync_wrapper(*args: Any, **kwargs: Any) -> Any:
        token = _bind_runtime(build_runtime())
        try:
            return func(*args, **kwargs)
        except ComexError as exc:
            raise _translate(exc) from None
        finally:
            _reset_runtime(token)

    sync_wrapper.__signature__ = sdk_signature  # type: ignore[attr-defined]
    return sync_wrapper
