from __future__ import annotations

import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import zipfile
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any, cast
from urllib.parse import quote

import httpx
import yaml
from pydantic import ValidationError

from comex_worker.core.config import (
    AppConfig,
    expand_env,
    format_validation_error,
    load_config,
)
from comex_worker.core.errors import (
    ComexError,
    ConfigError,
    ConflictError,
    NetworkError,
    NotFoundError,
    RequestValidationError,
    WorkerRuntimeError,
)
from comex_worker.plugins.scaffold import parse_repo, plugin_id_for_repo
from comex_worker.security.tls import build_ssl_context

GITHUB_API_URL = "https://api.github.com"
DEFAULT_PLUGIN_ORG = "ComEx-dev"
PLUGIN_RECORD_FILENAME = "installed.json"

_REPO_PART_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_TASK_DEFINITION_RE = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")
_TASK_SCHEMA_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_TASK_SCHEMA_FIELDS = ("input_keys", "output_keys")
_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MANIFEST_REQUIRED_FIELDS = (
    "id",
    "repo",
    "task_types",
    "entry_point",
    "version",
    "dependencies",
)
_MANIFEST_OPTIONAL_FIELDS = ("required_env", "task_schemas")
_TASK_PROBE_MARKER = "__COMEX_PLUGIN_TASKS__"
_TASK_PROBE_SCRIPT = (
    "import importlib.util, json, sys\n"
    "from conductor.client.automator.task_handler import _decorated_functions\n"
    "spec = importlib.util.spec_from_file_location('comex_plugin_entry', sys.argv[1])\n"
    "module = importlib.util.module_from_spec(spec)\n"
    "sys.modules['comex_plugin_entry'] = module\n"
    "spec.loader.exec_module(module)\n"
    "records = [\n"
    "    {'name': name, 'register_task_def': bool(record.get('register_task_def', False))}\n"
    "    for (name, _domain), record in _decorated_functions.items()\n"
    "]\n"
    "print('__COMEX_PLUGIN_TASKS__' + json.dumps(records))\n"
)
_GITHUB_HEADERS = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "comex-worker",
}


def plugin_reference_parts(reference: str) -> tuple[str, str]:
    raw = reference.strip()
    if not raw:
        raise RequestValidationError("Plugin repository or plugin id is required")
    if "/" in raw or "://" in raw or raw.startswith("git@github.com:"):
        return parse_repo(raw)
    if not _REPO_PART_RE.fullmatch(raw) or raw in {".", ".."}:
        raise RequestValidationError("Plugin id contains unsupported characters")
    return DEFAULT_PLUGIN_ORG, raw


def _github_get(client: httpx.Client, path: str) -> httpx.Response:
    try:
        response = client.get(path)
    except httpx.HTTPError as exc:
        raise NetworkError("GitHub API request failed") from exc
    if response.status_code == 404:
        raise NotFoundError("GitHub repository or plugin resource was not found")
    if response.status_code >= 400:
        raise NetworkError(f"GitHub API request failed with status {response.status_code}")
    return response


def github_api_client(
    config: AppConfig | None,
    *,
    base_url: str,
    headers: dict[str, str],
) -> httpx.Client:
    kwargs: dict[str, Any] = {
        "base_url": base_url,
        "headers": headers,
        "follow_redirects": True,
        "timeout": 30.0,
    }
    if config is not None:
        conductor = config.conductor
        if base_url.startswith("https://"):
            kwargs["verify"] = build_ssl_context(
                conductor.ca_bundle,
                allow_cert=conductor.allow_cert,
            )
        if conductor.proxy is not None:
            kwargs["proxy"] = conductor.proxy
        kwargs["trust_env"] = conductor.trust_env
    return httpx.Client(**kwargs)


def _github_json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise NetworkError("GitHub API returned invalid JSON") from exc


