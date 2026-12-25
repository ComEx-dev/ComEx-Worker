from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from comex_worker.core.config import SQLPolicyConfig
from comex_worker.core.errors import (
    ConfigError,
    NotFoundError,
    RequestValidationError,
    SqlPolicyError,
)
from comex_worker.core.parameters import ParameterSpec
from comex_worker.security.sql_policy import validate_sql_policy

_TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_PLACEHOLDER_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")


@dataclass(frozen=True, slots=True)
class Placeholder:
    start: int
    end: int
    name: str


def scan_placeholders(sql: str) -> tuple[list[Placeholder], str]:
    """Find named ``:param`` placeholders outside strings/comments/brackets.

    Returns placeholders in source order and a masked SQL string where each
    placeholder is replaced by ``NULL`` for parsing/policy validation.
    """
    placeholders: list[Placeholder] = []
    masked: list[str] = []
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < length else ""
        if ch == "'":
            start = i
            i += 1
            while i < length:
                if sql[i] == "'":
                    if i + 1 < length and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            masked.append(sql[start:i])
            continue
        if ch == '"' or ch == "[":
            close = '"' if ch == '"' else "]"
            start = i
            i += 1
            while i < length:
                if sql[i] == close:
                    if i + 1 < length and sql[i + 1] == close:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            masked.append(sql[start:i])
            continue
        if ch == "-" and nxt == "-":
            start = i
            i += 2
            while i < length and sql[i] not in "\r\n":
                i += 1
            masked.append(sql[start:i])
            continue
        if ch == "/" and nxt == "*":
            start = i
            i += 2
            depth = 1
            while i < length and depth:
                if sql.startswith("/*", i):
                    depth += 1
                    i += 2
                elif sql.startswith("*/", i):
                    depth -= 1
                    i += 2
                else:
                    i += 1
            masked.append(sql[start:i])
            continue
        if ch == ":" and nxt == ":":
            masked.append("::")
            i += 2
            continue
        if ch == ":":
            match = re.match(r":[A-Za-z_][A-Za-z0-9_]{0,63}", sql[i:])
            if match is not None:
                name = match.group(0)[1:]
                placeholders.append(Placeholder(i, i + len(match.group(0)), name))
                masked.append("NULL")
                i += len(match.group(0))
                continue
        masked.append(ch)
        i += 1
    return placeholders, "".join(masked)


class TemplateLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_rows: int | None = Field(default=None, ge=1, le=100_000_000)
    max_bytes: int | None = Field(default=None, ge=1024, le=1024**4)
    timeout_seconds: int | None = Field(default=None, ge=1, le=3600)
    batch_rows: int | None = Field(default=None, ge=1, le=500_000)


class KeysetPagination(BaseModel):
    model_config = ConfigDict(extra="forbid")

    strategy: str = "keyset"
    key_column: str
    parameter: str
    limit_parameter: str | None = None
    page_size: int = Field(default=5000, ge=1, le=100_000)

    @field_validator("strategy")
    @classmethod
    def validate_strategy(cls, value: str) -> str:
        if value != "keyset":
            raise ValueError("only keyset pagination is supported")
        return value

    @field_validator("key_column", "parameter", "limit_parameter")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is not None and not _PLACEHOLDER_NAME_RE.fullmatch(value):
            raise ValueError("pagination identifiers are invalid")
        return value


class WatermarkSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    column: str
    since_parameter: str
    until_parameter: str

    @field_validator("column")
    @classmethod
    def validate_column(cls, value: str) -> str:
        if not _PLACEHOLDER_NAME_RE.fullmatch(value):
            raise ValueError("watermark column is invalid")
        return value

    @field_validator("since_parameter", "until_parameter")
    @classmethod
    def validate_params(cls, value: str) -> str:
        if not _PLACEHOLDER_NAME_RE.fullmatch(value):
            raise ValueError("watermark parameter name is invalid")
        return value


