from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from comex_worker.core.constants import ARTIFACT_FORMATS, COMPRESSIONS

ColumnType = Literal[
    "string", "int32", "int64", "float64", "bool", "decimal", "binary", "date", "time", "timestamp"
]
ArtifactFormat = Literal["jsonl", "csv", "parquet"]
CompressionName = Literal["none", "gzip", "zstd", "snappy"]


class ColumnMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    type: ColumnType
    nullable: bool = True
    precision: int | None = Field(default=None, ge=1, le=38)
    scale: int | None = Field(default=None, ge=0, le=38)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not value or any(ord(ch) < 32 for ch in value) or len(value) > 256:
            raise ValueError("column name is empty or contains control characters")
        return value

    @model_validator(mode="after")
    def validate_type_metadata(self) -> ColumnMeta:
        if self.type == "decimal":
            if self.precision is None or self.scale is None:
                raise ValueError("decimal columns require precision and scale")
            if self.scale > self.precision:
                raise ValueError("decimal scale cannot exceed precision")
        elif self.precision is not None or self.scale is not None:
            raise ValueError("precision/scale only apply to decimal columns")
        return self


class ArtifactSchema(BaseModel):
    model_config = ConfigDict(extra="forbid")

    columns: list[ColumnMeta] = Field(min_length=1)

    def fingerprint(self) -> str:
        canonical = json.dumps(
            [column.model_dump(mode="json") for column in self.columns],
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()


class ArtifactManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    artifact_id: str
    artifact_ref: str
    destination_id: str
    format: ArtifactFormat
    compression: CompressionName = "none"
    row_count: int = Field(ge=0)
    size_bytes: int = Field(ge=0)
    sha256: str
    schema_metadata: ArtifactSchema = Field(alias="schema")
    extracted_at: datetime
    processing_duration_ms: float = Field(ge=0)
    expires_at: datetime
    resource_id: str | None = None
    request_id: str | None = None
    template_id: str | None = None
    template_version: int | None = None
    procedure: str | None = None
    mode: Literal["template", "restricted", "procedure", "transform", "export"] | None = None
    watermark: dict[str, Any] | None = None
    source_artifacts: list[str] = Field(default_factory=list)
    operation: Literal["extract", "transform", "export"] = "extract"
    transform_operations: list[str] = Field(default_factory=list)

    @field_validator("sha256")
    @classmethod
    def validate_sha(cls, value: str) -> str:
        if len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
            raise ValueError("sha256 must be lowercase hex")
        return value

    @field_validator("extracted_at", "expires_at")
    @classmethod
    def ensure_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @field_validator("artifact_ref")
    @classmethod
    def validate_ref(cls, value: str) -> str:
        if not value.startswith("comex-artifact://") or ".." in value or " " in value:
            raise ValueError("artifact_ref is invalid")
        return value

    @model_validator(mode="after")
    def validate_times(self) -> ArtifactManifest:
        if self.expires_at <= self.extracted_at:
            raise ValueError("expires_at must be later than extracted_at")
        return self


def normalize_columns(columns: list[ColumnMeta]) -> list[ColumnMeta]:
    """Return column metadata with safe, unique names in original order."""
    normalized: list[ColumnMeta] = []
    used: dict[str, int] = {}
    for index, column in enumerate(columns):
        raw_name = (
            "".join(ch for ch in column.name if ord(ch) >= 32).strip() or f"column_{index + 1}"
        )
        name = raw_name
        if name in used:
            used[raw_name] += 1
            name = f"{raw_name}_{used[raw_name]}"
        else:
            used[raw_name] = 1
        while name in {existing.name for existing in normalized}:
            used[raw_name] += 1
            name = f"{raw_name}_{used[raw_name]}"
        if name != column.name:
            normalized.append(column.model_copy(update={"name": name}))
        else:
            normalized.append(column)
    return normalized


def schema_fingerprint(columns: list[ColumnMeta]) -> str:
    return ArtifactSchema(columns=columns).fingerprint()


def validate_compression(format_name: str, compression: str) -> None:
    if format_name not in ARTIFACT_FORMATS:
        raise ValueError("unsupported artifact format")
    if compression not in COMPRESSIONS:
        raise ValueError("unsupported compression")
    if format_name in ("jsonl", "csv") and compression not in ("none", "gzip"):
        raise ValueError("jsonl/csv support only none or gzip compression")
