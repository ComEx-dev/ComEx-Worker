from __future__ import annotations

import asyncio
import random
import socket
import ssl
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote, urlsplit
from urllib.request import getproxies, proxy_bypass

import httpx

from comex_worker.conductor.models import (
    ConductorTask,
    PollProbeResult,
    TaskResultPayload,
    ensure_inline_output_limit,
    ensure_task_logs_limit,
)
from comex_worker.core.config import ConductorConfig
from comex_worker.core.constants import (
    MAX_POLL_COUNT,
    MAX_POLL_TIMEOUT_MS,
    USER_AGENT,
    VERSION,
)
from comex_worker.core.errors import (
    AuthenticationError,
    AuthorizationError,
    ComexError,
    ConfigError,
    ConflictError,
    NetworkError,
    ProxyError,
    RequestValidationError,
    ResourceLimitError,
    TlsError,
    WorkerVersionError,
)
from comex_worker.core.resilience import CircuitBreaker, backoff_seconds
from comex_worker.credentials.rotate import CredentialProvider
from comex_worker.credentials.store import CredentialRecord, CredentialStore
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.tls import build_ssl_context


def _exception_chain(exc: BaseException) -> list[BaseException]:
    chain: list[BaseException] = []
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


def _tls_failure(exc: BaseException) -> bool:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLError):
            return True
        if isinstance(current, (ssl.CertificateError,)):
            return True
        current = current.__cause__ or current.__context__
    return False


def _exception_text(exc: BaseException) -> str:
    return " ".join(str(item).lower() for item in _exception_chain(exc))


def _legacy_zscaler_root(exc: BaseException) -> bool:
    text = _exception_text(exc)
    return (
        "basic constraints" in text
        and ("not marked critical" in text or "x509_v_err_ca_bcons_not_critical" in text)
    ) or "ca_bcons_not_critical" in text


def _dns_failure(exc: BaseException) -> bool:
    for item in _exception_chain(exc):
        if isinstance(item, socket.gaierror):
            return True
    text = _exception_text(exc)
    return any(
        fragment in text
        for fragment in (
            "name or service not known",
            "nodename nor servname",
            "temporary failure in name resolution",
            "getaddrinfo failed",
            "errno -2",
            "errno -3",
        )
    )


def _proxy_auth_failure(exc: BaseException) -> bool:
    text = _exception_text(exc)
    return (
        "proxy authentication" in text
        or "proxy-authenticate" in text
        or "407 proxy" in text
        or "status code 407" in text
    )


FAILURE_REMEDIATION: dict[str, str] = {
    "dns": (
        "Verify corporate DNS/proxy resolution for the Conductor worker hostname; "
        "do not bypass Zscaler with NO_PROXY or a VPN."
    ),
    "connect_timeout": (
        "Verify outbound TCP 443, the configured proxy endpoint and connect_timeout_seconds; "
        "corporate egress must reach the proxy without bypassing Zscaler."
    ),
    "read_timeout": (
        "The gateway or proxy did not answer within read_timeout_seconds; "
        "check proxy latency and keep read_timeout_seconds above poll_timeout_ms by >= 1s."
    ),
    "proxy_auth": (
        "Supply proxy credentials only in percent-encoded HTTP_PROXY/HTTPS_PROXY environment "
        "variables; HTTPX supports Basic proxy auth, not NTLM/Kerberos. Do not put credentials in YAML."
    ),
    "proxy": (
        "Verify HTTP_PROXY/HTTPS_PROXY/conductor.proxy, proxy reachability and outbound access "
        "to the proxy; never bypass the required corporate proxy."
    ),
    "tls_trust": (
        "Install the approved corporate CA chain in conductor.ca_bundle or the OS trust store, "
        "verify the hostname and clock, and keep TLS verification enabled."
    ),
    "legacy_zscaler_root": (
        "Replace the legacy Zscaler root (Basic Constraints not critical) with the renewed "
        "2025 root from the managed corporate source, restart the worker, and never disable TLS verification."
    ),
    "http_version": (
        "The gateway or proxy must negotiate HTTP/1.1; keep conductor.http2=false and verify the route."
    ),
    "redirect": (
        "Redirects are disabled for worker requests; fix conductor.base_url, the gateway route, "
        "or the proxy/SSO interception so the endpoint answers directly."
    ),
    "basic_auth_challenge": (
        "Worker routes require APISIX key-auth: unauthenticated requests must return HTTP/1.1 401 "
        "without a Basic realm; fix the gateway route or the configured endpoint."
    ),
    "http_401": (
        "The API key was rejected or revoked; verify the worker is active and rotate or re-enroll "
        "the credential. Never loop retries against a revoked key."
    ),
    "http_403": (
        "Verify the worker is active, the consumer restriction allows the route/task type, "
        "and the server-issued worker ID matches registration.worker_id."
    ),
    "http_429": (
        "The gateway rate-limited the worker; honor Retry-After and retry with bounded backoff."
    ),
    "http_5xx": (
        "The gateway or platform upstream is unavailable; retry with bounded backoff and check "
        "Conductor/Worker Management availability."
    ),
    "http_426": ("The platform rejected this worker version; upgrade comex-worker and restart."),
    "http_4xx": (
        "The gateway rejected the request; verify the fixed endpoint, route and worker configuration."
    ),
    "unexpected_status": (
        "The gateway returned an unexpected status; verify the fixed endpoint and route."
    ),
}


