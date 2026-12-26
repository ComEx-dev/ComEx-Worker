from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import NoReturn

import httpx

from comex_worker import __version__
from comex_worker.conductor.client import _proxy_in_use, _tls_failure
from comex_worker.core.config import AppConfig
from comex_worker.core.errors import (
    AuthenticationError,
    AuthorizationError,
    ConfigError,
    ConflictError,
    NetworkError,
    NotFoundError,
    ProxyError,
    RequestValidationError,
    ResourceLimitError,
    TlsError,
)
from comex_worker.core.redaction import GLOBAL_REDACTOR
from comex_worker.registration.models import (
    EnrollmentRequest,
    EnrollmentResponse,
    EnrollmentSession,
    ExchangeResponse,
    StatusResponse,
    UnregisterOutcome,
    UnregisterResponse,
)
from comex_worker.security.tls import build_ssl_context

USER_AGENT = f"comex-worker/{__version__} (HTTP/1.1)"


class RegistrationClient:
    """Synchronous HTTPS/1.1 enrollment client against the worker registration API."""

    def __init__(
        self,
        config: AppConfig,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self._config = config
        self._registration = config.registration
        self._conductor = config.conductor
        self._base_url = self._registration.base_url.rstrip("/")
        self._sleep: Callable[[float], None] = sleep or time.sleep
        self._monotonic: Callable[[], float] = monotonic or time.monotonic
        ssl_context: object = True
        if self._base_url.startswith("https://"):
            ssl_context = build_ssl_context(
                self._conductor.ca_bundle,
                client_cert=self._conductor.client_cert,
                client_key=self._conductor.client_key,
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
            "trust_env": self._conductor.trust_env,
            "headers": {"Accept": "application/json", "User-Agent": USER_AGENT},
            "timeout": timeout,
        }
        if self._conductor.proxy:
            client_kwargs["proxy"] = self._conductor.proxy
        if transport is not None:
            client_kwargs["transport"] = transport
        self._client = httpx.Client(**client_kwargs)  # type: ignore[arg-type]

    def __repr__(self) -> str:
        return f"RegistrationClient(base_url={self._base_url!r})"

    @property
    def management_url(self) -> str:
        return self._registration.management_url

    def monotonic(self) -> float:
        return self._monotonic()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self._sleep(seconds)

    def close(self) -> None:
        self._client.close()

    def _url(self, operation: str) -> str:
        return f"{self._base_url}/v1/{operation}"

    def _post(
        self,
        operation: str,
        *,
        body: dict[str, object] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        url = self._url(operation)
        try:
            return self._client.post(url, json=body, headers=headers)
        except httpx.ProxyError as exc:
            raise ProxyError("Registration connection failed through the configured proxy") from exc
        except httpx.TimeoutException as exc:
            raise NetworkError("Registration request timed out", retryable=True) from exc
        except httpx.ConnectError as exc:
            if _tls_failure(exc):
                raise TlsError(
                    "TLS certificate verification failed for the registration endpoint; "
                    "check the approved CA bundle"
                ) from exc
            if _proxy_in_use(self._conductor, url):
                raise ProxyError(
                    "Registration connection failed through the configured proxy"
                ) from exc
            raise NetworkError(
                "Unable to connect to the registration endpoint", retryable=True
            ) from exc
        except httpx.HTTPError as exc:
            raise NetworkError("Registration transport failed", retryable=True) from exc

    @staticmethod
    def _error_info(response: httpx.Response) -> tuple[str | None, str | None, str | None]:
        request_id = response.headers.get("X-Request-Id")
        code: str | None = None
        message: str | None = None
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                raw_code = error.get("code")
                raw_message = error.get("message")
                raw_request = error.get("request_id")
                if isinstance(raw_code, str):
                    code = raw_code[:128]
                if isinstance(raw_message, str):
                    message = " ".join(raw_message.split())[:256] or None
                if isinstance(raw_request, str):
                    request_id = raw_request
        if message is not None:
            message = GLOBAL_REDACTOR.redact_text(message)
        return code, message, request_id

    @staticmethod
    def _retry_after(response: httpx.Response, default: float | None) -> float | None:
        raw = response.headers.get("Retry-After")
        if raw is None:
            return default
        try:
            value = float(raw.strip())
        except ValueError:
            return default
        if value < 0:
            return default
        return value

    def _backoff(
        self,
        attempt: int,
        interval: float,
        cap: float,
        retry_after: float | None = None,
    ) -> float:
        if retry_after is not None:
            return max(0.0, min(retry_after, 300.0))
        base = max(1.0, interval) * (2 ** max(0, attempt - 1))
        base = min(cap, base)
        jitter = secrets.randbelow(1000) / 1000.0 * min(0.5, base * 0.1)
        return min(cap, base + jitter)

    def _raise_http_error(self, response: httpx.Response, *, operation: str) -> NoReturn:
        status = response.status_code
        code, message, request_id = self._error_info(response)
        text = f"{operation} failed (HTTP {status}"
        if code:
            text += f", {code}"
        text += ")"
        if message:
            text += f": {message}"
        if status == 400:
            raise RequestValidationError(text, request_id=request_id)
        if status == 401:
            raise AuthenticationError(text, request_id=request_id)
        if status == 403:
            raise AuthorizationError(text, request_id=request_id)
        if status == 404:
            raise NotFoundError(text, request_id=request_id)
        if status in (409, 410):
            raise ConflictError(text, request_id=request_id)
        if status == 413:
            raise ResourceLimitError(text, request_id=request_id)
        if status == 415:
            raise RequestValidationError(text, request_id=request_id)
        if status == 426:
            raise ConfigError(text, request_id=request_id)
        if status == 429 or status >= 500:
            raise NetworkError(text, retryable=True, request_id=request_id)
        raise NetworkError(text, retryable=False, request_id=request_id)

    def request_enrollment(self, request: EnrollmentRequest) -> EnrollmentResponse:
        payload = request.model_dump(mode="json")
        attempts = 0
        while True:
            attempts += 1
            try:
                response = self._post("request", body=payload)
            except NetworkError as exc:
                raise NetworkError(
                    "Enrollment request outcome is unknown (connection failed or timed out); "
                    "start a new enrollment after any previous enrollment expires",
                    retryable=True,
                ) from exc
            if response.status_code == 201:
                return self._parse_enrollment_response(response)
            if response.status_code in (429, 503) and attempts < 3:
                retry_after = self._retry_after(response, None)
                self.sleep(self._backoff(attempts, 5.0, 30.0, retry_after))
                continue
            self._raise_http_error(response, operation="Enrollment request")

    def _parse_enrollment_response(self, response: httpx.Response) -> EnrollmentResponse:
        try:
            data = EnrollmentResponse.model_validate(response.json())
        except Exception as exc:
            raise NetworkError(
                "Registration server returned an invalid enrollment response"
            ) from exc
        GLOBAL_REDACTOR.register_secret(data.device_secret)
        return data

    def _expired_error(self, session: EnrollmentSession, deadline: float) -> ConflictError:
        if self._monotonic() >= session.expires_at and session.expires_at <= deadline:
            return ConflictError(
                "Enrollment expired before approval; no credential was installed. "
                "Run 'comex-worker register' again."
            )
        return ConflictError(
            "Timed out waiting for enrollment approval; no credential was installed. "
            "The enrollment may remain pending until it expires."
        )

    def wait_for_ready(
        self,
        session: EnrollmentSession,
        *,
        deadline: float,
    ) -> StatusResponse:
        interval = max(0.0, session.interval_seconds)
        delay = interval
        poll_failures = 0
        while True:
            now = self._monotonic()
            if now >= min(session.expires_at, deadline):
                raise self._expired_error(session, deadline)
            if delay > 0:
                remaining = min(session.expires_at, deadline) - now
                if remaining <= 0:
                    raise self._expired_error(session, deadline)
                self.sleep(min(delay, remaining))
                if self._monotonic() >= min(session.expires_at, deadline):
                    raise self._expired_error(session, deadline)
            session.attempts += 1
            try:
                response = self._post(
                    "status",
                    body={"enrollment_id": session.enrollment_id},
                    headers={"X-Enrollment-Secret": session.device_secret},
                )
            except NetworkError:
                poll_failures += 1
                delay = self._backoff(poll_failures, interval, self._registration.poll_max_seconds)
                continue
            if response.status_code == 200:
                try:
                    status = StatusResponse.model_validate(response.json())
                except Exception as exc:
                    raise NetworkError(
                        "Registration server returned an invalid enrollment status"
                    ) from exc
                session.state = status.state
                if status.interval is not None:
                    session.interval_seconds = float(status.interval)
                    interval = max(0.0, session.interval_seconds)
                if status.expires_in is not None:
                    session.expires_at = min(
                        session.expires_at, self._monotonic() + status.expires_in
                    )
                if status.state == "ready":
                    return status
                if status.state == "rejected":
                    reason = status.rejection_reason or "no reason provided"
                    raise AuthorizationError(
                        f"Enrollment was rejected: {GLOBAL_REDACTOR.redact_text(reason)}"
                    )
                if status.state == "expired":
                    raise ConflictError(
                        "Enrollment expired; no credential was installed. "
                        "Run 'comex-worker register' again."
                    )
                if status.state == "failed":
                    code = status.error_code or "ENROLLMENT_FAILED"
                    raise ConflictError(
                        f"Enrollment failed ({GLOBAL_REDACTOR.redact_text(code)}); "
                        "no credential was installed. Run 'comex-worker register' again."
                    )
                if status.state in ("consumed", "cancelled"):
                    raise ConflictError(
                        f"Enrollment is {status.state}; no credential was installed. "
                        "Run 'comex-worker register' again."
                    )
                poll_failures = 0
                delay = interval
                continue
            error_code, _message, _request_id = self._error_info(response)
            status_code = response.status_code
            if status_code == 409 and error_code == "ENROLLMENT_NOT_READY":
                retry_after = self._retry_after(response, 5.0) or 5.0
                delay = max(interval, retry_after)
                continue
            if status_code == 429:
                if error_code == "ENROLLMENT_LOCKED":
                    retry_after = self._retry_after(response, 300.0) or 300.0
                    raise NetworkError(
                        "Enrollment is locked after failed attempts; "
                        f"wait {int(retry_after)}s before running 'comex-worker register' again",
                        retryable=False,
                    )
                poll_failures += 1
                retry_after_value: float | None = self._retry_after(response, None)
                delay = self._backoff(
                    poll_failures,
                    interval,
                    self._registration.poll_max_seconds,
                    retry_after_value,
                )
                continue
            if status_code == 503 or status_code >= 500:
                poll_failures += 1
                retry_after_value = self._retry_after(response, None)
                delay = self._backoff(
                    poll_failures,
                    interval,
                    self._registration.poll_max_seconds,
                    retry_after_value,
                )
                continue
            self._raise_http_error(response, operation="Enrollment status")

    def _recovery_context(self, session: EnrollmentSession) -> str:
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        return (
            f"enrollment_id={session.enrollment_id}, name={session.worker_name}, "
            f"hostname={session.hostname}, utc_time={now}"
        )

    def _lost_exchange_error(self, session: EnrollmentSession) -> NetworkError:
        return NetworkError(
            "Enrollment exchange outcome is unknown because the response was not received; "
            "the API key was not installed and exchange will not be retried. "
            f"Context: {self._recovery_context(session)}. "
            f"Check Worker Management ({self.management_url}) /workers for an orphan worker, "
            "revoke/deregister it, let any pending enrollment expire, then run "
            "'comex-worker register' again.",
            retryable=False,
        )

    def exchange_once(self, session: EnrollmentSession) -> ExchangeResponse:
        while True:
            if self._monotonic() >= session.expires_at:
                raise ConflictError(
                    "Enrollment expired before exchange; no credential was installed. "
                    "Run 'comex-worker register' again."
                )
            try:
                response = self._post(
                    "exchange",
                    body={"enrollment_id": session.enrollment_id},
                    headers={"X-Enrollment-Secret": session.device_secret},
                )
            except NetworkError as exc:
                raise self._lost_exchange_error(session) from exc
            if response.status_code == 200:
                try:
                    exchange = ExchangeResponse.model_validate(response.json())
                except Exception as exc:
                    raise NetworkError(
                        "Registration server returned an invalid exchange response; "
                        "no credential was installed",
                        retryable=False,
                    ) from exc
                GLOBAL_REDACTOR.register_secret(exchange.api_key)
                return exchange
            code, message, _request_id = self._error_info(response)
            status = response.status_code
            if status == 409 and code == "ENROLLMENT_NOT_READY":
                retry_after = self._retry_after(response, 5.0) or 5.0
                if self._monotonic() + retry_after >= session.expires_at:
                    raise ConflictError(
                        "Enrollment is not ready and expires before the next retry; "
                        "no credential was installed."
                    )
                self.sleep(retry_after)
                continue
            if status == 409 and code == "ENROLLMENT_CONSUMED":
                raise ConflictError(
                    "Enrollment was already consumed; the API key was not delivered again. "
                    f"Context: {self._recovery_context(session)}. "
                    f"Check Worker Management ({self.management_url}) /workers for an orphan "
                    "worker, revoke/deregister it, then run 'comex-worker register' again."
                )
            if status == 409 and code in (
                "ENROLLMENT_FAILED",
                "ENROLLMENT_CANCELLED",
            ):
                raise ConflictError(
                    f"Enrollment exchange failed ({code}); no credential was installed. "
                    "Run 'comex-worker register' again."
                )
            if status == 429 or status >= 500:
                raise self._lost_exchange_error(session)
            if status == 403 and code == "ENROLLMENT_REJECTED":
                raise AuthorizationError(
                    "Enrollment was rejected" + (f": {message}" if message else "")
                )
            self._raise_http_error(response, operation="Enrollment exchange")

    def unregister(
        self,
        api_key: str,
        *,
        reason: str | None = None,
        idempotency_key: str | None = None,
    ) -> UnregisterOutcome:
        GLOBAL_REDACTOR.register_secret(api_key)
        headers = {"apikey": api_key}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        body: dict[str, object] | None = {"reason": reason} if reason else None
        try:
            response = self._post("unregister", body=body, headers=headers)
        except NetworkError as exc:
            raise NetworkError(
                "Unregister outcome is unknown because the connection failed or timed out; "
                "the local credential was kept. Retry 'comex-worker unregister'.",
                retryable=True,
            ) from exc
        if response.status_code == 202:
            try:
                data = UnregisterResponse.model_validate(response.json())
            except Exception as exc:
                raise NetworkError(
                    "Registration server returned an invalid unregister response; "
                    "the local credential was kept",
                    retryable=False,
                ) from exc
            return UnregisterOutcome(response=data, already_unregistered=False)
        code, _message, _request_id = self._error_info(response)
        if response.status_code == 401 or (
            response.status_code == 403 and code == "WORKER_NOT_ACTIVE"
        ):
            return UnregisterOutcome(response=None, already_unregistered=True)
        if response.status_code == 429 or response.status_code >= 500:
            raise NetworkError(
                "Unregister failed; the local credential was kept. "
                "Retry 'comex-worker unregister'.",
                retryable=True,
            )
        self._raise_http_error(response, operation="Unregister")
