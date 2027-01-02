from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from comex_worker.connectors.mssql.connector import build_connection_string
from comex_worker.core.config import ConductorConfig, ResourceConfig, StorageDestinationConfig


def _mssql(**overrides: object) -> ResourceConfig:
    data: dict[str, object] = {
        "type": "mssql",
        "server": "sql.corp.example",
        "database": "Reporting",
        "authentication": "sql",
        "username": "comex_reader",
        "password_ref": "env:COMEX_SQL_PASSWORD",
    }
    data.update(overrides)
    return ResourceConfig.model_validate(data)


def test_mssql_trust_server_certificate_is_off_by_default_and_requires_explicit_opt_in() -> None:
    default = _mssql()
    assert default.trust_server_certificate is False
    assert default.encrypt is True
    default_conn = build_connection_string(default, "secret")
    assert "Encrypt=yes" in default_conn
    assert "TrustServerCertificate=no" in default_conn
    assert "TrustServerCertificate=yes" not in default_conn

    explicit_off = build_connection_string(_mssql(trust_server_certificate=False), "secret")
    assert "TrustServerCertificate=no" in explicit_off

    opted_in = _mssql(trust_server_certificate=True)
    assert opted_in.encrypt is True
    opted_in_conn = build_connection_string(opted_in, "secret")
    assert "Encrypt=yes" in opted_in_conn
    assert "TrustServerCertificate=yes" in opted_in_conn
    assert "TrustServerCertificate=no" not in opted_in_conn


def test_mssql_encrypt_cannot_be_disabled_with_the_certificate_bypass() -> None:
    with pytest.raises(ValidationError):
        _mssql(trust_server_certificate=True, encrypt=False)


def test_synthetic_resource_cannot_enable_sql_certificate_bypass() -> None:
    with pytest.raises(ValidationError, match="trust_server_certificate"):
        ResourceConfig.model_validate(
            {
                "type": "synthetic",
                "trust_server_certificate": True,
                "synthetic": {"columns": [{"name": "id", "type": "int64"}]},
            }
        )


def test_http_tls_verification_settings_remain_fixed_literals() -> None:
    base = {
        "base_url": "https://worker.hecvncomex.com/api",
        "auth_mode": "basic",
        "username": "worker-1",
        "password_ref": "env:COMEX_WORKER_PASSWORD",
    }
    config = ConductorConfig.model_validate(base)
    assert config.verify is True
    assert config.http2 is False
    with pytest.raises(ValidationError):
        ConductorConfig.model_validate({**base, "verify": False})
    with pytest.raises(ValidationError):
        ConductorConfig.model_validate({**base, "http2": True})


def test_config_schema_declares_trust_server_certificate_boolean_default_false() -> None:
    schema_path = (
        Path(__file__).resolve().parents[2]
        / "src"
        / "comex_worker"
        / "schemas"
        / "config.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    prop = schema["$defs"]["ResourceConfig"]["properties"]["trust_server_certificate"]
    assert prop["type"] == "boolean"
    assert prop["default"] is False
    assert "const" not in prop


def test_other_tls_config_sections_reject_trust_server_certificate() -> None:
    with pytest.raises(ValidationError):
        StorageDestinationConfig.model_validate(
            {
                "id": "out",
                "type": "local",
                "allowed_resources": ["sales-db"],
                "root": "/var/lib/comex/out",
                "trust_server_certificate": True,
            }
        )
