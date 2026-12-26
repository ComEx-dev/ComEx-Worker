from __future__ import annotations

import json
import os
from contextlib import suppress
from pathlib import Path

import pytest

from comex_worker.core.errors import (
    AuthenticationError,
    ComexError,
    ConfigError,
    DatabaseConnectionError,
    ErrorCode,
    QueryTimeoutError,
    RequestValidationError,
    SqlPolicyError,
)
from comex_worker.core.redaction import GLOBAL_REDACTOR, Redactor, redact_text, redact_value
from comex_worker.security.credentials import WorkerCredential, load_worker_credential
from comex_worker.security.secrets import SecretResolver, validate_secret_ref


def test_error_taxonomy_and_required_fields() -> None:
    cases = [
        (ConfigError("bad config"), ErrorCode.CONFIG, 2, False),
        (RequestValidationError("bad input"), ErrorCode.VALIDATION, 2, False),
        (SqlPolicyError("bad sql"), ErrorCode.SQL_POLICY, 3, False),
        (AuthenticationError("bad auth"), ErrorCode.AUTH, 6, False),
        (QueryTimeoutError("slow"), ErrorCode.QUERY_TIMEOUT, 7, True),
        (DatabaseConnectionError("down"), ErrorCode.DB_CONNECTION, 7, True),
    ]
    for error, code, exit_code, retryable in cases:
        payload = error.to_dict()
        assert error.code == code and error.exit_code == exit_code and error.retryable is retryable
        assert set(payload) == {
            "code",
            "message",
            "retryable",
            "request_id",
            "correlation_id",
            "worker_id",
            "timestamp",
            "diagnostic_ref",
        }
        assert payload["timestamp"].endswith("Z")
        assert len(payload["diagnostic_ref"]) == 12
    contextual = RequestValidationError("bad").with_context(
        request_id="req", correlation_id="corr", worker_id="w1"
    )
    assert contextual.to_dict()["worker_id"] == "w1"


def test_redaction_of_headers_urls_connection_strings_and_secret_values() -> None:
    redactor = Redactor()
    secret = "s3cr3t-Gateway-Pass!"
    redactor.register_secret(secret)
    text = (
        f"Authorization: Basic dXNlcjpwYXNz connection failed for {secret}; "
        "DRIVER={ODBC Driver 18 for SQL Server};SERVER=tcp:sql,1433;DATABASE=Reporting;UID=u;PWD=plain;"
        " https://user:password@example.com/api?token=abc"
    )
    redacted = redactor.redact_text(text)
    for forbidden in (secret, "dXNlcjpwYXNz", "PWD=plain", "password@example.com", "token=abc"):
        assert forbidden not in redacted
    assert "[REDACTED]" in redacted
    mapping = {
        "password": "p",
        "secret_key": "s",
        "authorization": "Bearer abc",
        "sql": "SELECT * FROM dbo.secret",
        "nested": {"connection_string": "Driver=..."},
        "safe": "visible",
        "sql_ok": True,
    }
    result = redactor.redact_value(mapping)
    assert result["password"] == "[REDACTED]"
    assert result["sql"] == "[REDACTED]"
    assert result["nested"]["connection_string"] == "[REDACTED]"
    assert result["safe"] == "visible"
    assert result["sql_ok"] is True
    assert "PWD=plain" not in redact_text(text)
    GLOBAL_REDACTOR.register_secret(secret)
    assert secret not in str(redact_value({"message": f"oops {secret}"}))


def test_secret_resolver_env_file_systemd_and_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secret = "env-secret-value"
    resolver = SecretResolver(environ={"MY_SECRET": secret})
    assert resolver.resolve("env:MY_SECRET") == secret
    with pytest.raises(ConfigError, match="not set"):
        resolver.resolve("env:MISSING_SECRET")
    with pytest.raises(ConfigError, match="invalid secret reference"):
        resolver.resolve("missing-colon")
    with pytest.raises(ConfigError, match="unsupported secret reference scheme"):
        resolver.resolve("vault:path")

    file_path = tmp_path / "secret.txt"
    file_path.write_text("file-secret-value\n", encoding="utf-8")
    with suppress(OSError):
        os.chmod(file_path, 0o600)
    assert resolver.resolve(f"file:{file_path}") == "file-secret-value"
    with pytest.raises(ConfigError, match="absolute"):
        resolver.resolve("file:relative.txt")

    credentials = tmp_path / "credentials"
    credentials.mkdir()
    (credentials / "gateway").write_text("systemd-secret\n", encoding="utf-8")
    sd_resolver = SecretResolver(environ={"CREDENTIALS_DIRECTORY": str(credentials)})
    assert sd_resolver.resolve("systemd:gateway") == "systemd-secret"
    with pytest.raises(ConfigError, match="CREDENTIALS_DIRECTORY"):
        resolver.resolve("systemd:gateway")
    if os.name == "nt":
        with pytest.raises(ConfigError):
            resolver.resolve(f"dpapi:{file_path}")
    else:
        with pytest.raises(ConfigError, match="only available on Windows"):
            resolver.resolve(f"dpapi:{file_path}")


