from __future__ import annotations

import os
from pathlib import Path

COMEX_DIR_NAME = ".comex"


def comex_home(environ: dict[str, str] | None = None) -> Path:
    """Return the single per-user root for local operational data."""
    env = os.environ if environ is None else environ
    if os.name == "nt":
        home = env.get("USERPROFILE") or env.get("HOME")
    else:
        home = env.get("HOME") or env.get("USERPROFILE")
    base = Path(home) if home else Path.home()
    return base / COMEX_DIR_NAME


def comex_subdir(name: str, environ: dict[str, str] | None = None) -> Path:
    return comex_home(environ) / name
