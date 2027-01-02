from __future__ import annotations

import tomllib
from pathlib import Path

import pytest
from pydantic import ValidationError

from comex_worker import __version__
from comex_worker.core.constants import (
    CANONICAL_HEARTBEAT_URL,
    CANONICAL_REGISTRATION_URL,
    CANONICAL_SERVER_URL,
    CONTRACT_VERSION,
    SUPPORTED_WORKER_VERSION_MAX_EXCLUSIVE,
    SUPPORTED_WORKER_VERSION_MIN,
    USER_AGENT,
    VERSION,
)
from comex_worker.core.versioning import (
    SemVer,
    contract_compatibility,
    parse_semver,
    version_in_range,
)
from comex_worker.registration.models import ExchangeResponse


def test_release_versions_are_pinned_and_consistent() -> None:
    assert VERSION == "0.7.2"
    assert __version__ == VERSION
    assert CONTRACT_VERSION == "1.0.0"
    assert SUPPORTED_WORKER_VERSION_MIN == "0.2.0"
    assert SUPPORTED_WORKER_VERSION_MAX_EXCLUSIVE is None
    expected_user_agent = f"comex-worker/{VERSION} (HTTP/1.1)"
    assert expected_user_agent == USER_AGENT
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == VERSION


@pytest.mark.parametrize(
    ("version", "minimum", "maximum", "expected"),
    [
        ("0.1.9", "0.2.0", None, False),
        ("0.2.0", "0.2.0", None, True),
        ("0.2.5", "0.2.0", "0.3.0", True),
        ("0.3.0", "0.2.0", "0.3.0", False),
        ("0.3.1", "0.2.0", "0.3.0", False),
        ("0.2.0-rc.1", "0.2.0", None, False),
        ("0.2.0-rc.1", "0.1.0", None, True),
        ("0.3.0-rc.1", "0.2.0", "0.3.0", True),
        ("0.2.0+build.5", "0.2.0", None, True),
        (None, "0.2.0", None, False),
        ("", "0.2.0", None, False),
        ("not-a-version", "0.2.0", None, False),
        ("0.2.0", None, None, True),
        ("0.2.0", None, "0.3.0", True),
        ("0.2.0", "bogus", None, False),
        ("0.2.0", None, "bogus", False),
    ],
)
def test_version_in_range(
    version: str | None,
    minimum: str | None,
    maximum: str | None,
    expected: bool,
) -> None:
    assert version_in_range(version, minimum, maximum) is expected


def test_parse_semver_accepts_contract_regex_suffixes() -> None:
    assert parse_semver("1.2.3") == SemVer(1, 2, 3)
    assert parse_semver("1.2.3-rc.1") == SemVer(1, 2, 3, ("rc", 1))
    assert parse_semver("1.2.3+build.5") == SemVer(1, 2, 3, (), "build.5")
    assert parse_semver("1.2") is None
    assert parse_semver(None) is None


def test_contract_compatibility_warn_vs_refuse() -> None:
    assert contract_compatibility("1.0.0", "1.0.0") == "ok"
    assert contract_compatibility("1.1.0", "1.0.0") == "warn"
    assert contract_compatibility("1.0.1", "1.0.0") == "warn"
    assert contract_compatibility("1.0.0-rc.1", "1.0.0") == "warn"
    assert contract_compatibility("1.0.0+build.1", "1.0.0") == "warn"
    assert contract_compatibility("2.0.0", "1.0.0") == "refuse"
    assert contract_compatibility(None, "1.0.0") == "refuse"
    assert contract_compatibility("bogus", "1.0.0") == "refuse"


def _exchange_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "worker_id": "22222222-2222-4222-8222-222222222222",
        "api_key": "cw_" + "B" * 43,
        "credential_version": 1,
        "server_url": CANONICAL_SERVER_URL,
        "heartbeat_url": CANONICAL_HEARTBEAT_URL,
        "registration_url": CANONICAL_REGISTRATION_URL,
        "name": "dev-host",
        "contract_version": CONTRACT_VERSION,
    }
    payload.update(overrides)
    return payload


def test_exchange_accepts_compatible_and_refuses_incompatible_contract_version() -> None:
    assert ExchangeResponse.model_validate(_exchange_payload())
    for compatible in ("1.1.0", "1.2.0"):
        assert (
            ExchangeResponse.model_validate(
                _exchange_payload(contract_version=compatible)
            ).contract_version
            == compatible
        )
    for bad in ("2.0.0", "bogus"):
        with pytest.raises(ValidationError):
            ExchangeResponse.model_validate(_exchange_payload(contract_version=bad))
    missing = _exchange_payload()
    missing.pop("contract_version")
    with pytest.raises(ValidationError):
        ExchangeResponse.model_validate(missing)
