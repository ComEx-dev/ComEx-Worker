from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from comex_worker.core.config import AppConfig, load_config
from comex_worker.core.errors import ComexError, WorkerRuntimeError
from comex_worker.security.credentials import default_credential_path

SERVICE_PREFIX = "ComExWorker"
SERVICE_NAME = "ComExWorker-default"
DISPLAY_NAME = "ComEx Worker Supervisor (default)"
DESCRIPTION = "ComEx secure outbound worker supervisor"
CONFIG_POINTER_NAME = "service-config.json"
CONFIG_FILENAME = "comex-worker.yaml"
EVENT_LOG_SOURCE = "ComEx-Worker"
EVENT_LOG_REGISTRY_PATH = (
    rf"SYSTEM\CurrentControlSet\Services\EventLog\Application\{EVENT_LOG_SOURCE}"
)
INSTANCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}$")
ADMIN_SID = "S-1-5-32-544"
SYSTEM_SID = "S-1-5-18"
ADMIN_ALIASES = (ADMIN_SID, f"*{ADMIN_SID}", "BUILTIN\\Administrators", "Administrators")
SYSTEM_ALIASES = (SYSTEM_SID, f"*{SYSTEM_SID}", "NT AUTHORITY\\SYSTEM", "SYSTEM")
RIGHTS_ORDER = {"R": 1, "RX": 2, "M": 3, "F": 4}


@dataclass(frozen=True, slots=True)
class _InstanceDescriptor:
    instance_id: str
    config_path: Path
    state_dir: Path
    control_port: int | None
    credential_path: Path | None


def _require_instance(instance_id: str) -> str:
    if not INSTANCE_ID_RE.fullmatch(instance_id):
        raise WorkerRuntimeError("Windows service instance id is invalid")
    return instance_id


def _require_windows() -> None:
    if sys.platform != "win32":
        raise WorkerRuntimeError("Windows service management is only available on Windows")


def program_data_dir() -> Path:
    value = os.environ.get("PROGRAMDATA") or r"C:\ProgramData"
    return Path(value)


def instances_root() -> Path:
    return program_data_dir() / "ComEx" / "Worker" / "instances"


def instance_root(instance_id: str = "default") -> Path:
    return instances_root() / _require_instance(instance_id)


def service_name_for(instance_id: str = "default") -> str:
    return f"{SERVICE_PREFIX}-{_require_instance(instance_id)}"


def display_name_for(instance_id: str = "default") -> str:
    return f"ComEx Worker Supervisor ({_require_instance(instance_id)})"


def instance_from_service_name(service_name: str) -> str:
    prefix = f"{SERVICE_PREFIX}-"
    if not service_name.startswith(prefix):
        raise WorkerRuntimeError("Unexpected Windows service name")
    return _require_instance(service_name[len(prefix) :])


def service_config_dir(instance_id: str = "default") -> Path:
    return instance_root(instance_id)


def config_pointer_path(instance_id: str = "default") -> Path:
    return instance_root(instance_id) / CONFIG_POINTER_NAME


def default_config_path(instance_id: str = "default") -> Path:
    return instance_root(instance_id) / CONFIG_FILENAME


def default_state_dir(instance_id: str = "default") -> Path:
    return instance_root(instance_id) / "state"


def default_log_dir(instance_id: str = "default") -> Path:
    return instance_root(instance_id) / "logs"


def default_log_file(instance_id: str = "default") -> Path:
    return default_log_dir(instance_id) / "comex-worker.log"


def default_queries_dir(instance_id: str = "default") -> Path:
    return instance_root(instance_id) / "queries"


def write_service_config_pointer(config_path: Path, instance_id: str = "default") -> Path:
    pointer = config_pointer_path(instance_id)
    pointer.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(
            {"instance_id": instance_id, "config_path": str(Path(config_path).resolve())}, indent=2
        )
        + "\n"
    )
    temporary = pointer.with_name(f"{pointer.name}.tmp")
    temporary.write_text(payload, encoding="utf-8")
    os.replace(temporary, pointer)
    return pointer


