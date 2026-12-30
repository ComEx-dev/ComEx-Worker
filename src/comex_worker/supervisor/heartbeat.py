from __future__ import annotations

import asyncio
import json
import os
import random
import re
import ssl
import sys
import tempfile
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urlsplit

import httpx
import structlog
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from comex_worker.core.config import AppConfig
from comex_worker.core.constants import (
    CANONICAL_HEARTBEAT_URL,
    COMPATIBILITY_GUIDANCE,
    CONTRACT_VERSION,
    SUPPORTED_WORKER_VERSION_MAX_EXCLUSIVE,
    USER_AGENT,
    VERSION,
)
from comex_worker.core.errors import ComexError, ConfigError, ErrorCode, StorageError
from comex_worker.core.redaction import GLOBAL_REDACTOR
from comex_worker.core.resilience import backoff_seconds
from comex_worker.core.versioning import (
    ContractCompatibility,
    contract_compatibility,
    version_in_range,
)
from comex_worker.credentials.rotate import CredentialProvider
from comex_worker.security.tls import build_ssl_context

logger = structlog.get_logger(__name__)

HEARTBEAT_CONNECT_TIMEOUT_SECONDS = 5.0
HEARTBEAT_READ_TIMEOUT_SECONDS = 10.0
HEARTBEAT_MAX_BACKOFF_SECONDS = 300.0
HEARTBEAT_DEFAULT_INTERVAL_SECONDS = 30.0
HEARTBEAT_MAX_BODY_BYTES = 16 * 1024
HEARTBEAT_MAX_PLUGINS = 32
HEARTBEAT_MAX_STATE_BYTES = 64 * 1024
HEARTBEAT_STATE_FILENAME = "heartbeat.json"
RUNTIME_COMPATIBILITY_FILENAME = "compatibility.json"
CLOCK_SKEW_WARN_SECONDS = 60.0
_SEMVER_PATTERN = r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$"
_ERROR_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")

Platform = Literal["windows", "linux", "darwin", "docker"]
HeartbeatState = Literal["starting", "running", "draining", "degraded", "stopped"]


def _parse_rfc3339(value: str, label: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} must be an RFC 3339 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone")
    return parsed