def _resolve_repository(client: httpx.Client, owner: str, name: str) -> dict[str, str]:
    response = _github_get(client, f"/repos/{owner}/{name}")
    payload = _github_json(response)
    if not isinstance(payload, dict):
        raise NetworkError("GitHub repository metadata is invalid")
    full_name = payload.get("full_name")
    repo_name = payload.get("name")
    default_branch = payload.get("default_branch")
    if (
        not isinstance(full_name, str)
        or not isinstance(repo_name, str)
        or not isinstance(default_branch, str)
        or not full_name
        or not repo_name
        or not default_branch
    ):
        raise NetworkError("GitHub repository metadata is incomplete")
    parts = full_name.split("/")
    if len(parts) != 2 or parts[1] != repo_name:
        raise NetworkError("GitHub repository metadata is invalid")
    if payload.get("private") is True:
        raise RequestValidationError("Plugin repository must be public")
    return {"full_name": full_name, "name": repo_name, "default_branch": default_branch}


def _fetch_commit(client: httpx.Client, repository: dict[str, str]) -> str:
    branch = quote(repository["default_branch"], safe="/")
    response = _github_get(client, f"/repos/{repository['full_name']}/commits/{branch}")
    payload = _github_json(response)
    if not isinstance(payload, dict):
        raise NetworkError("GitHub commit metadata is invalid")
    commit = payload.get("sha")
    if not isinstance(commit, str) or not commit:
        raise NetworkError("GitHub commit metadata is incomplete")
    return commit


def _fetch_archive(client: httpx.Client, repository: dict[str, str], commit: str) -> bytes:
    response = _github_get(
        client,
        f"/repos/{repository['full_name']}/zipball/{quote(commit, safe='')}",
    )
    return response.content


def _fetch_plugin(owner: str, name: str, config: AppConfig) -> tuple[dict[str, str], str, bytes]:
    try:
        with github_api_client(config, base_url=GITHUB_API_URL, headers=_GITHUB_HEADERS) as client:
            repository = _resolve_repository(client, owner, name)
            commit = _fetch_commit(client, repository)
            archive = _fetch_archive(client, repository, commit)
    except httpx.HTTPError as exc:
        raise NetworkError("GitHub API request failed") from exc
    return repository, commit, archive


def resolve_plugin_repository(
    owner: str, name: str, config: AppConfig | None = None
) -> tuple[dict[str, str], str]:
    try:
        with github_api_client(config, base_url=GITHUB_API_URL, headers=_GITHUB_HEADERS) as client:
            repository = _resolve_repository(client, owner, name)
            commit = _fetch_commit(client, repository)
    except httpx.HTTPError as exc:
        raise NetworkError("GitHub API request failed") from exc
    return repository, commit


def _archive_path(name: str) -> PurePosixPath:
    if (
        not name
        or "\x00" in name
        or "\\" in name
        or name.startswith("/")
        or re.match(r"^[A-Za-z]:", name)
    ):
        raise RequestValidationError("Plugin archive contains an unsafe path")
    path = PurePosixPath(name)
    if not path.parts or ".." in path.parts:
        raise RequestValidationError("Plugin archive contains an unsafe path")
    return path


def _extract_archive(archive: bytes, destination: Path) -> Path:
    try:
        archive_file = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as exc:
        raise RequestValidationError("Plugin archive is not a valid zip archive") from exc
    with archive_file:
        files: list[tuple[zipfile.ZipInfo, PurePosixPath]] = []
        for info in archive_file.infolist():
            path = _archive_path(info.filename)
            if stat.S_ISLNK(info.external_attr >> 16):
                raise RequestValidationError("Plugin archive contains a symlink")
            if info.is_dir():
                continue
            files.append((info, path))
        if not files:
            raise RequestValidationError("Plugin archive is empty")
        roots = {path.parts[0] for _, path in files}
        strip_root = len(roots) == 1 and all(len(path.parts) > 1 for _, path in files)
        root = destination / "plugin"
        root.mkdir(parents=True, exist_ok=False)
        for info, path in files:
            parts = path.parts[1:] if strip_root else path.parts
            target = root.joinpath(*parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(archive_file.read(info))
        return root


def _validate_entry_point(entry_point: str) -> PurePosixPath:
    path = PurePosixPath(entry_point)
    if (
        not entry_point
        or "\\" in entry_point
        or path.is_absolute()
        or ".." in path.parts
        or not path.name.endswith(".py")
    ):
        raise RequestValidationError("Plugin entry_point must be a repo-relative .py path")
    return path


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) and item.strip() for item in value)


