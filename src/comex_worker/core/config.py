from __future__ import annotations

import os
import re
import uuid
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit, urlunsplit

import yaml
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from comex_worker.core.constants import (
    ARTIFACT_FORMATS,
    CANONICAL_HEARTBEAT_URL,
    CANONICAL_MANAGEMENT_URL,
    CANONICAL_REGISTRATION_URL,
    CANONICAL_SERVER_URL,
    CANONICAL_WORKER_MANAGEMENT_URL,
    DEFAULT_ALLOWED_FUNCTIONS,
    DEFAULT_INLINE_MAX_BYTES,
    HARD_DENIED_FUNCTIONS,
    MAX_INLINE_POLICY_BYTES,
)
from comex_worker.core.errors import ConfigError
from comex_worker.core.parameters import ParameterSpec, validate_schema_table
from comex_worker.core.paths import comex_home
from comex_worker.security.secrets import validate_secret_ref

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
_WORKER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{1,63}$")
_HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")
_HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._:-]{0,127}$")
_TASK_TYPE_RE = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TEMPLATE_ALLOW_RE = re.compile(r"^(\*|[a-z0-9][a-z0-9._-]{1,127}(@[1-9][0-9]{0,5})?)$")
_PROC_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$#@]{0,127}\.[A-Za-z_][A-Za-z0-9_$#@]{0,127}$")
_SECRET_REF_RE = re.compile(r"^(env|file|systemd|dpapi):\S+$|^wm:[a-z][a-z0-9_-]{0,63}$")
_CREDENTIAL_REF_RE = re.compile(r"^(credential|file|systemd|dpapi):\S+$")


class RegistrationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str = CANONICAL_REGISTRATION_URL
    management_url: str = CANONICAL_MANAGEMENT_URL
    worker_id: str | None = None
    connect_timeout_seconds: float = Field(default=10.0, ge=0.5, le=300)
    read_timeout_seconds: float = Field(default=30.0, ge=1, le=900)
    poll_max_seconds: float = Field(default=30.0, ge=1, le=300)
    verify_timeout_seconds: float = Field(default=10.0, ge=1, le=120)

    @field_validator("base_url", "management_url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        raw = value.strip().rstrip("/")
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https"):
            raise ValueError("registration URLs must use http or https")
        if not parts.hostname or parts.username or parts.password:
            raise ValueError("registration URLs must not contain credentials")
        if parts.query or parts.fragment:
            raise ValueError("registration URLs must not contain a query or fragment")
        return raw

    @field_validator("worker_id")
    @classmethod
    def validate_worker_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            parsed = uuid.UUID(value)
        except ValueError as exc:
            raise ValueError(
                "registration.worker_id must be the server-issued worker UUID"
            ) from exc
        if str(parsed) != value.lower():
            raise ValueError("registration.worker_id must be the server-issued worker UUID")
        return value.lower()


ParameterType = Literal["string", "integer", "number", "boolean", "date", "datetime", "uuid"]
ColumnType = Literal[
    "string", "int32", "int64", "float64", "bool", "decimal", "binary", "date", "time", "timestamp"
]
Environment = Literal["production", "staging", "development"]
TaskType = str
FormatName = Literal["jsonl", "csv", "parquet", "json"]
CompressionName = Literal["none", "gzip", "zstd", "snappy"]


def _resolve_path_value(value: Path | None, info: ValidationInfo) -> Path | None:
    if value is None:
        return None
    raw = Path(value).expanduser()
    if raw.is_absolute():
        return raw.resolve()
    context = info.context or {}
    base_dir = Path(context.get("base_dir", Path.cwd()))
    return (base_dir / raw).resolve()


ConfigPath = Annotated[Path, AfterValidator(_resolve_path_value)]
OptionalConfigPath = Annotated[Path | None, AfterValidator(_resolve_path_value)]


def _check_secret_ref(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    if not _SECRET_REF_RE.fullmatch(value) or not validate_secret_ref(value):
        raise ValueError(f"{label} must be scheme:target (env|file|systemd|dpapi)")
    return value


def _default_storage_formats() -> list[FormatName]:
    return ["json", "jsonl", "csv", "parquet"]


class HostConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str | None = None
    instance_id: str = "default"
    name: str | None = None
    environment: Environment = "production"
    state_dir: ConfigPath = Field(default_factory=lambda: comex_home() / "state")
    queries_dir: OptionalConfigPath = None
    template_source: Literal["local", "worker_management"] = "local"
    template_refresh_seconds: int = Field(default=300, ge=5, le=86400)
    managed_secret_cache_seconds: int = Field(default=60, ge=0, le=86400)
    service_account: str | None = None
    service_group: str | None = None

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str | None) -> str | None:
        if value is not None and not _HOST_ID_RE.fullmatch(value):
            raise ValueError("host.id must match [A-Za-z0-9][A-Za-z0-9._-]{2,63}")
        return value

    @field_validator("instance_id")
    @classmethod
    def validate_instance_id(cls, value: str) -> str:
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{1,31}", value):
            raise ValueError("host.instance_id must match ^[a-z0-9][a-z0-9-]{1,31}$")
        return value

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str | None) -> str | None:
        if value is not None and not _HOSTNAME_RE.fullmatch(value):
            raise ValueError("host.name contains unsupported characters")
        return value

    @field_validator("service_account", "service_group")
    @classmethod
    def validate_service_identity(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Za-z0-9_.][A-Za-z0-9_.@\\-]{0,63}", value):
            raise ValueError("service_account/service_group contains unsupported characters")
        return value


class SupervisorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_workers: int = Field(default=8, ge=1, le=64)
    max_concurrent_tasks: int = Field(default=32, ge=1, le=512)
    max_sql_connections: int = Field(default=32, ge=1, le=256)
    heartbeat_interval_seconds: float = Field(default=5.0, ge=0.5, le=60)
    heartbeat_stale_seconds: float = Field(default=20.0, ge=2, le=600)
    shutdown_timeout_seconds: float = Field(default=30.0, ge=0.1, le=1800)
    restart_initial_seconds: float = Field(default=1.0, ge=0.05, le=60)
    restart_max_seconds: float = Field(default=60.0, ge=0.1, le=3600)
    stable_seconds: float = Field(default=60.0, ge=1, le=86400)
    control_enabled: bool = True
    control_host: Literal["127.0.0.1"] = "127.0.0.1"
    control_port: int = Field(default=8765, ge=1024, le=65535)
    memory_max_mb: int | None = Field(default=None, ge=64, le=1048576)

    @model_validator(mode="after")
    def validate_supervisor(self) -> SupervisorConfig:
        if self.heartbeat_stale_seconds < self.heartbeat_interval_seconds * 2:
            raise ValueError(
                "heartbeat_stale_seconds must be at least 2x heartbeat_interval_seconds"
            )
        if self.restart_max_seconds < self.restart_initial_seconds:
            raise ValueError("restart_max_seconds must be >= restart_initial_seconds")
        return self


class LimitsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_artifact_bytes: int = Field(default=5 * 1024**3, ge=1024, le=1024**4)
    max_temp_bytes: int = Field(default=5 * 1024**3, ge=1024, le=1024**4)
    max_task_seconds: int = Field(default=900, ge=1, le=86400)
    max_batch_rows: int = Field(default=5000, ge=1, le=500000)
    min_free_disk_bytes: int = Field(default=128 * 1024**2, ge=0, le=1024**4)
    idempotency_stale_seconds: float = Field(default=1800.0, ge=30, le=86400)
    cleanup_interval_seconds: float = Field(default=300.0, ge=10, le=86400)
    execution_retention_days: int = Field(default=30, ge=1, le=3650)


class ConductorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str
    auth_mode: Literal["api_key", "basic"] = "api_key"
    credential_ref: str = "credential:default"
    heartbeat_url: str = CANONICAL_HEARTBEAT_URL
    username: str | None = None
    password_ref: str | None = None
    ca_bundle: OptionalConfigPath = None
    allow_cert: bool = False
    client_cert: OptionalConfigPath = None
    client_key: OptionalConfigPath = None
    verify: Literal[True] = True
    http2: Literal[False] = False
    proxy: str | None = None
    trust_env: bool = True
    connect_timeout_seconds: float = Field(default=10.0, ge=0.5, le=300)
    read_timeout_seconds: float = Field(default=30.0, ge=1, le=900)
    poll_timeout_ms: int = Field(default=1000, ge=0, le=5000)
    domain: str | None = None
    update_retries: int = Field(default=3, ge=0, le=10)
    backoff_initial_seconds: float = Field(default=1.0, ge=0.05, le=60)
    backoff_max_seconds: float = Field(default=30.0, ge=0.1, le=600)
    circuit_failure_threshold: int = Field(default=5, ge=1, le=100)
    circuit_reset_seconds: float = Field(default=15.0, ge=0.1, le=600)

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str) -> str:
        raw = value.strip().rstrip("/")
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https"):
            raise ValueError("conductor.base_url must use http or https")
        if not parts.hostname or parts.username or parts.password:
            raise ValueError("conductor.base_url must not contain credentials")
        if parts.query or parts.fragment:
            raise ValueError("conductor.base_url must not contain a query or fragment")
        if not parts.path.rstrip("/").endswith("/api"):
            raise ValueError("conductor.base_url must end with /api")
        return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        if not value or ":" in value or any(ch.isspace() for ch in value):
            raise ValueError("conductor.username must be non-empty and contain no colon or spaces")
        return value

    @field_validator("password_ref")
    @classmethod
    def validate_password_ref(cls, value: str | None) -> str | None:
        checked = _check_secret_ref(value, "conductor.password_ref")
        return checked

    @field_validator("credential_ref")
    @classmethod
    def validate_credential_ref(cls, value: str) -> str:
        if not _CREDENTIAL_REF_RE.fullmatch(value):
            raise ValueError(
                "conductor.credential_ref must be credential:default or file|systemd|dpapi:<target>"
            )
        scheme, target = value.split(":", 1)
        if scheme in {"file", "dpapi"} and not Path(target).is_absolute():
            raise ValueError("conductor.credential_ref file/dpapi paths must be absolute")
        if scheme == "credential" and target != "default":
            raise ValueError("conductor.credential_ref only supports credential:default")
        return value

    @field_validator("heartbeat_url")
    @classmethod
    def validate_heartbeat_url(cls, value: str) -> str:
        raw = value.strip().rstrip("/")
        if raw != CANONICAL_HEARTBEAT_URL:
            raise ValueError("conductor.heartbeat_url must equal the fixed worker endpoint")
        return raw

    @field_validator("proxy")
    @classmethod
    def validate_proxy(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("conductor.proxy must be an http or https proxy URL")
        if parts.username or parts.password:
            raise ValueError("put proxy credentials in environment variables, not in YAML")
        return value.strip()

    @field_validator("domain")
    @classmethod
    def validate_domain(cls, value: str | None) -> str | None:
        if value is not None and not _TASK_TYPE_RE.fullmatch(value):
            raise ValueError("conductor.domain has unsupported characters")
        return value

    @model_validator(mode="after")
    def validate_timeouts(self) -> ConductorConfig:
        if self.auth_mode == "api_key":
            if self.username is not None or self.password_ref is not None:
                raise ValueError(
                    "conductor.username/password_ref are not allowed in api_key mode; "
                    "set auth_mode: basic for the migration window or remove them"
                )
        elif self.username is None or self.password_ref is None:
            raise ValueError("auth_mode: basic requires conductor.username and password_ref")
        if self.read_timeout_seconds * 1000 < self.poll_timeout_ms + 1000:
            raise ValueError("conductor.read_timeout_seconds must exceed poll_timeout_ms by >= 1s")
        if self.backoff_max_seconds < self.backoff_initial_seconds:
            raise ValueError("conductor.backoff_max_seconds must be >= backoff_initial_seconds")
        if (self.client_cert is None) != (self.client_key is None):
            raise ValueError("conductor.client_cert and client_key must be configured together")
        return self


class WorkerManagementConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str | None = None
    ca_bundle: OptionalConfigPath = None
    allow_cert: bool | None = None
    client_cert: OptionalConfigPath = None
    client_key: OptionalConfigPath = None
    proxy: str | None = None
    trust_env: bool | None = None

    @field_validator("base_url")
    @classmethod
    def validate_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        raw = value.strip().rstrip("/")
        parts = urlsplit(raw)
        if parts.scheme not in ("http", "https"):
            raise ValueError("worker_management.base_url must use http or https")
        if not parts.hostname or parts.username or parts.password:
            raise ValueError("worker_management.base_url must not contain credentials")
        if parts.query or parts.fragment:
            raise ValueError("worker_management.base_url must not contain a query or fragment")
        if not parts.path.rstrip("/").endswith("/api/worker/v1"):
            raise ValueError("worker_management.base_url must end with /api/worker/v1")
        return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))

    @field_validator("proxy")
    @classmethod
    def validate_proxy(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("worker_management.proxy must be an http or https proxy URL")
        if parts.username or parts.password:
            raise ValueError("put proxy credentials in environment variables, not in YAML")
        return value.strip()

    @model_validator(mode="after")
    def validate_worker_management(self) -> WorkerManagementConfig:
        if (self.client_cert is None) != (self.client_key is None):
            raise ValueError(
                "worker_management.client_cert and client_key must be configured together"
            )
        return self


def validate_worker_id(value: str) -> str:
    if not _WORKER_ID_RE.fullmatch(value):
        raise ValueError("worker id must match [a-z0-9][a-z0-9._-]{1,31}")
    return value


class ConductorServerConfig(ConductorConfig):
    workers: list[str] = Field(default_factory=list)

    @field_validator("workers")
    @classmethod
    def validate_workers(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("server workers contains duplicates")
        for worker_id in value:
            validate_worker_id(worker_id)
        return value


class PoolConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_connections: int = Field(default=4, ge=1, le=64)
    acquire_timeout_seconds: float = Field(default=15.0, ge=0.1, le=300)


class SyntheticColumn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    type: ColumnType
    precision: int | None = Field(default=None, ge=1, le=38)
    scale: int | None = Field(default=None, ge=0, le=38)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not _IDENT_RE.fullmatch(value) or len(value) > 128:
            raise ValueError("synthetic column name is invalid")
        return value

    @model_validator(mode="after")
    def validate_decimal(self) -> SyntheticColumn:
        if self.type == "decimal":
            if self.precision is None or self.scale is None:
                raise ValueError("decimal columns need precision and scale")
            if self.scale > self.precision:
                raise ValueError("scale cannot exceed precision")
        elif self.precision is not None or self.scale is not None:
            raise ValueError("precision/scale only apply to decimal columns")
        return self


class SyntheticConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: int = Field(default=1000, ge=0, le=10_000_000)
    start_id: int = Field(default=1, ge=-(2**31), le=2**31 - 1)
    columns: list[SyntheticColumn] = Field(min_length=1)

    @field_validator("columns")
    @classmethod
    def unique_columns(cls, value: list[SyntheticColumn]) -> list[SyntheticColumn]:
        names = [column.name for column in value]
        if len(set(names)) != len(names):
            raise ValueError("synthetic column names must be unique")
        return value


class ResourceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["mssql", "synthetic"] = "mssql"
    enabled: bool = True
    driver: str = "ODBC Driver 18 for SQL Server"
    server: str | None = None
    port: int = Field(default=1433, ge=1, le=65535)
    database: str | None = None
    authentication: Literal["integrated", "sql"] = "integrated"
    username: str | None = None
    password_ref: str | None = None
    encrypt: Literal[True] = True
    trust_server_certificate: bool = False
    connect_timeout_seconds: int = Field(default=10, ge=1, le=120)
    query_timeout_seconds: int = Field(default=60, ge=1, le=3600)
    pool: PoolConfig = Field(default_factory=PoolConfig)
    synthetic: SyntheticConfig | None = None

    @field_validator("server", "database")
    @classmethod
    def validate_nonempty(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or any(ch in value for ch in ";\r\n")):
            raise ValueError("SQL server/database value is invalid")
        return value

    @field_validator("driver")
    @classmethod
    def validate_driver(cls, value: str) -> str:
        if not value.strip() or any(ch in value for ch in "{};\r\n"):
            raise ValueError("ODBC driver name is invalid")
        return value

    @field_validator("password_ref")
    @classmethod
    def validate_password_ref(cls, value: str | None) -> str | None:
        return _check_secret_ref(value, "resource.password_ref")

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or any(ch in value for ch in ";\r\n")):
            raise ValueError("SQL username is invalid")
        return value

    @model_validator(mode="after")
    def validate_resource(self) -> ResourceConfig:
        if self.type == "synthetic":
            if self.synthetic is None:
                raise ValueError("synthetic resources require a synthetic section")
            if (
                self.server is not None
                or self.database is not None
                or self.password_ref is not None
                or self.trust_server_certificate
            ):
                raise ValueError(
                    "synthetic resources must not set SQL server/database/secret/trust_server_certificate fields"
                )
            return self
        if self.synthetic is not None:
            raise ValueError("synthetic section is only valid for type=synthetic resources")
        if not self.server:
            raise ValueError("mssql resources require server")
        if not self.database:
            raise ValueError("mssql resources require database")
        if self.authentication == "sql":
            if not self.username or not self.password_ref:
                raise ValueError("SQL authentication requires username and password_ref")
        elif self.password_ref is not None:
            raise ValueError("integrated authentication must not set password_ref")
        return self


class ProcedurePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    parameters: list[ParameterSpec] = Field(default_factory=list)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not _PROC_RE.fullmatch(value):
            raise ValueError("procedure name must be schema.name")
        return value

    @field_validator("parameters")
    @classmethod
    def unique_parameters(cls, value: list[ParameterSpec]) -> list[ParameterSpec]:
        names = [param.name.lower() for param in value]
        if len(set(names)) != len(names):
            raise ValueError("procedure parameter names must be unique")
        return value


class SQLPolicyConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    resource_id: str
    allowed_schemas: list[str] = Field(min_length=1)
    allowed_tables: list[str] = Field(default_factory=list)
    allowed_views: list[str] = Field(default_factory=list)
    allowed_templates: list[str] = Field(default_factory=list)
    allow_restricted_sql: bool = False
    allow_procedures: bool = False
    allow_updates: bool = False
    allow_upserts: bool = False
    allow_deletes: bool = False
    allowed_procedures: list[ProcedurePolicy] = Field(default_factory=list)
    allowed_functions: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED_FUNCTIONS))
    max_rows: int = Field(default=100_000, ge=1, le=100_000_000)
    max_bytes: int = Field(default=256 * 1024**2, ge=1024, le=1024**4)
    timeout_seconds: int = Field(default=60, ge=1, le=3600)
    max_batch_rows: int = Field(default=5000, ge=1, le=500_000)
    inline_max_rows: int = Field(default=1000, ge=1, le=1_000_000)
    inline_max_bytes: int = Field(
        default=DEFAULT_INLINE_MAX_BYTES, ge=1024, le=MAX_INLINE_POLICY_BYTES
    )

    @field_validator("resource_id")
    @classmethod
    def validate_resource_id(cls, value: str) -> str:
        if not _ID_RE.fullmatch(value):
            raise ValueError("policy resource_id is invalid")
        return value

    @field_validator("allowed_schemas")
    @classmethod
    def validate_schemas(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("allowed_schemas contains duplicates")
        for schema in value:
            if schema != "*" and not _IDENT_RE.fullmatch(schema):
                raise ValueError(f"invalid schema name {schema!r}")
        return value

    @field_validator("allowed_tables", "allowed_views")
    @classmethod
    def validate_table_list(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("allowed table/view list contains duplicates")
        for table in value:
            if table != "*" and not validate_schema_table(table):
                raise ValueError(f"invalid table/view name {table!r}; expected schema.name")
        return value

    @field_validator("allowed_templates")
    @classmethod
    def validate_template_list(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("allowed_templates contains duplicates")
        for entry in value:
            if not _TEMPLATE_ALLOW_RE.fullmatch(entry):
                raise ValueError(f"invalid allowed_templates entry {entry!r}")
        return value

    @field_validator("allowed_functions")
    @classmethod
    def validate_functions(cls, value: list[str]) -> list[str]:
        normalized: list[str] = []
        for entry in value:
            name = entry.strip().lower()
            if name != "*" and not _IDENT_RE.fullmatch(name):
                raise ValueError(f"invalid function name {entry!r}")
            if name in HARD_DENIED_FUNCTIONS:
                raise ValueError(f"function {name!r} cannot be allowed")
            if name not in normalized:
                normalized.append(name)
        return normalized

    @model_validator(mode="after")
    def validate_policy(self) -> SQLPolicyConfig:
        allowed_schema_set = set(self.allowed_schemas)
        schema_wildcard = "*" in allowed_schema_set
        for table in [*self.allowed_tables, *self.allowed_views]:
            if table == "*":
                continue
            schema = table.split(".", 1)[0]
            if schema not in allowed_schema_set and not schema_wildcard:
                raise ValueError(f"table {table!r} uses schema not in allowed_schemas")
            if schema in {"sys", "information_schema"}:
                raise ValueError("system schemas cannot be allowed")
        if self.inline_max_rows > self.max_rows:
            raise ValueError("inline_max_rows cannot exceed max_rows")
        if self.inline_max_bytes > self.max_bytes:
            raise ValueError("inline_max_bytes cannot exceed max_bytes")
        if self.allow_procedures and not self.allowed_procedures:
            raise ValueError("allow_procedures requires at least one allowed procedure")
        if (
            not self.allow_restricted_sql
            and not self.allow_procedures
            and not self.allowed_templates
            and not self.allow_updates
            and not self.allow_upserts
            and not self.allow_deletes
        ):
            raise ValueError("policy enables no SQL access mode")
        return self

    def template_allowed(self, template_id: str, version: int) -> bool:
        return (
            "*" in self.allowed_templates
            or template_id in self.allowed_templates
            or f"{template_id}@{version}" in self.allowed_templates
        )

    def procedure_allowed(self, name: str) -> ProcedurePolicy | None:
        for proc in self.allowed_procedures:
            if proc.name == name:
                return proc
        return None


class WorkerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    name: str | None = None
    task_types: list[TaskType] = Field(default_factory=list)
    task_domain: str | None = None
    concurrency: int = Field(default=1, ge=1, le=64)
    poll_interval_ms: int = Field(default=1000, ge=100, le=60_000)
    max_poll_interval_ms: int = Field(default=10_000, ge=100, le=300_000)
    resources: list[str] = Field(default_factory=list)
    policies: dict[str, str] = Field(default_factory=dict)

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        return validate_worker_id(value)

    @field_validator("task_types")
    @classmethod
    def validate_task_types(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("worker task_types contains duplicates")
        for task_type in value:
            if not _TASK_TYPE_RE.fullmatch(task_type):
                raise ValueError(f"invalid task type {task_type!r}")
        return value

    @field_validator("task_domain")
    @classmethod
    def validate_domain(cls, value: str | None) -> str | None:
        if value is not None and not _TASK_TYPE_RE.fullmatch(value):
            raise ValueError("worker task_domain contains unsupported characters")
        return value

    @field_validator("resources")
    @classmethod
    def validate_resources(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("worker resources contains duplicates")
        for resource in value:
            if not _ID_RE.fullmatch(resource):
                raise ValueError(f"invalid resource id {resource!r}")
        return value

    @model_validator(mode="after")
    def validate_worker(self) -> WorkerConfig:
        if self.max_poll_interval_ms < self.poll_interval_ms:
            raise ValueError("max_poll_interval_ms must be >= poll_interval_ms")
        if set(self.policies) != set(self.resources):
            raise ValueError("worker policies must bind exactly the worker resources")
        return self


class StorageDestinationConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    type: Literal["local", "s3"]
    allow_egress: bool = False
    allowed_resources: list[str] = Field(min_length=1)
    allowed_formats: list[FormatName] = Field(default_factory=_default_storage_formats)
    default_ttl_seconds: int = Field(default=86_400, ge=60, le=31_536_000)
    max_ttl_seconds: int = Field(default=604_800, ge=60, le=31_536_000)
    max_object_bytes: int | None = Field(default=None, ge=1024, le=1024**4)
    root: OptionalConfigPath = None
    bucket: str | None = None
    prefix: str = ""
    region: str | None = None
    endpoint_url: str | None = None
    access_key_ref: str = "env:AWS_ACCESS_KEY_ID"
    secret_key_ref: str = "env:AWS_SECRET_ACCESS_KEY"
    session_token_ref: str | None = None
    addressing_style: Literal["auto", "path", "virtual"] = "auto"

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        if not _ID_RE.fullmatch(value):
            raise ValueError("storage destination id is invalid")
        return value

    @field_validator("allowed_resources")
    @classmethod
    def validate_resources(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("allowed_resources contains duplicates")
        for entry in value:
            if entry != "*" and not _ID_RE.fullmatch(entry):
                raise ValueError(f"invalid storage resource id {entry!r}")
        return value

    @field_validator("allowed_formats")
    @classmethod
    def validate_formats(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("allowed_formats contains duplicates")
        for entry in value:
            if entry not in (*ARTIFACT_FORMATS, "json"):
                raise ValueError(f"unsupported format {entry!r}")
        return value

    @field_validator("access_key_ref", "secret_key_ref", "session_token_ref")
    @classmethod
    def validate_refs(cls, value: str | None) -> str | None:
        return _check_secret_ref(value, "storage secret reference")

    @field_validator("prefix")
    @classmethod
    def validate_prefix(cls, value: str) -> str:
        cleaned = value.strip().lstrip("/")
        if cleaned and not cleaned.endswith("/"):
            cleaned += "/"
        if ".." in cleaned or "//" in cleaned:
            raise ValueError("storage prefix is invalid")
        return cleaned

    @field_validator("bucket")
    @classmethod
    def validate_bucket(cls, value: str | None) -> str | None:
        if value is not None and (not value.strip() or "/" in value or ".." in value):
            raise ValueError("storage bucket is invalid")
        return value

    @field_validator("endpoint_url")
    @classmethod
    def validate_endpoint(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("endpoint_url must use http or https")
        if parts.username or parts.password:
            raise ValueError("endpoint_url must not contain credentials")
        return value.rstrip("/")

    @model_validator(mode="after")
    def validate_destination(self) -> StorageDestinationConfig:
        if self.max_ttl_seconds < self.default_ttl_seconds:
            raise ValueError("max_ttl_seconds must be >= default_ttl_seconds")
        if self.type == "local":
            if self.root is None:
                raise ValueError("local storage requires root")
            if self.allow_egress:
                raise ValueError("local storage cannot allow egress")
            if self.bucket is not None or self.endpoint_url is not None:
                raise ValueError("local storage must not set S3 bucket or endpoint_url")
        else:
            if self.root is not None:
                raise ValueError("s3 storage must not set root")
            if not self.bucket:
                raise ValueError("s3 storage requires bucket")
            if not self.allow_egress:
                raise ValueError(
                    "s3 storage requires allow_egress: true (data governance approval)"
                )
        return self


class StorageConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    destinations: list[StorageDestinationConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_ids(self) -> StorageConfig:
        ids = [destination.id for destination in self.destinations]
        if len(set(ids)) != len(ids):
            raise ValueError("storage destination ids must be unique")
        return self


class LoggingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    file: OptionalConfigPath = None
    rotation_mb: int = Field(default=10, ge=1, le=4096)
    backup_count: int = Field(default=5, ge=0, le=100)
    event_log: bool = False


class TracingConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    endpoint: str | None = None
    service_name: str = "comex-worker"
    sample_ratio: float = Field(default=0.1, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def validate_tracing(self) -> TracingConfig:
        if self.enabled:
            if not self.endpoint:
                raise ValueError("tracing.enabled requires endpoint")
            parts = urlsplit(self.endpoint)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                raise ValueError("tracing.endpoint must be an http(s) URL")
        return self


class AppConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    host: HostConfig
    supervisor: SupervisorConfig = Field(default_factory=SupervisorConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    conductor: ConductorConfig
    registration: RegistrationConfig = Field(default_factory=RegistrationConfig)
    worker_management: WorkerManagementConfig = Field(default_factory=WorkerManagementConfig)
    servers: dict[str, ConductorServerConfig] = Field(default_factory=dict)
    active_server: str | None = None
    resources: dict[str, ResourceConfig] = Field(default_factory=dict)
    sql_policies: dict[str, SQLPolicyConfig] = Field(default_factory=dict)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    tracing: TracingConfig = Field(default_factory=TracingConfig)
    workers: list[WorkerConfig] = Field(default_factory=list)
    source_path: Path | None = Field(default=None, exclude=True)

    @model_validator(mode="after")
    def validate_configuration(self) -> AppConfig:
        for resource_id in self.resources:
            if not _ID_RE.fullmatch(resource_id):
                raise ValueError(f"invalid resource id {resource_id!r}")
        for policy_id, policy in self.sql_policies.items():
            if not _ID_RE.fullmatch(policy_id):
                raise ValueError(f"invalid policy id {policy_id!r}")
            if policy.resource_id not in self.resources:
                raise ValueError(f"policy {policy_id!r} references unknown resource")
            if policy.timeout_seconds > self.limits.max_task_seconds:
                raise ValueError(f"policy {policy_id!r} timeout exceeds limits.max_task_seconds")
            if policy.max_batch_rows > self.limits.max_batch_rows:
                raise ValueError(
                    f"policy {policy_id!r} max_batch_rows exceeds limits.max_batch_rows"
                )
            if policy.max_bytes > self.limits.max_artifact_bytes:
                raise ValueError(
                    f"policy {policy_id!r} max_bytes exceeds limits.max_artifact_bytes"
                )
        if self.host.environment != "development":
            if urlsplit(self.conductor.base_url).scheme != "https":
                raise ValueError("conductor.base_url must use https outside development")
            if self.conductor.base_url != CANONICAL_SERVER_URL:
                raise ValueError(
                    "conductor.base_url must equal the fixed worker endpoint "
                    f"{CANONICAL_SERVER_URL}"
                )
            if urlsplit(self.conductor.heartbeat_url).scheme != "https":
                raise ValueError("conductor.heartbeat_url must use https outside development")
            if urlsplit(self.registration.base_url).scheme != "https":
                raise ValueError("registration.base_url must use https outside development")
            if self.registration.base_url != CANONICAL_REGISTRATION_URL:
                raise ValueError(
                    "registration.base_url must equal the fixed worker endpoint "
                    f"{CANONICAL_REGISTRATION_URL}"
                )
            if urlsplit(self.worker_management_base_url).scheme != "https":
                raise ValueError("worker_management.base_url must use https outside development")
            if self.worker_management_base_url != CANONICAL_WORKER_MANAGEMENT_URL:
                raise ValueError(
                    "worker_management.base_url must equal the fixed worker endpoint "
                    f"{CANONICAL_WORKER_MANAGEMENT_URL}"
                )
            if self.registration.management_url != CANONICAL_MANAGEMENT_URL:
                raise ValueError(
                    "registration.management_url must equal the fixed worker endpoint "
                    f"{CANONICAL_MANAGEMENT_URL}"
                )
            for destination in self.storage.destinations:
                if (
                    destination.endpoint_url
                    and urlsplit(destination.endpoint_url).scheme != "https"
                ):
                    raise ValueError("S3 endpoint_url must use https outside development")
        for _resource_id, resource in self.resources.items():
            if resource.type == "synthetic" and self.host.environment != "development":
                raise ValueError("synthetic resources are only allowed in development")
        for destination in self.storage.destinations:
            for resource_id in destination.allowed_resources:
                if resource_id != "*" and resource_id not in self.resources:
                    raise ValueError(
                        f"storage destination {destination.id!r} allows unknown resource {resource_id!r}"
                    )
            if (
                destination.max_object_bytes is not None
                and destination.max_object_bytes > self.limits.max_artifact_bytes
            ):
                raise ValueError(
                    f"storage destination {destination.id!r} max_object_bytes exceeds limits"
                )
        worker_ids = [worker.id for worker in self.workers]
        for server_name in self.servers:
            if not _SERVER_NAME_RE.fullmatch(server_name):
                raise ValueError(
                    f"server name {server_name!r} must match [A-Za-z0-9][A-Za-z0-9._-]{{1,63}}"
                )
        if self.active_server is not None:
            if self.active_server not in self.servers:
                raise ValueError("active_server references an unregistered server")
            active = self.servers[self.active_server]
            if active.model_dump(exclude={"workers"}) != self.conductor.model_dump():
                raise ValueError("conductor must match the active registered server")
        if len(set(worker_ids)) != len(worker_ids):
            raise ValueError("worker ids must be unique")
        if len(self.workers) > self.supervisor.max_workers:
            raise ValueError("configured workers exceed supervisor.max_workers")
        total_concurrency = sum(worker.concurrency for worker in self.workers)
        if total_concurrency > self.supervisor.max_concurrent_tasks:
            raise ValueError("sum of worker concurrency exceeds supervisor.max_concurrent_tasks")
        total_connections = 0
        for worker in self.workers:
            for resource_id in worker.resources:
                if resource_id not in self.resources:
                    raise ValueError(
                        f"worker {worker.id!r} references unknown resource {resource_id!r}"
                    )
                policy_id = worker.policies[resource_id]
                if policy_id not in self.sql_policies:
                    raise ValueError(
                        f"worker {worker.id!r} references unknown policy {policy_id!r}"
                    )
                policy = self.sql_policies[policy_id]
                if policy.resource_id != resource_id:
                    raise ValueError(
                        f"worker {worker.id!r} policy {policy_id!r} is for a different resource"
                    )
                total_connections += self.resources[resource_id].pool.max_connections
        if total_connections > self.supervisor.max_sql_connections:
            raise ValueError(
                "sum of per-worker resource connection pools exceeds supervisor.max_sql_connections"
            )
        if self.limits.idempotency_stale_seconds < self.limits.max_task_seconds + 300:
            raise ValueError(
                "limits.idempotency_stale_seconds must exceed max_task_seconds by at least 300s"
            )
        return self

    def worker(self, worker_id: str) -> WorkerConfig:
        for worker in self.workers:
            if worker.id == worker_id:
                return worker
        raise ConfigError(f"Unknown worker {worker_id!r}")

    @property
    def worker_management_base_url(self) -> str:
        if self.worker_management.base_url is not None:
            return self.worker_management.base_url
        parts = urlsplit(self.registration.base_url)
        return f"{parts.scheme}://{parts.netloc}/api/worker/v1"

    def resolved_worker_management(self) -> WorkerManagementConfig:
        settings = self.worker_management
        conductor = self.conductor
        return settings.model_copy(
            update={
                "base_url": self.worker_management_base_url,
                "ca_bundle": settings.ca_bundle
                if settings.ca_bundle is not None
                else conductor.ca_bundle,
                "allow_cert": conductor.allow_cert
                if settings.allow_cert is None
                else settings.allow_cert,
                "client_cert": settings.client_cert
                if settings.client_cert is not None
                else conductor.client_cert,
                "client_key": settings.client_key
                if settings.client_key is not None
                else conductor.client_key,
                "proxy": settings.proxy if settings.proxy is not None else conductor.proxy,
                "trust_env": conductor.trust_env
                if settings.trust_env is None
                else settings.trust_env,
            }
        )

    def policy_for(self, worker_id: str, resource_id: str) -> tuple[SQLPolicyConfig, str]:
        worker = self.worker(worker_id)
        if resource_id not in worker.resources:
            raise ConfigError(
                f"Worker {worker_id!r} is not authorized for resource {resource_id!r}"
            )
        policy_id = worker.policies[resource_id]
        return self.sql_policies[policy_id], policy_id

    def destination(self, destination_id: str) -> StorageDestinationConfig:
        for destination in self.storage.destinations:
            if destination.id == destination_id:
                return destination
        raise ConfigError(f"Unknown storage destination {destination_id!r}")

    def policy(self, policy_id: str) -> SQLPolicyConfig:
        try:
            return self.sql_policies[policy_id]
        except KeyError as exc:
            raise ConfigError(f"Unknown SQL policy {policy_id!r}") from exc

    def resource(self, resource_id: str) -> ResourceConfig:
        try:
            return self.resources[resource_id]
        except KeyError as exc:
            raise ConfigError(f"Unknown resource {resource_id!r}") from exc


def _expand_string(value: str, env: dict[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        default = match.group(2)
        if name in env:
            return env[name]
        if default is not None:
            return default
        raise ConfigError(f"Environment variable {name} is required by configuration")

    return _ENV_PATTERN.sub(replace, value)


def expand_env(value: Any, env: dict[str, str] | None = None) -> Any:
    active_env: dict[str, str] = dict(os.environ if env is None else env)
    if isinstance(value, str):
        return _expand_string(value, active_env)
    if isinstance(value, list):
        return [expand_env(item, active_env) for item in value]
    if isinstance(value, dict):
        return {key: expand_env(item, active_env) for key, item in value.items()}
    return value


def format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors(include_url=False, include_input=False):
        location = ".".join(str(part) for part in error.get("loc", ()))
        message = error.get("msg", "invalid value")
        parts.append(f"{location}: {message}" if location else message)
    return "Invalid configuration: " + "; ".join(parts)


def load_config(
    path: str | Path,
    *,
    env: dict[str, str] | None = None,
    validate_task_types: bool = True,
) -> AppConfig:
    config_path = Path(path).expanduser().resolve()
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Cannot read configuration file: {config_path}") from exc
    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in configuration file: {config_path}") from exc
    if not isinstance(data, dict):
        raise ConfigError("Configuration root must be a mapping")
    active_env: dict[str, str] = dict(os.environ if env is None else env)
    expanded = expand_env(data, active_env)
    try:
        config = AppConfig.model_validate(expanded, context={"base_dir": config_path.parent})
    except ValidationError as exc:
        raise ConfigError(format_validation_error(exc)) from exc
    config.source_path = config_path
    if config.host.queries_dir is None:
        config.host.queries_dir = (config_path.parent / "queries").resolve()
    if validate_task_types:
        from comex_worker.plugins.install import validate_configured_task_types

        validate_configured_task_types(config)
    return config


def config_to_public_dict(config: AppConfig) -> dict[str, Any]:
    """Serializable effective config with references only (no secret values)."""
    return config.model_dump(mode="json", exclude={"source_path"})