def _canonical_uuid(value: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise ValueError("worker_id must be a UUID") from exc
    if str(parsed) != value:
        raise ValueError("worker_id must be a lowercase UUID")
    return value


class HeartbeatPlugin(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1, max_length=128, pattern=r"^[a-z0-9][a-z0-9._-]{0,127}$")
    repo: str = Field(max_length=201, pattern=r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
    commit: str = Field(max_length=64, pattern=r"^[0-9a-f]{7,64}$")
    task_types: list[str] = Field(min_length=1)
    entry_point: str = Field(min_length=1, max_length=255)

    @field_validator("task_types")
    @classmethod
    def validate_task_types(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("plugins.task_types must be unique")
        for task_type in value:
            if not re.fullmatch(r"^[a-z][a-z0-9_.]{0,63}$", task_type):
                raise ValueError("plugins.task_types contains an invalid task type")
        return value

    @field_validator("entry_point")
    @classmethod
    def validate_entry_point(cls, value: str) -> str:
        if (
            value.startswith("/")
            or value.endswith("/")
            or "\\" in value
            or any(part in ("", ".", "..") for part in value.split("/"))
        ):
            raise ValueError("plugins.entry_point must be a repo-relative POSIX path")
        return value


def installed_plugin_inventory(config: AppConfig) -> list[HeartbeatPlugin] | None:
    from comex_worker.plugins.install import PLUGIN_RECORD_FILENAME

    path = config.host.state_dir / "plugins" / PLUGIN_RECORD_FILENAME
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("heartbeat.plugins_record_unreadable")
        return []
    if not isinstance(raw, dict) or not isinstance(raw.get("plugins"), dict):
        logger.warning("heartbeat.plugins_record_invalid")
        return []
    records: list[HeartbeatPlugin] = []
    for key, record in sorted(raw["plugins"].items()):
        if not isinstance(key, str) or not isinstance(record, dict):
            continue
        candidate = {
            "id": record.get("plugin_id", key),
            "repo": record.get("repo"),
            "commit": record.get("commit"),
            "task_types": record.get("task_types"),
            "entry_point": record.get("entry_point"),
        }
        try:
            records.append(HeartbeatPlugin.model_validate(candidate))
        except ValidationError:
            logger.warning("heartbeat.plugins_record_entry_skipped")
    return records[:HEARTBEAT_MAX_PLUGINS]


class HeartbeatPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_version: str = Field(min_length=1, max_length=64, pattern=_SEMVER_PATTERN)
    platform: Platform
    state: HeartbeatState
    active_tasks: int = Field(ge=0, le=1000)
    capacity: int = Field(ge=0, le=1000)
    instance_id: str | None = Field(default=None, min_length=1, max_length=64)
    host_id: str | None = Field(default=None, min_length=1, max_length=128)
    service_name: str | None = Field(default=None, min_length=1, max_length=128)
    plugins: list[HeartbeatPlugin] | None = Field(default=None, max_length=HEARTBEAT_MAX_PLUGINS)

    @model_validator(mode="after")
    def validate_counts(self) -> HeartbeatPayload:
        if self.active_tasks > self.capacity:
            raise ValueError("active_tasks must not exceed capacity")
        return self

    def to_wire(self) -> dict[str, Any]:
        return self.model_dump(exclude_none=True)


class HeartbeatResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    worker_id: str
    server_time: str
    heartbeat_interval_seconds: int = Field(ge=1, le=3600)
    offline_after_seconds: int = Field(ge=1, le=86400)
    rotation_requested: bool
    min_worker_version: str = Field(min_length=1, max_length=64, pattern=_SEMVER_PATTERN)
    contract_version: str = Field(min_length=1, max_length=64, pattern=_SEMVER_PATTERN)
    upgrade_required: bool

    @field_validator("worker_id")
    @classmethod
    def validate_worker_id(cls, value: str) -> str:
        return _canonical_uuid(value)

    @field_validator("server_time")
    @classmethod
    def validate_server_time(cls, value: str) -> str:
        _parse_rfc3339(value, "server_time")
        return value

    @property
    def contract_supported(self) -> bool:
        return self.contract_compatibility != "refuse"

    @property
    def contract_compatibility(self) -> ContractCompatibility:
        return contract_compatibility(self.contract_version, CONTRACT_VERSION)


class HeartbeatCredential(Protocol):
    api_key: str
    worker_id: str


@dataclass(frozen=True, slots=True)
class InstanceSnapshot:
    state: HeartbeatState
    active_tasks: int
    capacity: int
    instance_id: str | None = None
    host_id: str | None = None
    service_name: str | None = None


def _taxonomy_code(code: str, *, retryable: bool, auth_failed: bool) -> ErrorCode:
    if auth_failed:
        return ErrorCode.AUTH
    if code == "tls_error":
        return ErrorCode.TLS
    if code == "proxy_error":
        return ErrorCode.PROXY
    if code in {
        "invalid_payload",
        "invalid_response",
        "redirect_error",
        "worker_id_mismatch",
        "payload_too_large",
    }:
        return ErrorCode.CONFIG
    if retryable:
        return ErrorCode.NETWORK
    return ErrorCode.WORKER_RUNTIME


class HeartbeatError(ComexError):
    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        code: str = "heartbeat_error",
        status_code: int | None = None,
        retry_after: float | None = None,
        auth_failed: bool = False,
    ) -> None:
        super().__init__(
            message,
            code=_taxonomy_code(code, retryable=retryable, auth_failed=auth_failed),
            retryable=retryable,
        )
        self.wire_code = code
        self.status_code = status_code
        self.retry_after = retry_after
        self.auth_failed = auth_failed


def detect_platform() -> Platform:
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return "docker"
    if sys.platform.startswith("win"):
        return "windows"
    if sys.platform == "darwin":
        return "darwin"
    return "linux"


def build_instance_snapshot(
    config: AppConfig,
    workers: list[dict[str, Any]],
    *,
    stopping: bool = False,
    host_id: str | None = None,
) -> InstanceSnapshot:
    rows: list[dict[str, Any]] = [
        {
            "status": str(item.get("status") or ""),
            "derived_status": str(item.get("derived_status") or item.get("status") or ""),
            "desired_state": str(item.get("desired_state") or "running"),
            "process_alive": bool(item.get("process_alive")),
            "active_tasks": max(0, int(item.get("active_tasks") or 0)),
            "effective_concurrency": max(
                0,
                int(item.get("configured_concurrency") or item.get("effective_concurrency") or 1),
            ),
        }
        for item in workers
    ]
    if stopping:
        state: HeartbeatState = "stopped"
    elif any(row["status"] == "DRAINING" for row in rows) or any(
        row["desired_state"] == "stopped" and row["process_alive"] for row in rows
    ):
        state = "draining"
    elif any(row["status"] == "STOPPING" for row in rows) and not any(
        row["active_tasks"] > 0 for row in rows
    ):
        state = "stopped"
    elif any(
        row["derived_status"] in {"DEGRADED", "UNHEALTHY", "CRASHED"} or row["status"] == "DEGRADED"
        for row in rows
    ):
        state = "degraded"
    elif (
        rows
        and all(not row["process_alive"] for row in rows)
        and all(
            row["desired_state"] == "stopped" and row["status"] in {"STOPPED", "CRASHED"}
            for row in rows
        )
    ):
        state = "stopped"
    elif (
        any(row["status"] == "STARTING" for row in rows)
        or any(
            row["desired_state"] == "running"
            and not row["process_alive"]
            and row["status"] in {"STOPPED", ""}
            for row in rows
        )
        or not any(row["process_alive"] for row in rows)
    ):
        state = "starting"
    else:
        state = "running"

    accounted = [
        row
        for row in rows
        if row["desired_state"] == "running"
        or row["process_alive"]
        or row["status"] in {"STARTING", "IDLE", "BUSY", "DEGRADED", "DRAINING", "STOPPING"}
        or row["active_tasks"] > 0
    ]
    capacity = min(1000, sum(row["effective_concurrency"] for row in accounted))
    active_tasks = min(1000, sum(row["active_tasks"] for row in rows))
    if active_tasks > capacity:
        capacity = active_tasks
    active_tasks = min(active_tasks, capacity)

    instance_value = getattr(config.host, "instance_id", None) or "default"
    instance_id = (
        instance_value
        if isinstance(instance_value, str) and 1 <= len(instance_value) <= 64
        else None
    )
    host_value = host_id or config.host.id
    host_label = host_value if isinstance(host_value, str) and 1 <= len(host_value) <= 128 else None
    return InstanceSnapshot(
        state=state,
        active_tasks=active_tasks,
        capacity=capacity,
        instance_id=instance_id,
        host_id=host_label,
        service_name=None,
    )


def _tls_failure(exc: BaseException) -> bool:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (ssl.SSLError, ssl.CertificateError)):
            return True
        current = current.__cause__ or current.__context__
    return False


def _retry_after_seconds(value: str | None) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value.strip())
    except ValueError:
        return None
    if parsed < 0:
        return None
    return parsed


