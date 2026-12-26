from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

from comex_worker.core.config import AppConfig, load_config
from comex_worker.core.errors import ComexError, ConfigError
from comex_worker.security.credentials import default_credential_path

INSTANCE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}$")
CANONICAL_STATE_ROOT = Path("/var/lib/comex-worker")
DEFAULT_CONFIG_DIR = Path("/etc/comex-worker")


def instance_unit_name(instance_id: str) -> str:
    return f"comex-worker@{instance_id}.service"


def default_state_dir(instance_id: str) -> Path:
    return CANONICAL_STATE_ROOT / instance_id


def default_config_path(instance_id: str, config_dir: Path = DEFAULT_CONFIG_DIR) -> Path:
    return config_dir / f"{instance_id}.yaml"


def default_env_file(instance_id: str, config_dir: Path = DEFAULT_CONFIG_DIR) -> Path:
    return config_dir / f"{instance_id}.env"


def default_service_account(instance_id: str) -> str:
    if instance_id == "default":
        return "comex-worker"
    name = f"comex-worker-{instance_id}"
    if len(name) <= 32:
        return name
    digest = hashlib.sha256(instance_id.encode("utf-8")).hexdigest()[:16]
    return f"cw-{digest}-{instance_id[:12]}"


def credential_path(config: AppConfig, *, credential_source: Path | None = None) -> Path | None:
    ref = config.conductor.credential_ref
    scheme, separator, target = ref.partition(":")
    if not separator:
        raise ConfigError("conductor.credential_ref is invalid")
    if scheme == "credential":
        return default_credential_path(instance_id=config.host.instance_id)
    if scheme in {"file", "dpapi"}:
        return Path(target)
    if scheme == "systemd":
        if credential_source is not None:
            if not credential_source.is_absolute():
                raise ConfigError("systemd LoadCredential source must be an absolute path")
            return credential_source.resolve()
        return (DEFAULT_CONFIG_DIR / "credentials" / config.host.instance_id / target).resolve()
    return None


@dataclass(frozen=True, slots=True)
class InstanceInfo:
    instance_id: str
    config_path: Path
    state_dir: Path
    control_port: int
    credential_path: Path | None
    service_account: str
    service_group: str
    unit_name: str


def describe_instance(
    config: AppConfig,
    config_path: Path,
    *,
    credential_source: Path | None = None,
) -> InstanceInfo:
    account = config.host.service_account or default_service_account(config.host.instance_id)
    group = config.host.service_group or account
    return InstanceInfo(
        instance_id=config.host.instance_id,
        config_path=config_path.resolve(),
        state_dir=config.host.state_dir.resolve(),
        control_port=config.supervisor.control_port,
        credential_path=credential_path(config, credential_source=credential_source),
        service_account=account,
        service_group=group,
        unit_name=instance_unit_name(config.host.instance_id),
    )


def scan_instance_configs(
    directory: Path,
    *,
    exclude: Path | None = None,
) -> tuple[list[InstanceInfo], list[str]]:
    if not directory.is_dir():
        return [], []
    excluded = exclude.resolve() if exclude is not None else None
    instances: list[InstanceInfo] = []
    errors: list[str] = []
    seen_paths: set[Path] = set()
    for pattern in ("*.yaml", "*.yml"):
        for path in sorted(directory.glob(pattern)):
            resolved = path.resolve()
            if resolved in seen_paths or resolved == excluded:
                continue
            seen_paths.add(resolved)
            try:
                config = load_config(path)
            except (ComexError, ValueError):
                errors.append(path.name)
                continue
            instances.append(describe_instance(config, path))
    return instances, errors


def instance_conflicts(current: InstanceInfo, siblings: list[InstanceInfo]) -> list[str]:
    conflicts: list[str] = []
    for sibling in siblings:
        if sibling.config_path == current.config_path:
            continue
        if sibling.instance_id == current.instance_id:
            conflicts.append(
                f"instance_id {current.instance_id!r} is already configured in {sibling.config_path}"
            )
            continue
        if sibling.state_dir == current.state_dir:
            conflicts.append(
                f"state_dir {current.state_dir} is already configured in {sibling.config_path}"
            )
        if sibling.control_port == current.control_port:
            conflicts.append(
                f"control_port {current.control_port} is already configured in {sibling.config_path}"
            )
        if (
            current.credential_path is not None
            and sibling.credential_path is not None
            and sibling.credential_path == current.credential_path
        ):
            conflicts.append(
                f"credential path {current.credential_path} is already configured in {sibling.config_path}"
            )
    return conflicts


def preflight_instance(
    config: AppConfig,
    config_path: Path,
    *,
    credential_source: Path | None = None,
) -> list[str]:
    current = describe_instance(config, config_path, credential_source=credential_source)
    siblings, _errors = scan_instance_configs(
        current.config_path.parent, exclude=current.config_path
    )
    return instance_conflicts(current, siblings)
