from __future__ import annotations

import os
import re
from pathlib import Path

from comex_worker.core.errors import ConfigError
from comex_worker.core.paths import comex_subdir

_INSTANCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}$")
_SLOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")


def validate_worker_slot(worker_id: str) -> str:
    if not _SLOT_ID_RE.fullmatch(worker_id):
        raise ConfigError("worker_id is invalid")
    return worker_id


def default_credential_path(
    environ: dict[str, str] | None = None,
    *,
    windows: bool | None = None,
    instance_id: str = "default",
    worker_id: str | None = None,
) -> Path:
    if not _INSTANCE_ID_RE.fullmatch(instance_id):
        raise ConfigError("instance_id is invalid")
    if worker_id is not None:
        validate_worker_slot(worker_id)
    env = environ if environ is not None else dict(os.environ)
    override = env.get("COMEX_WORKER_CREDENTIAL_PATH")
    if override:
        path = Path(override)
        if worker_id is None:
            return path
        return path.parent / "workers" / worker_id / path.name
    is_windows = os.name == "nt" if windows is None else windows
    filename = "credential.json.dpapi" if is_windows else "credential.json"
    base = comex_subdir("credentials", env)
    if worker_id is not None:
        return base / instance_id / "workers" / worker_id / filename
    if instance_id != "default":
        base = base / instance_id
    return base / filename
