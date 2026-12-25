from __future__ import annotations

import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from comex_worker.core.constants import (
    TASK_DATA_EXPORT,
    TASK_DATA_TRANSFORM,
    TASK_SQL_EXTRACT,
    TASK_SQL_HEALTHCHECK,
    TASK_SQL_PROCEDURE,
    TASK_SQL_QUERY,
    TASK_WORKER_HEALTHCHECK,
)
from comex_worker.processing.models import ArtifactManifest, ColumnMeta, CompressionName

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_REQUESTER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_ARTIFACT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
_PROC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$#@]{0,127}\.[A-Za-z_][A-Za-z0-9_$#@]{0,127}$")


class RequestBase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str
    correlation_id: str | None = None
    idempotency_key: str | None = None
    requester: str | None = Field(
        default=None,
        description="Untrusted audit label. Never used for authorization.",
    )

    @field_validator("request_id")
    @classmethod
    def validate_request_id(cls, value: str) -> str:
        if not _REQUEST_ID_RE.fullmatch(value):
            raise ValueError("request_id has unsupported characters")
        return value

    @field_validator("correlation_id")
    @classmethod
    def validate_correlation_id(cls, value: str | None) -> str | None:
        if value is not None and not _REQUEST_ID_RE.fullmatch(value):
            raise ValueError("correlation_id has unsupported characters")
        return value

    @field_validator("idempotency_key")
    @classmethod
    def validate_idempotency_key(cls, value: str | None) -> str | None:
        if value is not None and not _REQUEST_ID_RE.fullmatch(value):
            raise ValueError("idempotency_key has unsupported characters")
        return value

    @field_validator("requester")
    @classmethod
    def validate_requester(cls, value: str | None) -> str | None:
        if value is not None and not _REQUESTER_RE.fullmatch(value):
            raise ValueError("requester has unsupported characters")
        return value


class ExecutionLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_rows: int | None = Field(default=None, ge=1, le=100_000_000)
    max_bytes: int | None = Field(default=None, ge=1024, le=1024**4)
    timeout_seconds: int | None = Field(default=None, ge=1, le=3600)
    batch_rows: int | None = Field(default=None, ge=1, le=500_000)


class WatermarkRange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    since: str | None = None
    until: str | None = None

    @model_validator(mode="after")
    def at_least_one(self) -> WatermarkRange:
        if self.since is None and self.until is None:
            raise ValueError("watermark requires since and/or until")
        return self


class _SqlSourceMixin(BaseModel):
    resource_id: str
    template_id: str | None = None
    template_version: int | None = Field(default=None, ge=1, le=999999)
    parameters: dict[str, Any] = Field(default_factory=dict)
    sql: str | None = Field(default=None, min_length=1, max_length=100_000)

    @field_validator("resource_id")
    @classmethod
    def validate_resource_id(cls, value: str) -> str:
        if not _ID_RE.fullmatch(value):
            raise ValueError("resource_id is invalid")
        return value

    @field_validator("template_id")
    @classmethod
    def validate_template_id(cls, value: str | None) -> str | None:
        if value is not None and not _TEMPLATE_ID_RE.fullmatch(value):
            raise ValueError("template_id is invalid")
        return value

    @model_validator(mode="after")
    def one_mode(self) -> _SqlSourceMixin:
        if (self.template_id is None) == (self.sql is None):
            raise ValueError("provide exactly one of template_id or sql")
        if self.sql is not None:
            if self.template_version is not None:
                raise ValueError("template_version is only valid with template_id")
            if self.parameters:
                raise ValueError("parameters are only valid with template_id")
        return self


class SqlQueryRequest(_SqlSourceMixin, RequestBase):
    output_format: Literal["json"] = "json"
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)