def _remediation_for(category: str) -> str | None:
    return FAILURE_REMEDIATION.get(category)


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 3)


def _probe_failure(
    category: str,
    detail: str,
    *,
    started: float,
    status_code: int | None = None,
    http_version: str | None = None,
    server_time: str | None = None,
) -> PollProbeResult:
    return PollProbeResult(
        ok=False,
        http_version=http_version,
        status_code=status_code,
        server_time=server_time,
        detail=detail,
        category=category,
        remediation=_remediation_for(category),
        latency_ms=_elapsed_ms(started),
    )


def _classify_transport_error(
    exc: BaseException, config: ConductorConfig, url: str
) -> tuple[str, str]:
    via_proxy = _proxy_in_use(config, url)
    if isinstance(exc, httpx.TimeoutException):
        if isinstance(exc, httpx.ConnectTimeout):
            if via_proxy:
                return (
                    "connect_timeout",
                    "Connect timeout through the configured proxy before TLS",
                )
            return "connect_timeout", "Connect timeout to the Conductor endpoint before TLS"
        return "read_timeout", "Read timeout waiting for the Conductor endpoint"
    if _proxy_auth_failure(exc):
        return "proxy_auth", "Proxy authentication failed (HTTP 407)"
    if _tls_failure(exc):
        if _legacy_zscaler_root(exc):
            return (
                "legacy_zscaler_root",
                "TLS verification failed: legacy Zscaler root CA (Basic Constraints not critical)",
            )
        return "tls_trust", "TLS certificate verification failed for the Conductor endpoint"
    if _dns_failure(exc):
        if via_proxy:
            return "dns", "DNS resolution failed for the proxy or Conductor endpoint"
        return "dns", "DNS resolution failed for the Conductor hostname"
    if isinstance(exc, httpx.ProxyError) or via_proxy:
        return "proxy", "Connection through the configured proxy failed"
    return "connect", "TCP connection to the Conductor endpoint failed"


def _proxy_in_use(config: ConductorConfig, url: str) -> bool:
    if config.proxy:
        return True
    if not config.trust_env:
        return False
    host = urlsplit(url).hostname or ""
    if proxy_bypass(host):
        return False
    proxies = getproxies()
    scheme = urlsplit(url).scheme
    return bool(proxies.get(scheme) or proxies.get("all"))