def resolve_service_config_path(service_name: str | None = None) -> Path:
    env_path = os.environ.get("COMEX_WORKER_CONFIG")
    if env_path:
        return Path(env_path)
    instance = instance_from_service_name(service_name) if service_name else "default"
    pointer = config_pointer_path(instance)
    try:
        raw = json.loads(pointer.read_text(encoding="utf-8"))
        path = raw["config_path"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise WorkerRuntimeError(
            "Windows service configuration pointer is missing; reinstall the service with --config"
        ) from exc
    if not isinstance(path, str) or not path:
        raise WorkerRuntimeError("Windows service configuration pointer is invalid")
    pointer_instance = raw.get("instance_id")
    if pointer_instance is not None and pointer_instance != instance:
        raise WorkerRuntimeError("Windows service configuration pointer instance mismatch")
    return Path(path)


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
        if ":" not in stripped:
            continue
        key, value = stripped.split(":", 1)
        key = key.strip().upper()
        tokens = value.split()
        if not tokens:
            continue
        if key == "STATE":
            parsed["state"] = tokens[-1]
        elif key == "START_TYPE":
            parsed["start_type"] = tokens[-1]
        elif key == "SERVICE_START_NAME":
            parsed["service_account"] = " ".join(tokens)
    return parsed


def _run_command(command: list[str], timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorkerRuntimeError("Windows service command could not be executed") from exc


def _credential_path(config: AppConfig) -> Path | None:
    ref = config.conductor.credential_ref
    if ":" not in ref:
        raise WorkerRuntimeError("conductor.credential_ref is invalid for a Windows service")
    scheme, target = ref.split(":", 1)
    if scheme == "credential":
        return default_credential_path(instance_id=config.host.instance_id)
    if scheme in {"file", "dpapi"}:
        return Path(target)
    return None


def _resolve_installed_config(config: AppConfig) -> Path:
    configured = config.source_path
    if configured is not None:
        return Path(configured).resolve()
    return default_config_path(config.host.instance_id)


def _descriptor(config: AppConfig, config_path: Path) -> _InstanceDescriptor:
    return _InstanceDescriptor(
        instance_id=config.host.instance_id,
        config_path=Path(config_path).resolve(),
        state_dir=config.host.state_dir.resolve(),
        control_port=config.supervisor.control_port if config.supervisor.control_enabled else None,
        credential_path=_credential_path(config),
    )


def _scan_sibling_configs(
    current_config_path: Path,
) -> tuple[list[tuple[Path, AppConfig]], list[Path]]:
    root = instances_root()
    current = current_config_path.resolve()
    found: list[tuple[Path, AppConfig]] = []
    invalid: list[Path] = []
    candidates: list[Path] = []
    if root.is_dir():
        candidates.extend(sorted(root.glob(f"*/{CONFIG_FILENAME}")))
    parent = current.parent
    if parent.is_dir():
        candidates.extend(sorted(parent.glob("*.yaml")))
        candidates.extend(sorted(parent.glob("*.yml")))
        candidates.extend(sorted(parent.glob(f"instances/*/{CONFIG_FILENAME}")))
    seen: set[Path] = set()
    for path in candidates:
        resolved = path.resolve()
        if resolved in seen or resolved == current:
            continue
        seen.add(resolved)
        try:
            found.append((resolved, load_config(resolved)))
        except (ComexError, ValueError):
            invalid.append(resolved)
    return found, invalid


def _account_key(value: str | None) -> str:
    if value is None:
        return ""
    key = value.strip().casefold()
    return key[2:] if key.startswith(".\\") else key


def preflight_windows(config: AppConfig, config_path: Path) -> dict[str, Any]:
    issues: list[str] = []
    warnings: list[str] = []
    instance = _require_instance(config.host.instance_id)
    account = config.host.service_account
    if not account:
        issues.append("host.service_account is required for a dedicated non-admin service account")
    else:
        normalized = account.strip().lower()
        if normalized in {"localsystem", "local system", ".\\localsystem", "system"} or (
            normalized.endswith("\\system") and normalized.startswith("nt authority")
        ):
            issues.append("host.service_account must not be LocalSystem or SYSTEM")
        if normalized in {"administrators", "builtin\\administrators"}:
            issues.append("host.service_account must not be Administrators")
    if not config.logging.event_log:
        warnings.append("logging.event_log is disabled; Windows Event Log output is not enabled")
    current = _descriptor(config, config_path)
    siblings, invalid = _scan_sibling_configs(current.config_path)
    for path in invalid:
        issues.append(f"sibling configuration is invalid: {path}")
    for sibling_path, sibling_config in siblings:
        sibling = _descriptor(sibling_config, sibling_path)
        if sibling.instance_id == current.instance_id:
            issues.append(
                f"instance_id {instance!r} is already configured in {sibling.config_path}"
            )
            continue
        current_account_key = _account_key(account)
        sibling_account_key = _account_key(sibling_config.host.service_account)
        if current_account_key and current_account_key == sibling_account_key:
            issues.append(f"service_account is shared with {sibling.config_path}")
        if str(sibling.state_dir).casefold() == str(current.state_dir).casefold():
            issues.append(f"state_dir is shared with {sibling.config_path}")
        if (
            sibling.control_port is not None
            and current.control_port is not None
            and sibling.control_port == current.control_port
        ):
            issues.append(f"control_port is shared with {sibling.config_path}")
        if (
            sibling.credential_path is not None
            and current.credential_path is not None
            and str(sibling.credential_path).casefold() == str(current.credential_path).casefold()
        ):
            issues.append(f"credential path is shared with {sibling.config_path}")
    return {
        "ok": not issues,
        "instance_id": instance,
        "service_name": service_name_for(instance),
        "issues": issues,
        "warnings": warnings,
        "scanned": len(siblings),
    }


def _acl_targets(config: AppConfig, config_path: Path) -> dict[str, dict[str, Any]]:
    targets: dict[str, dict[str, Any]] = {}

    def add(path: Path, kind: str, rights: str, *, create: bool = False) -> None:
        resolved = Path(path).expanduser()
        if resolved.parent == resolved:
            return
        key = str(resolved).casefold()
        existing = targets.get(key)
        if existing is not None:
            existing_rank = RIGHTS_ORDER.get(existing["service_account_rights"], 0)
            new_rank = RIGHTS_ORDER[rights]
            if new_rank > existing_rank:
                existing["service_account_rights"] = rights
            existing["create"] = existing["create"] or create
            return
        targets[key] = {
            "path": str(resolved),
            "kind": kind,
            "service_account_rights": rights,
            "create": create,
        }

    instance = config.host.instance_id
    root = instance_root(instance)
    add(root, "directory", "RX", create=True)
    add(Path(config_path), "file", "M")
    # Enrollment replaces the instance config atomically, so the service account
    # needs create/delete rights in the config directory; it remains restricted to
    # the service account, Administrators and SYSTEM.
    add(Path(config_path).parent, "directory", "M", create=True)
    add(config_pointer_path(instance), "file", "R")
    add(config.host.state_dir, "directory", "M", create=True)
    add(default_log_dir(instance), "directory", "M", create=True)
    if config.logging.file is not None:
        add(config.logging.file, "file", "M")
        add(config.logging.file.parent, "directory", "M", create=True)
    credential_path = _credential_path(config)
    if credential_path is not None:
        add(credential_path, "file", "M")
        add(credential_path.parent, "directory", "M", create=True)
    queries_dir = config.host.queries_dir or default_queries_dir(instance)
    add(queries_dir, "directory", "RX", create=True)
    if config.conductor.ca_bundle is not None:
        add(config.conductor.ca_bundle, "file", "R")
        add(config.conductor.ca_bundle.parent, "directory", "RX")
    return targets


def acl_specs(config: AppConfig, config_path: Path) -> list[dict[str, Any]]:
    return list(_acl_targets(config, config_path).values())


def _principal_aliases(principal: str) -> tuple[str, ...]:
    normalized = principal.strip().lstrip("*")
    return (principal.strip(), normalized, f"*{normalized}")


def _account_aliases(account: str) -> tuple[str, ...]:
    aliases = [account]
    if sys.platform == "win32":
        aliases.extend(_windows_account_aliases(account))
    return tuple(dict.fromkeys(aliases))


def _lookup_account_sid(account: str) -> Any:
    import win32security

    names = [account]
    if account.startswith(".\\"):
        names.append(account[2:])
    last_error: Exception | None = None
    for name in names:
        try:
            sid, _domain, _account_type = win32security.LookupAccountName(None, name)
            return sid
        except Exception as exc:
            last_error = exc
    raise WorkerRuntimeError(
        "Unable to resolve the configured Windows service account"
    ) from last_error


def _windows_account_aliases(account: str) -> tuple[str, ...]:
    try:
        import win32security

        sid = _lookup_account_sid(account)
        resolved = [win32security.ConvertSidToStringSid(sid)]
        name, domain, _account_type = win32security.LookupAccountSid(None, sid)
        resolved.extend([name, domain + "\\" + name])
        return tuple(resolved)
    except Exception:
        return ()


def _account_principal(account: str) -> str:
    if sys.platform == "win32":
        import win32security

        sid = _lookup_account_sid(account)
        return f"*{win32security.ConvertSidToStringSid(sid)}"
    return account


def _entry_matches(actual: str, aliases: tuple[str, ...]) -> bool:
    actual_norm = actual.strip().lstrip("*").casefold()
    for alias in aliases:
        alias_norm = alias.strip().lstrip("*").casefold()
        if not alias_norm:
            continue
        if actual_norm == alias_norm:
            return True
    return False


def _rights_sufficient(flags: list[str], required: str) -> bool:
    tokens = {flag.upper() for flag in flags if flag.upper() not in {"OI", "CI", "I", "NP"}}
    if required == "F":
        return "F" in tokens
    if required == "M":
        return bool(tokens & {"M", "F"})
    if required == "RX":
        return bool(tokens & {"RX", "M", "F"})
    return bool(tokens & {"R", "RX", "M", "F"})


def _parse_icacls_output(path: Path, output: str) -> list[tuple[str, list[str]]]:
    path_text = str(path)
    entries: list[tuple[str, list[str]]] = []
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.casefold().startswith(path_text.casefold()):
            line = line[len(path_text) :].strip()
        match = re.match(r"^(?P<name>.+?):(?P<flags>(?:\([^)]*\))+)$", line)
        if match is None:
            continue
        flags = re.findall(r"\(([^)]*)\)", match.group("flags"))
        entries.append((match.group("name").strip(), flags))
    return entries


def verify_acls(config: AppConfig, config_path: Path, *, strict_files: bool = True) -> list[str]:
    _require_windows()
    issues: list[str] = []
    account = config.host.service_account
    service_aliases = _account_aliases(account) if account else ()
    role_aliases = {
        "administrators": ADMIN_ALIASES,
        "system": SYSTEM_ALIASES,
        "service_account": service_aliases,
    }
    specs = acl_specs(config, config_path)
    managed_dirs = {
        str(Path(spec["path"])).casefold() for spec in specs if spec["kind"] == "directory"
    }
    for spec in specs:
        path = Path(spec["path"])
        kind = spec["kind"]
        if kind == "directory" and not path.is_dir():
            issues.append(f"managed directory is missing: {path}")
            continue
        if kind == "file" and not path.is_file():
            if strict_files:
                issues.append(f"managed file is missing: {path}")
            continue
        result = _run_command(["icacls", str(path)], timeout=30.0)
        if result.returncode != 0:
            issues.append(f"ACLs could not be read for {path}")
            continue
        entries = _parse_icacls_output(path, result.stdout)
        if not entries:
            issues.append(f"no ACL entries were reported for {path}")
            continue
        if any("I" in flags for _name, flags in entries) and (
            kind == "directory" or str(path.parent).casefold() not in managed_dirs
        ):
            issues.append(f"inherited ACL entries remain on {path}")
        expected_roles = spec["service_account_rights"]
        for role, aliases in role_aliases.items():
            required = "F" if role in {"administrators", "system"} else expected_roles
            matching = [flags for name, flags in entries if _entry_matches(name, aliases)]
            if not matching:
                issues.append(f"required principal {role} is missing from ACLs on {path}")
                continue
            if not any(_rights_sufficient(flags, required) for flags in matching):
                issues.append(f"principal {role} has insufficient rights on {path}")
        known_aliases = tuple(alias for aliases in role_aliases.values() for alias in aliases)
        for name, _flags in entries:
            if not _entry_matches(name, known_aliases):
                issues.append(f"unexpected principal is present in ACLs on {path}")
    return issues


def apply_acls(config: AppConfig, config_path: Path) -> list[dict[str, Any]]:
    _require_windows()
    account = config.host.service_account
    if not account:
        raise WorkerRuntimeError("Windows service ACLs require host.service_account")
    service_principal = _account_principal(account)
    specs = acl_specs(config, config_path)
    for spec in specs:
        path = Path(spec["path"])
        if spec["kind"] == "directory" and spec["create"]:
            path.mkdir(parents=True, exist_ok=True)
        if spec["kind"] == "file" and not path.exists():
            continue
        if spec["kind"] == "directory" and not path.is_dir():
            continue
        flags = "(OI)(CI)" if spec["kind"] == "directory" else ""
        args = ["icacls", str(path), "/inheritance:r", "/grant:r"]
        args.append(f"*{ADMIN_SID}:{flags}F")
        args.append(f"*{SYSTEM_SID}:{flags}F")
        rights = spec["service_account_rights"]
        args.append(f"{service_principal}:{flags}{rights}")
        result = _run_command(args, timeout=60.0)
        if result.returncode != 0:
            raise WorkerRuntimeError(f"Applying Windows ACLs failed for {path}")
    issues = verify_acls(config, config_path, strict_files=False)
    if issues:
        raise WorkerRuntimeError("Windows ACL verification failed: " + "; ".join(issues[:3]))
    return specs


def install_service(
    config: AppConfig,
    config_path: Path,
    *,
    dry_run: bool = False,
    start: bool = True,
    env_file: str | None = None,
) -> dict[str, Any]:
    del env_file
    instance = config.host.instance_id
    service_name = service_name_for(instance)
    account = config.host.service_account
    preflight = preflight_windows(config, config_path)
    python_class = "comex_worker.services.windows.service.ComexWorkerService"
    python_service = _pythonservice_exe(require_exists=not dry_run)
    log_file = config.logging.file or default_log_file(instance)
    credential_path = _credential_path(config)
    plan: dict[str, Any] = {
        "platform": "windows",
        "dry_run": dry_run,
        "instance_id": instance,
        "service_name": service_name,
        "display_name": display_name_for(instance),
        "python_class": python_class,
        "pythonservice": str(python_service),
        "config_pointer": str(config_pointer_path(instance)),
        "config_path": str(Path(config_path).resolve()),
        "state_dir": str(config.host.state_dir),
        "log_file": str(log_file),
        "credential_path": str(credential_path) if credential_path else None,
        "start_type": "automatic",
        "recovery": ["restart:5s", "restart:15s", "restart:60s", "no-action"],
        "service_account": account
        or "LocalSystem (not recommended for production; service_account required)",
        "start_after_install": start,
        "acl_targets": acl_specs(config, config_path),
        "preflight": preflight,
    }
    if dry_run:
        return plan
    _require_windows()
    if not preflight["ok"]:
        raise WorkerRuntimeError(
            "Windows service preflight failed: " + "; ".join(preflight["issues"])
        )
    if not account:
        raise WorkerRuntimeError("Windows service install requires host.service_account")
    service_password: str | None = None
    service_password = os.environ.get("COMEX_WINDOWS_SERVICE_PASSWORD")
    if not service_password:
        raise WorkerRuntimeError(
            "Set COMEX_WINDOWS_SERVICE_PASSWORD for the configured service account before installing"
        )
    try:
        instance_root(instance).mkdir(parents=True, exist_ok=True)
        Path(config_path).parent.mkdir(parents=True, exist_ok=True)
        config.host.state_dir.mkdir(parents=True, exist_ok=True)
        default_log_dir(instance).mkdir(parents=True, exist_ok=True)
        if credential_path is not None:
            credential_path.parent.mkdir(parents=True, exist_ok=True)
        write_service_config_pointer(config_path, instance)
        apply_acls(config, config_path)
        if config.logging.event_log:
            register_event_log_source()
        import win32service
        import win32serviceutil

        win32serviceutil.InstallService(
            pythonClassString=python_class,
            serviceName=service_name,
            displayName=display_name_for(instance),
            startType=win32service.SERVICE_AUTO_START,
            exeName=str(python_service),
            description=DESCRIPTION,
            userName=account,
            password=service_password,
        )
        _configure_recovery(service_name)
        if start:
            start_service(config)
    except ComexError:
        raise
    except Exception as exc:
        raise WorkerRuntimeError(
            "Windows service installation failed; verify administrator rights and service account logon rights"
        ) from exc
    plan["installed"] = True
    return plan


def _configure_recovery(service_name: str) -> None:
    import win32service

    scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_CONNECT)
    try:
        handle = win32service.OpenService(scm, service_name, win32service.SERVICE_CHANGE_CONFIG)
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


def register_event_log_source() -> bool:
    _require_windows()
    try:
        import win32evtlogutil

        win32evtlogutil.AddSourceToRegistry(EVENT_LOG_SOURCE)
    except Exception as exc:
        raise WorkerRuntimeError(
            "Windows Event Log source registration failed; install with administrator rights"
        ) from exc
    return True


def event_log_source_registered() -> bool:
    _require_windows()
    try:
        winreg: Any = __import__("winreg")
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, EVENT_LOG_REGISTRY_PATH)
        winreg.CloseKey(key)
        return True
    except OSError:
        return False


