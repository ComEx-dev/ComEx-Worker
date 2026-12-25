from __future__ import annotations

import json
import os
import re
import socket
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from comex_worker.core.errors import ConfigError

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{2,63}$")


def os_name() -> str:
    import platform

    return platform.system().lower()


@dataclass(frozen=True, slots=True)
class HostIdentity:
    host_id: str
    hostname: str
    os_name: str
    created_at: str
    state_dir: Path

    def to_dict(self) -> dict[str, str]:
        return {
            "host_id": self.host_id,
            "hostname": self.hostname,
            "os_name": self.os_name,
            "created_at": self.created_at,
        }


def _validate_id(host_id: str) -> str:
    if not _ID_RE.fullmatch(host_id):
        raise ConfigError("Host id must match [A-Za-z0-9][A-Za-z0-9._-]{2,63}")
    return host_id


def host_identity_path(state_dir: Path) -> Path:
    return state_dir / "host.json"


def read_host_identity(state_dir: Path) -> HostIdentity | None:
    path = host_identity_path(state_dir)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        host_id = _validate_id(str(raw["host_id"]))
        return HostIdentity(
            host_id=host_id,
            hostname=str(raw.get("hostname") or socket.gethostname()),
            os_name=str(raw.get("os_name") or os_name()),
            created_at=str(raw.get("created_at") or ""),
            state_dir=state_dir,
        )
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ConfigError("Persisted host identity is unreadable or invalid") from exc


def _atomic_write(path: Path, payload: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, temp_name = tempfile.mkstemp(prefix=".host-", suffix=".tmp", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    except BaseException:
        try:
            temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def load_or_create_host_identity(
    state_dir: Path, *, configured_id: str | None = None, hostname: str | None = None
) -> HostIdentity:
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    if configured_id is not None:
        _validate_id(configured_id)
    existing = read_host_identity(state_dir)
    current_hostname = hostname or socket.gethostname()
    if existing is not None:
        if configured_id is not None and existing.host_id != configured_id:
            raise ConfigError(
                "Configured host.id differs from the persisted host identity; refusing to fork identity"
            )
        if existing.hostname != current_hostname:
            updated = HostIdentity(
                host_id=existing.host_id,
                hostname=current_hostname,
                os_name=existing.os_name,
                created_at=existing.created_at,
                state_dir=state_dir,
            )
            try:
                _atomic_write(host_identity_path(state_dir), updated.to_dict())
            except OSError as exc:
                raise ConfigError("Cannot update persisted host identity") from exc
            return updated
        return existing
    host_id = configured_id or f"host-{uuid.uuid4().hex[:16]}"
    identity = HostIdentity(
        host_id=_validate_id(host_id),
        hostname=current_hostname,
        os_name=os_name(),
        created_at=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        state_dir=state_dir,
    )
    try:
        _atomic_write(host_identity_path(state_dir), identity.to_dict())
    except OSError as exc:
        raise ConfigError("Cannot persist host identity") from exc
    return identity


def identity_age_seconds(identity: HostIdentity) -> float:
    del identity
    return max(0.0, time.time() - time.time())
