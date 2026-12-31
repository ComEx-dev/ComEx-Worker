from __future__ import annotations

import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from comex_worker.core.config import AppConfig
from comex_worker.core.errors import ConfigError
from comex_worker.core.redaction import GLOBAL_REDACTOR
from comex_worker.registration.models import DEVICE_CREDENTIAL_PATTERN

MAX_EXCHANGE_ATTEMPTS = 3
_MAX_PENDING_BYTES = 64 * 1024

RegistrationState = Literal["pending", "validating", "failed", "installed"]


class PendingRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal[1] = 1
    enrollment_id: str
    device_secret: str = Field(repr=False)
    user_code: str
    verification_uri: str
    expires_at: str
    interval_seconds: float = Field(ge=0)
    worker_name: str
    hostname: str
    requested_task_types: list[str] = Field(min_length=1)
    worker_config_id: str | None = None
    route_worker_id: str
    state: RegistrationState = "pending"
    exchange_attempts: int = Field(default=0, ge=0, le=MAX_EXCHANGE_ATTEMPTS)
    diagnostic_ref: str | None = None

    @field_validator("device_secret")
    @classmethod
    def validate_device_secret(cls, value: str) -> str:
        import re

        if value and re.fullmatch(DEVICE_CREDENTIAL_PATTERN, value) is None:
            raise ValueError("device_secret is invalid")
        return value


class PendingStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    @classmethod
    def default(cls, config: AppConfig) -> PendingStore:
        return cls(config.host.state_dir / "registration-pending.json")

    def read(self) -> PendingRegistration | None:
        if not self.path.exists():
            return None
        if self.path.is_symlink():
            raise ConfigError("Pending registration record is a symlink; refusing to load")
        info = self.path.stat()
        if os.name != "nt":
            mode = stat.S_IMODE(info.st_mode)
            if mode != 0o600:
                raise ConfigError(
                    f"Pending registration record permissions are {oct(mode)}; expected 0o600"
                )
            if info.st_uid != os.geteuid():
                raise ConfigError("Pending registration record is owned by a different OS user")
        if info.st_size > _MAX_PENDING_BYTES:
            raise ConfigError("Pending registration record exceeds the maximum size")
        try:
            pending = PendingRegistration.model_validate(
                json.loads(self.path.read_text(encoding="utf-8"))
            )
        except Exception as exc:
            raise ConfigError(
                "Pending registration record is invalid; start a new enrollment"
            ) from exc
        if pending.device_secret:
            GLOBAL_REDACTOR.register_secret(pending.device_secret)
        return pending

    def write(self, pending: PendingRegistration) -> None:
        if pending.device_secret:
            GLOBAL_REDACTOR.register_secret(pending.device_secret)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=f"{self.path.name}.", suffix=".tmp"
        )
        temporary = Path(temp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(pending.model_dump_json(exclude_none=True))
            if os.name != "nt":
                os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)
