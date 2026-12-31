from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from comex_worker.core.constants import (
    CANONICAL_HEARTBEAT_URL,
    CANONICAL_REGISTRATION_URL,
    CANONICAL_SERVER_URL,
    CONTRACT_VERSION,
)
from comex_worker.core.versioning import contract_compatibility

UUID_PATTERN = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
API_KEY_PATTERN = r"^cw_[A-Za-z0-9_-]{43}$"
DEVICE_CREDENTIAL_PATTERN = r"^es_[A-Za-z0-9_-]{43}$"
SEMVER_PATTERN = r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$"
TASK_TYPE_PATTERN = r"^[a-z][a-z0-9_.]{0,63}$"
NAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._ -]*$"
HOSTNAME_PATTERN = r"^[A-Za-z0-9._-]+$"
USER_CODE_PATTERN = r"^[0-9A-HJKMNP-TV-Z]{4}-[0-9A-HJKMNP-TV-Z]{4}$"

Platform = Literal["windows", "linux", "darwin", "docker"]
EnrollmentState = Literal[
    "pending",
    "approved",
    "provisioning",
    "ready",
    "consumed",
    "rejected",
    "expired",
    "failed",
    "cancelled",
]


def _canonical_uuid(value: str, label: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be a UUID") from exc
    if str(parsed) != value:
        raise ValueError(f"{label} must be a lowercase UUID")
    return value


class EnrollmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128, pattern=NAME_PATTERN)
    hostname: str = Field(min_length=1, max_length=255, pattern=HOSTNAME_PATTERN)
    platform: Platform
    worker_version: str = Field(max_length=64, pattern=SEMVER_PATTERN)
    requested_task_types: list[str] = Field(min_length=1, max_length=16)

    @field_validator("requested_task_types")
    @classmethod
    def validate_task_types(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("requested_task_types contains duplicates")
        for task_type in value:
            if not _matches(task_type, TASK_TYPE_PATTERN):
                raise ValueError("requested_task_types contains an invalid task type")
        return value


def _matches(value: str, pattern: str) -> bool:
    import re

    return re.fullmatch(pattern, value) is not None


class EnrollmentResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enrollment_id: str = Field(pattern=UUID_PATTERN)
    device_secret: str = Field(repr=False, pattern=DEVICE_CREDENTIAL_PATTERN)
    user_code: str = Field(pattern=USER_CODE_PATTERN)
    verification_uri: str = Field(max_length=2048)
    expires_in: int = Field(ge=1)
    interval: int = Field(ge=0)

    @field_validator("enrollment_id")
    @classmethod
    def validate_enrollment_id(cls, value: str) -> str:
        return _canonical_uuid(value, "enrollment_id")

    @field_validator("verification_uri")
    @classmethod
    def validate_verification_uri(cls, value: str) -> str:
        from urllib.parse import urlsplit

        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("verification_uri must be an http(s) URL")
        if parts.username or parts.password:
            raise ValueError("verification_uri must not contain credentials")
        return value

    @model_validator(mode="after")
    def validate_no_secret_in_uri(self) -> EnrollmentResponse:
        if self.device_secret in self.verification_uri:
            raise ValueError("verification_uri must not contain the device secret")
        return self


class StatusResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enrollment_id: str | None = Field(default=None, pattern=UUID_PATTERN)
    state: EnrollmentState
    user_code: str | None = Field(default=None, pattern=USER_CODE_PATTERN)
    expires_in: int | None = Field(default=None, ge=0)
    interval: int | None = Field(default=None, ge=0)
    rejection_reason: str | None = Field(default=None, max_length=1024)
    error_code: str | None = Field(default=None, max_length=128)

    @field_validator("enrollment_id")
    @classmethod
    def validate_enrollment_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _canonical_uuid(value, "enrollment_id")


class ExchangeResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    worker_id: str = Field(pattern=UUID_PATTERN)
    api_key: str = Field(repr=False, pattern=API_KEY_PATTERN)
    credential_version: int = Field(ge=1)
    server_url: str
    heartbeat_url: str
    registration_url: str
    name: str = Field(min_length=1, max_length=128, pattern=NAME_PATTERN)
    contract_version: str = Field(max_length=64)

    @field_validator("worker_id")
    @classmethod
    def validate_worker_id(cls, value: str) -> str:
        return _canonical_uuid(value, "worker_id")

    @field_validator("server_url")
    @classmethod
    def validate_server_url(cls, value: str) -> str:
        if value != CANONICAL_SERVER_URL:
            raise ValueError("server_url does not match the fixed worker endpoint")
        return value

    @field_validator("heartbeat_url")
    @classmethod
    def validate_heartbeat_url(cls, value: str) -> str:
        if value != CANONICAL_HEARTBEAT_URL:
            raise ValueError("heartbeat_url does not match the fixed worker endpoint")
        return value

    @field_validator("registration_url")
    @classmethod
    def validate_registration_url(cls, value: str) -> str:
        if value != CANONICAL_REGISTRATION_URL:
            raise ValueError("registration_url does not match the fixed worker endpoint")
        return value

    @field_validator("contract_version")
    @classmethod
    def validate_contract_version(cls, value: str) -> str:
        if contract_compatibility(value, CONTRACT_VERSION) == "refuse":
            raise ValueError(
                f"contract_version is not compatible with pinned contract {CONTRACT_VERSION}"
            )
        return value


class UnregisterResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    operation_id: str = Field(min_length=1, max_length=128)
    worker_id: str = Field(pattern=UUID_PATTERN)
    state: str = Field(min_length=1, max_length=64)

    @field_validator("worker_id")
    @classmethod
    def validate_worker_id(cls, value: str) -> str:
        return _canonical_uuid(value, "worker_id")


class RotationResponse(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enrollment_id: str = Field(pattern=UUID_PATTERN)
    device_secret: str = Field(repr=False, pattern=DEVICE_CREDENTIAL_PATTERN)
    kind: Literal["rotation"]
    expires_in: int = Field(ge=1)
    interval: int = Field(ge=0)
    credential_version_expected: int = Field(ge=2)

    @field_validator("enrollment_id")
    @classmethod
    def validate_enrollment_id(cls, value: str) -> str:
        return _canonical_uuid(value, "enrollment_id")


@dataclass(slots=True)
class UnregisterOutcome:
    response: UnregisterResponse | None
    already_unregistered: bool


@dataclass(slots=True)
class EnrollmentSession:
    enrollment_id: str
    device_secret: str = field(repr=False)
    expires_at: float
    interval_seconds: float
    user_code: str = ""
    verification_uri: str = ""
    worker_name: str = ""
    hostname: str = ""
    state: str = "pending"
    attempts: int = 0
    kind: Literal["initial", "rotation"] = "initial"
    credential_version_expected: int | None = None
    worker_id: str | None = None

    def clear(self) -> None:
        self.device_secret = ""