def _valid_task_types(value: Any) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) for item in value)
        and len(set(value)) == len(value)
        and all(_TASK_DEFINITION_RE.fullmatch(item) for item in value)
    )


def _normalize_task_schemas(value: Any, task_types: list[str]) -> dict[str, dict[str, list[str]]]:
    if isinstance(value, str):
        try:
            value = yaml.safe_load(value)
        except yaml.YAMLError as exc:
            raise RequestValidationError("Plugin manifest task_schemas is not valid YAML") from exc
    if not isinstance(value, dict):
        raise RequestValidationError("Plugin manifest task_schemas must be a mapping")
    expected = set(task_types)
    actual = set(value)
    if actual != expected:
        parts = []
        missing = [task_type for task_type in task_types if task_type not in actual]
        if missing:
            parts.append("missing task type(s): " + ", ".join(missing))
        extra = sorted(str(task_type) for task_type in actual - expected)
        if extra:
            parts.append("unexpected task type(s): " + ", ".join(extra))
        raise RequestValidationError("Plugin manifest task_schemas: " + "; ".join(parts))
    normalized: dict[str, dict[str, list[str]]] = {}
    for task_type in task_types:
        entry = value[task_type]
        if not isinstance(entry, dict) or set(entry) != set(_TASK_SCHEMA_FIELDS):
            raise RequestValidationError(
                f"Plugin manifest task_schemas for {task_type!r} must contain input_keys and output_keys"
            )
        item: dict[str, list[str]] = {}
        for field in _TASK_SCHEMA_FIELDS:
            keys = entry[field]
            if not isinstance(keys, list) or not all(
                isinstance(key, str) and _TASK_SCHEMA_KEY_RE.fullmatch(key) for key in keys
            ):
                raise RequestValidationError(
                    f"Plugin manifest task_schemas for {task_type!r} has an invalid {field}"
                )
            if len(set(keys)) != len(keys):
                raise RequestValidationError(
                    f"Plugin manifest task_schemas for {task_type!r} has duplicate {field}"
                )
            item[field] = list(keys)
        normalized[task_type] = item
    return normalized


def record_task_schemas(record: dict[str, Any], plugin_id: str) -> dict[str, dict[str, list[str]]]:
    value = record.get("task_schemas")
    if value is None or value == {}:
        return {}
    try:
        return _normalize_task_schemas(value, record_task_types(record, plugin_id))
    except RequestValidationError as exc:
        raise ConfigError(f"Installed plugin {plugin_id!r} has invalid task_schemas") from exc


def record_task_types(record: dict[str, Any], plugin_id: str) -> list[str]:
    value = record.get("task_types")
    if not _valid_task_types(value):
        raise ConfigError(f"Installed plugin {plugin_id!r} has an invalid task_types value")
    return list(cast("list[str]", value))


def _valid_env_names(value: Any) -> bool:
    return (
        _string_list(value)
        and all(_ENV_NAME_RE.fullmatch(name) for name in value)
        and len(set(value)) == len(value)
    )


def require_plugin_env(required_env: list[str], error_cls: type[ComexError]) -> None:
    missing = [name for name in required_env if not os.environ.get(name)]
    if missing:
        raise error_cls(
            "Plugin requires environment variable(s) that are not set: " + ", ".join(missing)
        )


def installed_plugin_required_env(record: dict[str, Any]) -> list[str]:
    value = record.get("required_env", [])
    if not _valid_env_names(value):
        raise ConfigError("Installed plugin record has an invalid required_env value")
    return list(value)