def current_is_admin() -> bool:
    _require_windows()
    try:
        ctypes: Any = __import__("ctypes")
        windll = ctypes.windll
        return bool(windll.shell32.IsUserAnAdmin())
    except Exception as exc:
        raise WorkerRuntimeError("Unable to determine administrative token state") from exc


def uninstall_service(
    config: AppConfig | None = None,
    *,
    dry_run: bool = False,
    unit_dir: Path | None = None,
    instance_id: str | None = None,
) -> dict[str, Any]:
    del unit_dir
    instance = instance_id or (config.host.instance_id if config else "default")
    service_name = service_name_for(instance)
    plan: dict[str, Any] = {
        "platform": "windows",
        "dry_run": dry_run,
        "instance_id": instance,
        "service_name": service_name,
        "config_pointer": str(config_pointer_path(instance)),
        "steps": ["stop service", "remove SCM registration", "remove config pointer"],
        "data_removed": False,
    }
    if dry_run:
        return plan
    _require_windows()
    query = _run_command(["sc.exe", "query", service_name], timeout=15.0)
    if query.returncode == 0:
        state = _parse_sc_output(query.stdout).get("state")
        if state != "STOPPED":
            stop_service(config, instance_id=instance)
        try:
            import win32serviceutil

            win32serviceutil.RemoveService(service_name)
        except Exception as exc:
            raise WorkerRuntimeError(
                "Windows service removal failed; verify administrator rights"
            ) from exc
    try:
        config_pointer_path(instance).unlink(missing_ok=True)
    except OSError:
        pass
    plan["uninstalled"] = True
    return plan