def test_secret_resolver_registers_resolved_values_for_redaction() -> None:
    from comex_worker.core.redaction import Redactor

    redactor = Redactor()
    resolver = SecretResolver(environ={"A": "value-to-hide"}, redactor=redactor)
    resolver.resolve("env:A")
    assert "value-to-hide" not in redactor.redact_text("log value-to-hide here")


@pytest.mark.parametrize(
    ("ref", "valid"),
    [
        ("env:NAME", True),
        ("file:/etc/secret", True),
        ("systemd:comex", True),
        ("dpapi:C:/secret.bin", True),
        ("env:", False),
        ("vault:secret", False),
        ("plain", False),
    ],
)
def test_validate_secret_ref(ref: str, valid: bool) -> None:
    assert validate_secret_ref(ref) is valid


def test_error_messages_are_safe_and_unmodified() -> None:
    err = ComexError("Service unavailable", code=ErrorCode.NETWORK, retryable=True)
    assert err.to_dict()["message"] == "Service unavailable"
    assert isinstance(err, Exception)


def test_redaction_of_api_key_and_device_secret_headers() -> None:
    redactor = Redactor()
    api_key = "cw_" + "B" * 43
    device_secret = "es_" + "C" * 43
    text = (
        f"apikey: {api_key}\nX-Enrollment-Secret: {device_secret}\n"
        f"Authorization: Bearer abcdefghijklmnop\n"
    )
    redacted = redactor.redact_text(text)
    for forbidden in (api_key, device_secret, "abcdefghijklmnop"):
        assert forbidden not in redacted
    assert redacted.count("[REDACTED]") >= 2
    mapped = redactor.redact_value({"apikey": api_key, "x-enrollment-secret": device_secret})
    assert mapped == {"apikey": "[REDACTED]", "x-enrollment-secret": "[REDACTED]"}


def _credential_record(**overrides: object) -> dict[str, object]:
    record: dict[str, object] = {
        "schema_version": 1,
        "worker_id": "11111111-1111-4111-8111-111111111111",
        "server_url": "https://worker.hecvncomex.com/api",
        "credential_version": 1,
        "api_key": "cw_" + "D" * 43,
    }
    record.update(overrides)
    return record


def test_credential_file_load_validates_mode_identity_and_redacts(tmp_path: Path) -> None:
    path = tmp_path / "credential.json"
    record = _credential_record()
    path.write_text(json.dumps(record), encoding="utf-8")
    os.chmod(path, 0o600)
    credential = load_worker_credential(f"file:{path}", expected_worker_id=str(record["worker_id"]))
    assert credential.worker_id == record["worker_id"]
    assert str(record["api_key"]) not in repr(credential)
    assert str(record["api_key"]) not in str(redact_text(f"leak {record['api_key']}"))
    with pytest.raises(ConfigError, match="worker_id"):
        load_worker_credential(
            f"file:{path}", expected_worker_id="22222222-2222-4222-8222-222222222222"
        )
    if os.name != "nt":
        os.chmod(path, 0o644)
        with pytest.raises(ConfigError, match="permissions"):
            load_worker_credential(f"file:{path}")


def test_credential_load_fails_closed_on_missing_or_malformed_record(
    tmp_path: Path,
) -> None:
    with pytest.raises(ConfigError, match="not readable"):
        load_worker_credential(f"file:{tmp_path / 'missing.json'}")
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    os.chmod(bad, 0o600)
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_worker_credential(f"file:{bad}")
    bad.write_text(json.dumps(_credential_record(api_key="not-a-key")), encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid") as info:
        load_worker_credential(f"file:{bad}")
    assert "not-a-key" not in str(info.value)
    with pytest.raises(ConfigError, match="unsupported credential reference"):
        load_worker_credential("credential:other")
    inline = WorkerCredential.model_validate(_credential_record())
    assert inline.schema_version == 1