def _validate_manifest(root: Path, expected_id: str, expected_repo: str) -> dict[str, Any]:
    manifest_path = root / "plugin.json"
    if not manifest_path.is_file():
        raise RequestValidationError("Plugin manifest plugin.json is missing")
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RequestValidationError("Plugin manifest plugin.json is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise RequestValidationError("Plugin manifest must be a JSON object")
    keys = set(payload)
    missing = [field for field in _MANIFEST_REQUIRED_FIELDS if field not in keys]
    if missing:
        raise RequestValidationError(
            "Plugin manifest is missing required field(s): " + ", ".join(missing)
        )
    unsupported = sorted(keys - set(_MANIFEST_REQUIRED_FIELDS) - set(_MANIFEST_OPTIONAL_FIELDS))
    if unsupported:
        raise RequestValidationError(
            "Plugin manifest contains unsupported field(s): " + ", ".join(unsupported)
        )
    manifest: dict[str, Any] = {}
    for field in (
        "id",
        "repo",
        "entry_point",
        "version",
    ):
        value = payload[field]
        if not isinstance(value, str) or not value:
            raise RequestValidationError(f"Plugin manifest {field} must be a non-empty string")
        manifest[field] = value
    if manifest["id"] != expected_id:
        raise RequestValidationError("Plugin manifest id does not match repository name")
    if manifest["repo"] != expected_repo:
        raise RequestValidationError("Plugin manifest repo does not match resolved repository")
    task_types = payload["task_types"]
    if (
        not isinstance(task_types, list)
        or not task_types
        or not all(isinstance(item, str) and item for item in task_types)
    ):
        raise RequestValidationError(
            "Plugin manifest task_types must be a non-empty list of task types"
        )
    if len(set(task_types)) != len(task_types):
        raise RequestValidationError("Plugin manifest task_types must be unique")
    if not all(_TASK_DEFINITION_RE.fullmatch(item) for item in task_types):
        raise RequestValidationError("Plugin manifest task_types contains an invalid task type")
    manifest["task_types"] = list(task_types)
    if "task_schemas" in payload:
        manifest["task_schemas"] = _normalize_task_schemas(
            payload["task_schemas"], manifest["task_types"]
        )
    else:
        manifest["task_schemas"] = {}
    if not _VERSION_RE.fullmatch(manifest["version"]):
        raise RequestValidationError(
            "Plugin manifest version must be a semantic version (MAJOR.MINOR.PATCH)"
        )
    entry_path = _validate_entry_point(manifest["entry_point"])
    if not (root / entry_path).is_file():
        raise RequestValidationError("Plugin manifest entry_point does not exist")
    for field in ("dependencies",):
        if not _string_list(payload[field]):
            raise RequestValidationError(
                f"Plugin manifest {field} must be a list of non-empty strings"
            )
        manifest[field] = list(payload[field])
    required_env = payload.get("required_env", [])
    if not _valid_env_names(required_env):
        raise RequestValidationError(
            "Plugin manifest required_env must be a list of unique environment variable names"
        )
    manifest["required_env"] = list(required_env)
    return manifest


def _validate_plugin_candidate(
    root: Path, plugin_id: str, repository: dict[str, str]
) -> dict[str, Any]:
    manifest = _validate_manifest(root, plugin_id, repository["full_name"])
    require_plugin_env(manifest["required_env"], RequestValidationError)
    _verify_decorated_worker(root, manifest["entry_point"], manifest["task_types"])
    return manifest


def _check_task_type_conflicts(
    existing_plugins: dict[str, dict[str, Any]],
    plugin_id: str,
    task_types: list[str],
) -> None:
    for other_id, other in existing_plugins.items():
        if other_id == plugin_id:
            continue
        claimed = set(record_task_types(other, other_id))
        for task_type in task_types:
            if task_type in claimed:
                raise ConflictError(
                    f"Task type {task_type!r} is already provided by installed plugin "
                    f"{other_id!r} on this host; remove the existing install before installing "
                    f"{plugin_id!r}"
                )


def _verify_decorated_worker(root: Path, entry_point: str, task_types: list[str]) -> None:
    try:
        # The plugin entry point is intentionally imported to validate its decorator.
        completed = subprocess.run(  # noqa: S603
            [sys.executable, "-c", _TASK_PROBE_SCRIPT, str(root / entry_point)],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RequestValidationError("Plugin entry point could not be imported") from exc
    if completed.returncode != 0:
        raise RequestValidationError("Plugin entry point could not be imported")
    records: Any = None
    for line in completed.stdout.splitlines():
        if line.startswith(_TASK_PROBE_MARKER):
            try:
                records = json.loads(line[len(_TASK_PROBE_MARKER) :])
            except ValueError as exc:
                raise RequestValidationError("Plugin entry point metadata is invalid") from exc
    if not isinstance(records, list):
        raise RequestValidationError("Plugin entry point did not declare any decorated worker")
    for task_type in task_types:
        matched = [
            record
            for record in records
            if isinstance(record, dict) and record.get("name") == task_type
        ]
        if not matched:
            raise RequestValidationError(
                f"Plugin entry point does not declare a worker for {task_type!r}"
            )
        if not any(record.get("register_task_def") is True for record in matched):
            raise RequestValidationError(
                f"Plugin worker {task_type!r} must set register_task_def=True"
            )


def _select_worker_id(config: AppConfig, worker_id: str | None) -> str:
    if worker_id is None:
        if len(config.workers) == 1:
            return config.workers[0].id
        if not config.workers:
            raise ConfigError("No workers are configured")
        raise RequestValidationError("--worker is required when multiple workers are configured")
    for worker in config.workers:
        if worker.id == worker_id:
            return worker_id
    raise NotFoundError(f"Unknown worker {worker_id!r}")


def _read_raw_config(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot read configuration file: {path}") from exc
    if not isinstance(data, dict):
        raise ConfigError("Configuration root must be a mapping")
    return data


def _updated_config_text(
    config: AppConfig,
    raw: dict[str, Any],
    worker_id: str,
    plugin_task_types: list[str],
) -> str | None:
    workers = raw.get("workers")
    if not isinstance(workers, list):
        raise ConfigError("Configuration workers must be a list")
    target: dict[str, Any] | None = None
    for entry in workers:
        if isinstance(entry, dict) and entry.get("id") == worker_id:
            target = entry
            break
    if target is None:
        raise ConfigError(f"Configuration worker {worker_id!r} was not found")
    task_types = target.get("task_types")
    if not isinstance(task_types, list):
        raise ConfigError(f"Worker {worker_id!r} task_types must be a list")
    missing = [task_type for task_type in plugin_task_types if task_type not in task_types]
    if not missing:
        return None
    task_types.extend(missing)
    return _validated_config_text(config, raw)


def _validated_config_text(config: AppConfig, raw: dict[str, Any]) -> str:
    base_dir = config.source_path.parent if config.source_path is not None else Path.cwd()
    try:
        AppConfig.model_validate(expand_env(raw), context={"base_dir": base_dir})
    except ValidationError as exc:
        raise ConfigError(format_validation_error(exc)) from exc
    return yaml.safe_dump(raw, sort_keys=False)


def _updated_config_for_update(
    config: AppConfig,
    raw: dict[str, Any],
    old_task_types: list[str],
    new_task_types: list[str],
) -> tuple[str | None, list[str], str | None]:
    workers = raw.get("workers")
    if not isinstance(workers, list):
        raise ConfigError("Configuration workers must be a list")
    old_set = set(old_task_types)
    new_set = set(new_task_types)
    affected: list[str] = []
    verification_worker: str | None = None
    changed = False
    for entry in workers:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            raise ConfigError("Configuration workers must be a list")
        worker_id = entry["id"]
        task_types = entry.get("task_types")
        if not isinstance(task_types, list):
            raise ConfigError(f"Worker {worker_id!r} task_types must be a list")
        had_old = any(task_type in old_set for task_type in task_types)
        if had_old:
            filtered = [
                task_type
                for task_type in task_types
                if task_type not in old_set or task_type in new_set
            ]
            target = filtered + [
                task_type for task_type in new_task_types if task_type not in filtered
            ]
            if target != task_types:
                entry["task_types"] = target
                changed = True
            affected.append(worker_id)
        elif any(task_type in new_set for task_type in task_types):
            affected.append(worker_id)
        if verification_worker is None and any(
            task_type in new_set for task_type in entry.get("task_types", task_types)
        ):
            verification_worker = worker_id
    new_config_text = _validated_config_text(config, raw) if changed else None
    return new_config_text, sorted(affected), verification_worker


def installed_plugins_path(state_dir: Path) -> Path:
    return state_dir / "plugins" / PLUGIN_RECORD_FILENAME


def load_installed_plugins(state_dir: Path) -> dict[str, dict[str, Any]]:
    path = installed_plugins_path(state_dir)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError(f"Cannot read installed plugin record: {path}") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("plugins"), dict):
        raise ConfigError("Installed plugin record is invalid")
    plugins: dict[str, dict[str, Any]] = {}
    for key, value in payload["plugins"].items():
        if not isinstance(key, str) or not isinstance(value, dict):
            raise ConfigError("Installed plugin record is invalid")
        plugins[key] = value
    return plugins


def installed_plugin_task_types(state_dir: Path) -> set[str]:
    """Task-definition names owned by installed plugins."""
    names: set[str] = set()
    for plugin_id, record in load_installed_plugins(state_dir).items():
        names.update(record_task_types(record, plugin_id))
    return names


def task_type_owners(config: AppConfig) -> dict[str, list[str]]:
    owners: dict[str, list[str]] = {}
    for plugin_id, record in load_installed_plugins(config.host.state_dir).items():
        for task_type in record_task_types(record, plugin_id):
            owners.setdefault(task_type, []).append(plugin_id)
    return owners


def validate_configured_task_types(config: AppConfig) -> None:
    owners = task_type_owners(config)
    for worker in config.workers:
        for task_type in worker.task_types:
            declared = sorted(owners.get(task_type, []))
            if not declared:
                raise ConfigError(
                    f"Worker {worker.id!r} task type {task_type!r} is not served by any "
                    "installed plugin"
                )
            if len(declared) > 1:
                raise ConfigError(
                    f"Worker {worker.id!r} task type {task_type!r} is served by multiple "
                    "installed plugins: " + ", ".join(declared)
                )


def _atomic_replace_text(path: Path, text: str, *, validate_config: bool = False) -> None:
    fd, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        if validate_config:
            load_config(temporary)
        if path.exists():
            os.chmod(temporary, path.stat().st_mode & 0o7777)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _restore_installed_directory(final: Path, backup: Path | None) -> None:
    if final.exists():
        shutil.rmtree(final, ignore_errors=True)
    if backup is not None and backup.exists():
        os.replace(backup, final)


def _start_plugin_runner(
    config_path: Path, worker_id: str, plugin_id: str
) -> subprocess.Popen[bytes]:
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    # The worker launches the installed plugin runner entry point for verification.
    return subprocess.Popen(  # noqa: S603
        [
            sys.executable,
            "-m",
            "comex_worker.plugins.runner",
            str(config_path),
            "--worker-id",
            worker_id,
            "--plugin-id",
            plugin_id,
            "--stdin-control",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        cwd=str(config_path.parent),
    )


def _stop_plugin_runner(proc: subprocess.Popen[bytes], timeout: float) -> None:
    if proc.poll() is not None:
        return
    stdin = proc.stdin
    if stdin is not None:
        with suppress(OSError, ValueError):
            stdin.write(b"STOP\n")
            stdin.flush()
            stdin.close()
    try:
        proc.wait(timeout=timeout)
        return
    except subprocess.TimeoutExpired:
        pass
    with suppress(ProcessLookupError):
        proc.terminate()
    try:
        proc.wait(timeout=5.0)
        return
    except subprocess.TimeoutExpired:
        pass
    with suppress(ProcessLookupError):
        proc.kill()
    with suppress(subprocess.TimeoutExpired):
        proc.wait(timeout=5.0)


def _verify_plugin_runner(
    config: AppConfig,
    worker_id: str,
    task_types: list[str],
    proc: subprocess.Popen[bytes],
    *,
    timeout: float = 15.0,
) -> None:
    from comex_worker.plugins.runner import (
        build_http_client,
        read_task_definition,
        resolve_worker_credential,
    )

    _worker_uuid, api_key = resolve_worker_credential(config, worker_id)
    client = build_http_client(config, api_key)
    try:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise WorkerRuntimeError("Plugin runner exited before task definition registration")
            if all(read_task_definition(client, config, name) for name in task_types):
                return
            time.sleep(0.1)
        raise WorkerRuntimeError("Plugin runner did not confirm task definition registration")
    finally:
        client.close()


def _rollback_install(
    *,
    config_path: Path,
    old_config_text: str,
    new_config_text: str | None,
    record_path: Path,
    old_record_text: str | None,
    final_dir: Path,
    backup_dir: Path | None,
) -> None:
    if new_config_text is not None:
        with suppress(Exception):
            _atomic_replace_text(config_path, old_config_text)
    with suppress(Exception):
        if old_record_text is None:
            record_path.unlink(missing_ok=True)
        else:
            _atomic_replace_text(record_path, old_record_text)
    _restore_installed_directory(final_dir, backup_dir)


def install_plugin(
    reference: str,
    config_path: Path,
    *,
    worker_id: str | None = None,
) -> dict[str, Any]:
    config_path = Path(config_path).expanduser().resolve()
    config = load_config(config_path, validate_task_types=False)
    selected_worker = _select_worker_id(config, worker_id)
    raw = _read_raw_config(config_path)
    owner, name = plugin_reference_parts(reference)
    with tempfile.TemporaryDirectory(prefix="comex-plugin-") as temporary:
        destination = Path(temporary)
        repository, commit, archive = _fetch_plugin(owner, name, config)
        root = _extract_archive(archive, destination)
        plugin_id = plugin_id_for_repo(repository["name"])
        manifest = _validate_plugin_candidate(root, plugin_id, repository)
        task_types = manifest["task_types"]
        state_dir = config.host.state_dir
        existing_plugins = load_installed_plugins(state_dir)
        _check_task_type_conflicts(existing_plugins, plugin_id, task_types)
        new_config_text = _updated_config_text(config, raw, selected_worker, task_types)
        final_dir, _record = _replace_installed_plugin(
            config_path=config_path,
            config=config,
            root=root,
            repository=repository,
            commit=commit,
            manifest=manifest,
            plugin_id=plugin_id,
            existing_plugins=existing_plugins,
            new_config_text=new_config_text,
            verification_worker=selected_worker,
        )
    return {
        "plugin_id": plugin_id,
        "repo": repository["full_name"],
        "commit": commit,
        "task_types": list(task_types),
        "entry_point": manifest["entry_point"],
        "worker_id": selected_worker,
        "installed_path": str(final_dir),
        "config_path": str(config_path),
    }


def update_plugin(plugin_id: str, config_path: Path) -> dict[str, Any]:
    config_path = Path(config_path).expanduser().resolve()
    config = load_config(config_path, validate_task_types=False)
    raw = _read_raw_config(config_path)
    existing_plugins = load_installed_plugins(config.host.state_dir)
    record = existing_plugins.get(plugin_id)
    if record is None:
        raise NotFoundError(f"Plugin {plugin_id!r} is not installed")
    old_task_types = record_task_types(record, plugin_id)
    old_commit = record.get("commit")
    if not isinstance(old_commit, str) or not old_commit:
        raise ConfigError(f"Installed plugin {plugin_id!r} has an invalid commit value")
    repo_value = record.get("repo")
    repo_error = f"Installed plugin {plugin_id!r} has an invalid repo value"
    if not isinstance(repo_value, str) or not repo_value:
        raise ConfigError(repo_error)
    try:
        owner, name = parse_repo(repo_value)
    except RequestValidationError as exc:
        raise ConfigError(repo_error) from exc
    with tempfile.TemporaryDirectory(prefix="comex-plugin-") as temporary:
        destination = Path(temporary)
        repository, commit, archive = _fetch_plugin(owner, name, config)
        root = _extract_archive(archive, destination)
        manifest = _validate_plugin_candidate(root, plugin_id, repository)
        new_task_types = manifest["task_types"]
        _check_task_type_conflicts(existing_plugins, plugin_id, new_task_types)
        new_config_text, affected_workers, verification_worker = _updated_config_for_update(
            config, raw, old_task_types, new_task_types
        )
        final_dir, _record = _replace_installed_plugin(
            config_path=config_path,
            config=config,
            root=root,
            repository=repository,
            commit=commit,
            manifest=manifest,
            plugin_id=plugin_id,
            existing_plugins=existing_plugins,
            new_config_text=new_config_text,
            verification_worker=verification_worker,
        )
    return {
        "plugin_id": plugin_id,
        "repo": repository["full_name"],
        "old_commit": old_commit,
        "new_commit": commit,
        "task_types": list(new_task_types),
        "added_task_types": [
            task_type for task_type in new_task_types if task_type not in old_task_types
        ],
        "removed_task_types": [
            task_type for task_type in old_task_types if task_type not in new_task_types
        ],
        "affected_workers": affected_workers,
        "entry_point": manifest["entry_point"],
        "installed_path": str(final_dir),
        "config_path": str(config_path),
    }


def _replace_installed_plugin(
    *,
    config_path: Path,
    config: AppConfig,
    root: Path,
    repository: dict[str, str],
    commit: str,
    manifest: dict[str, Any],
    plugin_id: str,
    existing_plugins: dict[str, dict[str, Any]],
    new_config_text: str | None,
    verification_worker: str | None,
) -> tuple[Path, dict[str, Any]]:
    task_types = manifest["task_types"]
    record = {
        "plugin_id": plugin_id,
        "repo": repository["full_name"],
        "commit": commit,
        "task_types": list(task_types),
        "task_schemas": manifest["task_schemas"],
        "entry_point": manifest["entry_point"],
        "version": manifest["version"],
        "dependencies": manifest["dependencies"],
        "required_env": manifest["required_env"],
    }
    state_dir = config.host.state_dir
    plugins_dir = state_dir / "plugins"
    record_path = installed_plugins_path(state_dir)
    updated_plugins = dict(existing_plugins)
    updated_plugins[plugin_id] = record
    new_record_text = json.dumps({"plugins": updated_plugins}, indent=2, sort_keys=True) + "\n"
    old_record_text = record_path.read_text(encoding="utf-8") if record_path.exists() else None
    old_config_text = config_path.read_text(encoding="utf-8")
    final_dir = plugins_dir / plugin_id
    staging_dir = plugins_dir / f".stage-{plugin_id}-{uuid.uuid4().hex}"
    backup_dir = plugins_dir / f".backup-{plugin_id}-{uuid.uuid4().hex}"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copytree(root, staging_dir)
    except BaseException:
        shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    moved_old = False
    installed = False
    try:
        if final_dir.exists():
            os.replace(final_dir, backup_dir)
            moved_old = True
        os.replace(staging_dir, final_dir)
        installed = True
        try:
            _atomic_replace_text(record_path, new_record_text)
        except BaseException:
            _restore_installed_directory(final_dir, backup_dir if moved_old else None)
            installed = False
            raise
        if new_config_text is not None:
            try:
                _atomic_replace_text(config_path, new_config_text, validate_config=True)
            except BaseException:
                if old_record_text is None:
                    record_path.unlink(missing_ok=True)
                else:
                    _atomic_replace_text(record_path, old_record_text)
                _restore_installed_directory(final_dir, backup_dir if moved_old else None)
                installed = False
                raise
        if verification_worker is not None:
            runner = None
            try:
                runner = _start_plugin_runner(config_path, verification_worker, plugin_id)
                _verify_plugin_runner(config, verification_worker, task_types, runner)
            except BaseException:
                if runner is not None:
                    _stop_plugin_runner(runner, config.supervisor.shutdown_timeout_seconds + 5.0)
                _rollback_install(
                    config_path=config_path,
                    old_config_text=old_config_text,
                    new_config_text=new_config_text,
                    record_path=record_path,
                    old_record_text=old_record_text,
                    final_dir=final_dir,
                    backup_dir=backup_dir if moved_old else None,
                )
                installed = False
                raise
            else:
                _stop_plugin_runner(runner, config.supervisor.shutdown_timeout_seconds + 5.0)
    except BaseException:
        if not installed:
            shutil.rmtree(staging_dir, ignore_errors=True)
        if moved_old and backup_dir.exists() and not final_dir.exists():
            os.replace(backup_dir, final_dir)
        raise
    if moved_old:
        shutil.rmtree(backup_dir, ignore_errors=True)
    return final_dir, record