def service_status(
    config: AppConfig | None = None,
    *,
    instance_id: str | None = None,
) -> dict[str, Any]:
    _require_windows()
    instance = instance_id or (config.host.instance_id if config else "default")
    service_name = service_name_for(instance)
    query = _run_command(["sc.exe", "query", service_name], timeout=15.0)
    installed = query.returncode == 0
    parsed = _parse_sc_output(query.stdout) if installed else {}
    config_parsed: dict[str, str] = {}
    if installed:
        config_query = _run_command(["sc.exe", "qc", service_name], timeout=15.0)
        if config_query.returncode == 0:
            config_parsed = _parse_sc_output(config_query.stdout)
    return {
        "platform": "windows",
        "instance_id": instance,
        "service_name": service_name,
        "config_pointer": str(config_pointer_path(instance)),
        "installed": installed,
        "state": parsed.get("state", "UNKNOWN" if installed else "NOT_INSTALLED"),
        "start_type": config_parsed.get("start_type", "unknown"),
        "service_account": config_parsed.get("service_account"),
        "detail": "state reported by sc.exe" if installed else "service not registered",
    }


def _service_state(service_name: str) -> tuple[bool, str]:
    result = _run_command(["sc.exe", "query", service_name], timeout=15.0)
    if result.returncode != 0:
        return False, "NOT_INSTALLED"
    return True, _parse_sc_output(result.stdout).get("state", "UNKNOWN")


