from __future__ import annotations

import os
import re
from pathlib import Path

from comex_worker.core.errors import ConfigError

_INSTANCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}$")


def windows_credential_path(program_data: str, instance_id: str = "default") -> Path:
    if not _INSTANCE_ID_RE.fullmatch(instance_id):
        raise ValueError("instance_id is invalid")
    return (
        Path(program_data)
        / "ComEx"
        / "Worker"
        / "instances"
        / instance_id
        / "credentials"
        / "credential.json.dpapi"
    )


def default_credential_path(
    environ: dict[str, str] | None = None,
    *,
    instance_id: str = "default",
) -> Path:
    if not _INSTANCE_ID_RE.fullmatch(instance_id):
        raise ConfigError("instance_id is invalid")
    env = environ if environ is not None else dict(os.environ)
    override = env.get("COMEX_WORKER_CREDENTIAL_PATH")
    if override:
        return Path(override)
    if os.name == "nt":
        program_data = env.get("ProgramData", r"C:\ProgramData")
        return windows_credential_path(program_data, instance_id)
    return Path("/var/lib/comex-worker") / instance_id / "credentials" / "credential.json"
