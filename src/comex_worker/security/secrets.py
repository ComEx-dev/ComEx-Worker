from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from comex_worker.core.errors import ConfigError
from comex_worker.core.redaction import GLOBAL_REDACTOR, Redactor

SUPPORTED_SECRET_SCHEMES = ("env", "file", "systemd", "dpapi", "wm")
_MANAGED_SECRET_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")


def validate_secret_ref(ref: str) -> bool:
    if ":" not in ref:
        return False
    scheme, target = ref.split(":", 1)
    if scheme == "wm":
        return bool(_MANAGED_SECRET_RE.fullmatch(target))
    return scheme in SUPPORTED_SECRET_SCHEMES and bool(target.strip())


class SecretResolver:
    """Extensible secret lookup driven by explicit ``scheme:target`` references.

    Supported schemes:
    - ``env:NAME``: environment variable (default for services/Docker)
    - ``file:/absolute/path``: secret file, trailing newline stripped
    - ``systemd:NAME``: systemd ``LoadCredential`` file under ``$CREDENTIALS_DIRECTORY``
    - ``dpapi:/absolute/path``: DPAPI machine-scope protected blob (Windows)
    """

    def __init__(
        self,
        *,
        environ: dict[str, str] | None = None,
        redactor: Redactor | None = None,
    ) -> None:
        self._environ = environ if environ is not None else dict(os.environ)
        self._redactor = redactor or GLOBAL_REDACTOR
        self._management: Any | None = None
        self._management_identity: tuple[Any, str] | None = None

    def enable_worker_management(
        self, config: Any, worker_id: str, *, provider: Any | None = None
    ) -> None:
        if provider is not None:
            self._management = provider
            return
        self._management_identity = (config, worker_id)

    def resolve(self, ref: str, *, label: str = "secret") -> str:
        if ":" not in ref:
            raise ConfigError(f"{label}: invalid secret reference (expected scheme:target)")
        scheme, target = ref.split(":", 1)
        target = target.strip()
        if not target:
            raise ConfigError(f"{label}: empty secret reference target")
        if scheme == "env":
            return self._resolve_env(target, label)
        if scheme == "file":
            return self._resolve_file(target, label)
        if scheme == "systemd":
            return self._resolve_systemd(target, label)
        if scheme == "dpapi":
            return self._resolve_dpapi(target, label)
        if scheme == "wm":
            if self._management is None and self._management_identity is not None:
                from comex_worker.security.worker_management import WorkerManagementSecretProvider

                config, worker_id = self._management_identity
                self._management = WorkerManagementSecretProvider(
                    config, worker_id, redactor=self._redactor
                )
            if self._management is None:
                raise ConfigError(
                    f"{label}: managed secret references require an enrolled worker identity"
                )
            return self._remember(self._management.resolve(target, label=label))
        raise ConfigError(f"{label}: unsupported secret reference scheme {scheme!r}")

    def resolve_optional(self, ref: str | None, *, label: str = "secret") -> str | None:
        if ref is None:
            return None
        return self.resolve(ref, label=label)

    def _remember(self, value: str) -> str:
        self._redactor.register_secret(value)
        return value

    def _resolve_env(self, name: str, label: str) -> str:
        value = self._environ.get(name)
        if value is None or value == "":
            raise ConfigError(f"{label}: environment variable {name} is not set")
        return self._remember(value)

    def _read_file(self, path: str, label: str) -> bytes:
        secret_path = Path(path)
        if not secret_path.is_absolute():
            raise ConfigError(f"{label}: secret file path must be absolute")
        try:
            return secret_path.read_bytes()
        except OSError as exc:
            raise ConfigError(f"{label}: secret file is not readable") from exc

    def _decode(self, data: bytes, label: str) -> str:
        try:
            value = data.decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError as exc:
            raise ConfigError(f"{label}: secret is not valid UTF-8") from exc
        if not value:
            raise ConfigError(f"{label}: secret is empty")
        return self._remember(value)

    def _resolve_file(self, path: str, label: str) -> str:
        return self._decode(self._read_file(path, label), label)

    def _resolve_systemd(self, name: str, label: str) -> str:
        directory = self._environ.get("CREDENTIALS_DIRECTORY")
        if not directory:
            raise ConfigError(f"{label}: CREDENTIALS_DIRECTORY is not set")
        if "/" in name or "\\" in name or name in {".", ".."}:
            raise ConfigError(f"{label}: invalid systemd credential name")
        path = Path(directory) / name
        return self._resolve_file(str(path), label)

    def _resolve_dpapi(self, path: str, label: str) -> str:
        if os.name != "nt":
            raise ConfigError(f"{label}: DPAPI secrets are only available on Windows")
        raw = self._read_file(path, label)
        try:
            import win32crypt

            _, plaintext = win32crypt.CryptUnprotectData(raw, None, None, None, 0)
        except Exception as exc:
            raise ConfigError(f"{label}: DPAPI decryption failed") from exc
        return self._decode(plaintext, label)