def _wait_for_state(service_name: str, target: str, wait_seconds: float) -> None:
    deadline = time.monotonic() + wait_seconds
    while True:
        installed, state = _service_state(service_name)
        if not installed:
            raise WorkerRuntimeError("Windows service is no longer registered")
        if state == target:
            return
        if time.monotonic() >= deadline:
            raise WorkerRuntimeError(f"Windows service did not reach {target} within the timeout")
        time.sleep(0.25)


def start_service(
    config: AppConfig | None = None,
    *,
    dry_run: bool = False,
    instance_id: str | None = None,
    wait_seconds: float | None = None,
) -> dict[str, Any]:
    instance = instance_id or (config.host.instance_id if config else "default")
    service_name = service_name_for(instance)
    timeout = wait_seconds if wait_seconds is not None else 60.0
    plan: dict[str, Any] = {
        "platform": "windows",
        "dry_run": dry_run,
        "action": "start",
        "instance_id": instance,
        "service_name": service_name,
        "wait_seconds": timeout,
    }
    if dry_run:
        return plan
    _require_windows()
    installed, state = _service_state(service_name)
    if not installed:
        raise WorkerRuntimeError("Windows service is not installed")
    if state != "RUNNING":
        result = _run_command(["sc.exe", "start", service_name], timeout=30.0)
        if result.returncode != 0:
            raise WorkerRuntimeError(
                "Windows service start failed; verify administrator rights and service state"
            )
        _wait_for_state(service_name, "RUNNING", timeout)
    plan["started"] = True
    plan["state"] = "RUNNING"
    return plan