class SqlExtractRequest(_SqlSourceMixin, RequestBase):
    output_format: Literal["jsonl", "csv", "parquet"] = "parquet"
    compression: CompressionName = "none"
    destination_id: str
    expires_in_seconds: int | None = Field(default=None, ge=60, le=31_536_000)
    watermark: WatermarkRange | None = None
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)

    @field_validator("destination_id")
    @classmethod
    def validate_destination(cls, value: str) -> str:
        if not _ID_RE.fullmatch(value):
            raise ValueError("destination_id is invalid")
        return value

    @model_validator(mode="after")
    def validate_mode_options(self) -> SqlExtractRequest:
        if self.sql is not None and self.watermark is not None:
            raise ValueError("watermark requires template mode")
        return self


class SqlProcedureRequest(RequestBase):
    resource_id: str
    procedure: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    destination_id: str | None = None
    output_format: Literal["json", "jsonl", "csv", "parquet"] = "json"
    compression: CompressionName = "none"
    expires_in_seconds: int | None = Field(default=None, ge=60, le=31_536_000)
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)

    @field_validator("resource_id")
    @classmethod
    def validate_resource_id(cls, value: str) -> str:
        if not _ID_RE.fullmatch(value):
            raise ValueError("resource_id is invalid")
        return value

    @field_validator("procedure")
    @classmethod
    def validate_procedure(cls, value: str) -> str:
        if not _PROC_RE.fullmatch(value):
            raise ValueError("procedure must be schema.name")
        return value

    @field_validator("destination_id")
    @classmethod
    def validate_destination(cls, value: str | None) -> str | None:
        if value is not None and not _ID_RE.fullmatch(value):
            raise ValueError("destination_id is invalid")
        return value

    @model_validator(mode="after")
    def validate_output(self) -> SqlProcedureRequest:
        if self.destination_id is None and self.output_format != "json":
            raise ValueError("non-JSON procedure output requires destination_id")
        if self.destination_id is not None and self.output_format == "json":
            raise ValueError("artifact procedure output requires jsonl, csv or parquet")
        if self.destination_id is None and self.compression != "none":
            raise ValueError("compression only applies to artifact output")
        return self


class SqlHealthcheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str
    resource_id: str

    @field_validator("request_id")
    @classmethod
    def validate_request_id(cls, value: str) -> str:
        if not _REQUEST_ID_RE.fullmatch(value):
            raise ValueError("request_id has unsupported characters")
        return value

    @field_validator("resource_id")
    @classmethod
    def validate_resource_id(cls, value: str) -> str:
        if not _ID_RE.fullmatch(value):
            raise ValueError("resource_id is invalid")
        return value


class WorkerHealthcheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str

    @field_validator("request_id")
    @classmethod
    def validate_request_id(cls, value: str) -> str:
        if not _REQUEST_ID_RE.fullmatch(value):
            raise ValueError("request_id has unsupported characters")
        return value


class SelectOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["select"]
    columns: list[str] = Field(min_length=1, max_length=256)

    @field_validator("columns")
    @classmethod
    def unique_columns(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("select columns must be unique")
        return value


class RenameOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["rename"]
    columns: dict[str, str] = Field(min_length=1, max_length=256)

    @field_validator("columns")
    @classmethod
    def validate_columns(cls, value: dict[str, str]) -> dict[str, str]:
        if len(set(value.values())) != len(value):
            raise ValueError("renamed columns must be unique")
        for new_name in value.values():
            if not new_name or any(ord(ch) < 32 for ch in new_name) or len(new_name) > 256:
                raise ValueError("new column name is invalid")
        return value


class FilterCondition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    column: str
    operator: Literal["eq", "ne", "gt", "gte", "lt", "lte", "in", "not_in", "is_null", "not_null"]
    value: Any | None = None

    @model_validator(mode="after")
    def validate_value(self) -> FilterCondition:
        if self.operator in ("is_null", "not_null"):
            if self.value is not None:
                raise ValueError("is_null/not_null must not include a value")
        elif self.value is None:
            raise ValueError("filter operator requires a value; use is_null/not_null")
        elif self.operator in ("in", "not_in") and (
            not isinstance(self.value, list) or not self.value
        ):
            raise ValueError("in/not_in requires a non-empty list")
        return self


class FilterOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["filter"]
    conditions: list[FilterCondition] = Field(min_length=1, max_length=32)


class LimitOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    op: Literal["limit"]
    count: int = Field(ge=0, le=100_000_000)


TransformOperation = Annotated[
    SelectOperation | RenameOperation | FilterOperation | LimitOperation,
    Field(discriminator="op"),
]


class DataTransformRequest(RequestBase):
    artifact_id: str
    operations: list[TransformOperation] = Field(min_length=1, max_length=50)
    output_format: Literal["jsonl", "csv", "parquet"] | None = None
    compression: CompressionName | None = None
    destination_id: str | None = None
    expires_in_seconds: int | None = Field(default=None, ge=60, le=31_536_000)
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)

    @field_validator("artifact_id")
    @classmethod
    def validate_artifact_id(cls, value: str) -> str:
        if not _ARTIFACT_ID_RE.fullmatch(value):
            raise ValueError("artifact_id is invalid")
        return value

    @field_validator("destination_id")
    @classmethod
    def validate_destination(cls, value: str | None) -> str | None:
        if value is not None and not _ID_RE.fullmatch(value):
            raise ValueError("destination_id is invalid")
        return value


