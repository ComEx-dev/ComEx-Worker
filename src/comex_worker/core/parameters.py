from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from comex_worker.core.errors import RequestValidationError

ParameterType = Literal["string", "integer", "number", "boolean", "date", "datetime", "uuid"]
PARAMETER_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_$#@]{0,127}$")


class ParameterSpec(BaseModel):
    """Typed, bounded query or procedure parameter."""

    model_config = ConfigDict(extra="forbid")

    name: str
    type: ParameterType
    required: bool = True
    default: Any | None = None
    enum: list[Any] | None = None
    minimum: float | int | None = None
    maximum: float | int | None = None
    min_length: int | None = Field(default=None, ge=0)
    max_length: int | None = Field(default=None, ge=0)
    pattern: str | None = None

    @model_validator(mode="after")
    def validate_spec(self) -> ParameterSpec:
        if not PARAMETER_NAME_RE.fullmatch(self.name):
            raise ValueError(f"invalid parameter name: {self.name!r}")
        if self.default is not None:
            self.default = coerce_parameter_value(self, self.default)
        if self.enum is not None:
            if not self.enum:
                raise ValueError(f"parameter {self.name}: enum must not be empty")
            converted = [coerce_parameter_value(self, item, allow_none=False) for item in self.enum]
            self.enum = converted
        if self.required and self.default is not None:
            raise ValueError(f"parameter {self.name}: required parameters cannot have a default")
        if (
            self.min_length is not None
            and self.max_length is not None
            and self.min_length > self.max_length
        ):
            raise ValueError(f"parameter {self.name}: min_length exceeds max_length")
        if self.pattern is not None:
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"parameter {self.name}: invalid pattern") from exc
        if self.minimum is not None and self.maximum is not None and self.minimum > self.maximum:
            raise ValueError(f"parameter {self.name}: minimum exceeds maximum")
        return self

    def validate_value(self, value: Any) -> Any:
        try:
            return coerce_parameter_value(self, value)
        except RequestValidationError:
            raise
        except (ValueError, TypeError, InvalidOperation) as exc:
            raise RequestValidationError(
                f"Invalid parameter {self.name!r}: expected {self.type}"
            ) from exc


def coerce_parameter_value(spec: ParameterSpec, value: Any, *, allow_none: bool = True) -> Any:
    if value is None:
        if spec.required:
            raise RequestValidationError(f"Missing required parameter {spec.name!r}")
        return None
    if allow_none is False and value is None:
        raise RequestValidationError(f"Parameter {spec.name!r} cannot be null")

    val: Any
    try:
        if spec.type == "string":
            if not isinstance(value, str):
                raise ValueError("not a string")
            val = value
        elif spec.type == "integer":
            if isinstance(value, bool):
                raise ValueError("boolean is not an integer")
            if isinstance(value, int):
                val = value
            elif isinstance(value, str) and re.fullmatch(r"[+-]?\d+", value.strip()):
                val = int(value.strip())
            else:
                raise ValueError("not an integer")
        elif spec.type == "number":
            if isinstance(value, bool):
                raise ValueError("boolean is not a number")
            if isinstance(value, (int, float, Decimal, str)):
                val = Decimal(str(value).strip())
                if not val.is_finite():
                    raise ValueError("non-finite number")
            else:
                raise ValueError("not a number")
        elif spec.type == "boolean":
            if not isinstance(value, bool):
                raise ValueError("not a boolean")
            val = value
        elif spec.type == "date":
            if isinstance(value, datetime):
                raise ValueError("datetime is not a date")
            if isinstance(value, date):
                val = value
            elif isinstance(value, str):
                val = date.fromisoformat(value.strip())
            else:
                raise ValueError("not a date")
        elif spec.type == "datetime":
            if isinstance(value, datetime):
                val = value
            elif isinstance(value, str):
                raw = value.strip()
                if raw.endswith("Z"):
                    raw = raw[:-1] + "+00:00"
                val = datetime.fromisoformat(raw)
            else:
                raise ValueError("not a datetime")
        elif spec.type == "uuid":
            val = UUID(str(value).strip())
        else:  # pragma: no cover - guarded by Literal
            raise ValueError("unsupported parameter type")
    except (ValueError, TypeError, InvalidOperation) as exc:
        raise RequestValidationError(
            f"Invalid parameter {spec.name!r}: expected {spec.type}"
        ) from exc

    if spec.enum is not None and val not in spec.enum:
        raise RequestValidationError(f"Parameter {spec.name!r} is outside the allowed values")
    if spec.type in ("integer", "number"):
        numeric = Decimal(val)
        if spec.minimum is not None and numeric < Decimal(str(spec.minimum)):
            raise RequestValidationError(f"Parameter {spec.name!r} is below the minimum")
        if spec.maximum is not None and numeric > Decimal(str(spec.maximum)):
            raise RequestValidationError(f"Parameter {spec.name!r} exceeds the maximum")
    if spec.type == "string":
        if spec.min_length is not None and len(val) < spec.min_length:
            raise RequestValidationError(
                f"Parameter {spec.name!r} is shorter than the minimum length"
            )
        if spec.max_length is not None and len(val) > spec.max_length:
            raise RequestValidationError(f"Parameter {spec.name!r} exceeds the maximum length")
        if spec.pattern is not None and re.fullmatch(spec.pattern, val) is None:
            raise RequestValidationError(
                f"Parameter {spec.name!r} does not match the required pattern"
            )
    return val


def validate_sql_identifier(value: str) -> bool:
    return bool(_IDENTIFIER_RE.fullmatch(value))


def validate_schema_table(value: str) -> bool:
    parts = value.split(".")
    return len(parts) == 2 and all(_IDENTIFIER_RE.fullmatch(part) for part in parts)