def stop_service(
    config: AppConfig | None = None,
    *,
    dry_run: bool = False,
    instance_id: str | None = None,
    wait_seconds: float | None = None,
) -> dict[str, Any]:
    instance = instance_id or (config.host.instance_id if config else "default")
    service_name = service_name_for(instance)
    if wait_seconds is not None:
        timeout = wait_seconds
    elif config is not None:
        timeout = float(config.supervisor.shutdown_timeout_seconds) + 15.0
    else:
        timeout = 60.0
    plan: dict[str, Any] = {
        "platform": "windows",
        "dry_run": dry_run,
        "action": "stop",
        "instance_id": instance,
        "service_name": service_name,
        "wait_seconds": timeout,
    }
    if dry_run:
        return plan
    _require_windows()
    installed, state = _service_state(service_name)
    if not installed:
        raise WorkerRuntimeError("Windows service is not installed")
    if state != "STOPPED":
        result = _run_command(["sc.exe", "stop", service_name], timeout=30.0)
        if result.returncode != 0:
            raise WorkerRuntimeError("Windows service stop failed; verify administrator rights")
        _wait_for_state(service_name, "STOPPED", timeout)
    plan["stopped"] = True
    plan["state"] = "STOPPED"
    return plan


def restart_service(
    config: AppConfig | None = None,
    *,
    dry_run: bool = False,
    instance_id: str | None = None,
    wait_seconds: float | None = None,
) -> dict[str, Any]:
    instance = instance_id or (config.host.instance_id if config else "default")
    service_name = service_name_for(instance)
    plan: dict[str, Any] = {
        "platform": "windows",
        "dry_run": dry_run,
        "action": "restart",
        "instance_id": instance,
        "service_name": service_name,
    }
    if dry_run:
        plan["steps"] = ["stop service", "start service"]
        return plan
    stop_result = stop_service(config, instance_id=instance, wait_seconds=wait_seconds)
    start_result = start_service(config, instance_id=instance, wait_seconds=wait_seconds)
    plan["stopped"] = stop_result.get("stopped", False)
    plan["started"] = start_result.get("started", False)
    plan["state"] = "RUNNING"
    return plan