def _error_code(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        if isinstance(code, str) and code.isupper() and code.replace("_", "").isalnum():
            return code[:64]
    return None


def _retry_after_seconds(response: httpx.Response) -> float | None:
    raw = response.headers.get("retry-after")
    if raw is None or not raw.strip().isdigit():
        if response.status_code == 429:
            return 60.0
        return None
    return min(float(raw.strip()), 300.0)


class ConductorClient:
    """Async Conductor worker transport.

    Routes validated against Conductor 3.34.12 TaskResource.java:
    ``GET /tasks/poll/batch/{tasktype}``, ``POST /tasks/update-v2`` and the
    fallback ``POST /tasks``. Count=0 polls authenticate at the gateway while
    the server returns immediately without claiming tasks.
    """

    def __init__(
        self,
        config: ConductorConfig,
        secrets: SecretResolver,
        *,
        worker_id: str | None = None,
        credential_store: CredentialStore | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleeper: Callable[[float], Awaitable[Any]] | None = None,
    ) -> None:
        self._config = config
        self._base_url = config.base_url.rstrip("/")
        self._use_update_v2 = True
        self._breaker = CircuitBreaker(
            failure_threshold=config.circuit_failure_threshold,
            reset_seconds=config.circuit_reset_seconds,
        )
        self._sleeper: Callable[[float], Awaitable[Any]] = sleeper or asyncio.sleep
        self._auth_mode = config.auth_mode
        self._credential: CredentialRecord | None = None
        self._provider: CredentialProvider | None = None
        basic_auth: httpx.BasicAuth | None = None
        if config.auth_mode == "api_key":
            store = credential_store or CredentialStore.from_ref(config.credential_ref)
            expected_server = self._base_url if self._base_url.startswith("https://") else None
            self._provider = CredentialProvider.from_store(
                store,
                expected_worker_id=worker_id,
                expected_server_url=expected_server,
            )
            credential = self._provider.current()
            self._credential = credential
            self._worker_id = credential.worker_id
        else:
            if config.username is None or config.password_ref is None:
                raise ConfigError("Basic auth mode requires conductor.username and password_ref")
            password = secrets.resolve(config.password_ref, label="conductor.password_ref")
            basic_auth = httpx.BasicAuth(config.username, password)
            self._worker_id = config.username
        ssl_context: ssl.SSLContext | bool = True
        if self._base_url.startswith("https://"):
            ssl_context = build_ssl_context(
                config.ca_bundle,
                allow_cert=config.allow_cert,
                client_cert=config.client_cert,
                client_key=config.client_key,
            )
        cert: tuple[str, str] | None = None
        if config.client_cert is not None and config.client_key is not None:
            cert = (str(config.client_cert), str(config.client_key))
        timeout = httpx.Timeout(
            timeout=config.read_timeout_seconds,
            connect=config.connect_timeout_seconds,
            read=config.read_timeout_seconds,
            write=config.read_timeout_seconds,
            pool=config.connect_timeout_seconds,
        )
        headers: dict[str, str] = {"Accept": "application/json", "User-Agent": USER_AGENT}
        client_kwargs: dict[str, object] = {
            "http2": False,
            "follow_redirects": False,
            "verify": ssl_context,
            "trust_env": config.trust_env,
            "headers": headers,
            "timeout": timeout,
        }
        if basic_auth is not None:
            client_kwargs["auth"] = basic_auth
        if cert is not None:
            client_kwargs["cert"] = cert
        if config.proxy:
            client_kwargs["proxy"] = config.proxy
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.AsyncClient(**client_kwargs)  # type: ignore[arg-type]

    def __repr__(self) -> str:
        return f"ConductorClient(base_url={self._base_url!r})"

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def worker_id(self) -> str:
        return self._worker_id

    def _poll_url(self, task_type: str) -> str:
        return f"{self._base_url}/tasks/poll/batch/{quote(task_type, safe='')}"

    def _poll_timeout(self, poll_timeout_ms: int) -> httpx.Timeout:
        read = max(self._config.read_timeout_seconds, poll_timeout_ms / 1000.0 + 5.0)
        return httpx.Timeout(
            timeout=read,
            connect=self._config.connect_timeout_seconds,
            read=read,
            write=self._config.read_timeout_seconds,
            pool=self._config.connect_timeout_seconds,
        )

    async def _request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str | int] | None = None,
        json_body: dict[str, object] | None = None,
        timeout: httpx.Timeout | None = None,
        allow_redirects: bool = False,
    ) -> httpx.Response:
        async def send(api_key: str | None) -> httpx.Response:
            headers = {"X-Request-Id": uuid.uuid4().hex}
            if api_key is not None:
                headers["apikey"] = api_key
            try:
                return await self._client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    timeout=timeout,
                    follow_redirects=allow_redirects,
                    headers=headers,
                )
            except httpx.ProxyError as exc:
                if _proxy_auth_failure(exc):
                    raise ProxyError(
                        "Conductor proxy authentication failed (HTTP 407); check proxy credentials"
                    ) from exc
                raise ProxyError(
                    "Conductor connection failed through the configured proxy"
                ) from exc
            except httpx.TimeoutException as exc:
                if isinstance(exc, httpx.ConnectTimeout) and _proxy_in_use(self._config, url):
                    raise ProxyError(
                        "Conductor connection timed out through the configured proxy"
                    ) from exc
                raise NetworkError("Conductor request timed out", retryable=True) from exc
            except httpx.ConnectError as exc:
                if _tls_failure(exc):
                    if _legacy_zscaler_root(exc):
                        raise TlsError(
                            "TLS certificate verification failed for Conductor: legacy Zscaler "
                            "root CA (Basic Constraints not critical); install the renewed approved root"
                        ) from exc
                    raise TlsError(
                        "TLS certificate verification failed for Conductor; check the approved CA bundle"
                    ) from exc
                if _dns_failure(exc):
                    raise NetworkError(
                        "Unable to resolve Conductor hostname; check corporate DNS/proxy resolution",
                        retryable=True,
                    ) from exc
                if _proxy_in_use(self._config, url):
                    raise ProxyError(
                        "Conductor connection failed through the configured proxy"
                    ) from exc
                raise NetworkError("Unable to connect to Conductor", retryable=True) from exc
            except httpx.HTTPError as exc:
                raise NetworkError("Conductor transport failed", retryable=True) from exc

        used_key: str | None = None
        if self._provider is not None:
            used_key = getattr(self._provider.current(), "api_key", None)
        response = await send(used_key)
        if self._provider is not None and response.status_code in (401, 403):
            previous = self._provider.previous_candidate()
            if previous is not None:
                retry = await send(previous.api_key)
                if retry.status_code not in (401, 403):
                    self._provider.revert_to_previous()
                response = retry
        if (
            self._provider is not None
            and used_key is not None
            and response.status_code not in (401, 403)
        ):
            self._provider.confirm_success(used_key)
        return response

    async def poll(
        self,
        task_type: str,
        *,
        count: int,
        timeout_ms: int,
        domain: str | None = None,
    ) -> list[ConductorTask]:
        self._breaker.check()
        url = self._poll_url(task_type)
        effective_count = max(0, min(MAX_POLL_COUNT, count))
        effective_timeout = max(0, min(MAX_POLL_TIMEOUT_MS, timeout_ms))
        params: dict[str, str | int] = {
            "workerid": self._worker_id,
            "count": effective_count,
            "timeout": effective_timeout,
        }
        if self._auth_mode == "basic":
            effective_domain = domain if domain is not None else self._config.domain
            if effective_domain:
                params["domain"] = effective_domain
        response = await self._request(
            "GET", url, params=params, timeout=self._poll_timeout(effective_timeout)
        )
        status = response.status_code
        if status in (200, 204):
            self._breaker.record_success()
            if status == 204 or not response.content:
                return []
            try:
                payload = response.json()
            except ValueError as exc:
                raise NetworkError(
                    "Conductor returned an unreadable poll response", retryable=True
                ) from exc
            if payload is None:
                return []
            if not isinstance(payload, list):
                raise NetworkError("Conductor returned an unexpected poll response", retryable=True)
            try:
                tasks = [ConductorTask.model_validate(item) for item in payload]
            except Exception as exc:
                raise NetworkError(
                    "Conductor returned an invalid task payload", retryable=True
                ) from exc
            return tasks
        code = _error_code(response)
        suffix = f" [{code}]" if code else ""
        if 300 <= status < 400:
            raise ConfigError(
                f"Conductor returned a redirect (HTTP {status}); redirects are disabled"
            )
        if status == 401:
            raise AuthenticationError(f"Conductor rejected worker credentials (HTTP 401{suffix})")
        if status == 403:
            raise AuthorizationError(f"Conductor denied worker access (HTTP 403{suffix})")
        if status in (409, 410):
            raise ConflictError(
                f"Conductor poll requires re-enrollment or reconciliation (HTTP {status}{suffix})"
            )
        if status == 426:
            raise WorkerVersionError(
                f"Platform rejected worker version {VERSION} (HTTP 426{suffix}); "
                "upgrade comex-worker before polling"
            )
        if status in (404, 405):
            raise ConfigError(
                f"Conductor polling route was rejected (HTTP {status}); check gateway route and task type"
            )
        if status == 429 or status >= 500:
            self._breaker.record_failure()
            raise NetworkError(f"Conductor poll failed with HTTP {status}", retryable=True)
        raise ConfigError(f"Conductor poll was rejected with HTTP {status}{suffix}")

    async def _post_update_once(
        self, payload: TaskResultPayload, *, claim_next: bool = True
    ) -> tuple[httpx.Response, bool]:
        """Return (response, used_v2)."""
        if claim_next and self._use_update_v2:
            response = await self._request(
                "POST",
                f"{self._base_url}/tasks/update-v2",
                json_body=payload.payload(),
            )
            if response.status_code not in (404, 405):
                return response, True
            self._use_update_v2 = False
        response = await self._request(
            "POST", f"{self._base_url}/tasks", json_body=payload.payload()
        )
        return response, False

    async def update_task(
        self, payload: TaskResultPayload, *, claim_next: bool = True
    ) -> ConductorTask | None:
        """Submit a task result and optionally return the next task claimed by update-v2.

        ``claim_next=False`` uses the v1 update route so outbox retries cannot
        claim a task that the caller is not ready to process.
        """
        if self._auth_mode == "api_key":
            if payload.worker_id is None:
                payload = payload.model_copy(update={"worker_id": self._worker_id})
            elif payload.worker_id != self._worker_id:
                raise ConfigError(
                    "Task result worker_id does not match the server-issued worker identity"
                )
        ensure_inline_output_limit(payload.output_data)
        ensure_task_logs_limit(payload.logs)
        self._breaker.check()
        attempts = self._config.update_retries + 1
        last_error: Exception | None = None
        for attempt in range(attempts):
            try:
                response, used_v2 = await self._post_update_once(payload, claim_next=claim_next)
            except (NetworkError, ProxyError) as exc:
                last_error = exc
                self._breaker.record_failure()
                if claim_next and self._use_update_v2:
                    raise
                if attempt + 1 < attempts:
                    await self._sleeper(
                        backoff_seconds(
                            attempt,
                            initial=self._config.backoff_initial_seconds,
                            maximum=self._config.backoff_max_seconds,
                            rng=random.SystemRandom(),
                        )
                    )
                    continue
                raise
            except (AuthenticationError, AuthorizationError, TlsError):
                raise

            status = response.status_code
            if status in (200, 204):
                self._breaker.record_success()
                if not used_v2 or status == 204 or not response.content:
                    return None
                try:
                    data = response.json()
                except ValueError as exc:
                    raise NetworkError(
                        "Conductor returned an unreadable task update response", retryable=True
                    ) from exc
                if not data:
                    return None
                try:
                    return ConductorTask.model_validate(data)
                except Exception as exc:
                    raise NetworkError(
                        "Conductor returned an invalid next task", retryable=True
                    ) from exc
            code = _error_code(response)
            suffix = f" [{code}]" if code else ""
            if status == 401:
                raise AuthenticationError(
                    f"Conductor rejected worker credentials (HTTP 401{suffix})"
                )
            if status == 403:
                raise AuthorizationError(f"Conductor denied task update (HTTP 403{suffix})")
            if status in (400, 422):
                raise RequestValidationError(
                    f"Conductor rejected task update payload (HTTP {status}{suffix})"
                )
            if status == 413:
                raise ResourceLimitError("Task result payload is too large for Conductor")
            if status in (409, 410):
                raise ConflictError(f"Conductor task update conflicted (HTTP {status}{suffix})")
            if status in (404, 405):
                raise ConfigError(
                    f"Conductor task update route was rejected (HTTP {status}{suffix})"
                )
            if status == 426:
                raise WorkerVersionError(
                    f"Platform rejected worker version {VERSION} (HTTP 426{suffix}); "
                    "upgrade comex-worker before reporting results"
                )
            if 300 <= status < 400:
                raise ConfigError(
                    f"Conductor returned a redirect (HTTP {status}); redirects are disabled"
                )
            if status == 429 or status >= 500:
                self._breaker.record_failure()
                last_error = NetworkError(
                    f"Conductor task update failed with HTTP {status}{suffix}", retryable=True
                )
                if claim_next and used_v2:
                    raise last_error
                if attempt + 1 < attempts:
                    retry_after = _retry_after_seconds(response)
                    await self._sleeper(
                        retry_after
                        if retry_after is not None
                        else backoff_seconds(
                            attempt,
                            initial=self._config.backoff_initial_seconds,
                            maximum=self._config.backoff_max_seconds,
                            rng=random.SystemRandom(),
                        )
                    )
                    continue
                raise last_error
            raise ConfigError(f"Conductor task update was rejected with HTTP {status}{suffix}")
        if last_error is not None:
            raise last_error
        raise NetworkError("Conductor task update failed", retryable=True)

    async def preflight_unauthenticated(self, task_type: str) -> PollProbeResult:
        """Unauthenticated poll expecting the gateway key-auth HTTP/1.1 401 challenge."""
        return await preflight_unauthenticated_request(self._config, task_type)

    async def probe_authenticated(self, task_type: str) -> PollProbeResult:
        """Authenticated count=0 poll; verifies credentials without claiming work."""
        started = time.perf_counter()
        url = self._poll_url(task_type)
        try:
            response = await self._request(
                "GET",
                url,
                params={"workerid": self._worker_id, "count": 0, "timeout": 0},
            )
        except ComexError as exc:
            cause: BaseException = exc.__cause__ or exc
            category, detail = _classify_transport_error(cause, self._config, url)
            if isinstance(exc, TlsError) and "legacy_zscaler_root" not in category:
                category = "legacy_zscaler_root" if _legacy_zscaler_root(cause) else "tls_trust"
            if isinstance(exc, ProxyError) and _proxy_auth_failure(cause):
                category = "proxy_auth"
                detail = "Proxy authentication failed during authenticated poll probe (HTTP 407)"
            return _probe_failure(
                category, f"Authenticated poll probe failed: {detail}", started=started
            )
        except httpx.HTTPError as exc:
            category, detail = _classify_transport_error(exc, self._config, url)
            return _probe_failure(
                category, f"Authenticated poll probe failed: {detail}", started=started
            )
        status = response.status_code
        elapsed = _elapsed_ms(started)
        if 300 <= status < 400:
            return _probe_failure(
                "redirect",
                f"Authenticated poll probe returned redirect HTTP {status}; redirects are disabled",
                started=started,
                status_code=status,
                http_version=response.http_version,
            )
        if status == 401:
            return _probe_failure(
                "http_401",
                "Authenticated poll probe was rejected (HTTP 401)",
                started=started,
                status_code=status,
                http_version=response.http_version,
            )
        if status == 403:
            return _probe_failure(
                "http_403",
                "Authenticated poll probe was forbidden (HTTP 403)",
                started=started,
                status_code=status,
                http_version=response.http_version,
            )
        if status == 429:
            return _probe_failure(
                "http_429",
                "Authenticated poll probe was rate-limited (HTTP 429)",
                started=started,
                status_code=status,
                http_version=response.http_version,
            )
        if status >= 500:
            return _probe_failure(
                "http_5xx",
                f"Authenticated poll probe failed with HTTP {status}",
                started=started,
                status_code=status,
                http_version=response.http_version,
            )
        if status == 426:
            return PollProbeResult(
                ok=False,
                http_version=response.http_version,
                status_code=status,
                detail=(
                    f"Worker version {VERSION} is not supported by the platform "
                    "(HTTP 426 WORKER_VERSION_UNSUPPORTED); upgrade comex-worker and restart"
                ),
                category="http_426",
                remediation=_remediation_for("http_426"),
                latency_ms=elapsed,
            )
        if status != 200:
            category = "http_4xx" if 400 <= status < 500 else "unexpected_status"
            return _probe_failure(
                category,
                f"Authenticated poll probe returned HTTP {status}",
                started=started,
                status_code=status,
                http_version=response.http_version,
            )
        ok = True
        detail = "Authenticated poll route accepted credentials (count=0, no task claimed)"
        if response.status_code == 200:
            try:
                data = response.json()
                if data != []:
                    ok = False
                    detail = "Authenticated poll probe unexpectedly returned tasks"
                    return PollProbeResult(
                        ok=False,
                        http_version=response.http_version,
                        status_code=status,
                        detail=detail,
                        category="unexpected_status",
                        remediation=_remediation_for("unexpected_status"),
                        latency_ms=elapsed,
                    )
            except ValueError:
                ok = False
                detail = "Authenticated poll probe returned a non-JSON response"
                return PollProbeResult(
                    ok=False,
                    http_version=response.http_version,
                    status_code=status,
                    detail=detail,
                    category="unexpected_status",
                    remediation=_remediation_for("unexpected_status"),
                    latency_ms=elapsed,
                )
        return PollProbeResult(
            ok=ok,
            http_version=response.http_version,
            status_code=status,
            detail=detail,
            latency_ms=elapsed,
        )

    async def aclose(self) -> None:
        await self._client.aclose()


