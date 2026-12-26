from __future__ import annotations

import json
import os
import stat
import uuid
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from comex_worker.core.errors import ConfigError
from comex_worker.core.redaction import GLOBAL_REDACTOR

API_KEY_PATTERN = r"^cw_[A-Za-z0-9_-]{43}$"


class PreviousCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(pattern=API_KEY_PATTERN)
    credential_version: int = Field(ge=1)
    overlap_until: str | None = None


class WorkerCredential(BaseModel):
    """W-03 credential record. Never rendered or serialized into logs."""

    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    worker_id: str
    server_url: str
    heartbeat_url: str | None = None
    registration_url: str | None = None
    consumer_name: str | None = None
    credential_version: int = Field(default=1, ge=1)
    api_key: str = Field(pattern=API_KEY_PATTERN, repr=False)
    fingerprint: str | None = None
    contract_version: str | None = None
    installed_at: str | None = None
    rotated_at: str | None = None
    previous: PreviousCredential | None = None

    def __repr__(self) -> str:
        return (
            f"WorkerCredential(worker_id={self.worker_id!r}, "
            f"credential_version={self.credential_version}, server_url={self.server_url!r})"
        )

    __str__ = __repr__

    @field_validator("worker_id")
    @classmethod
    def validate_worker_id(cls, value: str) -> str:
        try:
            parsed = uuid.UUID(value)
        except ValueError as exc:
            raise ValueError("credential worker_id must be a UUID") from exc
        if str(parsed) != value.lower():
            raise ValueError("credential worker_id must be a UUID")
        return value.lower()

    @field_validator("server_url")
    @classmethod
    def validate_server_url(cls, value: str) -> str:
        cleaned = value.strip().rstrip("/")
        if not cleaned.startswith("https://"):
            raise ValueError("credential server_url must use https")
        return cleaned


def default_credential_path(environ: dict[str, str] | None = None) -> Path:
    env = environ if environ is not None else dict(os.environ)
    override = env.get("COMEX_WORKER_CREDENTIAL_PATH")
    if override:
        return Path(override)
    if os.name == "nt":
        program_data = env.get("ProgramData", r"C:\ProgramData")
        return (
            Path(program_data)
            / "ComEx"
            / "Worker"
            / "instances"
            / "default"
            / "credentials"
            / "credential.json.dpapi"
        )
    return Path("/var/lib/comex-worker/default/credentials/credential.json")


def _read_credential_bytes(path: Path, label: str, *, dpapi: bool) -> bytes:
    if path.is_symlink():
        raise ConfigError(f"{label}: credential store must not be a symlink")
    try:
        info = path.stat()
    except OSError as exc:
        raise ConfigError(f"{label}: credential store is not readable") from exc
    if not stat.S_ISREG(info.st_mode):
        raise ConfigError(f"{label}: credential store must be a regular file")
    if os.name != "nt":
        if stat.S_IMODE(info.st_mode) & 0o077:
            raise ConfigError(f"{label}: credential store permissions must be 0600")
        if info.st_uid != os.geteuid():
            raise ConfigError(f"{label}: credential store is owned by another account")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"{label}: credential store is not readable") from exc
    if not dpapi:
        return raw
    if os.name != "nt":
        raise ConfigError(f"{label}: DPAPI credentials are only available on Windows")
    try:
        import win32crypt

        _, plaintext = win32crypt.CryptUnprotectData(raw, None, None, None, 0)
        return bytes(plaintext)
    except Exception as exc:
        raise ConfigError(f"{label}: DPAPI credential decryption failed") from exc


def _credential_path(ref: str, environ: dict[str, str], label: str) -> tuple[Path, bool]:
    if ":" not in ref:
        raise ConfigError(f"{label}: invalid credential reference")
    scheme, target = ref.split(":", 1)
    if scheme == "credential":
        if target != "default":
            raise ConfigError(f"{label}: unsupported credential reference")
        path = default_credential_path(environ)
        if path.is_absolute():
            return path, path.suffix == ".dpapi" or os.name == "nt"
        raise ConfigError(f"{label}: credential path must be absolute")
    if scheme == "file":
        path = Path(target)
        if not path.is_absolute():
            raise ConfigError(f"{label}: credential file path must be absolute")
        return path, False
    if scheme == "systemd":
        directory = environ.get("CREDENTIALS_DIRECTORY")
        if not directory:
            raise ConfigError(f"{label}: CREDENTIALS_DIRECTORY is not set")
        if "/" in target or "\\" in target or target in {".", ".."}:
            raise ConfigError(f"{label}: invalid systemd credential name")
        return Path(directory) / target, False
    if scheme == "dpapi":
        path = Path(target)
        if not path.is_absolute():
            raise ConfigError(f"{label}: credential DPAPI path must be absolute")
        return path, True
    raise ConfigError(f"{label}: unsupported credential reference scheme")


def load_worker_credential(
    ref: str,
    *,
    environ: dict[str, str] | None = None,
    expected_worker_id: str | None = None,
    label: str = "conductor.credential_ref",
) -> WorkerCredential:
    env = environ if environ is not None else dict(os.environ)
    path, dpapi = _credential_path(ref, env, label)
    raw = _read_credential_bytes(path, label, dpapi=dpapi)
    try:
        data: Any = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ConfigError(f"{label}: credential record is not valid JSON") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{label}: credential record must be a JSON object")
    try:
        credential = WorkerCredential.model_validate(data)
    except ValidationError as exc:
        fields = sorted({str(error["loc"][0]) for error in exc.errors() if error.get("loc")})
        raise ConfigError(
            f"{label}: credential record is invalid ({', '.join(fields) or 'schema'})"
        ) from exc
    if expected_worker_id is not None and credential.worker_id != expected_worker_id.lower():
        raise ConfigError(f"{label}: credential worker_id does not match registration.worker_id")
    GLOBAL_REDACTOR.register_secret(credential.api_key)
    if credential.previous is not None:
        GLOBAL_REDACTOR.register_secret(credential.previous.api_key)
    return credential
