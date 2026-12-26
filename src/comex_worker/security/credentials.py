from __future__ import annotations

import os
from pathlib import Path


def default_credential_path(environ: dict[str, str] | None = None) -> Path:
    env = environ if environ is not None else dict(os.environ)
    override = env.get("COMEX_WORKER_CREDENTIAL_PATH")
    if override:
        return Path(override)
    if os.name == "nt":
        program_data = env.get("ProgramData", r"C:\ProgramData")
        return (
            Path(program_data)
            / "ComEx"
            / "Worker"
            / "instances"
            / "default"
            / "credentials"
            / "credential.json.dpapi"
        )
    return Path("/var/lib/comex-worker/default/credentials/credential.json")
