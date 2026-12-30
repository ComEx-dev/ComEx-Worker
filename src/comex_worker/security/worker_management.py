from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from comex_worker.conductor.client import _proxy_in_use, _tls_failure
from comex_worker.core.constants import USER_AGENT
from comex_worker.core.errors import (
    AuthenticationError,
    AuthorizationError,
    ComexError,
    ConfigError,
    NetworkError,
    NotFoundError,
    ProxyError,
    RequestValidationError,
    TlsError,
    WorkerRuntimeError,
)
from comex_worker.core.redaction import GLOBAL_REDACTOR, Redactor
from comex_worker.credentials.store import CredentialStore, _dpapi_protect, _dpapi_unprotect
from comex_worker.security.templates import QueryTemplate, TemplateRegistry
from comex_worker.security.tls import build_ssl_context

if TYPE_CHECKING:
    from comex_worker.core.config import AppConfig

SECRET_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
CHECKSUM_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
FINGERPRINT_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_SECRET_BYTES = 64 * 1024
MAX_TEMPLATE_BUNDLE_BYTES = 1024 * 1024


def _canonical_json(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")


def template_content(template: TemplateBundleVersion) -> dict[str, Any]:
    return {
        "title": template.title,
        "description": template.description,
        "sql": template.sql,
        "parameters": template.parameters,
        "limits": template.limits,
        "resource_id": template.resource_id,
        "policy_id": template.policy_id,
    }


def template_checksum(template: TemplateBundleVersion) -> str:
    return "sha256:" + hashlib.sha256(_canonical_json(template_content(template))).hexdigest()


def bundle_digest(templates: list[TemplateBundleVersion]) -> str:
    identity = [
        {"id": template.id, "version": template.version, "checksum": template.checksum}
        for template in sorted(templates, key=lambda item: item.id)
    ]
    return hashlib.sha256(_canonical_json(identity)).hexdigest()


class WorkerSecretDelivery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    version: int = Field(ge=1)
    fingerprint: str
    payload: dict[str, str] = Field(min_length=1)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not SECRET_NAME_RE.fullmatch(value):
            raise ValueError("invalid secret name")
        return value

    @field_validator("fingerprint")
    @classmethod
    def validate_fingerprint(cls, value: str) -> str:
        if not FINGERPRINT_RE.fullmatch(value):
            raise ValueError("invalid secret fingerprint")
        return value

    @field_validator("payload")
    @classmethod
    def validate_payload(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if not isinstance(key, str) or not (1 <= len(key) <= 128):
                raise ValueError("invalid secret payload field")
            if not isinstance(item, str):
                raise ValueError("secret payload values must be strings")
        if len(_canonical_json(value)) > 16 * 1024:
            raise ValueError("secret payload exceeds limit")
        return value


class TemplateBundleVersion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    version: int = Field(ge=1, le=999999)
    checksum: str
    title: str = Field(min_length=1, max_length=200)
    description: str = Field(default="", max_length=2000)
    sql: str = Field(min_length=1)
    parameters: list[dict[str, Any]] = Field(default_factory=list)
    limits: dict[str, Any] = Field(default_factory=dict)
    resource_id: str
    policy_id: str

    @field_validator("id", "resource_id", "policy_id")
    @classmethod
    def validate_identifier(cls, value: str) -> str:
        if not TEMPLATE_ID_RE.fullmatch(value):
            raise ValueError("invalid template identifier")
        return value

    @field_validator("checksum")
    @classmethod
    def validate_checksum(cls, value: str) -> str:
        if not CHECKSUM_RE.fullmatch(value):
            raise ValueError("invalid template checksum")
        return value

    @model_validator(mode="after")
    def validate_content_checksum(self) -> TemplateBundleVersion:
        if template_checksum(self) != self.checksum:
            raise ValueError("template checksum does not match content")
        return self


class TemplateBundle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    etag: str
    version: str
    templates: list[TemplateBundleVersion]

    @field_validator("etag", "version")
    @classmethod
    def validate_digest(cls, value: str) -> str:
        if not DIGEST_RE.fullmatch(value):
            raise ValueError("invalid template bundle digest")
        return value

    @model_validator(mode="after")
    def validate_bundle(self) -> TemplateBundle:
        ids = [template.id for template in self.templates]
        if ids != sorted(ids):
            raise ValueError("template bundle is not sorted by id")
        if len(set(ids)) != len(ids):
            raise ValueError("template bundle contains duplicate ids")
        digest = bundle_digest(self.templates)
        if self.etag != digest or self.version != digest:
            raise ValueError("template bundle digest does not match content")
        return self


def _protected_read(path: Path) -> bytes | None:
    if not path.exists():
        return None
    raw = path.read_bytes()
    if os.name == "nt":
        raw = _dpapi_unprotect(raw)
    return raw


def _protected_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    if os.name == "nt":
        data = _dpapi_protect(data)
    fd, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


class WorkerManagementClient:
    """Worker-facing Worker Management API client (worker host only)."""

    def __init__(
        self,
        config: AppConfig,
        worker_id: str,
        *,
        transport: httpx.BaseTransport | None = None,
        credential_store: CredentialStore | None = None,
    ) -> None:
        self._config = config
        self._worker_id = worker_id
        self._registration = config.registration
        settings = config.resolved_worker_management()
        assert settings.base_url is not None
        self._base_url = settings.base_url
        self._proxy_config = config.conductor.model_copy(
            update={"proxy": settings.proxy, "trust_env": settings.trust_env}
        )
        self._credential_store = credential_store or CredentialStore.default(
            config, worker_id=worker_id
        )
        self._store_error = False
        self._sleep = time.sleep
        ssl_context: object = True
        if self._base_url.startswith("https://"):
            ssl_context = build_ssl_context(
                settings.ca_bundle,
                allow_cert=bool(settings.allow_cert),
                client_cert=settings.client_cert,
                client_key=settings.client_key,
            )
        timeout = httpx.Timeout(
            timeout=self._registration.read_timeout_seconds,
            connect=self._registration.connect_timeout_seconds,
            read=self._registration.read_timeout_seconds,
            write=self._registration.read_timeout_seconds,
            pool=self._registration.connect_timeout_seconds,
        )
        client_kwargs: dict[str, object] = {
            "http2": False,
            "follow_redirects": False,
            "verify": ssl_context,
            "trust_env": bool(settings.trust_env),
            "headers": {"Accept": "application/json", "User-Agent": USER_AGENT},
            "timeout": timeout,
        }
        if settings.proxy:
            client_kwargs["proxy"] = settings.proxy
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.Client(**client_kwargs)  # type: ignore[arg-type]

    def close(self) -> None:
        self._client.close()

    def _headers(self) -> dict[str, str]:
        record = self._credential_store.read()
        if record is None:
            raise ConfigError(
                "Worker credential is not installed; run 'comex-worker register' first"
            )
        GLOBAL_REDACTOR.register_secret(record.api_key)
        return {"apikey": record.api_key}

    def _get(
        self, path: str, *, headers: dict[str, str] | None = None, limit: int
    ) -> httpx.Response:
        url = f"{self._base_url}{path}"
        request_headers = self._headers()
        if headers:
            request_headers.update(headers)
        try:
            response = self._client.get(url, headers=request_headers)
        except httpx.ProxyError as exc:
            raise ProxyError(
                "Worker Management connection failed through the configured proxy"
            ) from exc
        except httpx.TimeoutException as exc:
            raise NetworkError("Worker Management request timed out", retryable=True) from exc
        except httpx.ConnectError as exc:
            if _tls_failure(exc):
                raise TlsError(
                    "TLS certificate verification failed for the Worker Management endpoint"
                ) from exc
            if _proxy_in_use(self._proxy_config, url):
                raise ProxyError(
                    "Worker Management connection failed through the configured proxy"
                ) from exc
            raise NetworkError("Unable to connect to Worker Management", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise NetworkError("Worker Management transport failed", retryable=True) from exc
        if len(response.content) > limit:
            raise WorkerRuntimeError("Worker Management response exceeds limit")
        return response

    @staticmethod
    def _error(response: httpx.Response, operation: str) -> ComexError:
        status = response.status_code
        if status == 304:
            raise WorkerRuntimeError("Unexpected 304 response")
        if status == 400:
            return RequestValidationError(f"{operation} request was rejected")
        if status == 401:
            return AuthenticationError(f"{operation} authentication failed")
        if status == 403:
            return AuthorizationError(f"{operation} denied")
        if status == 404:
            return NotFoundError("Secret not found")
        if status == 429 or status >= 500:
            return NetworkError(f"{operation} is temporarily unavailable", retryable=True)
        return NetworkError(f"{operation} failed (HTTP {status})", retryable=False)

    def fetch_secret(self, name: str) -> WorkerSecretDelivery:
        if not SECRET_NAME_RE.fullmatch(name):
            raise RequestValidationError("Managed secret name is invalid")
        response = self._get(f"/secrets/{quote(name, safe='')}", limit=MAX_SECRET_BYTES)
        if response.status_code != 200:
            raise self._error(response, "Managed secret fetch")
        try:
            secret = WorkerSecretDelivery.model_validate(response.json())
        except Exception as exc:
            raise WorkerRuntimeError("Managed secret response is invalid") from exc
        if secret.name != name:
            raise WorkerRuntimeError("Managed secret response name does not match request")
        for value in secret.payload.values():
            GLOBAL_REDACTOR.register_secret(value)
        return secret

    def fetch_templates(self, etag: str | None = None) -> TemplateBundle | None:
        headers = {"If-None-Match": f'"{etag}"'} if etag else None
        response = self._get("/templates", headers=headers, limit=MAX_TEMPLATE_BUNDLE_BYTES)
        if response.status_code == 304:
            return None
        if response.status_code != 200:
            raise self._error(response, "Template bundle fetch")
        try:
            return TemplateBundle.model_validate(response.json())
        except Exception as exc:
            raise WorkerRuntimeError("Template bundle response is invalid") from exc


def validate_template_bundle(bundle: TemplateBundle, config: AppConfig) -> list[QueryTemplate]:
    templates: list[QueryTemplate] = []
    for item in bundle.templates:
        policy = config.sql_policies.get(item.policy_id)
        if policy is None:
            raise ConfigError(f"Template {item.id!r} references unknown policy {item.policy_id!r}")
        if item.resource_id not in config.resources:
            raise ConfigError(
                f"Template {item.id!r} references unknown resource {item.resource_id!r}"
            )
        if policy.resource_id != item.resource_id:
            raise ConfigError(
                f"Template {item.id!r} and policy {item.policy_id!r} use different resources"
            )
        try:
            template = QueryTemplate.model_validate(
                {
                    "id": item.id,
                    "version": item.version,
                    "title": item.title,
                    "description": item.description,
                    "resource_id": item.resource_id,
                    "policy_id": item.policy_id,
                    "sql": item.sql,
                    "parameters": item.parameters,
                    "limits": item.limits,
                }
            )
        except Exception as exc:
            raise ConfigError(f"Invalid managed query template {item.id!r}") from exc
        template.validate_sql(policy)
        templates.append(template)
    return templates


class ManagedTemplateSource(TemplateRegistry):
    """Opt-in Worker Management template source with last-known-good cache."""

    def __init__(
        self,
        config: AppConfig,
        worker_id: str,
        *,
        client: WorkerManagementClient | None = None,
        cache_path: Path | None = None,
    ) -> None:
        super().__init__([])
        self._config = config
        self._worker_id = worker_id
        self._client = client or WorkerManagementClient(config, worker_id)
        self._cache_path = cache_path or (
            config.host.state_dir / "worker-management" / f"templates-{worker_id}.json"
        )
        self._current = TemplateRegistry([])
        self._etag: str | None = None
        self._loaded = False
        self._lock = threading.Lock()

    def _load_cache(self) -> bool:
        try:
            raw = _protected_read(self._cache_path)
            if raw is None:
                return False
            bundle = TemplateBundle.model_validate(json.loads(raw.decode("utf-8")))
            templates = validate_template_bundle(bundle, self._config)
        except Exception:
            return False
        self._current = TemplateRegistry(templates)
        self._etag = bundle.etag
        self._loaded = True
        return True

    def refresh(self) -> bool:
        with self._lock:
            try:
                bundle = self._client.fetch_templates(self._etag)
            except (AuthenticationError, AuthorizationError, NotFoundError, RequestValidationError):
                self.clear()
                raise
            except ComexError:
                raise
            if bundle is None:
                if not self._loaded:
                    raise ConfigError(
                        "Worker Management returned 304 without a cached template bundle"
                    )
                return False
            templates = validate_template_bundle(bundle, self._config)
            _protected_write(
                self._cache_path,
                json.dumps(bundle.model_dump(mode="json"), sort_keys=True).encode("utf-8"),
            )
            self._current = TemplateRegistry(templates)
            self._etag = bundle.etag
            self._loaded = True
            return True

    def load_or_refresh(self) -> None:
        loaded = self._load_cache()
        try:
            self.refresh()
        except (AuthenticationError, AuthorizationError, NotFoundError, RequestValidationError):
            self.clear()
            raise
        except ComexError:
            if loaded:
                return
            raise

    def clear(self) -> None:
        self._current = TemplateRegistry([])
        self._etag = None
        self._loaded = False

    def resolve(self, template_id: str, version: int | None = None) -> QueryTemplate:
        return self._current.resolve(template_id, version)

    def templates(self) -> list[QueryTemplate]:
        return self._current.templates()

    def ids(self) -> list[str]:
        return self._current.ids()

    def __len__(self) -> int:
        return len(self._current)


class WorkerManagementSecretProvider:
    """Fetch-on-demand managed secret resolver with protected last-known-good cache."""

    def __init__(
        self,
        config: AppConfig,
        worker_id: str,
        *,
        client: WorkerManagementClient | None = None,
        cache_path: Path | None = None,
        redactor: Redactor | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._worker_id = worker_id
        self._client = client or WorkerManagementClient(config, worker_id)
        self._cache_path = cache_path or (
            config.host.state_dir / "worker-management" / f"secrets-{worker_id}.json"
        )
        self._redactor = redactor or GLOBAL_REDACTOR
        self._now = now or time.time
        self._ttl = float(config.host.managed_secret_cache_seconds)
        self._lock = threading.Lock()
        self._not_before = 0.0
        self._cache: dict[str, dict[str, Any]] = self._load_cache()

    def _load_cache(self) -> dict[str, dict[str, Any]]:
        try:
            raw = _protected_read(self._cache_path)
            if raw is None:
                return {}
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(name): entry for name, entry in data.items() if isinstance(entry, dict)}

    def _save_cache(self) -> None:
        _protected_write(self._cache_path, json.dumps(self._cache, sort_keys=True).encode("utf-8"))

    def _remember(self, payload: dict[str, str]) -> None:
        for value in payload.values():
            self._redactor.register_secret(value)
            GLOBAL_REDACTOR.register_secret(value)

    @staticmethod
    def _select_value(name: str, payload: dict[str, str]) -> str:
        if len(payload) == 1:
            return next(iter(payload.values()))
        for key in ("password", "api_key", "value", "secret", "token"):
            if key in payload:
                return payload[key]
        raise ConfigError(
            f"Managed secret {name!r} has multiple fields and no password/api_key value"
        )

    def resolve(self, name: str, *, label: str = "secret") -> str:
        if not SECRET_NAME_RE.fullmatch(name):
            raise ConfigError(f"{label}: invalid managed secret name")
        with self._lock:
            now = self._now()
            cached = self._cache.get(name)
            if cached is not None and self._ttl > 0:
                fetched = cached.get("fetched_at")
                if isinstance(fetched, (int, float)) and now - fetched < self._ttl:
                    payload = cached.get("payload")
                    if isinstance(payload, dict):
                        self._remember(payload)
                        return self._select_value(name, payload)
            if now < self._not_before:
                if cached is not None and isinstance(cached.get("payload"), dict):
                    self._remember(cached["payload"])
                    return self._select_value(name, cached["payload"])
                raise ConfigError(f"{label}: managed secret is temporarily unavailable")
            try:
                delivery = self._client.fetch_secret(name)
            except (NotFoundError, AuthorizationError):
                self._cache.pop(name, None)
                self._save_cache()
                raise ConfigError(f"{label}: managed secret {name!r} is not available") from None
            except ComexError as exc:
                if cached is not None and isinstance(cached.get("payload"), dict):
                    self._remember(cached["payload"])
                    return self._select_value(name, cached["payload"])
                raise ConfigError(f"{label}: managed secret is unavailable") from exc
            self._remember(delivery.payload)
            self._cache[name] = {
                "version": delivery.version,
                "fingerprint": delivery.fingerprint,
                "payload": delivery.payload,
                "fetched_at": self._now(),
            }
            self._save_cache()
            return self._select_value(name, delivery.payload)
