from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class ErrorCode(StrEnum):
    VALIDATION = "E_VALIDATION"
    CONFIG = "E_CONFIG"
    AUTH = "E_AUTH"
    AUTHORIZATION = "E_AUTHORIZATION"
    NOT_FOUND = "E_NOT_FOUND"
    CONFLICT = "E_CONFLICT"
    SQL_POLICY = "E_SQL_POLICY"
    DB_CONNECTION = "E_DB_CONNECTION"
    SQL_EXECUTION = "E_SQL_EXECUTION"
    QUERY_TIMEOUT = "E_QUERY_TIMEOUT"
    RESOURCE_LIMIT = "E_RESOURCE_LIMIT"
    NETWORK = "E_NETWORK"
    PROXY = "E_PROXY"
    TLS = "E_TLS"
    STORAGE = "E_STORAGE"
    DATA_PROCESSING = "E_DATA_PROCESSING"
    WORKER_RUNTIME = "E_WORKER_RUNTIME"
    CANCELLED = "E_CANCELLED"
    INTERNAL = "E_INTERNAL"


EXIT_CODES: dict[ErrorCode, int] = {
    ErrorCode.INTERNAL: 1,
    ErrorCode.CONFIG: 2,
    ErrorCode.VALIDATION: 2,
    ErrorCode.SQL_POLICY: 3,
    ErrorCode.AUTHORIZATION: 3,
    ErrorCode.NOT_FOUND: 4,
    ErrorCode.CONFLICT: 5,
    ErrorCode.WORKER_RUNTIME: 5,
    ErrorCode.AUTH: 6,
    ErrorCode.TLS: 6,
    ErrorCode.PROXY: 7,
    ErrorCode.NETWORK: 7,
    ErrorCode.DB_CONNECTION: 7,
    ErrorCode.QUERY_TIMEOUT: 7,
    ErrorCode.RESOURCE_LIMIT: 7,
    ErrorCode.CANCELLED: 8,
    ErrorCode.SQL_EXECUTION: 1,
    ErrorCode.STORAGE: 1,
    ErrorCode.DATA_PROCESSING: 1,
}


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def new_diagnostic_ref() -> str:
    return uuid.uuid4().hex[:12]


@dataclass(slots=True)
class ErrorInfo:
    code: ErrorCode
    message: str
    retryable: bool
    request_id: str | None
    correlation_id: str | None
    worker_id: str | None
    timestamp: str
    diagnostic_ref: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code.value,
            "message": self.message,
            "retryable": self.retryable,
            "request_id": self.request_id,
            "correlation_id": self.correlation_id,
            "worker_id": self.worker_id,
            "timestamp": self.timestamp,
            "diagnostic_ref": self.diagnostic_ref,
        }


class ComexError(Exception):
    """Base error. Messages are safe for logs, task results and CLI output."""

    code: ErrorCode = ErrorCode.INTERNAL
    default_retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: ErrorCode | None = None,
        retryable: bool | None = None,
        request_id: str | None = None,
        correlation_id: str | None = None,
        worker_id: str | None = None,
        diagnostic_ref: str | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code or type(self).code
        self.retryable = self.default_retryable if retryable is None else retryable
        self.request_id = request_id
        self.correlation_id = correlation_id
        self.worker_id = worker_id
        self.diagnostic_ref = diagnostic_ref or new_diagnostic_ref()
        self.timestamp = _utc_now_iso()

    @property
    def exit_code(self) -> int:
        return EXIT_CODES.get(self.code, 1)

    def to_dict(self) -> dict[str, Any]:
        return ErrorInfo(
            code=self.code,
            message=self.message,
            retryable=self.retryable,
            request_id=self.request_id,
            correlation_id=self.correlation_id,
            worker_id=self.worker_id,
            timestamp=self.timestamp,
            diagnostic_ref=self.diagnostic_ref,
        ).to_dict()

    def with_context(
        self,
        *,
        request_id: str | None = None,
        correlation_id: str | None = None,
        worker_id: str | None = None,
    ) -> ComexError:
        if request_id is not None:
            self.request_id = request_id
        if correlation_id is not None:
            self.correlation_id = correlation_id
        if worker_id is not None:
            self.worker_id = worker_id
        return self


class RequestValidationError(ComexError):
    code = ErrorCode.VALIDATION


class ConfigError(ComexError):
    code = ErrorCode.CONFIG


class WorkerVersionError(ConfigError):
    """Platform rejected this worker build (HTTP 426 WORKER_VERSION_UNSUPPORTED)."""


class AuthenticationError(ComexError):
    code = ErrorCode.AUTH


class AuthorizationError(ComexError):
    code = ErrorCode.AUTHORIZATION


class NotFoundError(ComexError):
    code = ErrorCode.NOT_FOUND


class ConflictError(ComexError):
    code = ErrorCode.CONFLICT


class SqlPolicyError(ComexError):
    code = ErrorCode.SQL_POLICY


class DatabaseConnectionError(ComexError):
    code = ErrorCode.DB_CONNECTION
    default_retryable = True


class SqlExecutionError(ComexError):
    code = ErrorCode.SQL_EXECUTION


class QueryTimeoutError(ComexError):
    code = ErrorCode.QUERY_TIMEOUT
    default_retryable = True


class ResourceLimitError(ComexError):
    code = ErrorCode.RESOURCE_LIMIT


class NetworkError(ComexError):
    code = ErrorCode.NETWORK
    default_retryable = True


class ProxyError(ComexError):
    code = ErrorCode.PROXY
    default_retryable = True


class TlsError(ComexError):
    code = ErrorCode.TLS


class StorageError(ComexError):
    code = ErrorCode.STORAGE
    default_retryable = True


class DataProcessingError(ComexError):
    code = ErrorCode.DATA_PROCESSING


class WorkerRuntimeError(ComexError):
    code = ErrorCode.WORKER_RUNTIME


class AppCancelledError(ComexError):
    code = ErrorCode.CANCELLED


class InternalError(ComexError):
    code = ErrorCode.INTERNAL


def internal_error(message: str = "Unexpected internal error") -> ComexError:
    return ComexError(message, code=ErrorCode.INTERNAL, retryable=False)


def error_from_code(
    code: str,
    message: str,
    *,
    retryable: bool = False,
    diagnostic_ref: str | None = None,
) -> ComexError:
    try:
        parsed = ErrorCode(code)
    except ValueError:
        parsed = ErrorCode.INTERNAL
    return ComexError(
        message,
        code=parsed,
        retryable=retryable,
        diagnostic_ref=diagnostic_ref,
    )