class QueryTemplate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    _masked_sql: str = PrivateAttr(default="")

    id: str
    version: int = Field(default=1, ge=1, le=999999)
    title: str | None = None
    description: str = ""
    resource_id: str
    policy_id: str
    sql: str = Field(min_length=1)
    parameters: list[ParameterSpec] = Field(default_factory=list)
    limits: TemplateLimits = Field(default_factory=TemplateLimits)
    pagination: KeysetPagination | None = None
    watermark: WatermarkSpec | None = None
    source_path: str | None = Field(default=None, exclude=True)

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        if not _TEMPLATE_ID_RE.fullmatch(value):
            raise ValueError("template id is invalid")
        return value

    @field_validator("resource_id", "policy_id")
    @classmethod
    def validate_ref(cls, value: str) -> str:
        if not _TEMPLATE_ID_RE.fullmatch(value):
            raise ValueError("template resource/policy id is invalid")
        return value

    @field_validator("parameters")
    @classmethod
    def validate_parameter_list(cls, value: list[ParameterSpec]) -> list[ParameterSpec]:
        names = [param.name for param in value]
        if len(set(names)) != len(names):
            raise ValueError("template parameter names must be unique")
        return value

    @model_validator(mode="after")
    def validate_structure(self) -> QueryTemplate:
        placeholders, masked = scan_placeholders(self.sql)
        declared = {param.name: param for param in self.parameters}
        placeholder_names = {placeholder.name for placeholder in placeholders}
        unknown = placeholder_names - set(declared)
        if unknown:
            raise ValueError("SQL contains undeclared placeholders: " + ", ".join(sorted(unknown)))
        unused = set(declared) - placeholder_names
        if unused:
            raise ValueError("template declares unused parameters: " + ", ".join(sorted(unused)))
        if self.pagination is not None:
            param = declared.get(self.pagination.parameter)
            if param is None:
                raise ValueError("pagination parameter is not declared")
            if param.required or param.default is not None:
                raise ValueError("pagination parameter must be optional with default null")
            if self.pagination.parameter not in placeholder_names:
                raise ValueError("pagination parameter is not used by SQL")
            if self.pagination.limit_parameter is not None:
                limit_param = declared.get(self.pagination.limit_parameter)
                if limit_param is None:
                    raise ValueError("pagination limit parameter is not declared")
                if (
                    limit_param.type != "integer"
                    or limit_param.required
                    or limit_param.default is not None
                ):
                    raise ValueError(
                        "pagination limit parameter must be an optional integer with default null"
                    )
                if self.pagination.limit_parameter not in placeholder_names:
                    raise ValueError("pagination limit parameter is not used by SQL")
                if self.pagination.limit_parameter == self.pagination.parameter:
                    raise ValueError("pagination parameter and limit_parameter must differ")
        if self.watermark is not None:
            for name in (self.watermark.since_parameter, self.watermark.until_parameter):
                if name not in declared:
                    raise ValueError("watermark parameter is not declared")
                if name not in placeholder_names:
                    raise ValueError("watermark parameter is not used by SQL")
        # Replace placeholders with type-compatible literals so parsing and policy
        # validation see the same statement shape as execution.
        literals = {
            "string": "'x'",
            "integer": "1",
            "number": "1",
            "boolean": "1",
            "date": "'2026-01-01'",
            "datetime": "'2026-01-01T00:00:00'",
            "uuid": "'00000000-0000-0000-0000-000000000000'",
        }
        parts: list[str] = []
        cursor = 0
        for placeholder in placeholders:
            spec = declared[placeholder.name]
            parts.append(self.sql[cursor : placeholder.start])
            parts.append(literals[spec.type])
            cursor = placeholder.end
        parts.append(self.sql[cursor:])
        del masked
        self._masked_sql = "".join(parts)
        return self

    @property
    def masked_sql(self) -> str:
        return getattr(self, "_masked_sql", self.sql)

    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode("utf-8")).hexdigest()

    def parameter_spec(self, name: str) -> ParameterSpec:
        for param in self.parameters:
            if param.name == name:
                return param
        raise RequestValidationError(f"Unknown query parameter {name!r}")

    def validate_parameters(self, values: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(values, dict):
            raise RequestValidationError("parameters must be an object")
        declared_names = {param.name for param in self.parameters}
        extra = set(values) - declared_names
        if extra:
            raise RequestValidationError("Unknown query parameters: " + ", ".join(sorted(extra)))
        resolved: dict[str, Any] = {}
        for spec in self.parameters:
            if spec.name in values:
                resolved[spec.name] = spec.validate_value(values[spec.name])
            elif spec.default is not None:
                resolved[spec.name] = spec.validate_value(spec.default)
            elif spec.required:
                raise RequestValidationError(f"Missing required parameter {spec.name!r}")
            else:
                resolved[spec.name] = None
        return resolved

    def render(self, values: dict[str, Any]) -> tuple[str, list[Any]]:
        resolved = self.validate_parameters(values)
        placeholders, _ = scan_placeholders(self.sql)
        sql_parts: list[str] = []
        bound: list[Any] = []
        cursor = 0
        for placeholder in placeholders:
            sql_parts.append(self.sql[cursor : placeholder.start])
            sql_parts.append("?")
            bound.append(resolved[placeholder.name])
            cursor = placeholder.end
        sql_parts.append(self.sql[cursor:])
        return "".join(sql_parts), bound

    def validate_sql(self, policy: SQLPolicyConfig) -> None:
        if policy.resource_id != self.resource_id:
            raise ConfigError(
                f"Template {self.id!r} is for resource {self.resource_id!r}, not {policy.resource_id!r}"
            )
        if not policy.template_allowed(self.id, self.version):
            raise ConfigError(
                f"Template {self.id}@{self.version} is not listed in policy allowed_templates"
            )
        try:
            validate_sql_policy(self.masked_sql, policy)
        except SqlPolicyError as exc:
            raise ConfigError(
                f"Template {self.id}@{self.version} violates SQL policy {self.policy_id!r}: {exc.message}"
            ) from exc


class TemplateRegistry:
    def __init__(self, templates: list[QueryTemplate]) -> None:
        self._by_key: dict[tuple[str, int], QueryTemplate] = {}
        self._by_id: dict[str, list[QueryTemplate]] = {}
        for template in templates:
            key = (template.id, template.version)
            if key in self._by_key:
                raise ConfigError(f"Duplicate query template {template.id}@{template.version}")
            self._by_key[key] = template
            self._by_id.setdefault(template.id, []).append(template)
        for versions in self._by_id.values():
            versions.sort(key=lambda item: item.version)

    def __len__(self) -> int:
        return len(self._by_key)

    def ids(self) -> list[str]:
        return sorted(self._by_id)

    def resolve(self, template_id: str, version: int | None = None) -> QueryTemplate:
        versions = self._by_id.get(template_id)
        if not versions:
            raise NotFoundError(f"Unknown query template {template_id!r}")
        if version is None:
            return versions[-1]
        for template in versions:
            if template.version == version:
                return template
        raise NotFoundError(f"Unknown query template version {template_id}@{version}")

    def templates(self) -> list[QueryTemplate]:
        return list(self._by_key.values())


def load_template_file(path: Path, config_policies: dict[str, SQLPolicyConfig]) -> QueryTemplate:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot read query template file: {path}") from exc
    if not isinstance(raw, dict):
        raise ConfigError(f"Query template file must contain a mapping: {path}")
    try:
        template = QueryTemplate.model_validate(raw)
    except Exception as exc:
        raise ConfigError(f"Invalid query template {path.name}: {exc}") from exc
    template.source_path = str(path)
    policy = config_policies.get(template.policy_id)
    if policy is None:
        raise ConfigError(
            f"Template {template.id!r} references unknown policy {template.policy_id!r}"
        )
    if policy.resource_id != template.resource_id:
        raise ConfigError(
            f"Template {template.id!r} and policy {template.policy_id!r} use different resources"
        )
    template.validate_sql(policy)
    return template


def load_templates(
    directory: Path, config_policies: dict[str, SQLPolicyConfig]
) -> TemplateRegistry:
    if not directory.is_dir():
        raise ConfigError(f"Query template directory does not exist: {directory}")
    files = sorted(
        path
        for pattern in ("*.yaml", "*.yml")
        for path in directory.rglob(pattern)
        if path.is_file()
    )
    templates: list[QueryTemplate] = []
    for path in files:
        templates.append(load_template_file(path, config_policies))
    if not templates:
        raise ConfigError(f"No query templates found in {directory}")
    return TemplateRegistry(templates)
