from __future__ import annotations

from collections.abc import AsyncIterator, Iterable, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any


class PluginError(Exception):
    """Safe, structured error raised by the documented plugin runtime services."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable


@dataclass(slots=True, frozen=True)
class TaskContext:
    plugin_id: str
    worker_id: str
    worker_instance_id: str
    task_definition_name: str
    task_id: str
    workflow_id: str
    idempotency_key: str
    correlation_id: str | None = None


@dataclass(slots=True)
class PluginBatch:
    columns: list[dict[str, Any]]
    rows: list[list[Any]]


class SecretsService:
    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def resolve(self, ref: str, *, label: str = "secret") -> str:
        return self._backend.resolve_secret(ref, label=label)


class ConnectorHandle:
    def __init__(self, backend: Any, resource_id: str) -> None:
        self._backend = backend
        self.resource_id = resource_id

    async def probe(self) -> float:
        return await self._backend.connector_probe(self.resource_id)

    async def stream(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        batch_rows: int = 1000,
        timeout_seconds: int = 120,
    ) -> AsyncIterator[PluginBatch]:
        async for batch in self._backend.connector_stream(
            self.resource_id,
            sql,
            params,
            batch_rows=batch_rows,
            timeout_seconds=timeout_seconds,
        ):
            yield batch

    async def execute(
        self,
        sql: str,
        params: Sequence[Any] = (),
        *,
        timeout_seconds: int = 120,
    ) -> int:
        return await self._backend.connector_execute(
            self.resource_id, sql, params, timeout_seconds=timeout_seconds
        )

    async def close(self) -> None:
        await self._backend.connector_close(self.resource_id)


class ConnectorsService:
    def __init__(self, backend: Any) -> None:
        self._backend = backend

    async def open(self, resource_id: str) -> ConnectorHandle:
        await self._backend.validate_connector(resource_id)
        return ConnectorHandle(self._backend, resource_id)


class StorageService:
    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def describe(self, destination_id: str) -> dict[str, Any]:
        return self._backend.describe_storage(destination_id)

    async def write_bytes(
        self,
        destination_id: str,
        object_key: str,
        data: bytes,
        *,
        format_name: str = "jsonl",
        sha256: str | None = None,
    ) -> str:
        return await self._backend.write_storage_bytes(
            destination_id,
            object_key,
            data,
            format_name=format_name,
            sha256=sha256,
        )


class ArtifactsService:
    def __init__(self, backend: Any) -> None:
        self._backend = backend

    async def get(self, artifact_id: str) -> dict[str, Any]:
        return await self._backend.artifact_manifest(artifact_id)

    async def read_batches(
        self, artifact_id: str, *, batch_rows: int = 1000
    ) -> AsyncIterator[PluginBatch]:
        async for batch in self._backend.artifact_batches(artifact_id, batch_rows=batch_rows):
            yield batch

    async def write(
        self,
        *,
        task_type: str,
        idempotency_key: str,
        destination_id: str,
        format_name: str,
        compression: str = "none",
        batches: AsyncIterator[PluginBatch] | Iterable[PluginBatch],
        resource_id: str | None = None,
        manifest_fields: dict[str, Any] | None = None,
        ttl_seconds: int | None = None,
        limits: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._backend.write_artifact(
            task_type=task_type,
            idempotency_key=idempotency_key,
            destination_id=destination_id,
            format_name=format_name,
            compression=compression,
            batches=batches,
            resource_id=resource_id,
            manifest_fields=manifest_fields,
            ttl_seconds=ttl_seconds,
            limits=limits,
        )

    async def transform(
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
        return await self._backend.artifact_transform(
            task_type=task_type,
            idempotency_key=idempotency_key,
            request_id=request_id,
            artifact_id=artifact_id,
            operations=operations,
            output_format=output_format,
            compression=compression,
            destination_id=destination_id,
            expires_in_seconds=expires_in_seconds,
            limits=limits,
        )

    async def export(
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
        return await self._backend.artifact_export(
            task_type=task_type,
            idempotency_key=idempotency_key,
            request_id=request_id,
            artifact_id=artifact_id,
            destination_id=destination_id,
            output_format=output_format,
            compression=compression,
            expires_in_seconds=expires_in_seconds,
            limits=limits,
        )


class ResultService:
    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def report(self, output: dict[str, Any]) -> dict[str, Any]:
        return self._backend.report_result(output)


class HealthService:
    def __init__(self, backend: Any) -> None:
        self._backend = backend

    def facts(self) -> dict[str, Any]:
        return self._backend.worker_health_facts()


class SqlService:
    def __init__(self, backend: Any) -> None:
        self._backend = backend

    async def query(
        self,
        resource_id: str,
        *,
        template_id: str | None = None,
        template_version: int | None = None,
        parameters: dict[str, Any] | None = None,
        sql: str | None = None,
        limits: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._backend.sql_query(
            resource_id,
            template_id=template_id,
            template_version=template_version,
            parameters=parameters,
            sql=sql,
            limits=limits,
        )

    async def extract(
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
        return await self._backend.sql_extract(
            task_type=task_type,
            idempotency_key=idempotency_key,
            request_id=request_id,
            resource_id=resource_id,
            destination_id=destination_id,
            template_id=template_id,
            template_version=template_version,
            parameters=parameters,
            sql=sql,
            output_format=output_format,
            compression=compression,
            expires_in_seconds=expires_in_seconds,
            watermark=watermark,
            limits=limits,
        )

    async def procedure(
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
        return await self._backend.sql_procedure(
            task_type=task_type,
            idempotency_key=idempotency_key,
            request_id=request_id,
            resource_id=resource_id,
            procedure=procedure,
            arguments=arguments,
            destination_id=destination_id,
            output_format=output_format,
            compression=compression,
            expires_in_seconds=expires_in_seconds,
            limits=limits,
        )

    async def mutate(
        self,
        *,
        operation: str,
        resource_id: str,
        table: str,
        key: dict[str, Any],
        values: dict[str, Any] | None = None,
        limits: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return await self._backend.sql_mutate(
            operation=operation,
            resource_id=resource_id,
            table=table,
            key=key,
            values=values,
            limits=limits,
        )

    async def healthcheck(self, resource_id: str) -> dict[str, Any]:
        return await self._backend.sql_healthcheck(resource_id)


class PluginRuntime:
    def __init__(self, backend: Any, context: TaskContext) -> None:
        self.context = context
        self.secrets = SecretsService(backend)
        self.connectors = ConnectorsService(backend)
        self.sql = SqlService(backend)
        self.storage = StorageService(backend)
        self.artifacts = ArtifactsService(backend)
        self.result = ResultService(backend)
        self.health = HealthService(backend)


_runtime_var: ContextVar[PluginRuntime | None] = ContextVar("comex_plugin_runtime", default=None)


def get_runtime() -> PluginRuntime:
    runtime = _runtime_var.get()
    if runtime is None:
        raise PluginError(
            "NO_RUNTIME_CONTEXT",
            "Plugin runtime is only available inside a plugin task invocation",
        )
    return runtime


def _bind_runtime(runtime: PluginRuntime) -> Token[PluginRuntime | None]:
    return _runtime_var.set(runtime)


def _reset_runtime(token: Token[PluginRuntime | None]) -> None:
    _runtime_var.reset(token)
