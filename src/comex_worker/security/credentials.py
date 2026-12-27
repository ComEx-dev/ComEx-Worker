from __future__ import annotations

import os
import re
from pathlib import Path

from comex_worker.core.errors import ConfigError
from comex_worker.core.paths import comex_subdir

_INSTANCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,31}$")


def default_credential_path(
    environ: dict[str, str] | None = None,
    *,
    windows: bool | None = None,
    instance_id: str = "default",
) -> Path:
    if not _INSTANCE_ID_RE.fullmatch(instance_id):
        raise ConfigError("instance_id is invalid")
    env = environ if environ is not None else dict(os.environ)
    override = env.get("COMEX_WORKER_CREDENTIAL_PATH")
    if override:
        return Path(override)
    is_windows = os.name == "nt" if windows is None else windows
    filename = "credential.json.dpapi" if is_windows else "credential.json"
    base = comex_subdir("credentials", env)
    if instance_id != "default":
        base = base / instance_id
    return base / filename
