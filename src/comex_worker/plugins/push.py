from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, NoReturn
from urllib.parse import urlsplit

import httpx

from comex_worker.core.errors import (
    AuthenticationError,
    ConfigError,
    ConflictError,
    NetworkError,
    RequestValidationError,
)
from comex_worker.plugins import install as plugin_install
from comex_worker.plugins.validation import validate_plugin_project

_DEFAULT_GITHUB_API_URL = "https://api.github.com"
GITHUB_API_URL = _DEFAULT_GITHUB_API_URL
GIT_TIMEOUT_SECONDS = 300.0
_GITHUB_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "comex-worker",
}
_AUTH_FAILURE_MARKERS = (
    "authentication failed",
    "authorization failed",
    "could not read username",
    "could not read password",
    "invalid username or password",
    "http basic: access denied",
    "access denied",
    "permission denied",
    "permission to ",
    "repository not found",
    "the requested url returned error: 401",
    "the requested url returned error: 403",
)
_CONFLICT_MARKERS = (
    "non-fast-forward",
    "fetch first",
    "[rejected]",
    "remote rejected",
    "updates were rejected",
    "failed to push some refs",
)


def _api_base_url() -> str:
    if GITHUB_API_URL != _DEFAULT_GITHUB_API_URL:
        return GITHUB_API_URL
    return plugin_install.GITHUB_API_URL


