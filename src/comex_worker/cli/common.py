from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import typer
from pydantic import ValidationError
from rich.console import Console
from typer.core import TyperGroup

from comex_worker.core.config import AppConfig, load_config
from comex_worker.core.constants import default_config_path
from comex_worker.core.errors import ComexError, RequestValidationError, WorkerRuntimeError
from comex_worker.registry.store import Registry
from comex_worker.security.templates import TemplateRegistry, load_templates

if TYPE_CHECKING:
    from typer._click import Context as ParserContext
    from typer._click.exceptions import UsageError
else:
    try:
        from typer._click.exceptions import UsageError
    except ImportError:  # Older supported Typer releases use external Click.
        from click.exceptions import UsageError

stdout_console = Console()
stderr_console = Console(stderr=True)


@dataclass(slots=True)
class CliState:
    config_path: Path
    json_output: bool


def state_from(ctx: typer.Context) -> CliState:
    root = ctx.find_root()
    state = root.obj
    if isinstance(state, CliState):
        return state
    return CliState(config_path=default_config_path(), json_output=False)


def load_app_config(ctx: typer.Context, *, validate_task_types: bool = True) -> AppConfig:
    return load_config(state_from(ctx).config_path, validate_task_types=validate_task_types)


def load_templates_for(config: AppConfig) -> TemplateRegistry:
    directory = config.host.queries_dir or (config.host.state_dir / "queries")
    return load_templates(directory, config.sql_policies)


def registry_for(config: AppConfig) -> Registry:
    return Registry(config.host.state_dir / "registry.sqlite3")


def emit(
    ctx: typer.Context,
    data: Any,
    render: Callable[[Any], None] | None = None,
) -> None:
    state = state_from(ctx)
    if state.json_output:
        typer.echo(json.dumps({"ok": True, "data": data}, indent=2, default=str))
        return
    if render is not None:
        render(data)
    else:
        typer.echo(json.dumps(data, indent=2, default=str))


def _emit_json_error(error: ComexError) -> None:
    typer.echo(json.dumps({"ok": False, "error": error.to_dict()}, indent=2, default=str))


def _exit_with_json_usage_error(exc: UsageError) -> NoReturn:
    # Parser messages can include raw arguments. Only identify declared parameters.
    message = "Invalid command-line arguments"
    if isinstance(exc, typer.BadParameter) and exc.param is not None:
        parameter = exc.param.opts[0] if exc.param.opts else exc.param.name
        message = f"Invalid or missing value for {parameter}"
    error = RequestValidationError(f"{message}. Run the command with --help for usage.")
    _emit_json_error(error)
    raise typer.Exit(code=error.exit_code) from None


class JsonUsageGroup(TyperGroup):
    def parse_args(self, ctx: ParserContext, args: list[str]) -> list[str]:
        # The root has no value-taking options; a leading --json is unambiguous
        # even if parsing fails before setting ctx.params.
        json_requested = args[:1] == ["--json"]
        try:
            return super().parse_args(ctx, args)
        except UsageError as exc:
            if json_requested:
                _exit_with_json_usage_error(exc)
            raise

    def invoke(self, ctx: ParserContext) -> Any:
        try:
            return super().invoke(ctx)
        except UsageError as exc:
            if ctx.params.get("json_output") is True:
                _exit_with_json_usage_error(exc)
            raise


def fail(ctx: typer.Context, error: ComexError) -> None:
    state = state_from(ctx)
    if state.json_output:
        _emit_json_error(error)
        return
    stderr_console.print(f"[bold red]{error.code.value}[/bold red] {error.message}")
    stderr_console.print(
        f"[dim]diagnostic_ref={error.diagnostic_ref} retryable={str(error.retryable).lower()}[/dim]"
    )


def _pydantic_to_error(exc: ValidationError) -> ComexError:
    parts: list[str] = []
    for error in exc.errors(include_url=False, include_input=False):
        location = ".".join(str(part) for part in error.get("loc", ()))
        message = error.get("msg", "invalid value")
        parts.append(f"{location}: {message}" if location else message)
    return RequestValidationError("Invalid input: " + "; ".join(parts))


@contextmanager
def error_boundary(ctx: typer.Context) -> Iterator[None]:
    try:
        yield
    except ComexError as exc:
        fail(ctx, exc)
        raise typer.Exit(code=exc.exit_code) from None
    except ValidationError as exc:
        error = _pydantic_to_error(exc)
        fail(ctx, error)
        raise typer.Exit(code=error.exit_code) from None
    except KeyboardInterrupt:
        typer.echo("Interrupted", err=True)
        raise typer.Exit(code=130) from None
    except OSError as exc:
        error = WorkerRuntimeError("A local file or system operation failed")
        fail(ctx, error)
        raise typer.Exit(code=error.exit_code) from exc


def require_worker(config: AppConfig, worker_id: str | None) -> list[str]:
    if worker_id is None:
        return [worker.id for worker in config.workers]
    for worker in config.workers:
        if worker.id == worker_id:
            return [worker_id]
    from comex_worker.core.errors import NotFoundError

    raise NotFoundError(f"Unknown worker {worker_id!r}")


def iso_now() -> str:
    from datetime import UTC, datetime

    return datetime.now(UTC).isoformat().replace("+00:00", "Z")
