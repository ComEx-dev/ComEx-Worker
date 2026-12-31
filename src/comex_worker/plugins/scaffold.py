from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from comex_worker.core.errors import ConflictError, RequestValidationError, StorageError

_REPO_PART_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
_TASK_DEFINITION_RE = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")
_PLUGIN_VERSION = "0.1.0"
_PLUGIN_DEPENDENCIES = ["conductor-python==2.1.0"]

_ENTRY_POINT_TEMPLATE = """from conductor.client.worker.worker_task import worker_task

@worker_task(task_definition_name={task_definition_name_json}, register_task_def=True)
def {function_name}(name: str) -> dict:
    return {{"result": f"Hello {{name}}"}}
"""

_README_TEMPLATE = """# {repo_name}

ComEx-Worker plugin that provides {task_types}.

## Install

```bash
comex-worker plugin install {plugin_id}
```

## Local test

```bash
uv sync
uv run python -c "import importlib.util, json; spec = importlib.util.spec_from_file_location('plugin', '{entry_point}'); module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module); print(json.dumps(module.{function_name}('Ada')))"
```

The last command prints `{{"result": "Hello Ada"}}`.
"""

_PYPROJECT_TEMPLATE = """[project]
name = "{package_name}"
version = "{version}"
requires-python = ">=3.12"
dependencies = {dependencies}
"""


def parse_repo(repo: str) -> tuple[str, str]:
    """Return the canonical (owner, name) for an owner/repo string or GitHub URL."""
    raw = repo.strip()
    for prefix in ("https://github.com/", "http://github.com/", "git@github.com:"):
        if raw.startswith(prefix):
            raw = raw[len(prefix) :]
            break
    raw = raw.rstrip("/").removesuffix(".git").rstrip("/")
    parts = raw.split("/")
    if (
        len(parts) != 2
        or any(part in {".", ".."} for part in parts)
        or not all(_REPO_PART_RE.fullmatch(part) for part in parts)
    ):
        raise RequestValidationError("Plugin repository must be in owner/repo form")
    return parts[0], parts[1]


def plugin_id_for_repo(repo_name: str) -> str:
    return repo_name.lower()


def _validate_entry_point(entry_point: str) -> PurePosixPath:
    path = PurePosixPath(entry_point)
    if (
        not entry_point
        or "\x00" in entry_point
        or "\\" in entry_point
        or entry_point.endswith("/")
        or re.match(r"^[A-Za-z]:", entry_point) is not None
        or path.is_absolute()
        or ".." in path.parts
        or not path.name.endswith(".py")
    ):
        raise RequestValidationError("Entry point must be a repo-relative .py path")
    return path


def _entry_point_source(task_types: list[str]) -> str:
    functions: list[str] = []
    used_names: set[str] = set()
    for index, task_type in enumerate(task_types):
        base_name = "greet" if index == 0 else "greet_" + re.sub(r"[^A-Za-z0-9_]", "_", task_type)
        function_name = base_name
        suffix = 2
        while function_name in used_names:
            function_name = f"{base_name}_{suffix}"
            suffix += 1
        used_names.add(function_name)
        functions.append(
            _ENTRY_POINT_TEMPLATE.format(
                task_definition_name_json=json.dumps(task_type),
                function_name=function_name,
            ).rstrip()
        )
    return "\n\n".join(functions) + "\n"


def scaffold_plugin(
    repo: str,
    *,
    task_types: Sequence[str],
    entry_point: str = "hello_world.py",
    force: bool = False,
) -> dict[str, Any]:
    owner, repo_name = parse_repo(repo)
    declared = list(task_types)
    if not declared or any(not isinstance(task, str) or not task for task in declared):
        raise RequestValidationError("task types must be a non-empty list")
    if len(set(declared)) != len(declared):
        raise RequestValidationError("task types must be unique")
    if not all(_TASK_DEFINITION_RE.fullmatch(task) for task in declared):
        raise RequestValidationError("task type must match ^[a-z][a-z0-9_.]{0,63}$")
    entry_path = _validate_entry_point(entry_point)
    plugin_id = plugin_id_for_repo(repo_name)
    if not _PLUGIN_ID_RE.fullmatch(plugin_id):
        raise RequestValidationError("Plugin id derived from the repository name is invalid")
    target = Path.cwd() / repo_name
    if target.exists():
        if not target.is_dir():
            raise ConflictError(f"Plugin target is not a directory: {target}")
        if any(target.iterdir()) and not force:
            raise ConflictError(
                f"Refusing to overwrite non-empty plugin directory without --force: {target}"
            )
    entry_file = target / entry_path
    if entry_file.is_dir():
        raise ConflictError(f"Entry point path is a directory: {entry_file}")
    generated_paths = {
        target / "plugin.json",
        target / "pyproject.toml",
        target / "README.md",
    }
    ancestor = target
    for part in entry_path.parts[:-1]:
        ancestor = ancestor / part
        if ancestor in generated_paths or (ancestor.exists() and not ancestor.is_dir()):
            raise ConflictError(f"Entry point path conflicts with an existing path: {ancestor}")
    manifest = {
        "id": plugin_id,
        "repo": f"{owner}/{repo_name}",
        "task_types": declared,
        "entry_point": entry_path.as_posix(),
        "version": _PLUGIN_VERSION,
        "task_schemas": {
            task: {"input_keys": ["name"], "output_keys": ["result"]} for task in declared
        },
        "dependencies": list(_PLUGIN_DEPENDENCIES),
    }
    manifest_source = json.dumps(manifest, indent=2) + "\n"
    pyproject_source = _PYPROJECT_TEMPLATE.format(
        package_name=plugin_id.replace(".", "-"),
        version=_PLUGIN_VERSION,
        dependencies=json.dumps(_PLUGIN_DEPENDENCIES),
    )
    first_function = "greet"
    entry_source = _entry_point_source(declared)
    readme_source = _README_TEMPLATE.format(
        repo_name=repo_name,
        task_types=", ".join(f"`{task_type}`" for task_type in declared),
        function_name=first_function,
        plugin_id=plugin_id,
        entry_point=entry_path.as_posix(),
    )
    try:
        target.mkdir(parents=True, exist_ok=True)
        entry_file.parent.mkdir(parents=True, exist_ok=True)
        (target / "plugin.json").write_text(manifest_source, encoding="utf-8")
        (target / "pyproject.toml").write_text(pyproject_source, encoding="utf-8")
        entry_file.write_text(entry_source, encoding="utf-8")
        (target / "README.md").write_text(readme_source, encoding="utf-8")
    except OSError as exc:
        raise StorageError("Plugin scaffold files could not be written") from exc
    return {
        "root": str(target),
        "repo": manifest["repo"],
        "plugin_id": plugin_id,
        "task_types": declared,
        "entry_point": entry_path.as_posix(),
        "files": ["plugin.json", "pyproject.toml", entry_path.as_posix(), "README.md"],
    }
