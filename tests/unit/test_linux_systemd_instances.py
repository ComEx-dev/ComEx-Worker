from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from comex_worker.core.config import load_config
from comex_worker.core.errors import ConfigError, WorkerRuntimeError
from comex_worker.observability.diagnostics import run_doctor
from comex_worker.security.credentials import default_credential_path
from comex_worker.services import manager as service_manager
from comex_worker.services.instances import instance_unit_name, preflight_instance
from comex_worker.services.linux import systemd
from tests.helpers import worker_credential_path, write_credential, write_project


def _copy_instance_config(
    root: Path,
    *,
    instance_id: str,
    control_port: int,
    mutate: Any | None = None,
) -> tuple[Path, Any]:
    work = root / f"work-{instance_id}"

    def apply(raw: dict[str, Any]) -> None:
        raw["host"]["instance_id"] = instance_id
        raw["host"]["state_dir"] = str(work / "state")
        raw["host"]["service_account"] = f"svc-{instance_id}"
        raw["host"]["service_group"] = f"svc-{instance_id}"
        raw["supervisor"]["control_port"] = control_port
        if mutate is not None:
            mutate(raw)

    source = write_project(work, control_port=control_port, mutate=apply)
    shared = root / "etc"
    shared.mkdir(exist_ok=True)
    target = shared / f"{instance_id}.yaml"
    target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    return target, load_config(target)


