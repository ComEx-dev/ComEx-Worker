from __future__ import annotations

import json
import re
from collections.abc import Sequence
from pathlib import Path, PurePosixPath
from typing import Any

from comex_worker.core.errors import ConflictError, RequestValidationError

_REPO_PART_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_TASK_DEFINITION_RE = re.compile(r"^[a-z][a-z0-9_.]{0,63}$")
_PLUGIN_VERSION = "0.1.0"
_PLUGIN_DEPENDENCIES = ["conductor-python==2.1.0"]
_PLUGIN_INPUTS = ["name: str"]
_PLUGIN_OUTPUTS = ["result: dict"]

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
    raw = raw.removesuffix(".git").strip("/")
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
        or "\\" in entry_point
        or path.is_absolute()
        or ".." in path.parts
        or not path.name.endswith(".py")
    ):
        raise RequestValidationError("Entry point must be a repo-relative .py path")
    return path


def _entry_point_source(task_types: list[str]) -> str:
    functions: list[str] = []
    for index, task_type in enumerate(task_types):
        function_name = (
            "greet" if index == 0 else "greet_" + re.sub(r"[^A-Za-z0-9_]", "_", task_type)
        )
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
    task_types: Sequence[str] = ("hello_work",),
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
    target = Path.cwd() / repo_name
    if target.exists():
        if not target.is_dir():
            raise ConflictError(f"Plugin target is not a directory: {target}")
        if any(target.iterdir()) and not force:
            raise ConflictError(
                f"Refusing to overwrite non-empty plugin directory without --force: {target}"
            )
    target.mkdir(parents=True, exist_ok=True)
    entry_file = target / entry_path
    if entry_file.is_dir():
        raise ConflictError(f"Entry point path is a directory: {entry_file}")
    entry_file.parent.mkdir(parents=True, exist_ok=True)
    manifest = {
        "id": plugin_id,
        "repo": f"{owner}/{repo_name}",
        "task_types": declared,
        "entry_point": entry_path.as_posix(),
        "version": _PLUGIN_VERSION,
        "inputs": list(_PLUGIN_INPUTS),
        "outputs": list(_PLUGIN_OUTPUTS),
        "dependencies": list(_PLUGIN_DEPENDENCIES),
    }
    manifest_path = target / "plugin.json"
    pyproject_path = target / "pyproject.toml"
    readme_path = target / "README.md"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    pyproject_path.write_text(
        _PYPROJECT_TEMPLATE.format(
            package_name=plugin_id.replace(".", "-"),
            version=_PLUGIN_VERSION,
            dependencies=json.dumps(_PLUGIN_DEPENDENCIES),
        ),
        encoding="utf-8",
    )
    first_function = "greet"
    entry_file.write_text(_entry_point_source(declared), encoding="utf-8")
    readme_path.write_text(
        _README_TEMPLATE.format(
            repo_name=repo_name,
            task_types=", ".join(f"`{task_type}`" for task_type in declared),
            function_name=first_function,
            plugin_id=plugin_id,
            entry_point=entry_path.as_posix(),
        ),
        encoding="utf-8",
    )
    return {
        "root": str(target),
        "repo": manifest["repo"],
        "plugin_id": plugin_id,
        "task_types": declared,
        "entry_point": entry_path.as_posix(),
        "files": ["plugin.json", "pyproject.toml", entry_path.as_posix(), "README.md"],
    }
