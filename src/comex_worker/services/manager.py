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
) -> dict[str, Any]:
    if sys.platform == "linux":
        return systemd.install_service(
            config,
            config_path,
            dry_run=dry_run,
            start=start,
            env_file=env_file or systemd.DEFAULT_ENV_FILE,
            unit_dir=unit_dir or systemd.DEFAULT_UNIT_DIR,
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
        return systemd.uninstall_service(
            config, dry_run=dry_run, unit_dir=unit_dir or systemd.DEFAULT_UNIT_DIR
        )
    if sys.platform == "win32":
        return scm.uninstall_service(config, dry_run=dry_run)
    raise WorkerRuntimeError("Service removal is supported on Windows and systemd Linux only")


def service_status() -> dict[str, Any]:
    if sys.platform == "linux":
        return systemd.service_status()
    if sys.platform == "win32":
        return scm.service_status()
    return {
        "platform": sys.platform,
        "supported": False,
        "installed": False,
        "detail": "unsupported OS",
    }