def backup_instance(
    config: AppConfig,
    config_path: Path,
    backup_dir: Path,
    *,
    artifact_dir: Path | None = None,
) -> dict[str, Any]:
    backup_dir = Path(backup_dir)
    config_path = Path(config_path)
    state_dir = config.host.state_dir
    artifact_path = Path(artifact_dir) if artifact_dir is not None else None
    if config_path.is_symlink() or state_dir.is_symlink():
        raise WorkerRuntimeError("Refusing to back up a symlinked Windows service path")
    if artifact_path is not None:
        if artifact_path.is_symlink() or not artifact_path.is_dir():
            raise WorkerRuntimeError("The configured artifact directory is invalid")
        if state_dir.is_dir() and state_dir.resolve().is_relative_to(artifact_path.resolve()):
            raise WorkerRuntimeError(
                "Refusing to back up an artifact directory that contains the state directory"
            )
        if backup_dir.resolve().is_relative_to(artifact_path.resolve()):
            raise WorkerRuntimeError("Backup directory must not be inside the artifact directory")
    if backup_dir.exists():
        raise WorkerRuntimeError("Backup directory already exists")
    if state_dir.is_dir() and backup_dir.resolve().is_relative_to(state_dir.resolve()):
        raise WorkerRuntimeError("Backup directory must not be inside the state directory")
    backup_dir.mkdir(parents=True)
    config_backup = backup_dir / "config"
    config_backup.mkdir()
    shutil.copy2(config_path, config_backup / config_path.name)
    state_copied = False
    if state_dir.is_dir():
        shutil.copytree(state_dir, backup_dir / "state", symlinks=False)
        state_copied = True
    artifact_copied = False
    if artifact_path is not None:
        shutil.copytree(artifact_path, backup_dir / "artifact", symlinks=False)
        artifact_copied = True
    manifest = {
        "schema_version": 1,
        "instance_id": config.host.instance_id,
        "created_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "config_name": config_path.name,
        "state_included": state_copied,
        "artifact_included": artifact_copied,
        "credentials_excluded": True,
    }
    (backup_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return {
        "backup_dir": str(backup_dir),
        "instance_id": config.host.instance_id,
        "state_included": state_copied,
        "artifact_included": artifact_copied,
        "credentials_excluded": True,
    }


def read_backup_manifest(backup_dir: Path) -> dict[str, Any]:
    manifest_path = Path(backup_dir) / "manifest.json"
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WorkerRuntimeError("Windows service backup manifest is missing or invalid") from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise WorkerRuntimeError("Windows service backup manifest is invalid")
    config_name = raw.get("config_name")
    if (
        not isinstance(raw.get("instance_id"), str)
        or not isinstance(config_name, str)
        or not config_name
        or Path(config_name).name != config_name
    ):
        raise WorkerRuntimeError("Windows service backup manifest is invalid")
    if raw.get("credentials_excluded") is not True:
        raise WorkerRuntimeError(
            "Windows service backup manifest has an unexpected credential state"
        )
    return raw


def restore_instance(
    config: AppConfig,
    config_path: Path,
    backup_dir: Path,
    *,
    artifact_dir: Path | None = None,
) -> dict[str, Any]:
    backup_dir = Path(backup_dir)
    config_path = Path(config_path)
    manifest = read_backup_manifest(backup_dir)
    if manifest["instance_id"] != config.host.instance_id:
        raise WorkerRuntimeError("Windows service backup belongs to a different instance")
    artifact_included = manifest.get("artifact_included", False)
    if not isinstance(artifact_included, bool):
        raise WorkerRuntimeError("Windows service backup manifest is invalid")
    if artifact_included and artifact_dir is None:
        raise WorkerRuntimeError(
            "Windows service backup includes an artifact snapshot; pass the artifact directory"
        )
    if config_path.is_symlink() or config.host.state_dir.is_symlink():
        raise WorkerRuntimeError("Refusing to restore into a symlinked Windows service path")
    config_source = backup_dir / "config" / manifest["config_name"]
    if not config_source.is_file():
        raise WorkerRuntimeError("Windows service backup is missing its configuration file")
    state_source = backup_dir / "state"
    if state_source.exists() and not state_source.is_dir():
        raise WorkerRuntimeError("Windows service backup state is invalid")
    config_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = config_path.with_name(f".{config_path.name}.restore-{uuid.uuid4().hex}.tmp")
    try:
        shutil.copy2(config_source, temporary)
        os.replace(temporary, config_path)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise WorkerRuntimeError("Unable to restore the Windows service configuration") from exc
    preserved: str | None = None
    state_restored = False
    if state_source.is_dir():
        state_dir = config.host.state_dir
        if state_dir.is_symlink():
            raise WorkerRuntimeError("Refusing to restore into a symlinked state directory")
        if state_dir.exists():
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            preserved_path = state_dir.with_name(
                f"{state_dir.name}.pre-rollback-{stamp}-{uuid.uuid4().hex[:6]}"
            )
            state_dir.rename(preserved_path)
            preserved = str(preserved_path)
        try:
            shutil.copytree(state_source, state_dir, symlinks=False)
        except OSError as exc:
            if preserved is not None:
                shutil.rmtree(state_dir, ignore_errors=True)
                Path(preserved).rename(state_dir)
            raise WorkerRuntimeError(
                "Unable to restore the Windows service state directory"
            ) from exc
        state_restored = True
    artifact_restored = False
    preserved_artifact: str | None = None
    if artifact_included:
        assert artifact_dir is not None
        artifact_path = Path(artifact_dir)
        artifact_source = backup_dir / "artifact"
        if not artifact_source.is_dir():
            raise WorkerRuntimeError("Windows service backup is missing its artifact snapshot")
        if artifact_path.is_symlink():
            raise WorkerRuntimeError("Refusing to restore into a symlinked artifact directory")
        if artifact_path.exists() and not artifact_path.is_dir():
            raise WorkerRuntimeError("The configured artifact directory is invalid")
        artifact_path.parent.mkdir(parents=True, exist_ok=True)
        if artifact_path.exists():
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            preserved_path = artifact_path.with_name(
                f"{artifact_path.name}.pre-rollback-{stamp}-{uuid.uuid4().hex[:6]}"
            )
            artifact_path.rename(preserved_path)
            preserved_artifact = str(preserved_path)
        try:
            shutil.copytree(artifact_source, artifact_path, symlinks=False)
        except OSError as exc:
            if preserved_artifact is not None:
                shutil.rmtree(artifact_path, ignore_errors=True)
                Path(preserved_artifact).rename(artifact_path)
            raise WorkerRuntimeError("Unable to restore the artifact directory") from exc
        artifact_restored = True
    return {
        "backup_dir": str(backup_dir),
        "restored_config": str(config_path),
        "restored_state": state_restored,
        "preserved_state_dir": preserved,
        "restored_artifact": artifact_restored,
        "preserved_artifact_dir": preserved_artifact,
        "credentials_touched": False,
    }


def upgrade_service(
    config: AppConfig,
    config_path: Path,
    *,
    dry_run: bool = False,
    start: bool = True,
    wait_seconds: float | None = None,
    backup_dir: Path | None = None,
    artifact_dir: Path | None = None,
) -> dict[str, Any]:
    instance = config.host.instance_id
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target_backup = backup_dir or (instance_root(instance) / "backups" / f"upgrade-{stamp}")
    steps = ["stop service", "back up configuration and state (credentials excluded)"]
    if artifact_dir is not None:
        steps.insert(2, "back up the installed artifact directory")
    if start:
        steps.extend(["start service", "run doctor under the service account"])
    else:
        steps.extend(
            [
                "replace the installed artifact and configuration",
                "run doctor under the service account",
                "start service",
            ]
        )
    plan: dict[str, Any] = {
        "platform": "windows",
        "dry_run": dry_run,
        "action": "upgrade",
        "instance_id": instance,
        "service_name": service_name_for(instance),
        "config_path": str(Path(config_path).resolve()),
        "state_dir": str(config.host.state_dir),
        "backup_dir": str(target_backup),
        "artifact_dir": str(Path(artifact_dir)) if artifact_dir is not None else None,
        "artifact_included": artifact_dir is not None,
        "steps": steps,
        "start_after_upgrade": start,
    }
    if dry_run:
        return plan
    _require_windows()
    installed, _state = _service_state(plan["service_name"])
    if not installed:
        raise WorkerRuntimeError("Windows service is not installed")
    stop_result = stop_service(config, wait_seconds=wait_seconds)
    backup = backup_instance(config, config_path, target_backup, artifact_dir=artifact_dir)
    plan["stopped"] = stop_result.get("stopped", False)
    plan["backup"] = backup
    if start:
        start_result = start_service(config, wait_seconds=wait_seconds)
        plan["started"] = start_result.get("started", False)
        plan["state"] = "RUNNING"
    else:
        plan["state"] = "STOPPED"
    return plan


def rollback_service(
    config: AppConfig,
    config_path: Path,
    *,
    backup_dir: Path,
    dry_run: bool = False,
    start: bool = True,
    wait_seconds: float | None = None,
    artifact_dir: Path | None = None,
) -> dict[str, Any]:
    instance = config.host.instance_id
    steps = [
        "stop service",
        "restore configuration, state and optional artifact from backup (credentials excluded)",
    ]
    if start:
        steps.extend(["start service", "run doctor under the service account"])
    else:
        steps.extend(["run doctor under the service account", "start service"])
    plan: dict[str, Any] = {
        "platform": "windows",
        "dry_run": dry_run,
        "action": "rollback",
        "instance_id": instance,
        "service_name": service_name_for(instance),
        "config_path": str(Path(config_path).resolve()),
        "backup_dir": str(Path(backup_dir)),
        "artifact_dir": str(Path(artifact_dir)) if artifact_dir is not None else None,
        "steps": steps,
        "start_after_rollback": start,
    }
    if dry_run:
        return plan
    _require_windows()
    manifest = read_backup_manifest(backup_dir)
    if manifest["instance_id"] != instance:
        raise WorkerRuntimeError("Windows service backup belongs to a different instance")
    if manifest.get("artifact_included") and artifact_dir is None:
        raise WorkerRuntimeError(
            "Windows service backup includes an artifact snapshot; pass the artifact directory"
        )
    installed, _state = _service_state(plan["service_name"])
    if not installed:
        raise WorkerRuntimeError("Windows service is not installed")
    stop_result = stop_service(config, wait_seconds=wait_seconds)
    restored = restore_instance(config, config_path, backup_dir, artifact_dir=artifact_dir)
    plan["stopped"] = stop_result.get("stopped", False)
    plan["restored"] = restored
    if start:
        start_result = start_service(config, wait_seconds=wait_seconds)
        plan["started"] = start_result.get("started", False)
        plan["state"] = "RUNNING"
    else:
        plan["state"] = "STOPPED"
    return plan
