from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from comex_worker.core.config import load_config
from comex_worker.credentials.store import CredentialStore
from comex_worker.observability import diagnostics
from comex_worker.observability.diagnostics import _Collector
from comex_worker.security.credentials import default_credential_path
from comex_worker.services.windows import scm
from tests.helpers import write_project


def _windows_project(tmp_path: Path, instance: str, **mutate_values: Any) -> tuple[Path, Any]:
    root = tmp_path / "ComEx" / "Worker" / "instances" / instance

    def mutate(raw: dict[str, Any]) -> None:
        raw["host"]["instance_id"] = instance
        raw["host"]["service_account"] = f".\\svc-comex-{instance}"
        raw["host"]["state_dir"] = str(root / "state")
        raw["host"]["queries_dir"] = str(root / "queries")
        raw["supervisor"]["control_port"] = mutate_values.get("control_port", 9200)
        raw["logging"]["file"] = str(root / "logs" / "comex-worker.log")
        raw["logging"]["event_log"] = True
        raw["conductor"]["credential_ref"] = mutate_values.get(
            "credential_ref", f"dpapi:{root / 'credentials' / 'credential.json.dpapi'}"
        )

    path = write_project(root, mutate=mutate)
    return path, load_config(path)


def test_instance_id_defaults_and_validates(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    config = load_config(path)
    assert config.host.instance_id == "default"
    with pytest.raises(Exception):
        bad_path = write_project(
            tmp_path / "bad", mutate=lambda raw: raw["host"].update({"instance_id": "Bad_ID"})
        )
        load_config(bad_path)
    from comex_worker.security.credentials import windows_credential_path

    assert windows_credential_path(str(tmp_path), "sales-a") == (
        tmp_path
        / "ComEx"
        / "Worker"
        / "instances"
        / "sales-a"
        / "credentials"
        / "credential.json.dpapi"
    )
    expected_default = (
        windows_credential_path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"), "sales-a")
        if os.name == "nt"
        else Path("/var/lib/comex-worker/sales-a/credentials/credential.json")
    )
    assert default_credential_path(instance_id="sales-a") == expected_default
    store = CredentialStore.from_ref("credential:default", instance_id="sales-a")
    assert store.path == expected_default


def test_windows_instance_paths_are_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
    assert scm.service_name_for("sales-a") == "ComExWorker-sales-a"
    assert scm.service_name_for("sales-b") == "ComExWorker-sales-b"
    assert scm.instance_from_service_name("ComExWorker-sales-a") == "sales-a"
    with pytest.raises(Exception, match="service name"):
        scm.instance_from_service_name("OtherService")
    root = scm.instance_root("sales-a")
    assert root == tmp_path / "ComEx" / "Worker" / "instances" / "sales-a"
    assert scm.config_pointer_path("sales-a") == root / "service-config.json"
    assert scm.default_config_path("sales-a") == root / "comex-worker.yaml"
    config_path, _config = _windows_project(tmp_path, "sales-a")
    pointer = scm.write_service_config_pointer(config_path, "sales-a")
    assert json.loads(pointer.read_text(encoding="utf-8"))["instance_id"] == "sales-a"
    monkeypatch.setenv("COMEX_WORKER_CONFIG", str(config_path))
    assert scm.resolve_service_config_path("ComExWorker-sales-a") == config_path.resolve()
    monkeypatch.delenv("COMEX_WORKER_CONFIG")
    assert scm.resolve_service_config_path("ComExWorker-sales-a") == config_path.resolve()
    with pytest.raises(Exception, match="pointer"):
        scm.resolve_service_config_path("ComExWorker-sales-b")


def test_windows_install_plan_is_per_instance_and_has_no_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
    config_path, config = _windows_project(tmp_path, "sales-a")
    monkeypatch.setenv("COMEX_WINDOWS_SERVICE_PASSWORD", "super-secret-password")
    plan = scm.install_service(config, config_path, dry_run=True, start=False)
    assert plan["service_name"] == "ComExWorker-sales-a"
    assert plan["display_name"] == "ComEx Worker Supervisor (sales-a)"
    assert plan["config_pointer"].endswith("instances\\sales-a\\service-config.json") or plan[
        "config_pointer"
    ].endswith("instances/sales-a/service-config.json")
    assert (
        plan["credential_path"].endswith("instances/sales-a/credentials/credential.json.dpapi")
        or plan["credential_path"].endswith(
            "instances\\sales-a\\credentials\\credential.json.dpapi"
        )
        or plan["credential_path"].endswith("credentials/credential.json.dpapi")
    )
    assert plan["service_account"] == ".\\svc-comex-sales-a"
    assert plan["preflight"]["ok"] is True
    assert any(target["kind"] == "directory" for target in plan["acl_targets"])
    assert any(target["kind"] == "file" for target in plan["acl_targets"])
    assert "super-secret-password" not in json.dumps(plan)
    assert "api_key" not in json.dumps(plan).lower()


def test_windows_preflight_detects_duplicate_instance_state_port_and_credentials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
    config_a_path, config_a = _windows_project(tmp_path, "sales-a", control_port=9201)
    config_b_path, _config_b = _windows_project(tmp_path, "sales-b", control_port=9202)
    assert scm.preflight_windows(config_a, config_a_path)["ok"] is True
    raw_b = yaml.safe_load(config_b_path.read_text(encoding="utf-8"))
    raw_b["supervisor"]["control_port"] = 9201
    raw_b["host"]["state_dir"] = str(config_a.host.state_dir)
    raw_b["conductor"]["credential_ref"] = f"file:{tmp_path / 'shared-credential.json'}"
    config_b_path.write_text(yaml.safe_dump(raw_b, sort_keys=False), encoding="utf-8")
    result = scm.preflight_windows(config_a, config_a_path)
    assert result["ok"] is False
    joined = " ".join(result["issues"])
    assert "control_port" in joined
    assert "state_dir" in joined
    raw_a = yaml.safe_load(config_a_path.read_text(encoding="utf-8"))
    raw_a["conductor"]["credential_ref"] = f"file:{tmp_path / 'shared-credential.json'}"
    config_a_path.write_text(yaml.safe_dump(raw_a, sort_keys=False), encoding="utf-8")
    with_shared_cred = load_config(config_a_path)
    assert any(
        "credential path" in issue
        for issue in scm.preflight_windows(with_shared_cred, config_a_path)["issues"]
    )
    raw_a["host"]["instance_id"] = "sales-b"
    config_a_path.write_text(yaml.safe_dump(raw_a, sort_keys=False), encoding="utf-8")
    duplicate_instance = load_config(config_a_path)
    assert any(
        "instance_id" in issue
        for issue in scm.preflight_windows(duplicate_instance, config_a_path)["issues"]
    )


def test_windows_preflight_requires_dedicated_account_and_reports_event_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
    config_path, _config = _windows_project(tmp_path, "sales-a")
    for account, expected in [
        (None, "service_account"),
        ("LocalSystem", "LocalSystem"),
        ("SYSTEM", "SYSTEM"),
    ]:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if account is None:
            raw["host"].pop("service_account", None)
        else:
            raw["host"]["service_account"] = account
        config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        loaded = load_config(config_path)
        result = scm.preflight_windows(loaded, config_path)
        assert result["ok"] is False
        assert any(expected in issue for issue in result["issues"])
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    raw["host"]["service_account"] = ".\\svc-comex-sales-a"
    raw["logging"]["event_log"] = False
    config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    result = scm.preflight_windows(load_config(config_path), config_path)
    assert result["ok"] is True
    assert any("event_log" in warning for warning in result["warnings"])
    invalid_sibling = tmp_path / "ComEx" / "Worker" / "instances" / "bad" / "comex-worker.yaml"
    invalid_sibling.parent.mkdir(parents=True)
    invalid_sibling.write_text("not: [valid", encoding="utf-8")
    result = scm.preflight_windows(load_config(config_path), config_path)
    assert result["ok"] is False
    assert any("invalid" in issue for issue in result["issues"])


def test_windows_preflight_rejects_shared_account_and_scans_custom_config_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
    config_a_path, config_a = _windows_project(tmp_path, "sales-a", control_port=9211)
    config_b_path, _config_b = _windows_project(tmp_path, "sales-b", control_port=9212)
    raw_b = yaml.safe_load(config_b_path.read_text(encoding="utf-8"))
    raw_b["host"]["service_account"] = config_a.host.service_account
    config_b_path.write_text(yaml.safe_dump(raw_b, sort_keys=False), encoding="utf-8")
    shared = scm.preflight_windows(config_a, config_a_path)
    assert any("service_account is shared" in issue for issue in shared["issues"])
    custom_root = tmp_path / "custom"
    custom_path = write_project(
        custom_root,
        mutate=lambda raw: raw["host"].update(
            {
                "instance_id": "sales-c",
                "service_account": ".\\svc-comex-sales-c",
                "state_dir": str(custom_root / "c-state"),
                "queries_dir": str(custom_root / "c-queries"),
            }
        ),
    )
    raw_custom = yaml.safe_load(custom_path.read_text(encoding="utf-8"))
    raw_custom["supervisor"]["control_port"] = 9213
    raw_custom["conductor"]["credential_ref"] = f"dpapi:{tmp_path / 'c-cred.dpapi'}"
    custom_path.write_text(yaml.safe_dump(raw_custom, sort_keys=False), encoding="utf-8")
    raw_sibling = yaml.safe_load(custom_path.read_text(encoding="utf-8"))
    raw_sibling["host"]["instance_id"] = "sales-d"
    raw_sibling["host"]["service_account"] = ".\\svc-comex-sales-d"
    raw_sibling["host"]["state_dir"] = str(custom_root / "d-state")
    raw_sibling["conductor"]["credential_ref"] = f"dpapi:{tmp_path / 'd-cred.dpapi'}"
    sibling_path = custom_path.parent / "other-instance.yaml"
    sibling_path.write_text(yaml.safe_dump(raw_sibling, sort_keys=False), encoding="utf-8")
    custom_config = load_config(custom_path)
    custom_result = scm.preflight_windows(custom_config, custom_path)
    assert custom_result["ok"] is False
    assert any("control_port is shared" in issue for issue in custom_result["issues"])


def test_windows_acl_matching_is_exact_and_rights_are_not_substring_based() -> None:
    assert scm._entry_matches("BUILTIN\\Administrators", ("BUILTIN\\Administrators",))
    assert not scm._entry_matches("OTHERDOMAIN\\svc-comex-a", (".\\svc-comex-a",))
    assert not scm._rights_sufficient(["R"], "RX")
    assert scm._rights_sufficient(["RX"], "RX")
    assert scm._rights_sufficient(["M"], "RX")
    assert "\\\\" not in scm.EVENT_LOG_REGISTRY_PATH


def _fake_acl_runner(
    account: str, rights_by_path: dict[str, str], *, inherited: bool = False, extra: bool = False
) -> Any:
    calls: list[list[str]] = []

    def run(command: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        del timeout
        calls.append(command)
        if len(command) == 2 and command[0] == "icacls":
            path = command[1]
            rights = rights_by_path.get(path, "M")
            suffix = (
                ":(OI)(CI)"
                if Path(path).is_dir()
                or path.endswith(("state", "logs", "credentials", "instances", "sales-a"))
                else ":"
            )
            flags = "(I)" if inherited else ""
            if suffix == ":(OI)(CI)":
                lines = [
                    f"{path} BUILTIN\\Administrators:(OI)(CI)(F){flags}",
                    f"{path} NT AUTHORITY\\SYSTEM:(OI)(CI)(F){flags}",
                    f"{path} {account}:(OI)(CI)({rights}){flags}",
                ]
            else:
                lines = [
                    f"{path} BUILTIN\\Administrators:(F){flags}",
                    f"{path} NT AUTHORITY\\SYSTEM:(F){flags}",
                    f"{path} {account}:({rights}){flags}",
                ]
            if extra:
                lines.append(f"{path} BUILTIN\\Users:(RX)")
            stdout = "\n".join(lines)
            return subprocess.CompletedProcess(command, 0, stdout, "")
        return subprocess.CompletedProcess(command, 0, "", "")

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_windows_acl_apply_and_verify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
    config_path, config = _windows_project(tmp_path, "sales-a")
    account = config.host.service_account or ""
    monkeypatch.setattr(scm, "_require_windows", lambda: None)
    monkeypatch.setattr(scm, "_account_principal", lambda value: value)
    monkeypatch.setattr(scm, "_account_aliases", lambda value: (value,))
    specs = scm.acl_specs(config, config_path)
    rights_by_path = {spec["path"]: spec["service_account_rights"] for spec in specs}
    runner = _fake_acl_runner(account, rights_by_path)
    monkeypatch.setattr(scm, "_run_command", runner)
    applied = scm.apply_acls(config, config_path)
    assert applied
    apply_calls = [call for call in runner.calls if len(call) > 2]
    assert apply_calls
    assert all("/inheritance:r" in call for call in apply_calls)
    assert all(
        "*S-1-5-32-544:F" in call or "*S-1-5-32-544:(OI)(CI)F" in call for call in apply_calls
    )
    assert any(account in " ".join(call) for call in apply_calls)
    assert scm.verify_acls(config, config_path, strict_files=False) == []
    missing_issues = scm.verify_acls(config, config_path)
    assert any("managed file is missing" in issue for issue in missing_issues)
    inherited_runner = _fake_acl_runner(account, rights_by_path, inherited=True)
    monkeypatch.setattr(scm, "_run_command", inherited_runner)
    issues = scm.verify_acls(config, config_path, strict_files=False)
    assert any("inherited" in issue for issue in issues)
    extra_runner = _fake_acl_runner(account, rights_by_path, extra=True)
    monkeypatch.setattr(scm, "_run_command", extra_runner)
    issues = scm.verify_acls(config, config_path, strict_files=False)
    assert any("unexpected principal" in issue for issue in issues)
    monkeypatch.setattr(scm, "_run_command", _fake_acl_runner(account, rights_by_path))
    with pytest.raises(Exception, match="ACL verification failed"):
        monkeypatch.setattr(scm, "verify_acls", lambda _config, _path, **kwargs: ["bad ACL"])
        scm.apply_acls(config, config_path)


def test_windows_service_status_start_stop_and_dry_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
    _config_path, config = _windows_project(tmp_path, "sales-a")
    state = {"current": "STOPPED"}
    calls: list[list[str]] = []

    def run(command: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
        del timeout
        calls.append(command)
        if command[:2] == ["sc.exe", "query"]:
            return subprocess.CompletedProcess(command, 0, f"STATE : 4 {state['current']}\n", "")
        if command[:2] == ["sc.exe", "qc"]:
            return subprocess.CompletedProcess(
                command,
                0,
                "START_TYPE : 2 AUTO_START\nSERVICE_START_NAME : CORP\\svc-comex-sales-a\n",
                "",
            )
        if command[:2] == ["sc.exe", "start"]:
            state["current"] = "RUNNING"
            return subprocess.CompletedProcess(command, 0, "", "")
        if command[:2] == ["sc.exe", "stop"]:
            state["current"] = "STOPPED"
            return subprocess.CompletedProcess(command, 0, "", "")
        raise AssertionError(command)

    monkeypatch.setattr(scm, "_require_windows", lambda: None)
    monkeypatch.setattr(scm, "_run_command", run)
    status = scm.service_status(config)
    assert status["service_name"] == "ComExWorker-sales-a"
    assert status["installed"] is True
    assert status["state"] == "STOPPED"
    assert status["start_type"] == "AUTO_START"
    assert status["service_account"] == "CORP\\svc-comex-sales-a"
    started = scm.start_service(config, wait_seconds=1)
    assert started["started"] is True and started["state"] == "RUNNING"
    stopped = scm.stop_service(config, wait_seconds=1)
    assert stopped["stopped"] is True and stopped["state"] == "STOPPED"
    restarted = scm.restart_service(config, wait_seconds=1)
    assert restarted["started"] is True and restarted["state"] == "RUNNING"
    dry_start = scm.start_service(config, dry_run=True)
    assert dry_start["dry_run"] is True and dry_start["service_name"] == "ComExWorker-sales-a"
    assert scm.stop_service(config, dry_run=True)["action"] == "stop"
    assert scm.restart_service(config, dry_run=True)["steps"] == ["stop service", "start service"]
    uninstall = scm.uninstall_service(config, dry_run=True)
    assert uninstall["dry_run"] is True and uninstall["data_removed"] is False


def test_windows_upgrade_rollback_backup_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
    config_path, config = _windows_project(tmp_path, "sales-a")
    (config.host.state_dir).mkdir(parents=True, exist_ok=True)
    (config.host.state_dir / "registry.sqlite3").write_text("original-state", encoding="utf-8")
    credential_path = tmp_path / "separate-credentials" / "credential.json.dpapi"
    credential_path.parent.mkdir(parents=True)
    credential_path.write_text("not-a-secret-for-test", encoding="utf-8")
    backup_dir = tmp_path / "backup-one"
    plan = scm.upgrade_service(config, config_path, dry_run=True, backup_dir=backup_dir)
    assert plan["dry_run"] is True and plan["action"] == "upgrade"
    backup = scm.backup_instance(config, config_path, backup_dir)
    assert backup["credentials_excluded"] is True
    assert (backup_dir / "manifest.json").is_file()
    assert not (backup_dir / "credentials").exists()
    assert not list(backup_dir.rglob("credential.json.dpapi"))
    config_path.write_text("changed", encoding="utf-8")
    (config.host.state_dir / "registry.sqlite3").write_text("changed-state", encoding="utf-8")
    restored = scm.restore_instance(config, config_path, backup_dir)
    assert restored["restored_state"] is True
    assert restored["credentials_touched"] is False
    assert (config.host.state_dir / "registry.sqlite3").read_text(
        encoding="utf-8"
    ) == "original-state"
    assert "instance_id" in config_path.read_text(encoding="utf-8")
    assert restored["preserved_state_dir"] is not None
    assert credential_path.read_text(encoding="utf-8") == "not-a-secret-for-test"
    monkeypatch.setattr(scm, "_require_windows", lambda: None)
    monkeypatch.setattr(scm, "_service_state", lambda _name: (True, "RUNNING"))
    monkeypatch.setattr(scm, "stop_service", lambda *a, **k: {"stopped": True})
    monkeypatch.setattr(scm, "start_service", lambda *a, **k: {"started": True})
    upgrade = scm.upgrade_service(config, config_path, backup_dir=tmp_path / "backup-two")
    assert upgrade["stopped"] is True and upgrade["started"] is True
    rollback = scm.rollback_service(config, config_path, backup_dir=backup_dir)
    assert rollback["stopped"] is True and rollback["started"] is True
    assert rollback["restored"]["restored_state"] is True


def test_windows_upgrade_rollback_artifact_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path))
    config_path, config = _windows_project(tmp_path, "sales-a")
    artifact = tmp_path / "installed-artifact"
    artifact.mkdir()
    (artifact / "version.txt").write_text("v1", encoding="utf-8")
    backup_dir = tmp_path / "artifact-backup"
    backup = scm.backup_instance(config, config_path, backup_dir, artifact_dir=artifact)
    assert backup["artifact_included"] is True
    (artifact / "version.txt").write_text("v2", encoding="utf-8")
    with pytest.raises(Exception, match="artifact snapshot"):
        scm.restore_instance(config, config_path, backup_dir)
    restored = scm.restore_instance(config, config_path, backup_dir, artifact_dir=artifact)
    assert restored["restored_artifact"] is True
    assert (artifact / "version.txt").read_text(encoding="utf-8") == "v1"
    assert restored["preserved_artifact_dir"] is not None
    monkeypatch.setattr(scm, "_require_windows", lambda: None)
    monkeypatch.setattr(scm, "_service_state", lambda _name: (True, "RUNNING"))
    monkeypatch.setattr(scm, "stop_service", lambda *a, **k: {"stopped": True})
    monkeypatch.setattr(scm, "start_service", lambda *a, **k: {"started": True})
    plan = scm.upgrade_service(config, config_path, dry_run=True, artifact_dir=artifact)
    assert plan["artifact_included"] is True
    with pytest.raises(Exception, match="artifact snapshot"):
        scm.rollback_service(config, config_path, backup_dir=backup_dir)
    rollback = scm.rollback_service(
        config, config_path, backup_dir=backup_dir, artifact_dir=artifact
    )
    assert rollback["restored"]["restored_artifact"] is True


def test_windows_doctor_platform_checks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path, config = _windows_project(tmp_path, "sales-a")
    bundle = tmp_path / "approved-ca-bundle.pem"
    bundle.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    config.conductor.ca_bundle = bundle
    config_path_loaded = load_config(config_path)
    config_path_loaded.conductor.ca_bundle = bundle
    config_path_loaded.logging.event_log = True
    monkeypatch.setattr(
        scm,
        "service_status",
        lambda c: {
            "installed": True,
            "state": "RUNNING",
            "service_name": "ComExWorker-sales-a",
            "service_account": ".\\svc-comex-sales-a",
        },
    )
    monkeypatch.setattr(
        scm,
        "preflight_windows",
        lambda c, p: {
            "ok": True,
            "instance_id": "sales-a",
            "scanned": 0,
            "warnings": [],
            "issues": [],
        },
    )
    monkeypatch.setattr(scm, "current_is_admin", lambda: False)
    monkeypatch.setattr(scm, "verify_acls", lambda c, p, **kwargs: [])
    monkeypatch.setattr(scm, "event_log_source_registered", lambda: True)
    monkeypatch.setattr("comex_worker.credentials.store.dpapi_roundtrip_probe", lambda: True)
    collector = _Collector()
    diagnostics._windows_platform_checks(config_path_loaded, collector)
    checks = {check.name: check for check in collector.checks}
    for name in (
        "windows_service",
        "windows_preflight",
        "service_account_privilege",
        "dpapi",
        "windows_acl",
        "ca_bundle",
        "event_log",
    ):
        assert checks[name].status == "pass"
    failing = _Collector()
    monkeypatch.setattr(
        scm,
        "service_status",
        lambda c: {"installed": True, "state": "STOPPED", "service_name": "ComExWorker-sales-a"},
    )
    monkeypatch.setattr(
        scm,
        "preflight_windows",
        lambda c, p: {
            "ok": False,
            "issues": ["control_port is shared"],
            "warnings": [],
            "scanned": 1,
        },
    )
    monkeypatch.setattr(scm, "current_is_admin", lambda: True)
    monkeypatch.setattr(scm, "verify_acls", lambda c, p, **kwargs: ["inherited ACL entries remain"])
    monkeypatch.setattr(scm, "event_log_source_registered", lambda: False)
    monkeypatch.setattr("comex_worker.credentials.store.dpapi_roundtrip_probe", lambda: False)
    bundle.unlink()
    diagnostics._windows_platform_checks(config_path_loaded, failing)
    failed = {check.name: check for check in failing.checks}
    for name in (
        "windows_service",
        "windows_preflight",
        "service_account_privilege",
        "dpapi",
        "windows_acl",
        "ca_bundle",
        "event_log",
    ):
        assert failed[name].status == "fail"


def test_event_log_json_formatter_redacts_secret() -> None:
    from comex_worker.core.redaction import GLOBAL_REDACTOR
    from comex_worker.observability.logging import JsonFormatter

    secret = "cw_" + "Z" * 43
    GLOBAL_REDACTOR.register_secret(secret)
    record = logging.LogRecord(
        "comex_worker", logging.WARNING, __file__, 1, "secret=%s", (secret,), None
    )
    rendered = JsonFormatter().format(record)
    assert secret not in rendered


def test_windows_local_account_name_matches_service_identity() -> None:
    assert diagnostics._account_matches(".\\svc-comex-default", "HOST\\svc-comex-default")
    assert not diagnostics._account_matches(".\\svc-comex-default", "HOST\\other")


def test_windows_service_runtime_unavailable_on_linux() -> None:
    if sys.platform != "win32":
        from comex_worker.services.windows.service import ComexWorkerService

        with pytest.raises(RuntimeError):
            ComexWorkerService(["ComExWorker-default"])
