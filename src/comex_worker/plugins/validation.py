from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from comex_worker.core.errors import NotFoundError, RequestValidationError, StorageError

IMPORT_TIMEOUT_SECONDS = 30.0

_REPO_PART_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_TASK_DEFINITION_RE = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")
_TASK_SCHEMA_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_VERSION_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DIST_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_VERSION_SPEC = r"(?:===|==|~=|!=|<=|>=|<|>)\s*[A-Za-z0-9][A-Za-z0-9.*+!_-]*"
_REQUIREMENT_RE = re.compile(
    rf"^{_DIST_NAME}"
    rf"(?:\s*\[\s*{_DIST_NAME}(?:\s*,\s*{_DIST_NAME})*\s*\])?"
    rf"(?:\s*\(?\s*{_VERSION_SPEC}(?:\s*,\s*{_VERSION_SPEC})*\s*\)?)?"
    r"(?:\s*;\s*\S[^;\r\n\x00]*)?$"
)
_PLUGIN_NAME_PREFIX = "CW.Plugin."
_MANIFEST_REQUIRED_FIELDS = ("id", "repo", "task_types", "entry_point", "version", "dependencies")
_MANIFEST_OPTIONAL_FIELDS = ("required_env", "task_schemas")
_TASK_SCHEMA_FIELDS = ("input_keys", "output_keys")
_TASK_PROBE_MARKER = "__COMEX_PLUGIN_TASKS__"
_TASK_PROBE_SCRIPT = (
    "import importlib.util, json, sys\n"
    "sys.dont_write_bytecode = True\n"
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


def _project_root(path: Path) -> Path:
    root = path.resolve()
    if not root.exists():
        raise NotFoundError("Plugin project directory was not found")
    if not root.is_dir():
        raise NotFoundError("Plugin project path is not a directory")
    return root


def _read_manifest_payload(root: Path) -> Any:
    manifest_path = root / "plugin.json"
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise RequestValidationError("Plugin manifest plugin.json is missing") from exc
    except UnicodeDecodeError as exc:
        raise RequestValidationError("Plugin manifest plugin.json is not valid JSON") from exc
    except OSError as exc:
        raise StorageError("Plugin manifest plugin.json could not be read") from exc
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise RequestValidationError("Plugin manifest plugin.json is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise RequestValidationError("Plugin manifest must be a JSON object")
    return payload


def _check_manifest_fields(payload: dict[str, Any]) -> dict[str, Any]:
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
    for field in ("id", "repo"):
        value = payload[field]
        if not isinstance(value, str) or not value:
            raise RequestValidationError(f"Plugin manifest {field} must be a non-empty string")
        manifest[field] = value
    for field in ("task_types", "entry_point", "version", "dependencies"):
        manifest[field] = payload[field]
    if "task_schemas" in payload:
        manifest["task_schemas"] = payload["task_schemas"]
    manifest["required_env"] = payload.get("required_env", [])
    return manifest


def _check_publishing(manifest: dict[str, Any]) -> None:
    repo = manifest["repo"]
    if (
        "://" in repo
        or repo.startswith("git@")
        or "\\" in repo
        or ".." in repo
        or any(char.isspace() for char in repo)
    ):
        raise RequestValidationError("Plugin manifest repo must have canonical owner/name form")
    parts = repo.split("/")
    if len(parts) != 2 or any(
        part in {".", ".."} or not _REPO_PART_RE.fullmatch(part) for part in parts
    ):
        raise RequestValidationError("Plugin manifest repo must have canonical owner/name form")
    name = parts[1]
    if not name.startswith(_PLUGIN_NAME_PREFIX) or len(name) <= len(_PLUGIN_NAME_PREFIX):
        raise RequestValidationError(
            "Plugin repository name must start with CW.Plugin. and include a plugin name"
        )
    if manifest["id"] != name.lower() or not _PLUGIN_ID_RE.fullmatch(manifest["id"]):
        raise RequestValidationError(
            "Plugin manifest id must equal the lowercased repository name and be a valid plugin id"
        )


def _check_version(manifest: dict[str, Any]) -> None:
    version = manifest["version"]
    if not isinstance(version, str) or not _VERSION_RE.fullmatch(version):
        raise RequestValidationError(
            "Plugin manifest version must be a semantic version (MAJOR.MINOR.PATCH)"
        )


def _check_task_types(manifest: dict[str, Any]) -> None:
    task_types = manifest["task_types"]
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


def _check_entry_point(root: Path, manifest: dict[str, Any]) -> None:
    entry_point = manifest["entry_point"]
    if not isinstance(entry_point, str) or not entry_point:
        raise RequestValidationError("Plugin entry_point must be a repo-relative .py path")
    path = PurePosixPath(entry_point)
    if (
        "\x00" in entry_point
        or "\\" in entry_point
        or entry_point.endswith("/")
        or re.match(r"^[A-Za-z]:", entry_point) is not None
        or path.is_absolute()
        or ".." in path.parts
        or not path.name.endswith(".py")
    ):
        raise RequestValidationError("Plugin entry_point must be a repo-relative .py path")
    relative = path.as_posix()
    candidate = root / relative
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise StorageError("Plugin entry_point could not be read") from exc
    if not resolved.is_relative_to(root):
        raise RequestValidationError("Plugin entry_point must stay inside the plugin project")
    if not candidate.is_file():
        raise RequestValidationError("Plugin manifest entry_point does not exist")
    try:
        with candidate.open("rb"):
            pass
    except OSError as exc:
        raise StorageError("Plugin entry_point could not be read") from exc
    manifest["entry_point"] = relative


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


def _check_task_schemas(manifest: dict[str, Any]) -> None:
    if "task_schemas" not in manifest:
        manifest["task_schemas"] = {}
        return
    manifest["task_schemas"] = _normalize_task_schemas(
        manifest["task_schemas"], manifest["task_types"]
    )


def _valid_requirement(value: Any) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and value == value.strip()
        and _REQUIREMENT_RE.fullmatch(value) is not None
    )


def _check_dependencies_and_env(manifest: dict[str, Any]) -> None:
    dependencies = manifest["dependencies"]
    if not isinstance(dependencies, list) or not all(
        isinstance(item, str) for item in dependencies
    ):
        raise RequestValidationError(
            "Plugin manifest dependencies must be a list of non-empty strings"
        )
    if not all(_valid_requirement(item) for item in dependencies):
        raise RequestValidationError(
            "Plugin manifest dependencies must be valid PEP 508-style requirements"
        )
    if len(set(dependencies)) != len(dependencies):
        raise RequestValidationError("Plugin manifest dependencies must be unique")
    required_env = manifest["required_env"]
    if not isinstance(required_env, list) or not all(
        isinstance(name, str) and name for name in required_env
    ):
        raise RequestValidationError(
            "Plugin manifest required_env must be a list of unique environment variable names"
        )
    if not all(_ENV_NAME_RE.fullmatch(name) for name in required_env):
        raise RequestValidationError(
            "Plugin manifest required_env must be a list of unique environment variable names"
        )
    if len(set(required_env)) != len(required_env):
        raise RequestValidationError(
            "Plugin manifest required_env must be a list of unique environment variable names"
        )
    manifest["dependencies"] = list(dependencies)
    manifest["required_env"] = list(required_env)


def _verify_decorated_workers(root: Path, entry_point: str, task_types: list[str]) -> None:
    try:
        # The plugin entry point is intentionally imported to validate its decorator.
        completed = subprocess.run(  # noqa: S603
            [sys.executable, "-B", "-c", _TASK_PROBE_SCRIPT, str(root / entry_point)],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=IMPORT_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RequestValidationError(
            "Plugin entry point import timed out; run `uv sync` in the plugin project "
            "to install its environment"
        ) from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise RequestValidationError(
            "Plugin entry point could not be imported; run `uv sync` in the plugin project "
            "to install its environment"
        ) from exc
    if completed.returncode != 0:
        raise RequestValidationError(
            "Plugin entry point could not be imported; run `uv sync` in the plugin project "
            "to install its environment"
        )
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


def _validate(path: Path, *, require_publishing: bool) -> dict[str, Any]:
    root = _project_root(path)
    payload = _read_manifest_payload(root)
    manifest = _check_manifest_fields(payload)
    if require_publishing:
        _check_publishing(manifest)
    _check_version(manifest)
    _check_task_types(manifest)
    _check_entry_point(root, manifest)
    _check_task_schemas(manifest)
    _check_dependencies_and_env(manifest)
    _verify_decorated_workers(root, manifest["entry_point"], manifest["task_types"])
    return {
        "path": str(root),
        "plugin_id": manifest["id"],
        "repo": manifest["repo"],
        "version": manifest["version"],
        "task_types": list(manifest["task_types"]),
        "entry_point": manifest["entry_point"],
    }


def validate_plugin_structure(path: Path) -> dict[str, Any]:
    """Validate the project structure without publishing-name constraints."""
    return _validate(path, require_publishing=False)


def validate_plugin_project(path: Path) -> dict[str, Any]:
    """Validate a plugin project including publishing-name constraints."""
    return _validate(path, require_publishing=True)
