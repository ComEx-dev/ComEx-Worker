from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from comex_worker.core.config import load_config
from comex_worker.core.errors import ConfigError
from comex_worker.credentials.store import CredentialStore
from comex_worker.observability.diagnostics import run_doctor
from comex_worker.security.credentials import default_credential_path
from comex_worker.services.linux import systemd
from tests.helpers import worker_credential_path, write_credential, write_project


def test_default_credential_path_rejects_invalid_instance_id() -> None:
    with pytest.raises(ConfigError, match="instance_id"):
        default_credential_path(environ={}, instance_id="../escape")


def test_systemd_credential_store_accepts_systemd_read_only_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credentials_dir = tmp_path / "credentials"
    credential_path = credentials_dir / "comex-api-key"
    write_credential(credential_path)
    credential_path.chmod(0o400)
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(credentials_dir))
    record = CredentialStore.from_ref("systemd:comex-api-key").read()
    assert record is not None
    assert record.worker_id == "11111111-1111-4111-8111-111111111111"


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX checks are Linux-only")
async def test_doctor_skips_systemd_credential_permissions_outside_unit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    account = os.environ.get("USER") or "root"

    def mutate(raw: dict[str, Any]) -> None:
        raw["host"]["service_account"] = account
        raw["conductor"]["credential_ref"] = "systemd:comex-api-key"

    config_path = write_project(tmp_path, mutate=mutate)
    config = load_config(config_path)
    config.host.state_dir.chmod(0o700)
    config_path.chmod(0o640)
    monkeypatch.delenv("CREDENTIALS_DIRECTORY", raising=False)
    result = await run_doctor(config, offline=True)
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["credential_permissions"]["status"] == "skip"
    assert result["healthy"] is True


@pytest.mark.skipif(sys.platform != "linux", reason="systemd is Linux-only")
def test_rendered_unit_and_env_template_never_include_api_key(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    config = load_config(config_path)
    unit = systemd.render_unit(
        config, config_path, executable=["/opt/comex-worker/venv/bin/comex-worker"]
    )
    env = systemd._env_template(
        config, "default", config.host.state_dir, "comex-worker", "comex-worker"
    )
    assert "COMEX_WORKER_PASSWORD" not in unit
    assert "COMEX_WORKER_PASSWORD" not in env
    assert "cw_" not in unit
    assert "cw_" not in env
    assert "LoadCredential" not in unit


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX permissions are Linux-only")
async def test_doctor_credential_permission_failure_does_not_leak_key(
    tmp_path: Path,
) -> None:
    api_key = "cw_" + "S" * 43
    worker_id = "11111111-1111-4111-8111-111111111111"
    base_credential_path = tmp_path / "credentials" / "credential.json"
    credential_path = worker_credential_path(base_credential_path)
    account = os.environ.get("USER") or "root"

    def mutate(raw: dict[str, Any]) -> None:
        raw["host"]["service_account"] = account
        raw["conductor"]["credential_ref"] = f"file:{base_credential_path}"

    config_path = write_project(tmp_path, mutate=mutate)
    config = load_config(config_path)
    config.host.state_dir.chmod(0o700)
    config_path.chmod(0o640)
    write_credential(credential_path, worker_id=worker_id, api_key=api_key)
    credential_path.chmod(0o644)
    result = await run_doctor(config, offline=True)
    checks = {check["name"]: check for check in result["checks"]}
    assert result["healthy"] is False
    assert checks["credential_permissions"]["status"] == "fail"
    rendered = json.dumps(result)
    assert api_key not in rendered
    assert "api_key" not in rendered
