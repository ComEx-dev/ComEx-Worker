from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from comex_worker.core.config import load_config
from comex_worker.core.errors import ConfigError, WorkerRuntimeError
from comex_worker.credentials.store import dpapi_roundtrip_probe
from comex_worker.services.windows import scm
from tests.helpers import write_project


def _windows_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Any]:
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
    root = tmp_path / "ComEx" / "Worker" / "instances" / "sales-a"

    def mutate(raw: dict[str, Any]) -> None:
        raw["host"]["instance_id"] = "sales-a"
        raw["host"]["service_account"] = ".\\svc-comex-sales-a"
        raw["host"]["state_dir"] = str(root / "state")
        raw["host"]["queries_dir"] = str(root / "queries")
        raw["supervisor"]["control_port"] = 9300
        raw["logging"]["file"] = str(root / "logs" / "comex-worker.log")
        raw["logging"]["event_log"] = True
        raw["conductor"]["credential_ref"] = (
            f"dpapi:{root / 'credentials' / 'credential.json.dpapi'}"
        )

    path = write_project(root, mutate=mutate)
    return path, load_config(path)


def test_windows_acl_verification_fails_closed_on_inherited_and_unexpected_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, config = _windows_config(tmp_path, monkeypatch)
    account = config.host.service_account or ""
    specs = scm.acl_specs(config, config_path)
    for spec in specs:
        if spec["kind"] == "directory":
            Path(spec["path"]).mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(scm, "_require_windows", lambda: None)
    monkeypatch.setattr(scm, "_account_aliases", lambda value: (value,))

    def run(command: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        del timeout
        if len(command) == 2 and command[0] == "icacls":
            path = command[1]
            stdout = (
                f"{path} BUILTIN\\Administrators:(I)(OI)(CI)(F)\n"
                f"{path} NT AUTHORITY\\SYSTEM:(I)(OI)(CI)(F)\n"
                f"{path} {account}:(I)(OI)(CI)(M)\n"
                f"{path} BUILTIN\\Users:(OI)(CI)(RX)\n"
            )
            return subprocess.CompletedProcess(command, 0, stdout, "")
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(scm, "_run_command", run)
    issues = scm.verify_acls(config, config_path, strict_files=False)
    assert any("inherited ACL entries remain" in issue for issue in issues)
    assert any("unexpected principal" in issue for issue in issues)


def test_windows_acl_apply_requires_service_account_and_never_grants_it_full_control(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, config = _windows_config(tmp_path, monkeypatch)
    specs = scm.acl_specs(config, config_path)
    assert {spec["service_account_rights"] for spec in specs} <= {"R", "RX", "M"}
    monkeypatch.setattr(scm, "_require_windows", lambda: None)
    config.host.service_account = None
    with pytest.raises(WorkerRuntimeError, match="service_account"):
        scm.apply_acls(config, config_path)


def test_dpapi_roundtrip_probe_fails_closed_off_windows() -> None:
    if sys.platform == "win32":
        pytest.skip("Windows DPAPI is available")
    with pytest.raises(ConfigError):
        dpapi_roundtrip_probe()


def test_windows_install_dry_run_never_contains_service_password_or_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path, config = _windows_config(tmp_path, monkeypatch)
    monkeypatch.setenv("COMEX_WINDOWS_SERVICE_PASSWORD", "do-not-expose-this-password")
    plan = scm.install_service(config, config_path, dry_run=True)
    rendered = json.dumps(plan)
    assert "do-not-expose-this-password" not in rendered
    assert "cw_" not in rendered
    assert "api_key" not in rendered.lower()


def test_windows_preflight_rejects_shared_credential_and_control_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
    config_a_path, config_a = _windows_config(tmp_path, monkeypatch)
    root_b = tmp_path / "ComEx" / "Worker" / "instances" / "sales-b"

    def mutate_b(raw: dict[str, Any]) -> None:
        raw["host"]["instance_id"] = "sales-b"
        raw["host"]["service_account"] = ".\\svc-comex-sales-b"
        raw["host"]["state_dir"] = str(root_b / "state")
        raw["host"]["queries_dir"] = str(root_b / "queries")
        raw["supervisor"]["control_port"] = 9300
        raw["logging"]["file"] = str(root_b / "logs" / "comex-worker.log")
        raw["logging"]["event_log"] = True
        raw["conductor"]["credential_ref"] = config_a.conductor.credential_ref

    write_project(root_b, mutate=mutate_b)
    result = scm.preflight_windows(config_a, config_a_path)
    assert result["ok"] is False
    joined = " ".join(result["issues"])
    assert "control_port" in joined
    assert "credential path" in joined
