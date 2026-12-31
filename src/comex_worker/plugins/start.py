from __future__ import annotations

import contextlib
import importlib.util
import inspect
import json
import sys
import uuid
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from comex_worker.core.errors import (
    AppCancelledError,
    RequestValidationError,
    WorkerRuntimeError,
)
from comex_worker.plugin_api import PluginError
from comex_worker.plugins.validation import validate_plugin_structure

_INSTALL_HINT = "run `uv sync` in the plugin project to install its environment"
_IMPORT_ERROR = f"Plugin entry point could not be imported; {_INSTALL_HINT}"


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Unsupported JSON constant: {value}")


def _decode_value(raw: str) -> Any:
    try:
        return json.loads(raw, parse_constant=_reject_json_constant)
    except ValueError:
        return raw


def _parse_inputs(raw_inputs: Sequence[str]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for item in raw_inputs:
        if "=" not in item:
            raise RequestValidationError("--input values must use KEY=VALUE form")
        key, raw = item.split("=", 1)
        if not key:
            raise RequestValidationError("--input keys must not be empty")
        values[key] = _decode_value(raw)
    return values


@contextlib.contextmanager
def _import_path(root: Path) -> Iterator[None]:
    entry = str(root)
    inserted = entry not in sys.path
    if inserted:
        sys.path.insert(0, entry)
    try:
        yield
    finally:
        if inserted and entry in sys.path:
            sys.path.remove(entry)


def _resolve_task_function(root: Path, entry_point: str, task_type: str) -> Any:
    from conductor.client.automator.task_handler import _decorated_functions
    from conductor.client.worker import worker_task as worker_task_module

    module_name = f"comex_plugin_start_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, root / entry_point)
    if spec is None or spec.loader is None:
        raise RequestValidationError(_IMPORT_ERROR)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    before = dict(_decorated_functions)
    before_modules = set(sys.modules)
    registrations: list[tuple[str, Any, bool]] = []
    original_register = worker_task_module.register_decorated_fn

    def recording_register(name: str, *args: Any, **kwargs: Any) -> Any:
        registrations.append(
            (name, kwargs.get("func"), bool(kwargs.get("register_task_def", False)))
        )
        return original_register(name, *args, **kwargs)

    worker_task_module.register_decorated_fn = recording_register
    try:
        with contextlib.redirect_stdout(sys.stderr):
            spec.loader.exec_module(module)
    except (Exception, SystemExit) as exc:
        raise RequestValidationError(_IMPORT_ERROR) from exc
    finally:
        worker_task_module.register_decorated_fn = original_register
        for key in list(_decorated_functions):
            if key not in before:
                _decorated_functions.pop(key, None)
            elif _decorated_functions[key] is not before[key]:
                _decorated_functions[key] = before[key]
        sys.modules.pop(module_name, None)
        for name in list(sys.modules):
            if name in before_modules:
                continue
            module_file = getattr(sys.modules[name], "__file__", None)
            if not module_file:
                continue
            try:
                if Path(module_file).resolve().is_relative_to(root):
                    sys.modules.pop(name, None)
            except (OSError, TypeError, ValueError):
                continue
    matches = [(func, register) for name, func, register in registrations if name == task_type]
    if not matches:
        raise RequestValidationError(
            f"Plugin entry point does not declare a worker for {task_type!r}"
        )
    if len(matches) > 1:
        raise RequestValidationError(
            f"Plugin entry point declares multiple workers for {task_type!r}"
        )
    func, register = matches[0]
    if not register:
        raise RequestValidationError(f"Plugin worker {task_type!r} must set register_task_def=True")
    if not callable(func):
        raise RequestValidationError(f"Plugin worker {task_type!r} is not callable")
    return func


def _function_parameters(func: Any) -> dict[str, inspect.Parameter]:
    try:
        signature = inspect.signature(func)
    except (TypeError, ValueError) as exc:
        raise RequestValidationError("Plugin task function signature is not supported") from exc
    parameters: dict[str, inspect.Parameter] = {}
    for parameter in signature.parameters.values():
        if parameter.kind is inspect.Parameter.POSITIONAL_ONLY:
            raise RequestValidationError(
                f"Plugin task function parameter {parameter.name!r} is positional-only"
            )
        if parameter.kind is inspect.Parameter.VAR_POSITIONAL:
            raise RequestValidationError("Plugin task function cannot use *args")
        if parameter.kind is inspect.Parameter.VAR_KEYWORD:
            raise RequestValidationError("Plugin task function cannot use **kwargs")
        parameters[parameter.name] = parameter
    return parameters


def _stdin_is_tty() -> bool:
    return bool(getattr(sys.stdin, "isatty", lambda: False)())


def _prompt(name: str) -> Any:
    sys.stderr.write(f"{name}: ")
    sys.stderr.flush()
    try:
        raw = input()
    except KeyboardInterrupt as exc:
        raise AppCancelledError("Input prompt was interrupted") from exc
    except EOFError as exc:
        raise RequestValidationError(f"Missing required input {name!r}") from exc
    return _decode_value(raw)


def _invoke(func: Any, values: dict[str, Any]) -> Any:
    try:
        with contextlib.redirect_stdout(sys.stderr):
            return func(**values)
    except PluginError as exc:
        raise WorkerRuntimeError(f"{exc.code}: {exc.message}") from exc
    except SystemExit as exc:
        if exc.code in (0, None):
            return None
        raise WorkerRuntimeError("Plugin task exited with a non-zero status (SystemExit)") from exc
    except Exception as exc:
        raise WorkerRuntimeError(f"Plugin task failed with {type(exc).__name__}") from exc


def start_plugin(
    path: Path,
    *,
    task_type: str | None = None,
    inputs: Sequence[str] | None = None,
    json_output: bool = False,
) -> dict[str, Any]:
    """Execute one decorated plugin task function locally."""
    validation = validate_plugin_structure(path)
    declared: list[str] = validation["task_types"]
    if task_type is None:
        if len(declared) != 1:
            raise RequestValidationError(
                "Plugin declares multiple task types; pass --task-type to select one"
            )
        selected = declared[0]
    else:
        if task_type not in declared:
            raise RequestValidationError(f"Task type {task_type!r} is not declared by the plugin")
        selected = task_type
    root = Path(validation["path"])
    supplied: dict[str, Any] | None = None
    with _import_path(root):
        func = _resolve_task_function(root, validation["entry_point"], selected)
        parameters = _function_parameters(func)
        provided = _parse_inputs(inputs or [])
        unknown = [key for key in provided if key not in parameters]
        if unknown:
            raise RequestValidationError("Unknown --input key(s): " + ", ".join(sorted(unknown)))
        supplied = provided
        missing = [
            name
            for name, parameter in parameters.items()
            if parameter.default is inspect.Parameter.empty and name not in supplied
        ]
        if missing:
            if json_output or not _stdin_is_tty():
                raise RequestValidationError("Missing required input(s): " + ", ".join(missing))
            for name in missing:
                supplied[name] = _prompt(name)
        result = _invoke(func, supplied)
    try:
        json.dumps(result, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise WorkerRuntimeError("Plugin task result is not JSON-serializable") from exc
    return {"task_type": selected, "result": result}
