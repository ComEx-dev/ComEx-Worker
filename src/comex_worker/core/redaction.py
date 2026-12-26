from __future__ import annotations

import re
import threading
from collections.abc import Mapping
from typing import Any

REDACTED = "[REDACTED]"

_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "pwd",
    "secret",
    "token",
    "authorization",
    "api_key",
    "apikey",
    "access_key",
    "private_key",
    "credential",
    "connection_string",
    "conn_str",
    "connectionstring",
    "dsn",
    "cookie",
)

_SENSITIVE_EXACT_KEYS = frozenset({"sql", "parameters", "params", "payload", "body"})

_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{8,}"),
        "Basic [REDACTED]",
    ),
    (
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
        "Bearer [REDACTED]",
    ),
    (
        re.compile(
            r"(?i)\b(DRIVER|SERVER|DATA SOURCE|DATABASE|INITIAL CATALOG|UID|USER ID|PWD|PASSWORD|"
            r"TRUSTED_CONNECTION|ENCRYPT|TRUSTSERVERCERTIFICATE|APP)\s*=\s*[^;\n]+"
        ),
        "[REDACTED_CONNECTION_STRING]",
    ),
    (
        re.compile(
            r"(?i)\b(password|passwd|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|authorization|"
            r"x-enrollment-secret)"
            r"(\s*[:=]\s*)([^\s,;]+)"
        ),
        r"\1\2[REDACTED]",
    ),
    (
        re.compile(r"\b(?:cw|es)_[A-Za-z0-9_-]{43}\b"),
        REDACTED,
    ),
    (
        re.compile(r"(?i)([a-z][a-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@"),
        r"\1[REDACTED]@",
    ),
    (
        re.compile(r"(?i)([?&](?:password|passwd|pwd|token|secret|key|sig|signature)=)[^&\s]+"),
        r"\1[REDACTED]",
    ),
)


def is_sensitive_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _SENSITIVE_EXACT_KEYS:
        return True
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)


class Redactor:
    """Removes known secret values and common credential patterns from text."""

    def __init__(self) -> None:
        self._secrets: set[str] = set()
        self._lock = threading.Lock()

    def register_secret(self, value: str) -> None:
        if not value:
            return
        with self._lock:
            self._secrets.add(value)

    def redact_text(self, text: str) -> str:
        redacted = text
        with self._lock:
            secrets = sorted(self._secrets, key=len, reverse=True)
        for secret in secrets:
            if secret and secret in redacted:
                redacted = redacted.replace(secret, REDACTED)
        for pattern, replacement in _TEXT_PATTERNS:
            redacted = pattern.sub(replacement, redacted)
        return redacted

    def redact_value(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact_text(value)
        if isinstance(value, Mapping):
            redacted: dict[str, Any] = {}
            for key, item in value.items():
                key_str = str(key)
                if is_sensitive_key(key_str):
                    redacted[key_str] = REDACTED
                else:
                    redacted[key_str] = self.redact_value(item)
            return redacted
        if isinstance(value, (list, tuple)):
            return [self.redact_value(item) for item in value]
        if isinstance(value, (set, frozenset)):
            return [self.redact_value(item) for item in value]
        return value


GLOBAL_REDACTOR = Redactor()


def redact_text(text: str) -> str:
    return GLOBAL_REDACTOR.redact_text(text)


def redact_value(value: Any) -> Any:
    return GLOBAL_REDACTOR.redact_value(value)


def redact_for_log(redactor: Redactor | None = None) -> Any:
    """Return a structlog processor that redacts event dictionaries."""

    def processor(logger: Any, method_name: str, event_dict: dict[str, Any]) -> dict[str, Any]:
        del logger, method_name
        active = redactor or GLOBAL_REDACTOR
        return dict(active.redact_value(event_dict))

    return processor
