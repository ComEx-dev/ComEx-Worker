from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from comex_worker.core.config import load_config
from comex_worker.services import manager as service_manager
from comex_worker.services.linux import systemd
from comex_worker.services.windows import scm as windows_scm
from comex_worker.supervisor.lock import InstanceLock
from tests.helpers import write_project


def test_instance_lock_prevents_duplicate_supervisors(tmp_path: Path) -> None:
    path = tmp_path / "supervisor.lock"
    first = InstanceLock(path)
    second = InstanceLock(path)
    assert first.acquire() is True
    assert second.acquire() is False
    assert first.acquire() is False
    first.release()
    assert second.acquire() is True
    second.release()
    assert first.acquire() is True
    first.release()


@pytest.mark.skipif(sys.platform != "linux", reason="systemd is Linux-only")
def test_systemd_unit_rendering_has_hardening_and_no_secrets(dev_project: Any) -> None:
    config = dev_project.config.model_copy(deep=True)
    config.host.service_account = "comex-worker"
    config.host.service_group = "comex-worker"
    config.supervisor.memory_max_mb = 1024
    unit = systemd.render_unit(
        config,
        dev_project.config_path,
        env_file=Path("/etc/comex-worker/comex-worker.env"),
        executable=["/opt/comex-worker/venv/bin/comex-worker"],
    )
    assert "User=comex-worker" in unit
    assert "Group=comex-worker" in unit
    assert "EnvironmentFile=-/etc/comex-worker/comex-worker.env" in unit
    assert f"--config {dev_project.config_path.resolve()}" in unit
    assert "supervisor run" in unit
    assert "Restart=on-failure" in unit
    assert "TimeoutStopSec=" in unit
    assert "NoNewPrivileges=true" in unit
    assert "ProtectSystem=strict" in unit
    assert "StateDirectory=comex-worker/default" in unit
    assert "SyslogIdentifier=comex-worker-default" in unit
    assert "RestartPreventExitStatus=2" in unit
    assert "MemoryMax=1024M" in unit
    assert "COMEX_WORKER_PASSWORD" not in unit
    assert "password" not in unit.lower()
    assert "StandardOutput=journal" in unit
    assert "WantedBy=multi-user.target" in unit


def test_systemd_install_and_uninstall_dry_run(dev_project: Any, tmp_path: Path) -> None:
    if sys.platform != "linux":
        pytest.skip("systemd dry-run is Linux")
    unit_dir = tmp_path / "systemd"
    install = service_manager.install_service(
        dev_project.config,
        dev_project.config_path,
        dry_run=True,
        start=False,
        env_file=tmp_path / "env",
        unit_dir=unit_dir,
    )
    assert install["dry_run"] is True
    assert install.get("installed", True)
    assert "unit_content" in install
    assert not unit_dir.exists()
    uninstall = service_manager.uninstall_service(
        dev_project.config, dry_run=True, unit_dir=unit_dir
    )
    assert uninstall["dry_run"] is True
    assert "uninstalled" not in uninstall


def test_windows_service_plan_requires_windows(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    config = load_config(path)
    plan = windows_scm.install_service(config, path, dry_run=True)
    assert plan["service_name"] == "ComExWorker-default"
    assert plan["instance_id"] == "default"
    assert plan["dry_run"] is True
    assert plan["preflight"]["ok"] is False
    if sys.platform != "win32":
        with pytest.raises(Exception):
            windows_scm.install_service(config, path, dry_run=False)
        with pytest.raises(Exception):
            windows_scm.service_status()


def test_unsupported_service_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service_manager.sys, "platform", "darwin")
    result = service_manager.service_status()
    assert result["supported"] is False


def test_worker_log_file_naming(tmp_path: Path) -> None:
    from comex_worker.observability.logging import worker_log_file

    assert worker_log_file(None, "worker-1") is None
    assert (
        worker_log_file(tmp_path / "comex-worker.log", "worker-1")
        == tmp_path / "comex-worker-worker-1.log"
    )
    assert (
        worker_log_file(tmp_path / "comex-worker.log", "../bad id")
        == tmp_path / "comex-worker-.._bad_id.log"
    )
