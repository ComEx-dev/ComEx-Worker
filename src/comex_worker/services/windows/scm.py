from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from comex_worker.core.config import AppConfig
from comex_worker.core.errors import WorkerRuntimeError

SERVICE_NAME = "ComExWorker"
DISPLAY_NAME = "ComEx Worker Supervisor"
DESCRIPTION = "ComEx secure outbound worker supervisor"
CONFIG_POINTER_NAME = "service-config.json"


def service_config_dir() -> Path:
    program_data = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
    return Path(program_data) / "ComEx" / "Worker"


def config_pointer_path() -> Path:
    return service_config_dir() / CONFIG_POINTER_NAME


def write_service_config_pointer(config_path: Path) -> Path:
    pointer = config_pointer_path()
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(
        json.dumps({"config_path": str(Path(config_path).resolve())}, indent=2) + "\n",
        encoding="utf-8",
    )
    return pointer


def resolve_service_config_path() -> Path:
    env_path = os.environ.get("COMEX_WORKER_CONFIG")
    if env_path:
        return Path(env_path)
    pointer = config_pointer_path()
    try:
        raw = json.loads(pointer.read_text(encoding="utf-8"))
        path = raw["config_path"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise WorkerRuntimeError(
            "Windows service configuration pointer is missing; reinstall the service with --config"
        ) from exc
    if not isinstance(path, str) or not path:
        raise WorkerRuntimeError("Windows service configuration pointer is invalid")
    return Path(path)


def _require_windows() -> None:
    if sys.platform != "win32":
        raise WorkerRuntimeError("Windows service management is only available on Windows")


def _pythonservice_exe(*, require_exists: bool = True) -> Path:
    candidate = Path(sys.exec_prefix) / "Scripts" / "pythonservice.exe"
    if require_exists and not candidate.is_file():
        raise WorkerRuntimeError(
            "pywin32 pythonservice.exe was not found; install pywin32 in the service Python environment"
        )
    return candidate


def _parse_sc_output(output: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("STATE") and ":" in stripped:
            tokens = stripped.split(":", 1)[1].split()
            if tokens:
                parsed["state"] = tokens[-1]
        elif stripped.startswith("START_TYPE") and ":" in stripped:
            tokens = stripped.split(":", 1)[1].split()
            if tokens:
                parsed["start_type"] = tokens[0]
    return parsed


def install_service(
    config: AppConfig,
    config_path: Path,
    *,
    dry_run: bool = False,
    start: bool = True,
    env_file: str | None = None,
) -> dict[str, Any]:
    del env_file
    _require_windows()
    python_class = "comex_worker.services.windows.service.ComexWorkerService"
    python_service = _pythonservice_exe(require_exists=not dry_run)
    account = config.host.service_account
    plan: dict[str, Any] = {
        "platform": "windows",
        "dry_run": dry_run,
        "service_name": SERVICE_NAME,
        "python_class": python_class,
        "pythonservice": str(python_service),
        "config_pointer": str(config_pointer_path()),
        "config_path": str(Path(config_path).resolve()),
        "start_type": "automatic",
        "recovery": ["restart:5s", "restart:15s", "restart:60s", "no-action"],
        "service_account": account or "LocalSystem (not recommended for production)",
        "start_after_install": start,
    }
    if dry_run:
        return plan
    import win32service
    import win32serviceutil

    service_password: str | None = None
    if account:
        service_password = os.environ.get("COMEX_WINDOWS_SERVICE_PASSWORD")
        if not service_password:
            raise WorkerRuntimeError(
                "Set COMEX_WINDOWS_SERVICE_PASSWORD for the configured service account before installing"
            )
    write_service_config_pointer(config_path)
    try:
        win32serviceutil.InstallService(
            pythonClassString=python_class,
            serviceName=SERVICE_NAME,
            displayName=DISPLAY_NAME,
            startType=win32service.SERVICE_AUTO_START,
            exeName=str(python_service),
            description=DESCRIPTION,
            userName=account,
            password=service_password,
        )
        _configure_recovery()
        if start:
            win32serviceutil.StartService(SERVICE_NAME)
    except Exception as exc:
        raise WorkerRuntimeError(
            "Windows service installation failed; verify administrator rights and service account logon rights"
        ) from exc
    plan["installed"] = True
    return plan


def _configure_recovery() -> None:
    import win32service

    scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    try:
        handle = win32service.OpenService(scm, SERVICE_NAME, win32service.SERVICE_CHANGE_CONFIG)
        try:
            actions = [
                (win32service.SC_ACTION_RESTART, 5000),
                (win32service.SC_ACTION_RESTART, 15000),
                (win32service.SC_ACTION_RESTART, 60000),
                (win32service.SC_ACTION_NONE, 0),
            ]
            win32service.ChangeServiceConfig2(
                handle,
                win32service.SERVICE_CONFIG_FAILURE_ACTIONS,
                {
                    "ResetPeriod": 86400,
                    "RebootMsg": None,
                    "Command": None,
                    "Actions": actions,
                },
            )
        finally:
            win32service.CloseServiceHandle(handle)
    finally:
        win32service.CloseServiceHandle(scm)


def uninstall_service(
    config: AppConfig,
    *,
    dry_run: bool = False,
    unit_dir: Path | None = None,
) -> dict[str, Any]:
    del config, unit_dir
    _require_windows()
    plan: dict[str, Any] = {
        "platform": "windows",
        "dry_run": dry_run,
        "service_name": SERVICE_NAME,
        "config_pointer": str(config_pointer_path()),
        "steps": ["stop service", "remove SCM registration", "remove config pointer"],
    }
    if dry_run:
        return plan
    import win32serviceutil

    try:
        try:
            win32serviceutil.StopService(SERVICE_NAME)
        except Exception:
            pass
        win32serviceutil.RemoveService(SERVICE_NAME)
    except Exception as exc:
        raise WorkerRuntimeError(
            "Windows service removal failed; verify administrator rights"
        ) from exc
    try:
        config_pointer_path().unlink(missing_ok=True)
    except OSError:
        pass
    plan["uninstalled"] = True
    return plan


def service_status() -> dict[str, Any]:
    _require_windows()
    try:
        query = subprocess.run(
            ["sc.exe", "query", SERVICE_NAME],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        config_query = subprocess.run(
            ["sc.exe", "qc", SERVICE_NAME],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return {
            "platform": "windows",
            "service_name": SERVICE_NAME,
            "installed": False,
            "state": "unknown",
        }
    installed = query.returncode == 0
    parsed = _parse_sc_output(query.stdout) if installed else {}
    config_parsed = _parse_sc_output(config_query.stdout) if config_query.returncode == 0 else {}
    return {
        "platform": "windows",
        "service_name": SERVICE_NAME,
        "installed": installed,
        "state": parsed.get("state", "UNKNOWN" if installed else "NOT_INSTALLED"),
        "start_type": config_parsed.get("start_type", "unknown"),
        "detail": "state reported by sc.exe" if installed else "service not registered",
    }