def test_host_instance_id_defaults_and_validates(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    assert load_config(path).host.instance_id == "default"
    bad = write_project(
        tmp_path / "bad",
        mutate=lambda raw: raw["host"].__setitem__("instance_id", "Bad_ID"),
    )
    with pytest.raises(ConfigError, match="instance_id"):
        load_config(bad)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux credential path")
def test_default_credential_path_is_per_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COMEX_WORKER_CREDENTIAL_PATH", raising=False)
    assert default_credential_path(
        environ={"HOME": "/home/example"}, instance_id="sales-a"
    ) == Path("/home/example/.comex/credentials/sales-a/credential.json")
    assert default_credential_path(
        environ={"HOME": "/home/example"}, instance_id="default"
    ) == Path("/home/example/.comex/credentials/credential.json")
    assert default_credential_path(
        environ={"COMEX_WORKER_CREDENTIAL_PATH": "/custom/c.json"}
    ) == Path("/custom/c.json")


@pytest.mark.skipif(sys.platform != "linux", reason="systemd is Linux-only")
def test_systemd_unit_rendering_per_instance_hardened(dev_project: Any, tmp_path: Path) -> None:
    config = dev_project.config.model_copy(deep=True)
    config.host.instance_id = "sales-a"
    config.host.state_dir = Path("/var/lib/comex-worker/sales-a")
    config.host.service_account = None
    config.host.service_group = None
    config.logging.file = Path("/var/log/comex-worker/sales-a/comex-worker.log")
    config.supervisor.shutdown_timeout_seconds = 30
    config.supervisor.memory_max_mb = 1024
    unit = systemd.render_unit(
        config,
        tmp_path / "sales-a.yaml",
        env_file=Path("/etc/comex-worker/sales-a.env"),
        executable=["/opt/comex-worker/venv/bin/comex-worker"],
    )
    assert "Description=ComEx Worker Supervisor (sales-a)" in unit
    assert "User=comex-worker-sales-a" in unit
    assert "Group=comex-worker-sales-a" in unit
    assert "EnvironmentFile=-/etc/comex-worker/sales-a.env" in unit
    assert "WorkingDirectory=/var/lib/comex-worker/sales-a" in unit
    assert "StateDirectory=comex-worker/sales-a" in unit
    assert "StateDirectoryMode=0700" in unit
    assert "LogsDirectory=comex-worker/sales-a" in unit
    assert "SyslogIdentifier=comex-worker-sales-a" in unit
    assert "supervisor run" in unit
    assert "Restart=on-failure" in unit
    assert "RestartSec=5" in unit
    assert "RestartPreventExitStatus=2" in unit
    assert "StartLimitIntervalSec=300" in unit
    assert "StartLimitBurst=5" in unit
    assert "TimeoutStopSec=45" in unit
    assert "KillSignal=SIGTERM" in unit
    assert "KillMode=mixed" in unit
    assert "ProtectSystem=strict" in unit
    assert "ProtectHome=true" in unit
    assert "PrivateDevices=true" in unit
    assert "UMask=0077" in unit
    assert "NoNewPrivileges=true" in unit
    assert "CapabilityBoundingSet=" in unit
    assert "SystemCallArchitectures=native" in unit
    assert "MemoryMax=1024M" in unit
    assert "LoadCredential" not in unit
    assert "COMEX_WORKER_PASSWORD" not in unit
    assert "password" not in unit.lower()
    assert "cw_" not in unit
    assert "StandardOutput=journal" in unit
    assert "WantedBy=multi-user.target" in unit


@pytest.mark.skipif(sys.platform != "linux", reason="systemd is Linux-only")
def test_systemd_unit_rendering_load_credential_and_custom_writable_paths(
    dev_project: Any, tmp_path: Path
) -> None:
    config = dev_project.config.model_copy(deep=True)
    config.host.instance_id = "sales-b"
    custom_state = tmp_path / "custom-state"
    custom_log = tmp_path / "custom-logs" / "worker.log"
    custom_artifact = tmp_path / "custom-artifacts"
    config.host.state_dir = custom_state
    config.logging.file = custom_log
    config.conductor.credential_ref = "systemd:comex-api-key"
    config.storage.destinations[0].root = custom_artifact
    credential_source = tmp_path / "api-key"
    unit = systemd.render_unit(
        config,
        tmp_path / "sales-b.yaml",
        executable=["/opt/comex-worker/venv/bin/comex-worker"],
        credential_source=credential_source,
    )
    assert f"LoadCredential=comex-api-key:{credential_source}" in unit
    assert f"ReadWritePaths={custom_state}" in unit
    assert f"ReadWritePaths={custom_artifact}" in unit
    assert f"ReadWritePaths={custom_log.parent}" in unit
    assert "credential.json" not in unit


@pytest.mark.skipif(sys.platform != "linux", reason="systemd is Linux-only")
def test_systemd_install_uninstall_dry_run_plans_per_instance(
    dev_project: Any, tmp_path: Path
) -> None:
    config = dev_project.config.model_copy(deep=True)
    config.host.instance_id = "sales-a"
    unit_dir = tmp_path / "systemd"
    env_file = tmp_path / "sales-a.env"
    install = service_manager.install_service(
        config,
        dev_project.config_path,
        dry_run=True,
        start=False,
        env_file=env_file,
        unit_dir=unit_dir,
    )
    assert install["dry_run"] is True
    assert install["instance_id"] == "sales-a"
    assert install["unit_name"] == "comex-worker@sales-a.service"
    assert install["unit_path"] == str(unit_dir / "comex-worker@sales-a.service")
    assert install["state_dir"] == str(dev_project.config.host.state_dir)
    assert install["credential_path"] == str(default_credential_path(instance_id="sales-a"))
    assert install["control_port"] == config.supervisor.control_port
    assert "enable comex-worker@sales-a.service" in " ".join(install["commands"])
    assert "self-container" not in install
    assert not unit_dir.exists()
    assert install.get("installed", True)
    uninstall = service_manager.uninstall_service(config, dry_run=True, unit_dir=unit_dir)
    assert uninstall["unit_name"] == "comex-worker@sales-a.service"
    assert uninstall["dry_run"] is True
    assert "uninstalled" not in uninstall
    assert "systemctl disable --now comex-worker@sales-a.service" in uninstall["commands"]


def test_systemd_preflight_rejects_duplicate_port_or_instance(tmp_path: Path) -> None:
    shared = tmp_path / "etc"
    shared.mkdir()
    path_a, config_a = _copy_instance_config(tmp_path, instance_id="sales-a", control_port=8801)
    path_b, config_b = _copy_instance_config(tmp_path, instance_id="sales-b", control_port=8801)
    conflicts = preflight_instance(config_a, path_a)
    assert any("control_port 8801" in item for item in conflicts)
    with pytest.raises(WorkerRuntimeError, match="Instance preflight failed"):
        systemd.install_service(config_a, path_a, dry_run=True)
    # A unique port clears the conflict.
    path_b2, config_b2 = _copy_instance_config(tmp_path, instance_id="sales-b", control_port=8802)
    assert preflight_instance(config_a, path_a) == []
    assert preflight_instance(config_b2, path_b2) == []
    del path_b, config_b


@pytest.mark.skipif(sys.platform != "linux", reason="systemd is Linux-only")
def test_systemd_live_install_coexists_and_uninstall_leaves_peer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(systemd.os, "geteuid", lambda: 0)
    monkeypatch.setattr(systemd.os, "chown", lambda *args, **kwargs: None)
    monkeypatch.setattr(systemd.shutil, "which", lambda name: "/usr/bin/systemctl")
    canonical_default = tmp_path / "canonical" / "sales-a" / "credentials" / "credential.json"
    monkeypatch.setattr(
        systemd, "default_credential_path", lambda *, instance_id: canonical_default
    )
    commands: list[list[str]] = []
    monkeypatch.setattr(systemd, "_run", lambda args, check=True: commands.append(args))
    monkeypatch.setattr(
        systemd, "_ensure_service_identity", lambda account, group, home: (4242, 4242)
    )
    path_a, config_a = _copy_instance_config(tmp_path, instance_id="sales-a", control_port=8801)
    path_b, config_b = _copy_instance_config(tmp_path, instance_id="sales-b", control_port=8802)
    unit_dir = tmp_path / "systemd"
    env_a = tmp_path / "sales-a.env"
    env_b = tmp_path / "sales-b.env"
    result_a = service_manager.install_service(
        config_a, path_a, start=True, env_file=env_a, unit_dir=unit_dir
    )
    result_b = service_manager.install_service(
        config_b, path_b, start=True, env_file=env_b, unit_dir=unit_dir
    )
    assert result_a["installed"] is True and result_b["installed"] is True
    unit_a = unit_dir / instance_unit_name("sales-a")
    unit_b = unit_dir / instance_unit_name("sales-b")
    assert unit_a.is_file() and unit_b.is_file()
    assert unit_a.read_text(encoding="utf-8") != unit_b.read_text(encoding="utf-8")
    assert stat.S_IMODE(path_a.stat().st_mode) == 0o640
    assert stat.S_IMODE(env_a.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_a.host.state_dir.stat().st_mode) == 0o700
    assert result_a["credential_path"] == str(canonical_default)
    assert stat.S_IMODE(canonical_default.parent.stat().st_mode) == 0o700
    env_text = env_a.read_text(encoding="utf-8")
    assert "cw_" not in env_text and "COMEX_WORKER_PASSWORD" not in env_text
    assert "COMEX_INSTANCE=sales-a" in env_text
    assert "COMEX_WORKER_STATE_DIR=" in env_text
    assert "systemctl enable --now comex-worker@sales-a.service" in " ".join(result_a["commands"])
    assert ["systemctl", "enable", "--now", "comex-worker@sales-a.service"] in commands
    removed = systemd.uninstall_service(config_a, unit_dir=unit_dir)
    assert removed["uninstalled"] is True
    assert not unit_a.exists()
    assert unit_b.is_file()
    assert "sales-b" in unit_b.read_text(encoding="utf-8")


@pytest.mark.skipif(sys.platform != "linux", reason="systemd is Linux-only")
def test_systemd_start_stop_restart_plans_per_instance(dev_project: Any) -> None:
    config = dev_project.config.model_copy(deep=True)
    config.host.instance_id = "sales-a"
    start = systemd.start_service(config, dry_run=True)
    stop = systemd.stop_service(config, dry_run=True)
    restart = systemd.restart_service(config, dry_run=True)
    assert start["commands"] == ["systemctl start comex-worker@sales-a.service"]
    assert stop["commands"] == ["systemctl stop comex-worker@sales-a.service"]
    assert restart["commands"] == ["systemctl restart comex-worker@sales-a.service"]
    assert start["unit_name"] == stop["unit_name"] == restart["unit_name"]


@pytest.mark.skipif(sys.platform != "linux", reason="systemd is Linux-only")
def test_systemd_status_uses_instance_unit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(systemd.shutil, "which", lambda name: "/usr/bin/systemctl")

    class Completed:
        stdout = "LoadState=loaded\nActiveState=active\nSubState=running\nUnitFileState=enabled\n"

    captured: list[list[str]] = []

    def fake_run(args: list[str], **kwargs: Any) -> Completed:
        captured.append(args)
        return Completed()

    monkeypatch.setattr(systemd.subprocess, "run", fake_run)
    result = systemd.service_status(instance_id="sales-a")
    assert result["unit"] == "comex-worker@sales-a.service"
    assert result["instance_id"] == "sales-a"
    assert result["installed"] is True and result["active"] == "active"
    assert captured and captured[0][2] == "comex-worker@sales-a.service"


@pytest.mark.skipif(sys.platform != "linux", reason="systemd is Linux-only")
def test_systemd_status_rejects_invalid_instance() -> None:
    with pytest.raises(WorkerRuntimeError, match="invalid instance_id"):
        systemd.service_status(instance_id="Bad_ID")


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX permissions are Linux-only")
async def test_doctor_flags_instance_conflicts_and_unsafe_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMEX_WORKER_CREDENTIAL_PATH", str(tmp_path / "absent-credential.json"))
    account = os.environ.get("USER") or "root"
    path_a, config_a = _copy_instance_config(
        tmp_path,
        instance_id="sales-a",
        control_port=8811,
        mutate=lambda raw: raw["host"].__setitem__("service_account", account),
    )
    path_b, config_b = _copy_instance_config(
        tmp_path,
        instance_id="sales-b",
        control_port=8811,
        mutate=lambda raw: raw["host"].__setitem__("service_account", account),
    )
    del path_b, config_b
    os.chmod(config_a.host.state_dir, 0o700)
    os.chmod(path_a, 0o640)
    result = await run_doctor(config_a, offline=True)
    checks = {check["name"]: check for check in result["checks"]}
    assert result["healthy"] is False
    assert checks["instance_preflight"]["status"] == "fail"
    assert "control_port 8811" in checks["instance_preflight"]["detail"]
    assert checks["state_permissions"]["status"] == "pass"
    assert checks["config_permissions"]["status"] == "pass"


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX permissions are Linux-only")
async def test_doctor_flags_insecure_state_and_config_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COMEX_WORKER_CREDENTIAL_PATH", str(tmp_path / "absent-credential.json"))
    account = os.environ.get("USER") or "root"
    path, config = _copy_instance_config(
        tmp_path,
        instance_id="sales-a",
        control_port=8812,
        mutate=lambda raw: raw["host"].__setitem__("service_account", account),
    )
    os.chmod(path, 0o644)
    config.host.state_dir.chmod(0o755)
    result = await run_doctor(config, offline=True)
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["state_permissions"]["status"] == "fail"
    assert checks["config_permissions"]["status"] == "fail"


@pytest.mark.skipif(sys.platform != "linux", reason="POSIX permissions are Linux-only")
async def test_doctor_validates_credential_permissions_and_ca_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = os.environ.get("USER") or "root"
    base_credential_path = tmp_path / "credentials" / "credential.json"
    credential_path = worker_credential_path(base_credential_path)
    ca_path = tmp_path / "invalid-ca.pem"
    ca_path.write_text("not a certificate\n", encoding="utf-8")
    path, config = _copy_instance_config(
        tmp_path,
        instance_id="sales-a",
        control_port=8813,
        mutate=lambda raw: (
            raw["host"].__setitem__("service_account", account),
            raw["conductor"].__setitem__("credential_ref", f"file:{base_credential_path}"),
            raw["conductor"].__setitem__("ca_bundle", str(ca_path)),
        ),
    )
    os.chmod(config.host.state_dir, 0o700)
    os.chmod(path, 0o640)
    write_credential(credential_path)
    os.chmod(credential_path.parent, 0o700)
    result = await run_doctor(config, offline=True)
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["credential_permissions"]["status"] == "pass"
    assert checks["ca_bundle"]["status"] == "fail"
    assert result["healthy"] is False
    # Wrong mode is reported without exposing any key material.
    os.chmod(credential_path, 0o644)
    result_bad = await run_doctor(config, offline=True)
    checks_bad = {check["name"]: check for check in result_bad["checks"]}
    assert checks_bad["credential_permissions"]["status"] == "fail"
    rendered = json.dumps(result_bad)
    assert "cw_" not in rendered
    assert "api_key" not in rendered
