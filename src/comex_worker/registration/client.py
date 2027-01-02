from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import NoReturn
from urllib.parse import quote

import httpx

from comex_worker import __version__
from comex_worker.conductor.client import _proxy_in_use, _tls_failure
from comex_worker.core.config import AppConfig
from comex_worker.core.constants import BOOTSTRAP_ENROLLMENT_TASK_TYPES, USER_AGENT
from comex_worker.core.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NetworkError,
    NotFoundError,
    ProxyError,
    RequestValidationError,
    ResourceLimitError,
    TlsError,
    WorkerVersionError,
)
from comex_worker.core.redaction import GLOBAL_REDACTOR
from comex_worker.registration.models import (
    EnrollmentRequest,
    EnrollmentResponse,
    EnrollmentSession,
    ExchangeResponse,
    RotationResponse,
    StatusResponse,
    UnregisterOutcome,
    UnregisterResponse,
)
from comex_worker.security.tls import build_ssl_context


class VerificationTaskTypeNotAllowed(AuthorizationError):
    def __init__(self, message: str, *, task_type: str) -> None:
        super().__init__(message)
        self.task_type = task_type


class InvalidExchangeResponseError(NetworkError):
    """Exchange returned a response that failed client-side validation."""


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
                allow_cert=self._conductor.allow_cert,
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
            raise WorkerVersionError(
                f"Platform rejected worker version {__version__} (HTTP 426); "
                "upgrade comex-worker and restart",
                request_id=request_id,
            )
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
                self._expired_message(
                    session, before="exchange" if session.kind == "rotation" else "approval"
                )
            )
        if session.kind == "rotation":
            return ConflictError(
                "Timed out waiting for the rotation enrollment; the current credential "
                "record was kept and the rotation may still be in progress. "
                "Check Worker Management and rerun 'comex-worker register --rotate' after "
                "the existing request/enrollment expires."
            )
        return ConflictError(
            "Timed out waiting for enrollment approval; no credential was installed. "
            "The enrollment may remain pending until it expires."
        )

    def _expired_message(self, session: EnrollmentSession, *, before: str) -> str:
        if session.kind == "rotation":
            return (
                f"Rotation request/enrollment expired before {before}; "
                "the current credential record was kept. Start a new admin rotation "
                "request and rerun 'comex-worker register --rotate'."
            )
        return (
            f"Enrollment expired before {before}; no credential was installed. "
            "Run 'comex-worker register' again."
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
        last_transient: NetworkError | None = None

        def deadline_error() -> NetworkError | ConflictError:
            if last_transient is not None:
                return last_transient
            return self._expired_error(session, deadline)

        while True:
            now = self._monotonic()
            if now >= min(session.expires_at, deadline):
                raise deadline_error()
            if delay > 0:
                remaining = min(session.expires_at, deadline) - now
                if remaining <= 0:
                    raise deadline_error()
                self.sleep(min(delay, remaining))
                if self._monotonic() >= min(session.expires_at, deadline):
                    raise deadline_error()
            session.attempts += 1
            try:
                response = self._post(
                    "status",
                    body={"enrollment_id": session.enrollment_id},
                    headers={"X-Enrollment-Secret": session.device_secret},
                )
            except NetworkError as exc:
                poll_failures += 1
                last_transient = exc
                delay = self._backoff(poll_failures, interval, self._registration.poll_max_seconds)
                continue
            if response.status_code == 200:
                try:
                    status = StatusResponse.model_validate(response.json())
                except Exception as exc:
                    raise NetworkError(
                        "Registration server returned an invalid enrollment status"
                    ) from exc
                last_transient = None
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
                    raise ConflictError(self._expired_message(session, before="exchange"))
                if status.state == "failed":
                    code = status.error_code or "ENROLLMENT_FAILED"
                    raise ConflictError(self._terminal_state_message(session, f"failed ({code})"))
                if status.state in ("consumed", "cancelled"):
                    raise ConflictError(self._terminal_state_message(session, f"{status.state}"))
                poll_failures = 0
                delay = interval
                continue
            error_code, _message, _request_id = self._error_info(response)
            status_code = response.status_code
            if status_code == 409 and error_code == "ENROLLMENT_NOT_READY":
                retry_after = self._retry_after(response, 5.0) or 5.0
                delay = max(interval, retry_after)
                last_transient = None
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
                text = f"Enrollment status failed (HTTP 429, {error_code or 'RATE_LIMITED'})"
                if _message:
                    text += f": {_message}"
                last_transient = NetworkError(text, retryable=True, request_id=_request_id)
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
                text = f"Enrollment status failed (HTTP {status_code}"
                if error_code:
                    text += f", {error_code}"
                text += ")"
                if _message:
                    text += f": {_message}"
                last_transient = NetworkError(text, retryable=True, request_id=_request_id)
                retry_after_value = self._retry_after(response, None)
                delay = self._backoff(
                    poll_failures,
                    interval,
                    self._registration.poll_max_seconds,
                    retry_after_value,
                )
                continue
            if status_code == 410:
                raise ConflictError(self._expired_message(session, before="exchange"))
            self._raise_http_error(response, operation="Enrollment status")

    def _terminal_state_message(self, session: EnrollmentSession, state: str) -> str:
        if session.kind == "rotation":
            return (
                f"Rotation enrollment {state}; the current credential record was kept. "
                "Check Worker Management, start a new admin rotation request and rerun "
                "'comex-worker register --rotate'."
            )
        return (
            f"Enrollment is {state}; no credential was installed. "
            "Run 'comex-worker register' again."
        )

    def _recovery_context(self, session: EnrollmentSession) -> str:
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        worker_part = f"worker_id={session.worker_id}, " if session.worker_id else ""
        return (
            f"{worker_part}enrollment_id={session.enrollment_id}, name={session.worker_name}, "
            f"hostname={session.hostname}, utc_time={now}"
        )

    def _lost_exchange_error(self, session: EnrollmentSession) -> NetworkError:
        if session.kind == "rotation":
            return NetworkError(
                "Rotation exchange outcome is unknown because the response was not received; "
                "the current credential record was kept and exchange will not be retried. "
                f"Context: {self._recovery_context(session)}. "
                f"Inspect Worker Management ({self.management_url}) for the worker credential "
                "version/rotation state, let the rotation request/enrollment expire or revoke "
                "the orphan new credential, then start a new admin rotation request and rerun "
                "'comex-worker register --rotate' while the old key is valid. If the old key "
                "was revoked, stop the worker and use admin-assisted rotation or re-enrollment.",
                retryable=False,
            )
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
                raise ConflictError(self._expired_message(session, before="exchange"))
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
                    raise InvalidExchangeResponseError(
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
                if session.kind == "rotation":
                    raise ConflictError(
                        "Rotation enrollment was already consumed; the new API key was not "
                        "delivered again and the current credential record was kept. "
                        f"Context: {self._recovery_context(session)}. "
                        f"Inspect Worker Management ({self.management_url}) for the worker "
                        "credential version/rotation state, let the rotation request/enrollment "
                        "expire or revoke the orphan new credential, then start a new admin "
                        "rotation request and rerun 'comex-worker register --rotate'."
                    )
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
                label = "Rotation enrollment" if session.kind == "rotation" else "Enrollment"
                raise AuthorizationError(
                    f"{label} was rejected" + (f": {message}" if message else "")
                )
            if status == 410:
                raise ConflictError(self._expired_message(session, before="exchange"))
            self._raise_http_error(response, operation="Enrollment exchange")

    def rotate(
        self,
        api_key: str,
        *,
        worker_id: str | None = None,
        hostname: str | None = None,
        platform: str | None = None,
    ) -> RotationResponse:
        GLOBAL_REDACTOR.register_secret(api_key)
        body: dict[str, object] = {"worker_version": __version__}
        if hostname is not None:
            body["hostname"] = hostname
        if platform is not None:
            body["platform"] = platform
        try:
            response = self._post("rotate", body=body, headers={"apikey": api_key})
        except NetworkError as exc:
            raise self._lost_rotate_error(worker_id, hostname) from exc
        if response.status_code == 202:
            try:
                rotation = RotationResponse.model_validate(response.json())
            except Exception as exc:
                raise NetworkError(
                    "Registration server returned an invalid rotation response; "
                    "the current credential record was kept",
                    retryable=False,
                ) from exc
            GLOBAL_REDACTOR.register_secret(rotation.device_secret)
            return rotation
        code, message, _request_id = self._error_info(response)
        status = response.status_code
        suffix = f" ({code})" if code else ""
        if status == 401:
            raise AuthenticationError(
                f"Rotation was rejected because the current API key is invalid or revoked "
                f"(HTTP 401{suffix}); the local credential record was kept. "
                "Use admin-assisted rotation or re-enrollment."
            )
        if status == 403:
            raise AuthorizationError(
                f"Rotation was denied because this worker is not active (HTTP 403{suffix}); "
                "the local credential record was kept. The worker will degrade/stop; "
                "use admin-assisted rotation or re-enrollment."
            )
        if status == 409 and code == "NO_ACTIVE_ROTATION_REQUEST":
            raise ConflictError(
                "No open admin rotation request exists; the current credential was kept. "
                "Ask an administrator to start a rotation request, then rerun "
                "'comex-worker register --rotate'."
            )
        if status == 409 and code == "ROTATION_IN_PROGRESS":
            retry_after = self._retry_after(response, None)
            wait = f" Retry after {int(retry_after)}s." if retry_after is not None else ""
            raise ConflictError(
                "A rotation enrollment is already in progress for this worker; no duplicate "
                f"replacement was created and the current credential was kept.{wait} "
                "Inspect Worker Management and wait for the existing rotation to finish or expire."
            )
        if status == 410 or code == "ROTATION_REQUEST_EXPIRED":
            raise ConflictError(
                "The rotation request expired before claim; the current credential remains "
                "valid. Start a new admin rotation request and rerun "
                "'comex-worker register --rotate'."
            )
        if status == 429:
            retry_after = self._retry_after(response, None)
            wait = f" Retry after {int(retry_after)}s." if retry_after is not None else ""
            raise NetworkError(
                f"Rotation was rate limited (HTTP 429{suffix}); the current credential was "
                f"kept.{wait}",
                retryable=True,
            )
        if status >= 500:
            raise self._lost_rotate_error(worker_id, hostname)
        if status == 400 and message:
            raise RequestValidationError(f"Rotation request was invalid{suffix}: {message}")
        self._raise_http_error(response, operation="Rotation")

    def _lost_rotate_error(self, worker_id: str | None, hostname: str | None) -> NetworkError:
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        context = (
            f"worker_id={worker_id or 'unknown'}, hostname={hostname or 'unknown'}, utc_time={now}"
        )
        return NetworkError(
            "Rotation outcome is unknown because the response was not received; the current "
            "credential record was kept and no retry was attempted. "
            f"Context: {context}. Inspect Worker Management ({self.management_url}) for the "
            "worker credential version/rotation state, let the rotation request/enrollment "
            "expire or revoke the orphan new credential, then start a new admin rotation "
            "request and rerun 'comex-worker register --rotate' while the old key is valid. "
            "If the old key was revoked, stop the worker and use admin-assisted rotation or "
            "re-enrollment.",
            retryable=False,
        )

    def verify_api_key(
        self,
        worker_id: str,
        api_key: str,
        *,
        task_type: str | None = None,
    ) -> None:
        GLOBAL_REDACTOR.register_secret(api_key)
        configured = (
            self._config.workers[0].task_types
            if self._config.workers and self._config.workers[0].task_types
            else []
        )
        resolved_task_type = task_type or (
            configured[0] if configured else BOOTSTRAP_ENROLLMENT_TASK_TYPES[0]
        )
        url = (
            f"{self._config.conductor.base_url.rstrip('/')}/tasks/poll/batch/"
            f"{quote(resolved_task_type, safe='')}"
        )
        timeout = httpx.Timeout(
            timeout=self._registration.verify_timeout_seconds,
            connect=min(
                self._registration.connect_timeout_seconds,
                self._registration.verify_timeout_seconds,
            ),
            read=self._registration.verify_timeout_seconds,
            write=self._registration.verify_timeout_seconds,
            pool=self._registration.connect_timeout_seconds,
        )
        try:
            response = self._client.get(
                url,
                params={"workerid": worker_id, "count": 0, "timeout": 0},
                headers={"apikey": api_key},
                timeout=timeout,
            )
        except httpx.ProxyError as exc:
            raise ProxyError(
                "New API key verification failed through the configured proxy"
            ) from exc
        except httpx.TimeoutException as exc:
            raise NetworkError(
                "New API key verification timed out; the current credential record was kept",
                retryable=False,
            ) from exc
        except httpx.ConnectError as exc:
            if _tls_failure(exc):
                raise TlsError(
                    "TLS certificate verification failed for the credential verification endpoint; "
                    "check the approved CA bundle",
                ) from exc
            if _proxy_in_use(self._conductor, url):
                raise ProxyError(
                    "New API key verification failed through the configured proxy"
                ) from exc
            raise NetworkError(
                "Unable to connect for new API key verification; the current credential "
                "record was kept",
                retryable=False,
            ) from exc
        except httpx.HTTPError as exc:
            raise NetworkError(
                "New API key verification transport failed; the current credential was kept",
                retryable=False,
            ) from exc
        if response.status_code == 200:
            try:
                payload = response.json()
            except ValueError as exc:
                raise NetworkError(
                    "New API key verification returned an unreadable response; "
                    "the current credential was kept",
                    retryable=False,
                ) from exc
            if payload == []:
                return
            raise NetworkError(
                "New API key verification returned unexpected tasks; "
                "the current credential was kept",
                retryable=False,
            )
        if response.status_code == 401:
            raise AuthenticationError(
                "The new API key was rejected during verification (HTTP 401); "
                "the current credential record was kept."
            )
        if response.status_code == 403:
            message = (
                "The new API key was denied during verification (HTTP 403); "
                "the current credential record was kept."
            )
            code, _, _ = self._error_info(response)
            if code == "TASK_TYPE_NOT_ALLOWED":
                raise VerificationTaskTypeNotAllowed(message, task_type=resolved_task_type)
            raise AuthorizationError(message)
        self._raise_http_error(response, operation="New API key verification")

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
                "the local credential was kept. The server may already have revoked this "
                "worker: rerun 'comex-worker unregister' (HTTP 401/403 WORKER_NOT_ACTIVE is "
                "treated as already unregistered) or inspect Worker Management.",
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
