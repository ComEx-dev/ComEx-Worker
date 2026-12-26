from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from comex_worker.core.config import AppConfig
from comex_worker.core.errors import WorkerRuntimeError
from comex_worker.services.linux import systemd
from comex_worker.services.windows import scm


def install_service(
    config: AppConfig,
    config_path: Path,
    *,
    dry_run: bool = False,
    start: bool = True,
    env_file: Path | None = None,
    unit_dir: Path | None = None,
    credential_source: Path | None = None,
) -> dict[str, Any]:
    if sys.platform == "linux":
        return systemd.install_service(
            config,
            config_path,
            dry_run=dry_run,
            start=start,
            env_file=env_file,
            unit_dir=unit_dir,
            credential_source=credential_source,
        )
    if sys.platform == "win32":
        return scm.install_service(
            config,
            config_path,
            dry_run=dry_run,
            start=start,
            env_file=str(env_file) if env_file else None,
        )
    raise WorkerRuntimeError("Service installation is supported on Windows and systemd Linux only")


def uninstall_service(
    config: AppConfig,
    *,
    dry_run: bool = False,
    unit_dir: Path | None = None,
) -> dict[str, Any]:
    if sys.platform == "linux":
        return systemd.uninstall_service(config, dry_run=dry_run, unit_dir=unit_dir)
    if sys.platform == "win32":
        return scm.uninstall_service(config, dry_run=dry_run)
    raise WorkerRuntimeError("Service removal is supported on Windows and systemd Linux only")


def start_service(config: AppConfig, *, dry_run: bool = False) -> dict[str, Any]:
    if sys.platform == "linux":
        return systemd.start_service(config, dry_run=dry_run)
    raise WorkerRuntimeError("Service start is supported on systemd Linux only")


def stop_service(config: AppConfig, *, dry_run: bool = False) -> dict[str, Any]:
    if sys.platform == "linux":
        return systemd.stop_service(config, dry_run=dry_run)
    raise WorkerRuntimeError("Service stop is supported on systemd Linux only")


def restart_service(config: AppConfig, *, dry_run: bool = False) -> dict[str, Any]:
    if sys.platform == "linux":
        return systemd.restart_service(config, dry_run=dry_run)
    raise WorkerRuntimeError("Service restart is supported on systemd Linux only")


def service_status(
    config: AppConfig | None = None,
    *,
    instance_id: str | None = None,
) -> dict[str, Any]:
    if sys.platform == "linux":
        return systemd.service_status(config, instance_id=instance_id)
    if sys.platform == "win32":
        return scm.service_status()
    return {
        "platform": sys.platform,
        "supported": False,
        "installed": False,
        "detail": "unsupported OS",
    }
