from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from comex_worker.core.config import AppConfig
from comex_worker.core.constants import (
    CANONICAL_HEARTBEAT_URL,
    CANONICAL_REGISTRATION_URL,
    CANONICAL_SERVER_URL,
    CONTRACT_VERSION,
)
from comex_worker.core.errors import ConfigError, StorageError
from comex_worker.core.redaction import GLOBAL_REDACTOR
from comex_worker.core.versioning import contract_compatibility
from comex_worker.security.credentials import default_credential_path, validate_worker_slot

API_KEY_PATTERN = r"^cw_[A-Za-z0-9_-]{43}$"
FINGERPRINT_PATTERN = r"^sha256:[0-9a-f]{64}$"
_MAX_CREDENTIAL_BYTES = 64 * 1024


def _validate_timestamp(value: str | None, label: str) -> str | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone")
    return value


def fingerprint_for(api_key: str) -> str:
    return "sha256:" + hashlib.sha256(api_key.encode("utf-8")).hexdigest()


class PreviousCredential(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_key: str = Field(repr=False, pattern=API_KEY_PATTERN)
    credential_version: int = Field(ge=1)
    fingerprint: str = Field(pattern=FINGERPRINT_PATTERN)
    valid_until: str

    @field_validator("valid_until")
    @classmethod
    def validate_valid_until(cls, value: str) -> str:
        checked = _validate_timestamp(value, "previous.valid_until")
        assert checked is not None
        return checked

    @model_validator(mode="after")
    def validate_fingerprint(self) -> PreviousCredential:
        if self.fingerprint != fingerprint_for(self.api_key):
            raise ValueError("previous.fingerprint does not match the previous api_key")
        return self


class CredentialRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    worker_id: str
    server_url: str = CANONICAL_SERVER_URL
    heartbeat_url: str = CANONICAL_HEARTBEAT_URL
    registration_url: str = CANONICAL_REGISTRATION_URL
    consumer_name: str
    credential_version: int = Field(ge=1)
    api_key: str = Field(repr=False, pattern=API_KEY_PATTERN)
    fingerprint: str = Field(pattern=FINGERPRINT_PATTERN)
    contract_version: str = CONTRACT_VERSION
    installed_at: str
    rotated_at: str | None = None
    previous: PreviousCredential | None = None

    @field_validator("worker_id")
    @classmethod
    def validate_worker_id(cls, value: str) -> str:
        import uuid

        try:
            parsed = uuid.UUID(value)
        except ValueError as exc:
            raise ValueError("credential worker_id must be a UUID") from exc
        if str(parsed) != value:
            raise ValueError("credential worker_id must be a lowercase UUID")
        return value

    @field_validator("server_url")
    @classmethod
    def validate_server_url(cls, value: str) -> str:
        if value != CANONICAL_SERVER_URL:
            raise ValueError("credential server_url must equal the fixed worker endpoint")
        return value

    @field_validator("heartbeat_url")
    @classmethod
    def validate_heartbeat_url(cls, value: str) -> str:
        if value != CANONICAL_HEARTBEAT_URL:
            raise ValueError("credential heartbeat_url must equal the fixed worker endpoint")
        return value

    @field_validator("registration_url")
    @classmethod
    def validate_registration_url(cls, value: str) -> str:
        if value != CANONICAL_REGISTRATION_URL:
            raise ValueError("credential registration_url must equal the fixed worker endpoint")
        return value

    @field_validator("contract_version")
    @classmethod
    def validate_contract_version(cls, value: str) -> str:
        if contract_compatibility(value, CONTRACT_VERSION) == "refuse":
            raise ValueError(
                f"credential contract_version is not compatible with {CONTRACT_VERSION}"
            )
        return value

    @field_validator("installed_at")
    @classmethod
    def validate_installed_at(cls, value: str) -> str:
        checked = _validate_timestamp(value, "installed_at")
        assert checked is not None
        return checked

    @field_validator("rotated_at")
    @classmethod
    def validate_rotated_at(cls, value: str | None) -> str | None:
        return _validate_timestamp(value, "rotated_at")

    @model_validator(mode="after")
    def validate_record(self) -> CredentialRecord:
        if self.fingerprint != fingerprint_for(self.api_key):
            raise ValueError("credential fingerprint does not match the api_key")
        expected_consumer = f"worker-{self.worker_id}-v{self.credential_version}"
        if self.consumer_name != expected_consumer:
            raise ValueError("credential consumer_name does not match worker_id/version")
        if (
            self.previous is not None
            and self.previous.credential_version >= self.credential_version
        ):
            raise ValueError("previous credential_version must be lower than the active version")
        return self

    def metadata(self, *, store_type: str, store_path: Path) -> dict[str, object]:
        return {
            "present": True,
            "worker_id": self.worker_id,
            "credential_version": self.credential_version,
            "fingerprint": self.fingerprint,
            "consumer_name": self.consumer_name,
            "contract_version": self.contract_version,
            "server_url": self.server_url,
            "heartbeat_url": self.heartbeat_url,
            "registration_url": self.registration_url,
            "installed_at": self.installed_at,
            "rotated_at": self.rotated_at,
            "rotation_pending": self.previous is not None,
            "previous_credential_version": (
                self.previous.credential_version if self.previous is not None else None
            ),
            "previous_fingerprint": (
                self.previous.fingerprint if self.previous is not None else None
            ),
            "previous_valid_until": (
                self.previous.valid_until if self.previous is not None else None
            ),
            "store_type": store_type,
            "store_path": str(store_path),
        }


def empty_metadata(*, store_type: str, store_path: Path) -> dict[str, object]:
    return {
        "present": False,
        "worker_id": None,
        "credential_version": None,
        "fingerprint": None,
        "consumer_name": None,
        "contract_version": None,
        "server_url": None,
        "heartbeat_url": None,
        "registration_url": None,
        "installed_at": None,
        "rotated_at": None,
        "rotation_pending": False,
        "previous_credential_version": None,
        "previous_fingerprint": None,
        "previous_valid_until": None,
        "store_type": store_type,
        "store_path": str(store_path),
    }


def _dpapi_protect(raw: bytes) -> bytes:
    if os.name != "nt":
        raise ConfigError("DPAPI credential storage is only available on Windows")
    try:
        import win32crypt

        protected = win32crypt.CryptProtectData(raw, None, None, None, None, 0)
    except Exception as exc:
        raise ConfigError("DPAPI credential protection failed") from exc
    if not isinstance(protected, (bytes, bytearray)):
        raise ConfigError("DPAPI credential protection returned invalid data")
    return bytes(protected)


def _dpapi_unprotect(raw: bytes) -> bytes:
    if os.name != "nt":
        raise ConfigError("DPAPI credential storage is only available on Windows")
    try:
        import win32crypt

        _description, plaintext = win32crypt.CryptUnprotectData(raw, None, None, None, 0)
    except Exception as exc:
        raise ConfigError("DPAPI credential decryption failed; re-enroll this worker") from exc
    return bytes(plaintext)


def dpapi_roundtrip_probe() -> bool:
    marker = b"comex-worker-dpapi-probe"
    protected = _dpapi_protect(marker)
    return _dpapi_unprotect(protected) == marker


class CredentialStore:
    def __init__(
        self,
        path: Path,
        *,
        dpapi: bool = False,
        read_only: bool = False,
        store_type: str | None = None,
    ) -> None:
        self.path = path
        self._dpapi = dpapi
        self._read_only = read_only
        self._store_type = store_type or ("dpapi" if dpapi else "file")

    @classmethod
    def default(cls, config: AppConfig, *, worker_id: str | None = None) -> CredentialStore:
        return cls.from_ref(
            config.conductor.credential_ref,
            instance_id=config.host.instance_id,
            worker_id=worker_id,
        )

    @classmethod
    def installed_routes(cls, config: AppConfig) -> list[str]:
        worker_store = cls.default(
            config, worker_id=config.workers[0].id if config.workers else "worker"
        )
        if worker_store.store_type == "systemd":
            return [worker.id for worker in config.workers]
        root = worker_store.path.parent.parent
        if not root.is_dir():
            return []
        routes: list[str] = []
        for entry in root.iterdir():
            if entry.is_symlink() or not entry.is_dir():
                continue
            try:
                validate_worker_slot(entry.name)
            except ConfigError:
                continue
            if (entry / worker_store.path.name).is_file():
                routes.append(entry.name)
        return sorted(routes)

    @classmethod
    def from_ref(
        cls, ref: str, *, instance_id: str = "default", worker_id: str | None = None
    ) -> CredentialStore:
        if ":" not in ref:
            raise ConfigError("conductor.credential_ref is invalid")
        scheme, target = ref.split(":", 1)
        if worker_id is not None:
            validate_worker_slot(worker_id)
        if scheme == "credential" and target == "default":
            path = default_credential_path(instance_id=instance_id, worker_id=worker_id)
            if not path.is_absolute():
                raise ConfigError("COMEX_WORKER_CREDENTIAL_PATH must be an absolute path")
            dpapi = path.name.endswith(".dpapi") or os.name == "nt"
            return cls(path, dpapi=dpapi, store_type="dpapi" if dpapi else "file")
        if scheme == "file":
            path = Path(target)
            if not path.is_absolute():
                raise ConfigError("conductor.credential_ref file path must be absolute")
            if worker_id is not None:
                path = path.parent / "workers" / worker_id / path.name
            return cls(path, store_type="file")
        if scheme == "dpapi":
            path = Path(target)
            if not path.is_absolute():
                raise ConfigError("conductor.credential_ref dpapi path must be absolute")
            if worker_id is not None:
                path = path.parent / "workers" / worker_id / path.name
            return cls(path, dpapi=True, store_type="dpapi")
        if scheme == "systemd":
            directory = os.environ.get("CREDENTIALS_DIRECTORY")
            if not directory:
                raise ConfigError(
                    "CREDENTIALS_DIRECTORY is not set for the systemd credential store"
                )
            name = target if worker_id is None else f"{target}-{worker_id}"
            return cls(Path(directory) / name, read_only=True, store_type="systemd")
        raise ConfigError("Unsupported conductor.credential_ref scheme")

    @property
    def store_type(self) -> str:
        return self._store_type

    @property
    def protected(self) -> bool:
        return self._dpapi

    @property
    def read_only(self) -> bool:
        return self._read_only

    def read(self) -> CredentialRecord | None:
        if not self.path.exists():
            return None
        if self.path.is_symlink():
            raise ConfigError("Credential record is a symlink; refusing to load")
        try:
            info = self.path.stat()
        except OSError as exc:
            raise ConfigError("Credential record is not readable") from exc
        if os.name != "nt" and self._store_type != "systemd":
            mode = stat.S_IMODE(info.st_mode)
            if mode != 0o600:
                raise ConfigError(f"Credential record permissions are {oct(mode)}; expected 0o600")
            if info.st_uid != os.geteuid():
                raise ConfigError("Credential record is owned by a different OS user")
        if info.st_size > _MAX_CREDENTIAL_BYTES:
            raise ConfigError("Credential record exceeds the maximum size")
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            raise ConfigError("Credential record is not readable") from exc
        plaintext = _dpapi_unprotect(raw) if self.protected else raw
        if len(plaintext) > _MAX_CREDENTIAL_BYTES:
            raise ConfigError("Credential record exceeds the maximum size")
        try:
            payload = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ConfigError("Credential record is corrupt; re-enroll this worker") from exc
        try:
            record = CredentialRecord.model_validate(payload)
        except Exception as exc:
            raise ConfigError("Credential record is invalid; re-enroll this worker") from exc
        GLOBAL_REDACTOR.register_secret(record.api_key)
        if record.previous is not None:
            GLOBAL_REDACTOR.register_secret(record.previous.api_key)
        return record

    def write(self, record: CredentialRecord) -> None:
        if self._read_only:
            raise ConfigError(
                "The configured systemd credential store is read-only; "
                "replace the credential file and restart the service instead"
            )
        data = json.dumps(record.model_dump(mode="json"), indent=2, sort_keys=True) + "\n"
        raw = data.encode("utf-8")
        payload = _dpapi_protect(raw) if self.protected else raw
        parent = self.path.parent
        temporary: Path | None = None
        try:
            parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            if parent.is_symlink():
                raise ConfigError("Credential directory is a symlink; refusing to write")
            if self.path.is_symlink():
                raise ConfigError("Credential record is a symlink; refusing to write")
            if os.name != "nt":
                os.chmod(parent, 0o700)
            fd, temp_name = tempfile.mkstemp(prefix=".credential-", suffix=".tmp", dir=str(parent))
            temporary = Path(temp_name)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            if os.name != "nt":
                os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            temporary = None
            if os.name != "nt":
                self._fsync_directory(parent)
        except ConfigError:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            raise
        except OSError as exc:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            raise StorageError("Unable to write the credential record") from exc

    def wipe(self) -> None:
        parent = self.path.parent
        try:
            self.path.unlink(missing_ok=True)
            if parent.is_dir():
                for leftover in parent.glob(".credential-*.tmp"):
                    leftover.unlink(missing_ok=True)
                if os.name != "nt":
                    self._fsync_directory(parent)
        except OSError as exc:
            raise StorageError("Unable to wipe the local credential record") from exc

    def metadata(self) -> dict[str, object]:
        record = self.read()
        if record is None:
            return empty_metadata(store_type=self.store_type, store_path=self.path)
        return record.metadata(store_type=self.store_type, store_path=self.path)

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
