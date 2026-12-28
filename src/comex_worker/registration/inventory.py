from __future__ import annotations

import re
from typing import Annotated, Literal
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from comex_worker.conductor.client import _proxy_in_use, _tls_failure
from comex_worker.core.config import AppConfig
from comex_worker.core.constants import USER_AGENT
from comex_worker.core.errors import (
    AuthenticationError,
    AuthorizationError,
    ConfigError,
    NetworkError,
    ProxyError,
    RequestValidationError,
    ResourceLimitError,
    TlsError,
)
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.tls import build_ssl_context

PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
MAX_HOST_LENGTH = 255
MAX_CURSOR_LENGTH = 512
_MAX_RESPONSE_BYTES = 1024 * 1024
_OPERATOR_REF = "env:COMEX_WORKER_ACCESS_TOKEN"

SingleLine = Annotated[str, Field(pattern=r"^[^\x00-\x1f\x7f-\x9f]*$")]


class RegisteredWorker(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    worker_id: UUID
    name: Annotated[SingleLine, Field(max_length=128)]
    hostname: Annotated[SingleLine, Field(max_length=MAX_HOST_LENGTH)]
    platform: Literal["windows", "linux", "darwin", "docker"]
    status: Literal["provisioning", "active", "revoking", "revoked", "deregistered", "failed"]
    liveness: Literal["online", "offline", "unknown"]
    task_types: list[SingleLine]


class WorkerPage(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    items: list[RegisteredWorker] = Field(max_length=MAX_PAGE_SIZE)
    next_cursor: Annotated[SingleLine, Field(min_length=1, max_length=MAX_CURSOR_LENGTH)] | None


def _check_status(response: httpx.Response) -> None:
    status = response.status_code
    if response.is_redirect or status == 401:
        raise AuthenticationError(
            "Sign in to Cloudflare Access and refresh COMEX_WORKER_ACCESS_TOKEN"
        )
    if status == 403:
        raise AuthorizationError("Worker Management denied the request; worker.read is required")
    if status == 400:
        raise RequestValidationError("Worker Management rejected the list filters or cursor")
    if status != 200:
        raise NetworkError(
            f"Worker Management listing failed (HTTP {status})",
            retryable=status == 429 or status >= 500,
        )


def _read_page(response: httpx.Response, limit: int) -> WorkerPage:
    _check_status(response)
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise NetworkError("Worker Management returned an unsupported encoding", retryable=False)
    data = bytearray()
    for chunk in response.iter_raw(chunk_size=65536):
        if len(data) + len(chunk) > _MAX_RESPONSE_BYTES:
            raise ResourceLimitError("Worker Management page is too large; lower --limit")
        data.extend(chunk)
    try:
        page = WorkerPage.model_validate_json(data)
    except ValidationError:
        raise NetworkError(
            "Worker Management returned an invalid worker page", retryable=False
        ) from None
    if len(page.items) > limit:
        raise NetworkError(
            "Worker Management returned more workers than requested", retryable=False
        )
    return page


def list_registered_workers(
    config: AppConfig, *, host: str | None, cursor: str | None, limit: int
) -> WorkerPage:
    try:
        management_url = httpx.URL(config.registration.management_url)
    except httpx.InvalidURL:
        raise ConfigError(
            "Invalid registration.management_url for Worker Management listing"
        ) from None
    if management_url.scheme != "https":
        raise ConfigError("Worker Management listing requires an HTTPS registration.management_url")
    url = f"{management_url}/api/v1/workers"
    token = SecretResolver().resolve(_OPERATOR_REF, label="Worker Management operator token")
    if len(token) > 16384 or not re.fullmatch(r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+){2}", token):
        raise AuthenticationError(
            "COMEX_WORKER_ACCESS_TOKEN must contain a Cloudflare Access application token"
        )

    params: dict[str, str | int] = {"limit": limit}
    if host is not None:
        params["host"] = host
    if cursor is not None:
        params["cursor"] = cursor
    conductor = config.conductor
    registration = config.registration
    try:
        with (
            httpx.Client(
                verify=build_ssl_context(conductor.ca_bundle, allow_cert=conductor.allow_cert),
                http2=False,
                follow_redirects=False,
                proxy=conductor.proxy,
                trust_env=conductor.trust_env,
                timeout=httpx.Timeout(
                    registration.read_timeout_seconds, connect=registration.connect_timeout_seconds
                ),
                headers={
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                    "User-Agent": USER_AGENT,
                    "CF-Access-Token": token,
                },
            ) as client,
            client.stream("GET", url, params=params) as response,
        ):
            return _read_page(response, limit)
    except httpx.ProxyError:
        raise ProxyError(
            "Worker Management connection failed through the configured proxy"
        ) from None
    except httpx.ConnectError as exc:
        if _tls_failure(exc):
            raise TlsError(
                "Worker Management TLS verification failed; check the approved CA bundle"
            ) from None
        if _proxy_in_use(conductor, url):
            raise ProxyError(
                "Worker Management connection failed through the configured proxy"
            ) from None
        raise NetworkError("Unable to connect to Worker Management") from None
    except httpx.HTTPError:
        raise NetworkError("Worker Management listing transport failed") from None