class DataExportRequest(RequestBase):
    artifact_id: str
    destination_id: str
    output_format: Literal["jsonl", "csv", "parquet"] | None = None
    compression: CompressionName | None = None
    expires_in_seconds: int | None = Field(default=None, ge=60, le=31_536_000)
    limits: ExecutionLimits = Field(default_factory=ExecutionLimits)

    @field_validator("artifact_id")
    @classmethod
    def validate_artifact_id(cls, value: str) -> str:
        if not _ARTIFACT_ID_RE.fullmatch(value):
            raise ValueError("artifact_id is invalid")
        return value

    @field_validator("destination_id")
    @classmethod
    def validate_destination(cls, value: str) -> str:
        if not _ID_RE.fullmatch(value):
            raise ValueError("destination_id is invalid")
        return value


class SqlResultOutput(BaseModel):
    request_id: str
    correlation_id: str | None = None
    resource_id: str
    mode: Literal["template", "restricted", "procedure"]
    template_id: str | None = None
    template_version: int | None = None
    procedure: str | None = None
    columns: list[ColumnMeta]
    rows: list[list[Any]]
    row_count: int = Field(ge=0)
    duration_ms: float = Field(ge=0)


class SqlHealthcheckOutput(BaseModel):
    request_id: str
    resource_id: str
    sql_ok: bool
    latency_ms: float = Field(ge=0)


class WorkerHealthcheckOutput(BaseModel):
    request_id: str
    worker_id: str
    host_id: str
    version: str
    status: str
    task_types: list[str]
    concurrency: int
    resources: list[str]
    conductor_connected: bool


TASK_INPUT_MODELS: dict[str, type[BaseModel]] = {
    TASK_SQL_QUERY: SqlQueryRequest,
    TASK_SQL_EXTRACT: SqlExtractRequest,
    TASK_SQL_PROCEDURE: SqlProcedureRequest,
    TASK_SQL_HEALTHCHECK: SqlHealthcheckRequest,
    TASK_DATA_TRANSFORM: DataTransformRequest,
    TASK_DATA_EXPORT: DataExportRequest,
    TASK_WORKER_HEALTHCHECK: WorkerHealthcheckRequest,
}

TASK_OUTPUT_MODELS: dict[str, type[BaseModel]] = {
    TASK_SQL_QUERY: SqlResultOutput,
    TASK_SQL_EXTRACT: ArtifactManifest,
    TASK_SQL_PROCEDURE: SqlResultOutput,
    TASK_SQL_HEALTHCHECK: SqlHealthcheckOutput,
    TASK_DATA_TRANSFORM: ArtifactManifest,
    TASK_DATA_EXPORT: ArtifactManifest,
    TASK_WORKER_HEALTHCHECK: WorkerHealthcheckOutput,
}