async def preflight_unauthenticated_request(
    config: ConductorConfig, task_type: str
) -> PollProbeResult:
    """Credential-free HTTPS/1.1 key-auth challenge check against the Conductor gateway."""
    started = time.perf_counter()
    base_url = config.base_url.rstrip("/")
    url = f"{base_url}/tasks/poll/batch/{quote(task_type, safe='')}"
    kwargs: dict[str, object] = {
        "http2": False,
        "follow_redirects": False,
        "verify": True,
        "trust_env": config.trust_env,
        "headers": {"Accept": "application/json", "User-Agent": USER_AGENT},
        "timeout": httpx.Timeout(
            timeout=config.read_timeout_seconds,
            connect=config.connect_timeout_seconds,
            read=config.read_timeout_seconds,
            write=config.read_timeout_seconds,
            pool=config.connect_timeout_seconds,
        ),
    }
    if base_url.startswith("https://"):
        kwargs["verify"] = build_ssl_context(
            config.ca_bundle,
            allow_cert=config.allow_cert,
            client_cert=config.client_cert,
            client_key=config.client_key,
        )
    if config.client_cert is not None and config.client_key is not None:
        kwargs["cert"] = (str(config.client_cert), str(config.client_key))
    if config.proxy:
        kwargs["proxy"] = config.proxy
    try:
        async with httpx.AsyncClient(**kwargs) as client:  # type: ignore[arg-type]
            response = await client.get(
                url, params={"count": 0, "timeout": 0}, headers={"X-Request-Id": uuid.uuid4().hex}
            )
    except httpx.HTTPError as exc:
        category, detail = _classify_transport_error(exc, config, url)
        return _probe_failure(category, detail, started=started)
    elapsed = _elapsed_ms(started)
    http_version = response.http_version
    status = response.status_code
    server_time = response.headers.get("date")
    if 300 <= status < 400:
        return _probe_failure(
            "redirect",
            f"Gateway returned redirect HTTP {status}; redirects are disabled",
            started=started,
            status_code=status,
            http_version=http_version,
            server_time=server_time,
        )
    basic_challenge = "basic" in response.headers.get("www-authenticate", "").lower()
    if basic_challenge and config.auth_mode == "api_key":
        return _probe_failure(
            "basic_auth_challenge",
            "Gateway returned a Basic-auth challenge; expected APISIX key-auth",
            started=started,
            status_code=status,
            http_version=http_version,
            server_time=server_time,
        )
    if http_version != "HTTP/1.1":
        return _probe_failure(
            "http_version",
            f"Expected HTTP/1.1, got HTTP/{http_version or 'unknown'} (status {status})",
            started=started,
            status_code=status,
            http_version=http_version,
            server_time=server_time,
        )
    if status == 401:
        return PollProbeResult(
            ok=True,
            http_version=http_version,
            status_code=status,
            server_time=server_time,
            detail="HTTPS/1.1 gateway challenge verified",
            latency_ms=elapsed,
        )
    if status == 403:
        return _probe_failure(
            "http_403",
            "Expected HTTP/1.1 401 key-auth challenge; got HTTP 403",
            started=started,
            status_code=status,
            http_version=http_version,
            server_time=server_time,
        )
    if status == 429:
        return _probe_failure(
            "http_429",
            "Expected HTTP/1.1 401 key-auth challenge; got HTTP 429",
            started=started,
            status_code=status,
            http_version=http_version,
            server_time=server_time,
        )
    if status >= 500:
        return _probe_failure(
            "http_5xx",
            f"Expected HTTP/1.1 401 key-auth challenge; got HTTP {status}",
            started=started,
            status_code=status,
            http_version=http_version,
            server_time=server_time,
        )
    category = "http_4xx" if 400 <= status < 500 else "unexpected_status"
    return _probe_failure(
        category,
        f"Expected HTTP/1.1 401 key-auth challenge; got HTTP/{http_version} {status}",
        started=started,
        status_code=status,
        http_version=http_version,
        server_time=server_time,
    )
