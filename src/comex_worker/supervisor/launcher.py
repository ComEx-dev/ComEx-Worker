from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from comex_worker.core.config import AppConfig
from comex_worker.core.constants import default_config_path
from comex_worker.core.errors import ConfigError, WorkerRuntimeError
from comex_worker.supervisor.control import supervisor_health


def supervisor_command() -> list[str]:
    return [
        sys.executable,
        "-m",
        "comex_worker",
        "supervisor",
        "run",
    ]


def ensure_supervisor(
    config: AppConfig,
    config_path: Path | None,
    *,
    timeout_seconds: float = 20.0,
) -> bool:
    """Return True when a supervisor answers; start a detached one if absent."""
    if supervisor_health(config, timeout=0.5):
        return True
    if not config.supervisor.control_enabled:
        raise WorkerRuntimeError(
            "Supervisor control is disabled in configuration; management commands cannot reach the supervisor"
        )
    resolved = (config_path or default_config_path()).expanduser().resolve()
    if not resolved.is_file():
        raise ConfigError(f"Configuration file is missing: {resolved}")
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
        "cwd": str(resolved.parent),
        "env": env,
    }
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        kwargs["creationflags"] = creationflags
    else:
        kwargs["start_new_session"] = True
    process = subprocess.Popen(supervisor_command(), **kwargs)
    deadline = time.monotonic() + max(1.0, timeout_seconds)
    while time.monotonic() < deadline:
        code = process.poll()
        if code is not None:
            raise WorkerRuntimeError(
                f"Supervisor exited during startup with code {code}; check configured logs"
            )
        if supervisor_health(config, timeout=0.4):
            return True
        time.sleep(0.2)
    raise WorkerRuntimeError(
        "Supervisor did not become ready in time; check configured logs and control port"
    )