def _error_code(response: httpx.Response, default: str) -> str:
    try:
        payload = response.json()
    except ValueError:
        return default
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            if isinstance(code, str) and _ERROR_CODE_PATTERN.fullmatch(code):
                return code
    return default


class HeartbeatClient:
    def __init__(
        self,
        config: AppConfig,
        credential: HeartbeatCredential,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._config = config
        self._credential = credential
        self._provider = (
            credential
            if isinstance(credential, CredentialProvider)
            else CredentialProvider(credential)
        )
        self._url = config.conductor.heartbeat_url.strip()
        allow_http = config.host.environment == "development"
        parts = urlsplit(self._url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ConfigError("heartbeat URL must be an http(s) URL")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise ConfigError("heartbeat URL must not contain credentials, query or fragment")
        if not allow_http and (parts.scheme != "https" or self._url != CANONICAL_HEARTBEAT_URL):
            raise ConfigError("heartbeat URL must equal the fixed worker heartbeat endpoint")
        initial = self._provider.current()
        if not initial.api_key or len(initial.api_key) > 256:
            raise ConfigError("heartbeat API key is invalid")
        GLOBAL_REDACTOR.register_secret(initial.api_key)
        ssl_context: ssl.SSLContext | bool = True
        if parts.scheme == "https":
            ssl_context = build_ssl_context(
                config.conductor.ca_bundle,
                allow_cert=config.conductor.allow_cert,
                client_cert=config.conductor.client_cert,
                client_key=config.conductor.client_key,
            )
        cert: tuple[str, str] | None = None
        if config.conductor.client_cert is not None and config.conductor.client_key is not None:
            cert = (str(config.conductor.client_cert), str(config.conductor.client_key))
        timeout = httpx.Timeout(
            HEARTBEAT_READ_TIMEOUT_SECONDS,
            connect=HEARTBEAT_CONNECT_TIMEOUT_SECONDS,
            read=HEARTBEAT_READ_TIMEOUT_SECONDS,
            write=HEARTBEAT_READ_TIMEOUT_SECONDS,
            pool=HEARTBEAT_CONNECT_TIMEOUT_SECONDS,
        )
        client_kwargs: dict[str, Any] = {
            "http2": False,
            "follow_redirects": False,
            "verify": ssl_context,
            "trust_env": config.conductor.trust_env,
            "headers": {
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
            "timeout": timeout,
        }
        if cert is not None:
            client_kwargs["cert"] = cert
        if config.conductor.proxy:
            client_kwargs["proxy"] = config.conductor.proxy
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.AsyncClient(**client_kwargs)

    def __repr__(self) -> str:
        return f"HeartbeatClient(url={self._url!r})"

    def current_credential(self) -> Any:
        return self._provider.current()

    async def send(self, payload: HeartbeatPayload) -> HeartbeatResponse:
        body = json.dumps(payload.to_wire(), separators=(",", ":"), sort_keys=True).encode("utf-8")
        if len(body) > HEARTBEAT_MAX_BODY_BYTES:
            raise HeartbeatError(
                "Heartbeat payload exceeds the 16 KiB limit", code="payload_too_large"
            )

        async def post(api_key: str) -> httpx.Response:
            GLOBAL_REDACTOR.register_secret(api_key)
            headers = {
                "apikey": api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            try:
                return await self._client.post(self._url, content=body, headers=headers)
            except httpx.TimeoutException as exc:
                raise HeartbeatError(
                    "Heartbeat request timed out", retryable=True, code="timeout"
                ) from exc
            except httpx.ProxyError as exc:
                raise HeartbeatError(
                    "Heartbeat connection failed through the configured proxy",
                    retryable=True,
                    code="proxy_error",
                ) from exc
            except httpx.ConnectError as exc:
                if _tls_failure(exc):
                    raise HeartbeatError(
                        "Heartbeat TLS certificate verification failed",
                        code="tls_error",
                    ) from exc
                raise HeartbeatError(
                    "Unable to connect to the heartbeat endpoint",
                    retryable=True,
                    code="network_error",
                ) from exc
            except httpx.HTTPError as exc:
                raise HeartbeatError(
                    "Heartbeat transport failed", retryable=True, code="network_error"
                ) from exc

        used_key = self._provider.current().api_key
        response = await post(used_key)
        if response.status_code in (401, 403):
            previous = self._provider.previous_candidate()
            if previous is not None:
                retry = await post(previous.api_key)
                if retry.status_code not in (401, 403):
                    self._provider.revert_to_previous()
                response = retry
        if response.status_code not in (401, 403):
            self._provider.confirm_success(used_key)
        status = response.status_code
        if status == 200:
            try:
                data = response.json()
            except ValueError as exc:
                raise HeartbeatError(
                    "Heartbeat returned an unreadable response",
                    code="invalid_response",
                ) from exc
            try:
                parsed = HeartbeatResponse.model_validate(data)
            except Exception as exc:
                raise HeartbeatError(
                    "Heartbeat response failed validation",
                    code="invalid_response",
                ) from exc
            if parsed.worker_id != str(self._provider.current().worker_id):
                raise HeartbeatError(
                    "Heartbeat response worker_id does not match the enrolled worker",
                    code="worker_id_mismatch",
                )
            return parsed
        code = _error_code(response, f"http_{status}")
        if status in (401, 403):
            raise HeartbeatError(
                "Heartbeat authentication was rejected",
                code=code,
                status_code=status,
                auth_failed=True,
            )
        if status == 429:
            raise HeartbeatError(
                "Heartbeat request was rate limited",
                retryable=True,
                code=code,
                status_code=status,
                retry_after=_retry_after_seconds(response.headers.get("retry-after")),
            )
        if status >= 500:
            raise HeartbeatError(
                f"Heartbeat failed with HTTP {status}",
                retryable=True,
                code=code,
                status_code=status,
            )
        if 300 <= status < 400:
            raise HeartbeatError(
                "Heartbeat redirect was refused",
                code="redirect_error",
                status_code=status,
            )
        raise HeartbeatError(
            f"Heartbeat was rejected with HTTP {status}",
            code=code,
            status_code=status,
        )

    async def aclose(self) -> None:
        await self._client.aclose()


def heartbeat_state_path(config: AppConfig, *, worker_id: str | None = None) -> Path:
    if worker_id is None:
        return config.host.state_dir / HEARTBEAT_STATE_FILENAME
    from comex_worker.core.config import validate_worker_id

    return (
        config.host.state_dir / "workers" / validate_worker_id(worker_id) / HEARTBEAT_STATE_FILENAME
    )


def _read_heartbeat_state_path(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        if path.stat().st_size > HEARTBEAT_MAX_STATE_BYTES:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def read_heartbeat_state(
    config: AppConfig, *, worker_id: str | None = None
) -> dict[str, Any] | None:
    if worker_id is not None:
        return _read_heartbeat_state_path(heartbeat_state_path(config, worker_id=worker_id))
    state = _read_heartbeat_state_path(heartbeat_state_path(config))
    if state is not None:
        return state
    candidates: list[tuple[float, dict[str, Any]]] = []
    for worker in config.workers:
        path = heartbeat_state_path(config, worker_id=worker.id)
        worker_state = _read_heartbeat_state_path(path)
        if not isinstance(worker_state, dict) or not worker_state.get("present"):
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates.append((mtime, worker_state))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def runtime_compatibility_path(config: AppConfig) -> Path:
    return config.host.state_dir / RUNTIME_COMPATIBILITY_FILENAME


def read_runtime_compatibility_state(config: AppConfig) -> dict[str, Any] | None:
    return _read_heartbeat_state_path(runtime_compatibility_path(config))


def write_runtime_compatibility_state(
    config: AppConfig, *, reason: str, operation: str, error_code: str
) -> None:
    _write_state_path(
        runtime_compatibility_path(config),
        {
            "present": True,
            "worker_version": VERSION,
            "contract_version": CONTRACT_VERSION,
            "reason": reason,
            "operation": operation,
            "error_code": error_code,
            "updated_at": _iso_time(time.time()),
        },
        label="Runtime compatibility state",
    )


def clear_runtime_compatibility_state(config: AppConfig) -> None:
    path = runtime_compatibility_path(config)
    try:
        if path.is_file() or path.is_symlink():
            path.unlink(missing_ok=True)
    except OSError:
        pass


def claiming_block_reason(state: dict[str, Any] | None) -> str | None:
    if not isinstance(state, dict) or not state.get("present"):
        return None
    if state.get("claiming_allowed") is True:
        return None
    if state.get("upgrade_required"):
        minimum = state.get("min_worker_version") or "the platform minimum"
        return f"worker version {VERSION} is below the platform minimum {minimum}"
    if state.get("contract_version_compatibility") == "refuse":
        return (
            f"platform contract {state.get('contract_version') or 'unknown'} is incompatible "
            f"with pinned contract {CONTRACT_VERSION}"
        )
    if state.get("claiming_allowed") is False:
        return "platform compatibility gate denied task claiming"
    return None


def compatibility_guidance(
    state: dict[str, Any] | None,
    runtime_state: dict[str, Any] | None = None,
) -> str | None:
    reason = claiming_block_reason(state)
    if reason is not None:
        return f"{reason}. {COMPATIBILITY_GUIDANCE}"
    if isinstance(runtime_state, dict) and runtime_state.get("present"):
        runtime_reason = runtime_state.get("reason") or "platform rejected this worker version"
        return f"Runtime compatibility denial: {runtime_reason}. {COMPATIBILITY_GUIDANCE}"
    return None


def compatibility_summary(
    state: dict[str, Any] | None,
    runtime_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    active = state if isinstance(state, dict) and state.get("present") else None
    runtime_denied = isinstance(runtime_state, dict) and bool(runtime_state.get("present"))
    claiming_allowed = active.get("claiming_allowed") if active else None
    if runtime_denied:
        claiming_allowed = False
    return {
        "worker_version": VERSION,
        "contract_version": CONTRACT_VERSION,
        "heartbeat_present": active is not None,
        "runtime_denied": runtime_denied,
        "runtime_reason": runtime_state.get("reason") if runtime_denied and runtime_state else None,
        "runtime_operation": (
            runtime_state.get("operation") if runtime_denied and runtime_state else None
        ),
        "minimum_worker_version": active.get("min_worker_version") if active else None,
        "upgrade_required": bool(active.get("upgrade_required")) if active else None,
        "contract_version_compatibility": (
            active.get("contract_version_compatibility") if active else None
        ),
        "claiming_allowed": claiming_allowed,
        "guidance": compatibility_guidance(state, runtime_state),
    }


def _write_state_path(path: Path, state: dict[str, Any], *, label: str) -> None:
    payload = (json.dumps(state, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")
    if len(payload) > HEARTBEAT_MAX_STATE_BYTES:
        raise StorageError(f"{label} exceeds the maximum size")
    parent = path.parent
    temporary: Path | None = None
    try:
        parent.mkdir(parents=True, exist_ok=True)
        if parent.is_symlink() or path.is_symlink():
            raise StorageError(f"{label} path is a symlink; refusing to write")
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=str(parent))
        temporary = Path(temp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(temporary, 0o600)
        os.replace(temporary, path)
        temporary = None
        if os.name != "nt":
            dir_fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except StorageError:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise
    except OSError as exc:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise StorageError(f"Unable to write {label.lower()}") from exc


class HeartbeatStateStore:
    def __init__(self, config: AppConfig, *, worker_id: str | None = None) -> None:
        self.path = heartbeat_state_path(config, worker_id=worker_id)

    def read(self) -> dict[str, Any] | None:
        return _read_heartbeat_state_path(self.path)

    def write(self, state: dict[str, Any]) -> None:
        _write_state_path(self.path, state, label="Heartbeat state")


def _iso_time(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


class HeartbeatLoop:
    def __init__(
        self,
        config: AppConfig,
        credential: HeartbeatCredential,
        snapshot: Callable[[], InstanceSnapshot],
        *,
        client: HeartbeatClient | None = None,
        state_store: HeartbeatStateStore | None = None,
        sleeper: Callable[[float], Awaitable[None]] | None = None,
        platform_fn: Callable[[], Platform] | None = None,
        rng: random.Random | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._credential = credential
        self._snapshot = snapshot
        self._client = client or HeartbeatClient(config, credential)
        self._store = state_store or HeartbeatStateStore(config)
        self._sleeper = sleeper
        self._platform_fn = platform_fn or detect_platform
        self._rng = rng or random.SystemRandom()
        self._clock = clock or time.time
        self._interval = HEARTBEAT_DEFAULT_INTERVAL_SECONDS
        self._consecutive_failures = 0
        self._auth_failed = False
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._state: dict[str, Any] = self._store.read() or {}

    def notify_state_change(self) -> None:
        self._wake_event.set()

    def _current_credential(self) -> Any:
        getter = getattr(self._client, "current_credential", None)
        if callable(getter):
            try:
                return getter()
            except Exception:
                pass
        return self._credential

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def _build_payload(self) -> HeartbeatPayload:
        snapshot = self._snapshot()
        return HeartbeatPayload(
            worker_version=VERSION,
            platform=self._platform_fn(),
            state=snapshot.state,
            active_tasks=snapshot.active_tasks,
            capacity=snapshot.capacity,
            instance_id=snapshot.instance_id,
            host_id=snapshot.host_id,
            service_name=snapshot.service_name,
            plugins=installed_plugin_inventory(self._config),
        )

    def _persist(self, now: float) -> None:
        self._state["updated_at"] = _iso_time(now)
        self._state["present"] = True
        try:
            self._store.write(self._state)
        except Exception as exc:
            logger.warning("heartbeat.state_write_failed", error_type=type(exc).__name__)

    async def run_once(self) -> float | None:
        attempt_at = self._clock()
        try:
            payload = self._build_payload()
        except Exception as exc:
            error = HeartbeatError("Heartbeat payload could not be built", code="invalid_payload")
            logger.error("heartbeat.payload_invalid", error_type=type(exc).__name__)
            return self._record_failure(error, None, attempt_at)
        try:
            response = await self._client.send(payload)
        except HeartbeatError as exc:
            return self._record_failure(exc, payload, attempt_at)
        except Exception as exc:
            logger.error("heartbeat.transport_unexpected", error_type=type(exc).__name__)
            error = HeartbeatError(
                "Heartbeat transport failed unexpectedly",
                retryable=True,
                code="network_error",
            )
            return self._record_failure(error, payload, attempt_at)

        self._consecutive_failures = 0
        self._auth_failed = False
        self._interval = float(response.heartbeat_interval_seconds)
        skew = 0.0
        try:
            server_time = _parse_rfc3339(response.server_time, "server_time")
            skew = self._clock() - server_time.timestamp()
        except ValueError:
            skew = 0.0
        if abs(skew) > CLOCK_SKEW_WARN_SECONDS:
            logger.warning(
                "heartbeat.clock_skew",
                worker_id=response.worker_id,
                clock_skew_seconds=round(skew, 3),
            )
        now = self._clock()
        compatibility = response.contract_compatibility
        upgrade_required = response.upgrade_required or not version_in_range(
            VERSION, response.min_worker_version, SUPPORTED_WORKER_VERSION_MAX_EXCLUSIVE
        )
        claiming_allowed = not upgrade_required and compatibility != "refuse"
        self._state.update(
            {
                "worker_id": response.worker_id,
                "state": payload.state,
                "worker_version": payload.worker_version,
                "platform": payload.platform,
                "active_tasks": payload.active_tasks,
                "capacity": payload.capacity,
                "instance_id": payload.instance_id,
                "host_id": payload.host_id,
                "service_name": payload.service_name,
                "heartbeat_interval_seconds": response.heartbeat_interval_seconds,
                "offline_after_seconds": response.offline_after_seconds,
                "rotation_requested": response.rotation_requested,
                "min_worker_version": response.min_worker_version,
                "contract_version": response.contract_version,
                "contract_version_supported": response.contract_supported,
                "contract_version_compatibility": compatibility,
                "upgrade_required": upgrade_required,
                "claiming_allowed": claiming_allowed,
                "server_time": response.server_time,
                "clock_skew_seconds": round(skew, 3),
                "last_attempt_at": _iso_time(attempt_at),
                "last_success_at": _iso_time(now),
                "consecutive_failures": 0,
                "last_error_code": None,
                "last_error": None,
                "last_error_status": None,
                "auth_failed": False,
                "credential_version": getattr(
                    self._current_credential(), "credential_version", None
                ),
            }
        )
        self._persist(now)
        logger.info(
            "heartbeat.sent",
            worker_id=response.worker_id,
            state=payload.state,
            active_tasks=payload.active_tasks,
            capacity=payload.capacity,
            heartbeat_interval_seconds=response.heartbeat_interval_seconds,
            offline_after_seconds=response.offline_after_seconds,
            rotation_requested=response.rotation_requested,
            upgrade_required=upgrade_required,
            min_worker_version=response.min_worker_version,
            contract_version=response.contract_version,
            contract_version_compatibility=compatibility,
            claiming_allowed=claiming_allowed,
            clock_skew_seconds=round(skew, 3),
        )
        if response.rotation_requested:
            logger.warning(
                "heartbeat.rotation_requested",
                worker_id=response.worker_id,
                credential_version=getattr(self._current_credential(), "credential_version", None),
            )
        if upgrade_required:
            logger.warning(
                "heartbeat.upgrade_required",
                worker_id=response.worker_id,
                worker_version=VERSION,
                min_worker_version=response.min_worker_version,
                server_upgrade_required=response.upgrade_required,
                remediation=COMPATIBILITY_GUIDANCE,
            )
        if compatibility != "ok":
            logger.warning(
                "heartbeat.contract_version_mismatch",
                worker_id=response.worker_id,
                contract_version=response.contract_version,
                supported_contract_version=CONTRACT_VERSION,
                compatibility=compatibility,
            )
        if not claiming_allowed:
            logger.error(
                "heartbeat.compatibility_denied",
                worker_id=response.worker_id,
                worker_version=VERSION,
                min_worker_version=response.min_worker_version,
                contract_version=response.contract_version,
                compatibility=compatibility,
                upgrade_required=upgrade_required,
            )
        return self._interval

    def _record_failure(
        self,
        error: HeartbeatError,
        payload: HeartbeatPayload | None,
        attempt_at: float,
    ) -> float | None:
        self._consecutive_failures += 1
        failures = self._consecutive_failures
        delay: float | None
        if error.auth_failed:
            self._auth_failed = True
            delay = None
            event = "heartbeat.auth_failed"
        elif error.status_code == 429:
            self._auth_failed = False
            base = (
                max(1.0, error.retry_after)
                if error.retry_after is not None
                else max(1.0, self._interval)
            )
            multiplier = 2 ** min(failures - 1, 8)
            delay = min(
                base * multiplier * (1.0 + self._rng.uniform(0.0, 0.2)),
                HEARTBEAT_MAX_BACKOFF_SECONDS,
            )
            event = "heartbeat.rate_limited"
        elif error.retryable:
            self._auth_failed = False
            initial = min(self._interval, 10.0)
            if initial <= 0:
                initial = 10.0
            delay = backoff_seconds(
                failures - 1,
                initial=initial,
                maximum=HEARTBEAT_MAX_BACKOFF_SECONDS,
                jitter=0.25,
                rng=self._rng,
            )
            event = "heartbeat.failed"
        else:
            self._auth_failed = False
            delay = min(max(self._interval, 60.0), HEARTBEAT_MAX_BACKOFF_SECONDS)
            event = "heartbeat.rejected"
        now = self._clock()
        self._state.update(
            {
                "last_attempt_at": _iso_time(attempt_at),
                "consecutive_failures": failures,
                "last_error_code": error.wire_code,
                "last_error": error.message,
                "last_error_status": error.status_code,
                "auth_failed": self._auth_failed,
                "credential_version": getattr(
                    self._current_credential(), "credential_version", None
                ),
            }
        )
        if payload is not None:
            self._state.update(
                {
                    "state": payload.state,
                    "worker_version": payload.worker_version,
                    "platform": payload.platform,
                    "active_tasks": payload.active_tasks,
                    "capacity": payload.capacity,
                    "instance_id": payload.instance_id,
                    "host_id": payload.host_id,
                    "service_name": payload.service_name,
                }
            )
        self._persist(now)
        logger.warning(
            event,
            worker_id=str(getattr(self._current_credential(), "worker_id", "")),
            error_code=error.wire_code,
            status_code=error.status_code,
            retryable=error.retryable,
            consecutive_failures=failures,
            backoff_seconds=round(delay, 3) if delay is not None else None,
        )
        return delay

    async def _wait(self, delay: float) -> None:
        if delay <= 0:
            await asyncio.sleep(0)
            return
        if self._sleeper is not None:
            await self._sleeper(delay)
            return
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=delay)
        except TimeoutError:
            pass
        self._wake_event.clear()

    async def run(self) -> None:
        while not self._stop_event.is_set():
            delay = await self.run_once()
            if delay is None or self._stop_event.is_set():
                break
            await self._wait(delay)

    async def aclose(self) -> None:
        await self._client.aclose()


def load_instance_credential(config: AppConfig) -> Any | None:
    from comex_worker.credentials.store import CredentialStore

    credential = CredentialStore.default(config).read()
    if credential is None:
        return None
    expected = config.registration.worker_id
    if expected is not None and credential.worker_id != expected.lower():
        raise ConfigError("Credential worker_id does not match registration.worker_id")
    return credential
