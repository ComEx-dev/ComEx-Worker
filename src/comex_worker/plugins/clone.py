from __future__ import annotations

import os
import shutil
import subprocess
from contextlib import suppress
from pathlib import Path
from typing import Any, NoReturn

from comex_worker.core.config import AppConfig
from comex_worker.core.errors import (
    AuthenticationError,
    ConfigError,
    ConflictError,
    NetworkError,
    RequestValidationError,
)
from comex_worker.plugins.install import plugin_reference_parts, resolve_plugin_repository

_PLUGIN_NAME_PREFIX = "CW.Plugin."
CLONE_TIMEOUT_SECONDS = 300.0
_AUTH_FAILURE_MARKERS = (
    "authentication failed",
    "authorization failed",
    "could not read username",
    "could not read password",
    "invalid username or password",
    "http basic: access denied",
    "access denied",
    "permission denied (publickey)",
    "the requested url returned error: 401",
    "the requested url returned error: 403",
)


def _git_available() -> bool:
    return shutil.which("git") is not None


def _require_git() -> None:
    if not _git_available():
        raise ConfigError("git must be installed and available on PATH to clone plugins")


def _run_git(*args: str) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("git")
    if executable is None:
        raise ConfigError("git must be installed and available on PATH to clone plugins")
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(  # noqa: S603
        [executable, *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=CLONE_TIMEOUT_SECONDS,
    )


def _git_failure(stderr: str) -> NoReturn:
    text = (stderr or "").casefold()
    if any(marker in text for marker in _AUTH_FAILURE_MARKERS):
        raise AuthenticationError("Git authentication failed while cloning the plugin repository")
    raise NetworkError("Git clone failed; the plugin repository could not be cloned")


def _clone_repository(url: str, branch: str, target: Path) -> None:
    try:
        completed = _run_git("clone", "--branch", branch, url, str(target))
    except subprocess.TimeoutExpired as exc:
        raise NetworkError("Git clone timed out") from exc
    except OSError as exc:
        raise ConfigError("git could not be executed") from exc
    if completed.returncode != 0:
        _git_failure(completed.stderr)


def _destination(repo_name: str, dest: str | None) -> Path:
    base = Path(dest).expanduser() if dest is not None else Path.cwd() / repo_name
    return base.resolve()


def _prepare_destination(target: Path) -> bool:
    if not target.exists() and not target.is_symlink():
        return True
    if target.is_symlink() or not target.is_dir():
        raise ConflictError(f"Plugin clone destination is not an empty directory: {target}")
    if any(target.iterdir()):
        raise ConflictError(f"Refusing to clone into a non-empty directory: {target}")
    return False


def _restore_destination(target: Path, created: bool) -> None:
    if created:
        shutil.rmtree(target, ignore_errors=True)
        return
    try:
        children = list(target.iterdir())
    except OSError:
        return
    for child in children:
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child, ignore_errors=True)
        else:
            with suppress(OSError):
                child.unlink()


def clone_plugin(
    repo: str, dest: str | None = None, config: AppConfig | None = None
) -> dict[str, Any]:
    owner, name = plugin_reference_parts(repo)
    _require_git()
    repository, commit = resolve_plugin_repository(owner, name, config=config)
    repo_name = repository["name"]
    if not repo_name.startswith(_PLUGIN_NAME_PREFIX) or len(repo_name) <= len(_PLUGIN_NAME_PREFIX):
        raise RequestValidationError(
            "Plugin repository name must start with CW.Plugin. and include a plugin name"
        )
    target = _destination(repo_name, dest)
    created = _prepare_destination(target)
    branch = repository["default_branch"]
    url = f"https://github.com/{repository['full_name']}.git"
    try:
        _clone_repository(url, branch, target)
    except BaseException:
        _restore_destination(target, created)
        raise
    return {
        "path": str(target),
        "repo": repository["full_name"],
        "branch": branch,
        "commit": commit,
    }