def _github_headers() -> dict[str, str]:
    headers = dict(_GITHUB_HEADERS)
    token = (os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _git_available() -> bool:
    return shutil.which("git") is not None


def _require_git() -> None:
    if not _git_available():
        raise ConfigError("git must be installed and available on PATH to push plugins")


def _run_git(*args: str) -> subprocess.CompletedProcess[str]:
    executable = shutil.which("git")
    if executable is None:
        raise ConfigError("git must be installed and available on PATH to push plugins")
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    return subprocess.run(  # noqa: S603
        [executable, *args],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=GIT_TIMEOUT_SECONDS,
    )


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return _run_git("-C", str(root), *args)
    except subprocess.TimeoutExpired as exc:
        raise NetworkError("Git operation timed out") from exc
    except OSError as exc:
        raise ConfigError("git could not be executed") from exc


def _raise_remote_failure(stderr: str, *, action: str) -> NoReturn:
    text = (stderr or "").casefold()
    if any(marker in text for marker in _AUTH_FAILURE_MARKERS):
        raise AuthenticationError(
            f"Git authentication or permission failed while {action} the plugin repository"
        )
    if action == "pushing" and any(marker in text for marker in _CONFLICT_MARKERS):
        raise ConflictError(
            "Plugin repository history has diverged; reconcile it manually and rerun"
        )
    raise NetworkError(f"Git could not reach the plugin repository while {action}")


def _resolve_local_repo(root: Path) -> None:
    top = _git(root, "rev-parse", "--show-toplevel")
    if top.returncode == 0:
        toplevel = Path(top.stdout.strip())
        try:
            resolved = toplevel.resolve()
        except OSError:
            resolved = toplevel
        if resolved != root:
            raise ConflictError("Plugin project path is inside another git work tree")
        return
    initialized = _git(root, "init", "-b", "main")
    if initialized.returncode != 0:
        raise ConfigError("Git repository could not be initialized at the plugin project path")


def _send(
    client: httpx.Client, method: str, path: str, payload: dict[str, Any] | None = None
) -> httpx.Response:
    try:
        return client.request(method, path, json=payload)
    except httpx.HTTPError as exc:
        raise NetworkError("GitHub API request failed") from exc


def _is_rate_limited(response: httpx.Response) -> bool:
    return (
        response.status_code == 429
        or response.headers.get("x-ratelimit-remaining") == "0"
        or "rate limit" in response.text.casefold()
    )


def _raise_github_status(
    response: httpx.Response, *, allow_not_found: bool = False, allow_conflict: bool = False
) -> None:
    status = response.status_code
    if status < 400:
        return
    if status == 404 and allow_not_found:
        return
    if status in {409, 422} and allow_conflict:
        raise ConflictError("Plugin GitHub repository already exists")
    if status == 404:
        raise AuthenticationError(
            "GitHub repository or organization was not found or access was denied"
        )
    if status == 401:
        raise AuthenticationError("GitHub authentication failed")
    rate_limited = _is_rate_limited(response)
    if status == 403:
        if rate_limited:
            raise NetworkError("GitHub API request was rate limited")
        raise AuthenticationError("GitHub authentication or repository permission failed")
    if rate_limited:
        raise NetworkError("GitHub API request was rate limited")
    raise NetworkError(f"GitHub API request failed with status {status}")


def _github_json(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError as exc:
        raise NetworkError("GitHub API returned invalid JSON") from exc
    if not isinstance(payload, dict):
        raise NetworkError("GitHub API returned invalid metadata")
    return payload


def _resolve_existing_repository(client: httpx.Client, owner: str, name: str) -> str | None:
    response = _send(client, "GET", f"/repos/{owner}/{name}")
    _raise_github_status(response, allow_not_found=True)
    if response.status_code == 404:
        return None
    payload = _github_json(response)
    if payload.get("private") is True:
        raise RequestValidationError("Plugin repository must be public")
    default_branch = payload.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        raise NetworkError("GitHub repository metadata is incomplete")
    return default_branch


def _create_repository(client: httpx.Client, owner: str, name: str) -> str | None:
    user_response = _send(client, "GET", "/user")
    login: str | None = None
    if user_response.status_code == 404:
        login = None
    elif user_response.status_code >= 400:
        _raise_github_status(user_response)
    else:
        raw_login = _github_json(user_response).get("login")
        if isinstance(raw_login, str) and raw_login:
            login = raw_login
    if login is not None:
        paths = (
            ["/user/repos"] if login.casefold() == owner.casefold() else [f"/orgs/{owner}/repos"]
        )
    else:
        paths = [f"/orgs/{owner}/repos", "/user/repos"]
    payload = {"name": name, "private": False, "auto_init": False}
    for index, path in enumerate(paths):
        response = _send(client, "POST", path, payload)
        if response.status_code == 404 and index + 1 < len(paths):
            continue
        _raise_github_status(response, allow_conflict=True)
        default_branch = _github_json(response).get("default_branch")
        if isinstance(default_branch, str) and default_branch:
            return default_branch
        return None
    return None


def _ensure_default_branch(client: httpx.Client, owner: str, name: str, branch: str) -> None:
    response = _send(client, "PATCH", f"/repos/{owner}/{name}", {"default_branch": branch})
    _raise_github_status(response)


def _origin_repository(url: str) -> tuple[str, str] | None:
    raw = url.strip()
    lowered = raw.casefold()
    if lowered.startswith("https://") or lowered.startswith("ssh://"):
        parsed = urlsplit(raw)
        if (parsed.hostname or "").casefold() != "github.com":
            return None
        path = parsed.path.strip("/")
        parts = path.split("/") if path else []
    elif lowered.startswith("git@github.com:"):
        parts = raw[len("git@github.com:") :].strip("/").split("/")
    else:
        return None
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None
    owner, name = parts
    if name.casefold().endswith(".git"):
        name = name[:-4]
    if not owner or not name:
        return None
    return owner, name


def _configure_origin(root: Path, owner: str, name: str) -> None:
    existing = _git(root, "config", "--get", "remote.origin.url")
    if existing.returncode == 0:
        parsed = _origin_repository(existing.stdout)
        if (
            parsed is None
            or parsed[0].casefold() != owner.casefold()
            or parsed[1].casefold() != name.casefold()
        ):
            raise ConflictError("Plugin origin remote does not match the manifest repository")
        return
    added = _git(root, "remote", "add", "origin", f"https://github.com/{owner}/{name}.git")
    if added.returncode != 0:
        raise ConfigError("Git origin remote could not be configured")


def _head_sha(root: Path) -> str | None:
    completed = _git(root, "rev-parse", "--verify", "HEAD")
    if completed.returncode != 0:
        return None
    sha = completed.stdout.strip()
    return sha or None


def _require_identity(root: Path) -> None:
    name = _git(root, "config", "--get", "user.name")
    email = _git(root, "config", "--get", "user.email")
    if (
        name.returncode != 0
        or not name.stdout.strip()
        or email.returncode != 0
        or not email.stdout.strip()
    ):
        raise ConfigError("Git commit identity is not configured; set user.name and user.email")


def _stage_and_commit(root: Path, plugin_id: str, message: str | None) -> tuple[bool, str]:
    head_before = _head_sha(root)
    added = _git(root, "add", "-A")
    if added.returncode != 0:
        raise ConfigError("Git could not stage plugin project changes")
    diff = _git(root, "diff", "--cached", "--quiet")
    if diff.returncode not in (0, 1):
        raise ConfigError("Git could not inspect staged plugin project changes")
    committed = False
    if diff.returncode == 1:
        _require_identity(root)
        if message is not None:
            commit_message = message
        elif head_before is None:
            commit_message = f"Initial plugin {plugin_id}"
        else:
            commit_message = f"Update plugin {plugin_id}"
        commit = _git(root, "commit", "-m", commit_message)
        if commit.returncode != 0:
            raise ConflictError("Plugin project changes could not be committed")
        committed = True
    head = _head_sha(root)
    if head is None:
        raise ConflictError("No commit exists after staging; nothing tracked to publish")
    return committed, head


def _remote_head(root: Path, branch: str) -> str | None:
    remote = _git(root, "ls-remote", "origin", f"refs/heads/{branch}")
    if remote.returncode != 0:
        _raise_remote_failure(remote.stderr, action="checking")
    for line in remote.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1] == f"refs/heads/{branch}":
            return parts[0]
    return None


def _push_if_needed(
    root: Path, head: str, branch: str, *, committed: bool, created_remote: bool
) -> bool:
    if not committed and not created_remote:
        remote_sha = _remote_head(root, branch)
        if remote_sha is not None and remote_sha.casefold() == head.casefold():
            return False
    pushed = _git(root, "push", "-u", "origin", f"HEAD:{branch}")
    if pushed.returncode != 0:
        _raise_remote_failure(pushed.stderr, action="pushing")
    return True


def push_plugin(path: Path, *, message: str | None = None) -> dict[str, Any]:
    validation = validate_plugin_project(path)
    root = Path(validation["path"])
    repo = validation["repo"]
    plugin_id = validation["plugin_id"]
    owner, name = repo.split("/", 1)
    _require_git()
    _resolve_local_repo(root)
    with httpx.Client(
        base_url=_api_base_url(),
        headers=_github_headers(),
        follow_redirects=True,
        timeout=30.0,
    ) as client:
        existing_branch = _resolve_existing_repository(client, owner, name)
        created_remote = existing_branch is None
        target_branch = existing_branch or "main"
        _configure_origin(root, owner, name)
        committed, head = _stage_and_commit(root, plugin_id, message)
        created_default_branch: str | None = None
        if created_remote:
            created_default_branch = _create_repository(client, owner, name)
        pushed = _push_if_needed(
            root, head, target_branch, committed=committed, created_remote=created_remote
        )
        if (
            created_remote
            and created_default_branch is not None
            and created_default_branch != target_branch
        ):
            _ensure_default_branch(client, owner, name, target_branch)
    return {
        "repo": repo,
        "url": f"https://github.com/{repo}",
        "branch": target_branch,
        "commit": head,
        "created_remote": created_remote,
        "committed": committed,
        "pushed": pushed,
    }
