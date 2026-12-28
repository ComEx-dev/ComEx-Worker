from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import psutil
import structlog
import typer
import yaml
from pydantic import ValidationError
from rich.console import Console
from rich.table import Table
from rich.text import Text

from comex_worker import __version__
from comex_worker.benchmarks import ALL_PROFILES, PROFILES, run_benchmark
from comex_worker.cli import select as cli_select
from comex_worker.cli.common import (
    CliState,
    JsonUsageGroup,
    emit,
    error_boundary,
    load_app_config,
    load_templates_for,
    registry_for,
    require_worker,
    state_from,
)
from comex_worker.cli.logs import collect_logs, follow_logs, render_logs
from comex_worker.connectors.factory import create_connector
from comex_worker.core.config import (
    AppConfig,
    WorkerConfig,
    config_to_public_dict,
    format_validation_error,
    load_config,
    validate_worker_id,
)
from comex_worker.core.constants import (
    CONTRACT_VERSION,
    SUPPORTED_WORKER_VERSION_MAX_EXCLUSIVE,
    SUPPORTED_WORKER_VERSION_MIN,
    default_config_path,
)
from comex_worker.core.errors import (
    AuthorizationError,
    ComexError,
    ConfigError,
    ConflictError,
    ErrorCode,
    NotFoundError,
    RequestValidationError,
    SqlPolicyError,
    WorkerRuntimeError,
)
from comex_worker.core.identity import (
    load_or_create_host_identity,
    read_host_identity,
)
from comex_worker.core.scaffold import init_project
from comex_worker.credentials.store import CredentialStore
from comex_worker.observability.diagnostics import build_support_bundle, run_doctor
from comex_worker.observability.logging import configure_logging
from comex_worker.observability.metrics import compute_metrics, render_prometheus
from comex_worker.registration.enroll import enroll_worker
from comex_worker.registration.inventory import (
    MAX_CURSOR_LENGTH,
    MAX_HOST_LENGTH,
    MAX_PAGE_SIZE,
    PAGE_SIZE,
    WorkerPage,
    list_registered_workers,
)
from comex_worker.registration.rotate import rotate_worker
from comex_worker.registration.unregister import unregister_worker
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.sql_policy import validate_sql_policy
from comex_worker.services.manager import (
    install_service,
    preflight_service,
    restart_service,
    rollback_service,
    service_status,
    start_service,
    stop_service,
    uninstall_service,
    upgrade_service,
)
from comex_worker.supervisor.control import control_request, supervisor_health
from comex_worker.supervisor.heartbeat import (
    compatibility_summary,
    read_heartbeat_state,
    read_runtime_compatibility_state,
)
from comex_worker.supervisor.launcher import ensure_supervisor
from comex_worker.supervisor.status import build_host_status
from comex_worker.supervisor.supervisor import Supervisor
from comex_worker.tasks.validation import validate_task_input

app = typer.Typer(
    name="comex-worker",
    cls=JsonUsageGroup,
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
    help="ComEx secure outbound worker runtime for Conductor OSS and corporate resources.",
)
config_app = typer.Typer(
    help="Validate, inspect or update configuration.", invoke_without_command=True
)
host_app = typer.Typer(help="Host and supervisor state.")
worker_app = typer.Typer(help="Manage worker processes through the host supervisor.")
service_app = typer.Typer(help="Install and inspect the OS service.")
sql_app = typer.Typer(
    help="SQL policy validation, connectivity probes and saved-config management."
)
task_app = typer.Typer(help="Validate structured task requests.")
supervisor_app = typer.Typer(help="Run or gracefully restart the host supervisor.")
server_app = typer.Typer(help="Register and select Conductor servers.")
update_app = typer.Typer(help="Update local configuration entries.")
update_worker_app = typer.Typer(help="Update worker entries in config.yaml.")
app.add_typer(config_app, name="config")
app.add_typer(host_app, name="host")
app.add_typer(worker_app, name="worker")
app.add_typer(service_app, name="service")
app.add_typer(sql_app, name="sql")
app.add_typer(task_app, name="task")
app.add_typer(supervisor_app, name="supervisor")
app.add_typer(server_app, name="server")
app.add_typer(update_app, name="update")
update_app.add_typer(update_worker_app, name="worker")


@app.callback()
def _root(
    ctx: typer.Context,
    json_output: bool = typer.Option(False, "--json", help="Emit machine-readable JSON."),
) -> None:
    ctx.obj = CliState(config_path=default_config_path(), json_output=json_output)


# ---- Version / init -------------------------------------------------------
@app.command()
def version(ctx: typer.Context) -> None:
    """Print runtime version."""
    data = {
        "name": "comex-worker",
        "version": __version__,
        "contract_version": CONTRACT_VERSION,
        "supported_worker_versions": {
            "minimum": SUPPORTED_WORKER_VERSION_MIN,
            "maximum": SUPPORTED_WORKER_VERSION_MAX_EXCLUSIVE,
        },
        "python": platform.python_version(),
    }
    emit(
        ctx,
        data,
        lambda d: typer.echo(
            f"{d['name']} {d['version']} (contract {d['contract_version']}, Python {d['python']})"
        ),
    )


@app.command()
def init(
    ctx: typer.Context,
    force: bool = typer.Option(False, "--force", help="Overwrite existing scaffold files."),
) -> None:
    """Create a development configuration in ~/.comex."""
    with error_boundary(ctx):
        result = init_project(force=force)

        def render(data: dict[str, Any]) -> None:
            Console().print(f"Initialized ComEx-Worker development scaffold in {data['root']}")
            for key in ("config", "template", "env_example", "host_id"):
                Console().print(f"  {key}: {data[key]}")
            Console().print("Next steps:")
            for step in data["next_steps"]:
                Console().print(f"  - {step}")

        emit(ctx, result, render)


# ---- Config ---------------------------------------------------------------
@config_app.callback()
def config_update(
    ctx: typer.Context,
    allow_cert: str | None = typer.Option(
        None,
        "--allow-cert",
        metavar="true|false",
        help="Persist conductor.allow_cert: trust the embedded renewed Zscaler root CA for HTTPS calls.",
    ),
) -> None:
    """Validate, inspect or update configuration."""
    if allow_cert is None:
        if ctx.invoked_subcommand is None:
            typer.echo(ctx.get_help())
            raise typer.Exit(code=2)
        return
    parsed = allow_cert.strip().lower()
    with error_boundary(ctx):
        if ctx.invoked_subcommand is not None:
            raise RequestValidationError("--allow-cert cannot be combined with a config subcommand")
        if parsed not in {"true", "false"}:
            raise RequestValidationError("--allow-cert must be true or false")
        config = load_app_config(ctx)
        path = _raw_config_path(config)
        value = parsed == "true"
        _set_conductor_allow_cert(path, value, active_server=config.active_server)
        data = {"config_path": str(path), "allow_cert": value}

        def render(payload: dict[str, Any]) -> None:
            Console().print(
                f"conductor.allow_cert = {'true' if payload['allow_cert'] else 'false'} "
                f"({payload['config_path']})"
            )

        emit(ctx, data, render)
    if ctx.invoked_subcommand is None:
        raise typer.Exit()


@config_app.command("validate")
def config_validate(
    ctx: typer.Context,
    check_files: bool = typer.Option(
        False, "--check-files", help="Check referenced local files exist."
    ),
) -> None:
    """Validate YAML configuration, policies and query templates without network access."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        templates = load_templates_for(config)
        if check_files:
            for label, path in (
                ("conductor.ca_bundle", config.conductor.ca_bundle),
                ("conductor.client_cert", config.conductor.client_cert),
                ("conductor.client_key", config.conductor.client_key),
            ):
                if path is not None and not path.is_file():
                    raise ConfigError(f"{label} file is missing: {path}")
            for destination in config.storage.destinations:
                if (
                    destination.type == "local"
                    and destination.root is not None
                    and destination.root.exists()
                    and not destination.root.is_dir()
                ):
                    raise ConfigError(f"Storage root is not a directory: {destination.root}")
        data = {
            "valid": True,
            "config_path": str(config.source_path),
            "environment": config.host.environment,
            "host_id": config.host.id,
            "workers": [worker.id for worker in config.workers],
            "resources": sorted(config.resources),
            "policies": sorted(config.sql_policies),
            "destinations": [destination.id for destination in config.storage.destinations],
            "templates": [
                {
                    "id": template.id,
                    "version": template.version,
                    "checksum": template.checksum(),
                    "resource_id": template.resource_id,
                }
                for template in sorted(templates.templates(), key=lambda t: (t.id, t.version))
            ],
        }

        def render(payload: dict[str, Any]) -> None:
            console = Console()
            console.print(f"[green]Configuration valid[/green] ({payload['config_path']})")
            console.print(
                f"environment={payload['environment']} workers={len(payload['workers'])} "
                f"resources={len(payload['resources'])} templates={len(payload['templates'])}"
            )

        emit(ctx, data, render)


@config_app.command("show")
def config_show(ctx: typer.Context) -> None:
    """Show effective configuration with secret references only (never secret values)."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        data = config_to_public_dict(config)
        if state_from(ctx).json_output:
            emit(ctx, data)
        else:
            typer.echo(yaml.safe_dump(data, sort_keys=False))


def _raw_config_path(config: AppConfig) -> Path:
    if config.source_path is None:
        raise ConfigError("Configuration path is unavailable")
    return config.source_path


def _read_raw_config(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot read configuration file: {path}") from exc
    if not isinstance(data, dict):
        raise ConfigError("Configuration root must be a mapping")
    return data


def _write_config_text(path: Path, text: str, *, preserve_mode: bool = False) -> AppConfig:
    fd, temporary_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        validated = load_config(temporary)
        if preserve_mode:
            os.chmod(temporary, path.stat().st_mode & 0o7777)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    validated.source_path = path
    return validated


def _write_raw_config(path: Path, data: dict[str, Any]) -> AppConfig:
    return _write_config_text(path, yaml.safe_dump(data, sort_keys=False))


def _line_indent(line: str) -> str:
    return line[: len(line) - len(line.lstrip())]


def _block_header_index(lines: list[str], key: str, *, indent: str | None = None) -> int | None:
    escaped = re.escape(key)
    pattern = re.compile(
        rf"^(?P<indent>[ \t]*)(?:{escaped}|\"{escaped}\"|'{escaped}')\s*:\s*(?:#.*)?$"
    )
    for index, line in enumerate(lines):
        match = pattern.match(line.rstrip("\r\n"))
        if match and (indent is None or match.group("indent") == indent):
            return index
    return None


def _block_content_indexes(lines: list[str], header_index: int) -> list[int]:
    header_indent = _line_indent(lines[header_index].rstrip("\r\n"))
    content: list[int] = []
    for index in range(header_index + 1, len(lines)):
        stripped = lines[index].rstrip("\r\n")
        if not stripped.strip() or stripped.lstrip().startswith("#"):
            continue
        if len(_line_indent(stripped)) <= len(header_indent):
            break
        content.append(index)
    return content


def _upsert_mapping_bool(
    lines: list[str],
    header_index: int,
    *,
    key: str,
    rendered: str,
    newline: str,
    label: str,
) -> None:
    content = _block_content_indexes(lines, header_index)
    if not content:
        raise ConfigError(f"Configuration must contain a block-style {label} mapping")
    indent_width = min(len(_line_indent(lines[index])) for index in content)
    indent = " " * indent_width
    escaped = re.escape(key)
    key_pattern = re.compile(rf"^(?P<indent>[ \t]+)(?:{escaped}|\"{escaped}\"|'{escaped}')\s*:")
    for index in content:
        line = lines[index].rstrip("\r\n")
        if len(_line_indent(line)) != indent_width or key_pattern.match(line) is None:
            continue
        old_line = lines[index]
        old_body = old_line.rstrip("\r\n")
        ending = old_line[len(old_body) :]
        comment_match = re.search(r"\s+#.*$", old_body)
        comment = comment_match.group(0) if comment_match else ""
        lines[index] = f"{indent}{key}: {rendered}{comment}{ending}"
        return
    insert_at = content[-1] + 1
    ending = (
        newline if insert_at < len(lines) or lines[insert_at - 1].endswith(("\n", "\r")) else ""
    )
    if insert_at == len(lines) and not ending:
        lines[insert_at - 1] += newline
    lines.insert(insert_at, f"{indent}{key}: {rendered}{ending}")


def _set_conductor_allow_cert(path: Path, value: bool, *, active_server: str | None) -> None:
    try:
        original = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ConfigError(f"Cannot read configuration file: {path}") from exc
    lines = original.splitlines(keepends=True)
    newline = "\r\n" if "\r\n" in original else "\n"
    rendered = "true" if value else "false"
    conductor_index = _block_header_index(lines, "conductor", indent="")
    if conductor_index is None:
        raise ConfigError("Configuration must contain a block-style conductor mapping")
    _upsert_mapping_bool(
        lines,
        conductor_index,
        key="allow_cert",
        rendered=rendered,
        newline=newline,
        label="conductor",
    )
    if active_server is not None:
        servers_index = _block_header_index(lines, "servers", indent="")
        if servers_index is None:
            raise ConfigError("Configuration must contain a block-style servers mapping")
        server_content = _block_content_indexes(lines, servers_index)
        if not server_content:
            raise ConfigError(
                f"Configuration must contain a block-style servers.{active_server} mapping"
            )
        server_indent_width = min(len(_line_indent(lines[index])) for index in server_content)
        escaped = re.escape(active_server)
        server_pattern = re.compile(
            rf"^(?P<indent>[ \t]*)(?:{escaped}|\"{escaped}\"|'{escaped}')\s*:\s*(?:#.*)?$"
        )
        server_index: int | None = None
        for index in server_content:
            line = lines[index].rstrip("\r\n")
            if len(_line_indent(line)) != server_indent_width:
                continue
            if server_pattern.match(line) is not None:
                server_index = index
                break
        if server_index is None:
            raise ConfigError(
                f"Configuration must contain a block-style servers.{active_server} mapping"
            )
        _upsert_mapping_bool(
            lines,
            server_index,
            key="allow_cert",
            rendered=rendered,
            newline=newline,
            label=f"servers.{active_server}",
        )
    updated = "".join(lines)
    try:
        parsed = yaml.safe_load(updated)
    except yaml.YAMLError as exc:
        raise ConfigError("Updated configuration is not valid YAML") from exc
    conductor = parsed.get("conductor") if isinstance(parsed, dict) else None
    if not isinstance(conductor, dict) or conductor.get("allow_cert") is not value:
        raise ConfigError("Failed to update conductor.allow_cert in configuration")
    if active_server is not None:
        servers = parsed.get("servers") if isinstance(parsed, dict) else None
        active = servers.get(active_server) if isinstance(servers, dict) else None
        if not isinstance(active, dict) or active.get("allow_cert") is not value:
            raise ConfigError(
                f"Failed to update servers.{active_server}.allow_cert in configuration"
            )
    _write_config_text(path, updated, preserve_mode=True)


# ---- Conductor servers ----------------------------------------------------
@server_app.command("register")
def server_register(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Name for the Conductor server."),
    base_url: str = typer.Option(..., "--base-url", help="Conductor API base URL ending in /api."),
    username: str = typer.Option(..., "--username", help="Conductor Basic-auth username."),
    password_ref: str = typer.Option(
        "env:COMEX_WORKER_PASSWORD",
        "--password-ref",
        help="Secret reference (env:, file:, systemd:, dpapi:) for the password.",
    ),
) -> None:
    """Register a Conductor server connection without changing the active server."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        path = _raw_config_path(config)
        raw = _read_raw_config(path)
        servers = raw.get("servers")
        if servers is None:
            servers = {}
            raw["servers"] = servers
        if not isinstance(servers, dict):
            raise ConfigError("servers must be a mapping")
        if name in servers:
            raise ConflictError(f"Server {name!r} is already registered")
        conductor = raw.get("conductor")
        if not isinstance(conductor, dict):
            raise ConfigError("conductor must be a mapping")
        entry = dict(conductor)
        entry.update(
            {
                "base_url": base_url,
                "username": username,
                "password_ref": password_ref,
                "workers": [],
            }
        )
        servers[name] = entry
        _write_raw_config(path, raw)
        data = {
            "registered": True,
            "server": name,
            "base_url": base_url,
            "username": username,
            "password_ref": password_ref,
        }

        def render(payload: dict[str, Any]) -> None:
            Console().print(
                f"Registered Conductor server {payload['server']} ({payload['base_url']})"
            )

        emit(ctx, data, render)


@server_app.command("switch")
def server_switch(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Registered server name to activate."),
) -> None:
    """Make a registered Conductor server the active server."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        path = _raw_config_path(config)
        raw = _read_raw_config(path)
        servers = raw.get("servers")
        if not isinstance(servers, dict) or name not in servers:
            raise NotFoundError(f"Server {name!r} is not registered")
        entry = servers[name]
        if not isinstance(entry, dict):
            raise ConfigError("Registered server entry must be a mapping")
        raw["conductor"] = {key: value for key, value in entry.items() if key != "workers"}
        raw["active_server"] = name
        _write_raw_config(path, raw)
        data = {"active_server": name, "base_url": raw["conductor"].get("base_url")}

        def render(payload: dict[str, Any]) -> None:
            Console().print(
                f"Active Conductor server: {payload['active_server']} ({payload['base_url']})"
            )

        emit(ctx, data, render)


# ---- Doctor ---------------------------------------------------------------
def _render_doctor(data: dict[str, Any]) -> None:
    table = Table(title="ComEx-Worker diagnostics")
    table.add_column("Status", no_wrap=True)
    table.add_column("Check")
    table.add_column("Category")
    table.add_column("Detail", overflow="fold")
    colors = {"pass": "green", "fail": "red", "skip": "dim", "warn": "yellow"}
    for check in data["checks"]:
        status = check["status"]
        table.add_row(
            f"[{colors.get(status, 'white')}]{status}[/{colors.get(status, 'white')}]",
            check["name"],
            check["category"],
            check["detail"],
        )
    Console().print(table)
    summary = data["summary"]
    Console().print(
        f"identity={data['identity']} pass={summary['pass']} fail={summary['fail']} "
        f"skip={summary['skip']} healthy={data['healthy']}"
    )
    cred = data.get("credential")
    if isinstance(cred, dict) and cred.get("present"):
        Console().print(
            f"credential worker_id={cred.get('worker_id')} "
            f"version={cred.get('credential_version')} "
            f"fingerprint={cred.get('fingerprint')} "
            f"rotation_pending={cred.get('rotation_pending')}"
        )
    elif isinstance(cred, dict) and cred.get("error"):
        Console().print(f"credential error={cred['error']}")
    for check in data["checks"]:
        if check["status"] == "fail" and check.get("remediation"):
            Console().print(f"remediation [{check['name']}]: {check['remediation']}")


@app.command()
def doctor(
    ctx: typer.Context,
    offline: bool = typer.Option(
        False, "--offline", help="Skip all network/SQL authentication probes."
    ),
    skip_sql: bool = typer.Option(False, "--skip-sql", help="Skip SQL login probes."),
) -> None:
    """Run local, proxy, TLS, Conductor, SQL Server and storage diagnostics."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        result = asyncio.run(run_doctor(config, offline=offline, include_sql=not skip_sql))
        emit(ctx, result, _render_doctor)
        if not result["healthy"]:
            raise typer.Exit(code=1)


def _render_support_bundle(data: dict[str, Any]) -> None:
    doctor_data = data["doctor"]
    Console().print(
        f"support-bundle version={data['version']} healthy={doctor_data['healthy']} "
        f"summary={json.dumps(doctor_data['summary'], sort_keys=True)}"
    )
    Console().print(f"network={json.dumps(doctor_data.get('network', {}), sort_keys=True)}")


@app.command("support-bundle")
def support_bundle(
    ctx: typer.Context,
    output: Path | None = typer.Option(
        None, "--output", "-o", help="Write the redacted JSON bundle to this file."
    ),
    offline: bool = typer.Option(
        False, "--offline", help="Skip all network/SQL authentication probes."
    ),
    skip_sql: bool = typer.Option(False, "--skip-sql", help="Skip SQL login probes."),
) -> None:
    """Produce a redacted support bundle with config references, network facts and timings."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        doctor_result = asyncio.run(run_doctor(config, offline=offline, include_sql=not skip_sql))
        bundle = build_support_bundle(config, doctor_result)
        if output is None:
            emit(ctx, bundle, _render_support_bundle)
            return
        output = output.expanduser()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(bundle, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        try:
            output.chmod(0o600)
        except OSError:
            pass
        summary = {
            "output": str(output),
            "healthy": doctor_result["healthy"],
            "summary": doctor_result["summary"],
            "network": doctor_result.get("network", {}),
        }
        emit(
            ctx,
            summary,
            lambda data: Console().print(
                f"Support bundle written to {data['output']} healthy={data['healthy']}"
            ),
        )


# ---- Reserved contract 1.0.0 top-level commands ---------------------------
def _reserved(ctx: typer.Context, name: str, replacement: str) -> None:
    with error_boundary(ctx):
        raise WorkerRuntimeError(
            f"'comex-worker {name}' is reserved for the contract 1.0.0 CLI and is not active yet; "
            f"use {replacement} in the meantime. No credential or configuration was changed."
        )


def _select_worker_routes(config: AppConfig, worker: str | None, *, action: str) -> list[str]:
    if worker is not None:
        return [worker]
    routes = CredentialStore.installed_routes(config)
    if not routes:
        if len(config.workers) == 1:
            return [config.workers[0].id]
        raise NotFoundError(
            f"No installed credentials found to {action}; run 'comex-worker register' first"
        )
    if len(routes) == 1:
        return routes
    return cli_select.select_many(routes)


def _rotate_workers(
    ctx: typer.Context,
    config: AppConfig,
    worker: str | None,
    timeout: float | None,
) -> None:
    routes = _select_worker_routes(config, worker, action="rotate")
    results = [rotate_worker(config, worker_id=route, timeout_seconds=timeout) for route in routes]
    data = results[0] if len(results) == 1 else {"rotated": True, "workers": results}

    def render(payload: dict[str, Any]) -> None:
        console = Console()
        for item in payload.get("workers") or [payload]:
            console.print(
                f"Rotated worker {item['worker_id']} "
                f"(credential version {item['credential_version']})"
            )
            console.print(f"  worker: {item.get('worker', '-')}")
            console.print(f"  fingerprint: {item['fingerprint']}")
            console.print(f"  consumer: {item['consumer_name']}")
            console.print(
                f"  previous version {item['previous_credential_version']} kept until "
                f"{item['overlap_valid_until']}"
            )
            console.print(f"  credential store: {item['store_path']}")
            if item.get("warning"):
                console.print(f"  warning: {item['warning']}")

    emit(ctx, data, render)


@app.command()
def register(
    ctx: typer.Context,
    worker: str | None = typer.Option(
        None,
        "--worker",
        help="Configured worker id to enroll, or worker name/route to rotate.",
    ),
    name: str | None = typer.Option(
        None,
        "--name",
        help="Worker name reported on enrollment (prompted if omitted).",
    ),
    rotate: bool = typer.Option(
        False,
        "--rotate",
        help="Rotate the current credential using an open admin rotation request.",
    ),
    headless: bool = typer.Option(
        False,
        "--headless",
        "--no-browser",
        help="Print the verification URL and user code without opening a browser.",
    ),
    timeout: float | None = typer.Option(
        None, "--timeout", help="Maximum seconds to wait for enrollment approval."
    ),
) -> None:
    """Enroll this worker: request, display URL/user code, poll, exchange and install."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        json_mode = state_from(ctx).json_output
        if rotate:
            _rotate_workers(ctx, config, worker, timeout)
            return

        def display(session: Any) -> None:
            console = Console(stderr=json_mode)
            console.print(f"Open this URL to approve the worker: {session.verification_uri}")
            console.print(f"User code: {session.user_code}")

        if worker is not None:
            worker_ids = [worker]
        elif len(config.workers) == 1:
            worker_ids = [config.workers[0].id]
        else:
            worker_ids = [item.id for item in config.workers]
        name = name.strip() if name and name.strip() else None
        if name is not None and len(worker_ids) > 1:
            raise RequestValidationError(
                "--name requires a single worker; select one with --worker WORKER_ID"
            )
        existing_worker_names = {
            value.casefold() for item in config.workers for value in (item.id, item.name) if value
        }
        if name is not None and name.casefold() in existing_worker_names:
            raise RequestValidationError(
                f"Worker name {name!r} already exists; use a new worker name"
            )
        results = []
        for worker_id in worker_ids:
            worker_name = name
            if worker_name is None and not headless:
                while True:
                    worker_name = typer.prompt(
                        "Your worker name",
                        default=None,
                        show_default=False,
                        err=json_mode,
                    ).strip()
                    if not worker_name:
                        continue
                    if worker_name.casefold() in existing_worker_names:
                        typer.echo(
                            f"Worker name {worker_name!r} already exists; enter a new name.",
                            err=json_mode,
                        )
                        continue
                    existing_worker_names.add(worker_name.casefold())
                    break
            results.append(
                enroll_worker(
                    config,
                    worker_id=worker_id,
                    name=worker_name,
                    headless=headless,
                    timeout_seconds=timeout,
                    display=display,
                )
            )
        data = results[0] if len(results) == 1 else {"enrolled": True, "workers": results}

        def render(payload: dict[str, Any]) -> None:
            console = Console()
            for item in payload.get("workers") or [payload]:
                console.print(
                    f"Enrolled worker {item['worker_id']} "
                    f"(credential version {item['credential_version']})"
                )
                console.print(f"  worker: {item.get('worker_name') or item.get('worker', '-')}")
                console.print(f"  fingerprint: {item['fingerprint']}")
                console.print(f"  consumer: {item['consumer_name']}")
                console.print(f"  credential store: {item['store_path']}")
                if item.get("warning"):
                    console.print(f"  warning: {item['warning']}")

        emit(ctx, data, render)


@app.command()
def unregister(
    ctx: typer.Context,
    worker: str | None = typer.Option(
        None, "--worker", help="Worker name to unregister; omit to select installed workers."
    ),
    reason: str | None = typer.Option(
        None, "--reason", help="Optional unregister reason (max 256 characters)."
    ),
) -> None:
    """Revoke the credential on the server and wipe local state only after acceptance."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        routes = _select_worker_routes(config, worker, action="unregister")
        results = [unregister_worker(config, worker_id=route, reason=reason) for route in routes]
        data = results[0] if len(results) == 1 else {"unregistered": True, "workers": results}

        def render(payload: dict[str, Any]) -> None:
            console = Console()
            for item in payload.get("workers") or [payload]:
                if item["already_unregistered"]:
                    console.print(
                        f"Worker {item['worker_id']} was already unregistered; "
                        "local credential wiped"
                    )
                else:
                    console.print(
                        f"Unregister accepted for worker {item['worker_id']} "
                        f"(operation {item['operation_id']}, state {item['state']})"
                    )
                    console.print(f"  local credential wiped: {item['store_path']}")
                if item.get("warning"):
                    console.print(f"  warning: {item['warning']}")

        emit(ctx, data, render)


@app.command()
def rotate(
    ctx: typer.Context,
    worker: str | None = typer.Option(
        None, "--worker", help="Worker name to rotate; omit to select installed workers."
    ),
    timeout: float | None = typer.Option(
        None, "--timeout", help="Maximum seconds to wait for rotation approval."
    ),
) -> None:
    """Rotate worker credentials using open admin rotation requests."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        _rotate_workers(ctx, config, worker, timeout)


@app.command(hidden=True)
def start(
    ctx: typer.Context,
    instance: str | None = typer.Option(
        None, "--instance", help="Enrolled instance id (reserved)."
    ),
) -> None:
    """Reserved top-level lifecycle command; not active yet (use 'worker start')."""
    del instance
    _reserved(ctx, "start", "'comex-worker worker start'")


@app.command(hidden=True)
def stop(
    ctx: typer.Context,
    instance: str | None = typer.Option(
        None, "--instance", help="Enrolled instance id (reserved)."
    ),
) -> None:
    """Reserved top-level lifecycle command; not active yet (use 'worker stop')."""
    del instance
    _reserved(ctx, "stop", "'comex-worker worker stop'")


@app.command(hidden=True)
def restart(
    ctx: typer.Context,
    instance: str | None = typer.Option(
        None, "--instance", help="Enrolled instance id (reserved)."
    ),
) -> None:
    """Reserved top-level lifecycle command; not active yet (use 'worker restart')."""
    del instance
    _reserved(ctx, "restart", "'comex-worker worker restart'")


@app.command("status")
def command_status(
    ctx: typer.Context,
    instance: str | None = typer.Option(
        None, "--instance", help="Instance id to report (default: current config)."
    ),
) -> None:
    """Show configured worker identity and credential metadata (never the API key)."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        worker_credentials = [
            {
                "worker": worker.id,
                **CredentialStore.default(config, worker_id=worker.id).metadata(),
            }
            for worker in config.workers
        ]
        credential = (
            worker_credentials[0]
            if len(worker_credentials) == 1
            else CredentialStore.default(config).metadata()
        )
        heartbeat = read_heartbeat_state(config)
        compatibility = compatibility_summary(heartbeat, read_runtime_compatibility_state(config))
        data = {
            "instance": instance or "default",
            "config_path": str(config.source_path) if config.source_path else None,
            "host_id": config.host.id,
            "hostname": config.host.name,
            "environment": config.host.environment,
            "version": __version__,
            "contract_version": CONTRACT_VERSION,
            "workers": [worker.id for worker in config.workers],
            "worker_id": credential.get("worker_id") if len(config.workers) == 1 else None,
            "worker_credentials": worker_credentials,
            "credential": credential,
            "compatibility": compatibility,
        }

        def render(payload: dict[str, Any]) -> None:
            console = Console()
            console.print(f"Instance {payload['instance']} host={payload['host_id']}")
            console.print(f"Workers: {', '.join(payload['workers'])}")
            console.print(f"Version: {payload['version']} (contract {payload['contract_version']})")
            guidance = payload["compatibility"].get("guidance")
            if guidance:
                console.print(f"Upgrade required: {guidance}")
            for cred in payload["worker_credentials"]:
                console.print(f"Worker {cred['worker']}:")
                if not cred["present"]:
                    console.print("  not installed (run 'comex-worker register')")
                    continue
                console.print(f"  Worker ID: {cred['worker_id']}")
                console.print(f"  Credential version: {cred['credential_version']}")
                console.print(f"  fingerprint: {cred['fingerprint']}")
                console.print(f"  Installed at: {cred['installed_at']} ({cred['store_path']})")
                if cred.get("rotation_pending"):
                    console.print(
                        f"  Rotation pending: previous version "
                        f"{cred.get('previous_credential_version')} kept until "
                        f"{cred.get('previous_valid_until')}"
                    )

        emit(ctx, data, render)


def _render_registered_workers(page: WorkerPage) -> None:
    console = Console()
    if page.items:
        table = Table(title="Worker Management registry")
        for column in ("Worker ID", "Name", "Hostname", "Status", "Liveness"):
            table.add_column(column, no_wrap=column == "Worker ID")
        for worker in page.items:
            table.add_row(
                str(worker.worker_id),
                Text(worker.name),
                Text(worker.hostname),
                worker.status,
                worker.liveness,
            )
        console.print(table)
    else:
        console.print("No Worker Management workers on this page.")
    if page.next_cursor is not None:
        typer.echo(f"Next cursor (pass to --cursor): {page.next_cursor}")


@app.command("list")
def command_list(
    ctx: typer.Context,
    instance: str | None = typer.Option(
        None, "--instance", help="Instance id label for the local entry."
    ),
    registered: bool = typer.Option(
        False, "--registered", help="Query Worker Management using COMEX_WORKER_ACCESS_TOKEN."
    ),
    host: str | None = typer.Option(
        None, "--host", help="Exact registered hostname (requires --registered)."
    ),
    limit: int | None = typer.Option(
        None,
        "--limit",
        min=1,
        max=MAX_PAGE_SIZE,
        help=f"Workers per page (requires --registered; default {PAGE_SIZE}).",
    ),
    cursor: str | None = typer.Option(
        None, "--cursor", help="Next page cursor (requires --registered)."
    ),
) -> None:
    """List the configured local instance or query the Worker Management registry."""
    with error_boundary(ctx):
        if registered:
            if instance is not None:
                raise RequestValidationError("--instance cannot be used with --registered")
            if host is not None and not 1 <= len(host) <= MAX_HOST_LENGTH:
                raise RequestValidationError(f"--host must be 1 to {MAX_HOST_LENGTH} characters")
            if cursor is not None and not 1 <= len(cursor) <= MAX_CURSOR_LENGTH:
                raise RequestValidationError(
                    f"--cursor must be 1 to {MAX_CURSOR_LENGTH} characters"
                )
            page = list_registered_workers(
                load_app_config(ctx), host=host, cursor=cursor, limit=limit or PAGE_SIZE
            )
            emit(ctx, page.model_dump(mode="json"), lambda _: _render_registered_workers(page))
            return
        if host is not None or limit is not None or cursor is not None:
            raise RequestValidationError("--host, --limit and --cursor require --registered")
        config = load_app_config(ctx)
        worker_credentials = [
            {
                "worker": worker.id,
                **CredentialStore.default(config, worker_id=worker.id).metadata(),
            }
            for worker in config.workers
        ]
        credential = (
            worker_credentials[0]
            if len(worker_credentials) == 1
            else CredentialStore.default(config).metadata()
        )
        entry = {
            "instance": instance or "default",
            "config_path": str(config.source_path) if config.source_path else None,
            "host_id": config.host.id,
            "workers": [worker.id for worker in config.workers],
            "worker_id": credential.get("worker_id") if len(config.workers) == 1 else None,
            "worker_credentials": worker_credentials,
            "credential": credential,
        }
        data = {
            "instances": [entry],
            "workers": [
                {"id": worker.id, "task_types": list(worker.task_types)}
                for worker in config.workers
            ],
        }

        def render(payload: dict[str, Any]) -> None:
            table = Table(title="Configured instances")
            for column in ("Instance", "Host", "Workers", "Worker ID", "Credential version"):
                table.add_column(column, no_wrap=column in {"Instance", "Host", "Worker ID"})
            for item in payload["instances"]:
                cred = item["credential"]
                worker_ids = [
                    str(entry.get("worker_id") or "not enrolled")
                    for entry in item.get("worker_credentials", [])
                ]
                versions = [
                    str(entry.get("credential_version") or "-")
                    for entry in item.get("worker_credentials", [])
                ]
                table.add_row(
                    item["instance"],
                    str(item["host_id"] or "-"),
                    ", ".join(item["workers"]),
                    ", ".join(worker_ids) or str(cred.get("worker_id") or "not enrolled"),
                    ", ".join(versions) or str(cred.get("credential_version") or "-"),
                )
            Console().print(table)

        emit(ctx, data, render)


# ---- Host -----------------------------------------------------------------
def _render_host_status(status: dict[str, Any]) -> None:
    console = Console()
    sup = status["supervisor"]
    console.print(
        f"Host {status['host_id']} ({status['hostname']}) healthy={status['healthy']} "
        f"supervisor_running={sup['running']} status={sup['status']} pid={sup['pid']}"
    )
    cap = status["capacity"]
    console.print(
        f"Workers {cap['configured_workers']}/{cap['max_workers']} "
        f"concurrency {cap['configured_concurrency_total']}/{cap['max_concurrent_tasks']} "
        f"sql_connections {cap['configured_connection_pools']}/{cap['max_sql_connections']} "
        f"pending_updates={status['pending_updates']}"
    )
    heartbeat = status.get("heartbeat")
    if isinstance(heartbeat, dict) and heartbeat.get("present"):
        console.print(
            f"Heartbeat state={heartbeat.get('state')} "
            f"last_success={heartbeat.get('last_success_at') or '-'} "
            f"interval={heartbeat.get('heartbeat_interval_seconds')}s "
            f"offline_after={heartbeat.get('offline_after_seconds')}s "
            f"rotation_requested={heartbeat.get('rotation_requested')} "
            f"upgrade_required={heartbeat.get('upgrade_required')} "
            f"min_worker_version={heartbeat.get('min_worker_version') or '-'} "
            f"contract_version={heartbeat.get('contract_version') or '-'} "
            f"contract_version_compatibility="
            f"{heartbeat.get('contract_version_compatibility') or '-'} "
            f"auth_failed={heartbeat.get('auth_failed')} "
            f"error={heartbeat.get('last_error_code') or '-'}"
        )
    else:
        console.print("Heartbeat: not reported")
    compatibility = status.get("compatibility")
    if isinstance(compatibility, dict) and compatibility.get("guidance"):
        console.print(f"Upgrade/rollback: {compatibility['guidance']}")
    _render_workers_table(status["workers"])


def _render_workers_table(workers: list[dict[str, Any]]) -> None:
    table = Table(title="Workers")
    for column in (
        "Worker",
        "Status",
        "Ready",
        "PID",
        "Active/Conc",
        "Heartbeat age",
        "CPU %",
        "Memory MB",
        "Conductor",
        "Errors/Restarts",
    ):
        table.add_column(column, no_wrap=column in {"Worker", "Status", "Ready"})
    for worker in workers:
        hb = worker.get("heartbeat_age_seconds")
        table.add_row(
            worker["worker_id"],
            worker.get("derived_status") or worker.get("status", "UNKNOWN"),
            "yes" if worker.get("ready") else "no",
            str(worker.get("pid") or "-"),
            f"{worker.get('active_tasks', 0)}/{worker.get('effective_concurrency', 1)}",
            f"{hb:.1f}s" if hb is not None else "n/a",
            f"{float(worker.get('cpu_percent') or 0):.1f}",
            f"{float(worker.get('memory_mb') or 0):.1f}",
            "up" if worker.get("conductor_connected") else "down",
            f"{worker.get('error_code') or '-'}/{worker.get('restart_count', 0)}",
        )
    Console().print(table)


def _host_status(ctx: typer.Context) -> tuple[Any, dict[str, Any]]:
    config = load_app_config(ctx)
    registry = registry_for(config)
    identity = read_host_identity(config.host.state_dir)
    running = supervisor_health(config, timeout=0.6)
    status = build_host_status(config, registry, identity=identity, supervisor_running=running)
    return config, status


@host_app.command("status")
def host_status(
    ctx: typer.Context,
    check: bool = typer.Option(False, "--check", help="Exit 5 unless the host is healthy."),
) -> None:
    """Show host supervisor and worker readiness."""
    with error_boundary(ctx):
        _config, status = _host_status(ctx)
        emit(ctx, status, _render_host_status)
        if check and not status["healthy"]:
            raise typer.Exit(code=5)


@host_app.command("inspect")
def host_inspect(ctx: typer.Context) -> None:
    """Show detailed host state, metrics, recent executions and redacted config."""
    with error_boundary(ctx):
        config, status = _host_status(ctx)
        registry = registry_for(config)
        snapshot = compute_metrics(config, registry, status["workers"])
        recent = registry.recent_executions(limit=50)
        system: dict[str, Any] = {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "cpu_count": psutil.cpu_count(),
            "load_average": list(os.getloadavg()) if hasattr(os, "getloadavg") else None,
        }
        try:
            memory = psutil.virtual_memory()
            system["memory_total_mb"] = round(memory.total / (1024 * 1024), 1)
            system["memory_available_mb"] = round(memory.available / (1024 * 1024), 1)
            disk = shutil.disk_usage(config.host.state_dir)
            system["state_disk_free_bytes"] = disk.free
        except OSError:
            pass
        data = {
            **status,
            "system": system,
            "metrics": snapshot,
            "recent_executions": recent,
            "config": config_to_public_dict(config),
        }

        def render(payload: dict[str, Any]) -> None:
            _render_host_status(payload)
            console = Console()
            console.print(f"System: {payload['system']}")
            console.print("Metrics:")
            console.print(json.dumps(payload["metrics"], indent=2, default=str))
            console.print("Recent executions:")
            for execution in payload["recent_executions"][:10]:
                console.print(
                    f"  {execution.get('execution_id')} {execution.get('task_type')} "
                    f"status={execution.get('status')} worker={execution.get('worker_id')} "
                    f"duration_ms={execution.get('duration_ms')} error={execution.get('error_code')}"
                )

        emit(ctx, data, render)


# ---- Workers --------------------------------------------------------------
def _ensure_supervisor_for_control(ctx: typer.Context, config: Any) -> None:
    if not supervisor_health(config, timeout=0.5):
        ensure_supervisor(config, default_config_path())


def _worker_action(
    ctx: typer.Context,
    action: str,
    worker_id: str | None,
    *,
    autostart: bool,
    body: dict[str, Any] | None = None,
) -> None:
    with error_boundary(ctx):
        config = load_app_config(ctx)
        if autostart:
            _ensure_supervisor_for_control(ctx, config)
        if action == "stop" and worker_id is None:
            status = control_request(config, "GET", "/status")
            targets = [worker["worker_id"] for worker in status["workers"]]
        else:
            targets = require_worker(config, worker_id)
        results: list[dict[str, Any]] = []
        for target in targets:
            try:
                response = control_request(
                    config,
                    "POST",
                    f"/workers/{target}/{action}",
                    json_body=body,
                )
            except ComexError as exc:
                if action not in ("start", "restart") or exc.code != ErrorCode.NOT_FOUND:
                    raise
                raise ConflictError(
                    f"Worker {target!r} is configured but not recognized by the running supervisor. "
                    "Restart the supervisor with 'comex-worker supervisor restart' to load the "
                    f"updated configuration, then retry 'comex-worker worker {action}'. "
                    "For an OS service, use 'comex-worker service restart'.",
                    diagnostic_ref=exc.diagnostic_ref,
                ) from exc
            worker = response.get("worker") if isinstance(response, dict) else None
            if isinstance(worker, dict):
                results.append(worker)

        def render(data: dict[str, Any]) -> None:
            Console().print(f"Action {action} applied")
            _render_workers_table(data["workers"])

        emit(ctx, {"action": action, "workers": results}, render)


@worker_app.command("list")
def worker_list(ctx: typer.Context) -> None:
    """List configured workers and their readiness."""
    with error_boundary(ctx):
        _config, status = _host_status(ctx)
        emit(
            ctx,
            {"workers": status["workers"], "healthy": status["healthy"]},
            lambda data: _render_workers_table(data["workers"]),
        )


@worker_app.command("start")
def worker_start(
    ctx: typer.Context,
    name: str | None = typer.Argument(None, help="Worker id; omit to start all."),
) -> None:
    """Start one or all configured workers (starts a detached supervisor if absent)."""
    _worker_action(ctx, "start", name, autostart=True)


@worker_app.command("stop")
def worker_stop(
    ctx: typer.Context,
    name: str | None = typer.Argument(None, help="Worker id; omit to stop all loaded workers."),
) -> None:
    """Gracefully stop workers and keep them stopped across supervisor restarts."""
    _worker_action(ctx, "stop", name, autostart=False)


@worker_app.command("restart")
def worker_restart(
    ctx: typer.Context,
    name: str | None = typer.Argument(None, help="Worker id; omit to restart all."),
) -> None:
    """Restart one or all workers."""
    _worker_action(ctx, "restart", name, autostart=True)


@worker_app.command("drain")
def worker_drain(
    ctx: typer.Context,
    name: str | None = typer.Argument(None, help="Worker id; omit to drain all."),
) -> None:
    """Drain active tasks and stop one or all workers."""
    _worker_action(ctx, "drain", name, autostart=False)


@worker_app.command("scale")
def worker_scale(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Worker id."),
    concurrency: int = typer.Argument(..., min=1, max=64, help="Target worker concurrency."),
) -> None:
    """Persist and apply a worker concurrency override within host limits."""
    _worker_action(ctx, "scale", name, autostart=False, body={"concurrency": concurrency})


@worker_app.command("inspect")
def worker_inspect(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Worker id."),
) -> None:
    """Inspect one worker, its pool stats and recent executions."""
    with error_boundary(ctx):
        config, status = _host_status(ctx)
        worker = next((item for item in status["workers"] if item["worker_id"] == name), None)
        if worker is None:
            raise NotFoundError(f"Unknown worker {name!r}")
        registry = registry_for(config)
        recent = registry.recent_executions(worker_id=name, limit=25)
        data = {"worker": worker, "recent_executions": recent, "supervisor": status["supervisor"]}

        def render(payload: dict[str, Any]) -> None:
            _render_workers_table([payload["worker"]])
            console = Console()
            console.print(json.dumps(payload["worker"], indent=2, default=str))
            console.print("Recent executions:")
            for execution in payload["recent_executions"]:
                console.print(
                    f"  {execution.get('execution_id')} status={execution.get('status')} "
                    f"task_type={execution.get('task_type')} rows={execution.get('rows')} "
                    f"error={execution.get('error_code')}"
                )

        emit(ctx, data, render)


def _split_worker_options(values: list[str] | None) -> list[str]:
    items: list[str] = []
    for value in values or []:
        items.extend(part.strip() for part in value.split(",") if part.strip())
    return items


def _parse_worker_policies(values: list[str] | None) -> dict[str, str]:
    policies: dict[str, str] = {}
    for value in _split_worker_options(values):
        resource, separator, policy = value.partition("=")
        if not separator or not resource.strip() or not policy.strip():
            raise RequestValidationError("--policy must use RESOURCE=POLICY")
        policies[resource.strip()] = policy.strip()
    return policies


def _prompt_required(label: str) -> str:
    while True:
        value = typer.prompt(label).strip()
        if value:
            return value
        Console().print(f"{label} is required")


def _worker_entry(
    *,
    worker_id: str | None,
    name: str | None,
    tasks: list[str] | None,
    task_domain: str | None,
    concurrency: int | None,
    poll_interval_ms: int | None,
    max_poll_interval_ms: int | None,
    resources: list[str] | None,
    policies: list[str] | None,
    interactive: bool,
) -> dict[str, Any]:
    task_types = _split_worker_options(tasks)
    resource_ids = _split_worker_options(resources)
    policy_map = _parse_worker_policies(policies)
    if interactive:
        worker_id = (
            typer.prompt("Worker id", default=worker_id)
            if worker_id
            else _prompt_required("Worker id")
        )
        name = typer.prompt("Display name", default=name or "")
        task_types = _split_worker_options(
            [typer.prompt("Task types (comma-separated)", default=",".join(task_types))]
        )
        task_domain = typer.prompt("Task domain", default=task_domain or "")
        concurrency = typer.prompt(
            "Concurrency", default=concurrency if concurrency is not None else 1, type=int
        )
        poll_interval_ms = typer.prompt(
            "Poll interval ms",
            default=poll_interval_ms if poll_interval_ms is not None else 1000,
            type=int,
        )
        max_poll_interval_ms = typer.prompt(
            "Max poll interval ms",
            default=max_poll_interval_ms if max_poll_interval_ms is not None else 10_000,
            type=int,
        )
        resource_ids = _split_worker_options(
            [typer.prompt("Resources (comma-separated)", default=",".join(resource_ids))]
        )
        policy_map = _parse_worker_policies(
            [
                typer.prompt(
                    "Policies (RESOURCE=POLICY, comma-separated)",
                    default=",".join(f"{key}={value}" for key, value in policy_map.items()),
                )
            ]
        )
    missing = [
        flag
        for flag, present in (
            ("--id", bool(worker_id and worker_id.strip())),
            ("--task", task_types),
            ("--resource", resource_ids),
            ("--policy", policy_map),
        )
        if not present
    ]
    if missing:
        raise RequestValidationError(f"Missing required worker fields: {', '.join(missing)}")
    entry: dict[str, Any] = {
        "id": (worker_id or "").strip(),
        "name": (name or "").strip() or None,
        "task_types": task_types,
        "task_domain": (task_domain or "").strip() or None,
        "concurrency": concurrency if concurrency is not None else 1,
        "poll_interval_ms": poll_interval_ms if poll_interval_ms is not None else 1000,
        "max_poll_interval_ms": (
            max_poll_interval_ms if max_poll_interval_ms is not None else 10_000
        ),
        "resources": resource_ids,
        "policies": policy_map,
    }
    try:
        worker = WorkerConfig.model_validate(entry)
    except ValidationError as exc:
        raise RequestValidationError(format_validation_error(exc)) from exc
    return worker.model_dump(exclude_none=True)


def _write_worker_entry(ctx: typer.Context, entry: dict[str, Any]) -> dict[str, Any]:
    config = load_app_config(ctx)
    path = _raw_config_path(config)
    raw = _read_raw_config(path)
    workers = raw.get("workers")
    if not isinstance(workers, list):
        raise ConfigError("Configuration workers must be a list")
    if any(isinstance(item, dict) and item.get("id") == entry["id"] for item in workers):
        raise ConflictError(f"Worker {entry['id']!r} already exists in configuration")
    raw["workers"] = [*workers, entry]
    _write_raw_config(path, raw)
    return {"config_path": str(path), "worker": entry}


@worker_app.command("add")
def worker_add(
    ctx: typer.Context,
    worker_id: str | None = typer.Argument(None, help="Local worker id to add."),
    entry_id: str | None = typer.Option(None, "--id", help="Worker id for a workers[] entry."),
    name: str | None = typer.Option(None, "--name", help="Display name for a workers[] entry."),
    task: list[str] | None = typer.Option(
        None, "--task", help="Task type for a workers[] entry (repeatable or comma-separated)."
    ),
    task_domain: str | None = typer.Option(None, "--task-domain", help="Task domain."),
    concurrency: int | None = typer.Option(None, "--concurrency", help="Worker concurrency."),
    poll_interval_ms: int | None = typer.Option(
        None, "--poll-interval-ms", help="Poll interval in milliseconds."
    ),
    max_poll_interval_ms: int | None = typer.Option(
        None, "--max-poll-interval-ms", help="Maximum poll interval in milliseconds."
    ),
    resource: list[str] | None = typer.Option(
        None, "--resource", help="Resource id (repeatable or comma-separated)."
    ),
    policy: list[str] | None = typer.Option(
        None, "--policy", help="Policy binding RESOURCE=POLICY (repeatable or comma-separated)."
    ),
    interactive: bool = typer.Option(False, "--interactive", help="Prompt for each worker field."),
) -> None:
    """Add a local worker-list entry, or a full workers[] entry with flags/interactive mode."""
    with error_boundary(ctx):
        entry_options = (
            entry_id,
            name,
            task,
            task_domain,
            concurrency,
            poll_interval_ms,
            max_poll_interval_ms,
            resource,
            policy,
        )
        auto_interactive = (
            worker_id is None
            and entry_id is None
            and not any(option is not None for option in entry_options)
            and not interactive
            and sys.stdin.isatty()
        )
        if (
            worker_id is not None
            and not any(option is not None for option in entry_options)
            and not interactive
            and not auto_interactive
        ):
            try:
                validate_worker_id(worker_id)
            except ValueError as exc:
                raise RequestValidationError(str(exc)) from exc
            config = load_app_config(ctx)
            path = _raw_config_path(config)
            raw = _read_raw_config(path)
            active = raw.get("active_server")
            servers = raw.get("servers")
            if (
                not isinstance(active, str)
                or not isinstance(servers, dict)
                or active not in servers
            ):
                raise ConfigError(
                    "No active Conductor server; register one and run 'comex-worker server switch <name>'"
                )
            entry = servers[active]
            if not isinstance(entry, dict):
                raise ConfigError("Registered server entry must be a mapping")
            workers = entry.get("workers")
            if workers is None:
                workers = []
            if not isinstance(workers, list):
                raise ConfigError("Registered server workers must be a list")
            if worker_id in workers:
                raise ConflictError(
                    f"Worker {worker_id!r} is already registered on server {active!r}"
                )
            entry["workers"] = [*workers, worker_id]
            _write_raw_config(path, raw)
            data = {"active_server": active, "worker_id": worker_id}

            def render_legacy(payload: dict[str, Any]) -> None:
                Console().print(
                    f"Added local worker-list entry {payload['worker_id']} "
                    f"on server {payload['active_server']} (not enrollment)"
                )

            emit(ctx, data, render_legacy)
            return
        if worker_id is not None and entry_id is not None and worker_id != entry_id:
            raise RequestValidationError(
                "Provide the worker id either positionally or with --id, not both"
            )
        entry = _worker_entry(
            worker_id=entry_id or worker_id,
            name=name,
            tasks=task,
            task_domain=task_domain,
            concurrency=concurrency,
            poll_interval_ms=poll_interval_ms,
            max_poll_interval_ms=max_poll_interval_ms,
            resources=resource,
            policies=policy,
            interactive=interactive or auto_interactive,
        )
        data = _write_worker_entry(ctx, entry)

        def render_entry(payload: dict[str, Any]) -> None:
            Console().print(f"Added worker {payload['worker']['id']} to {payload['config_path']}")

        emit(ctx, data, render_entry)


@update_worker_app.command("add")
def update_worker_add(
    ctx: typer.Context,
    entry_id: str | None = typer.Option(None, "--id", help="Worker id for a workers[] entry."),
    name: str | None = typer.Option(None, "--name", help="Display name for a workers[] entry."),
    task: list[str] | None = typer.Option(
        None, "--task", help="Task type for a workers[] entry (repeatable or comma-separated)."
    ),
    task_domain: str | None = typer.Option(None, "--task-domain", help="Task domain."),
    concurrency: int | None = typer.Option(None, "--concurrency", help="Worker concurrency."),
    poll_interval_ms: int | None = typer.Option(
        None, "--poll-interval-ms", help="Poll interval in milliseconds."
    ),
    max_poll_interval_ms: int | None = typer.Option(
        None, "--max-poll-interval-ms", help="Maximum poll interval in milliseconds."
    ),
    resource: list[str] | None = typer.Option(
        None, "--resource", help="Resource id (repeatable or comma-separated)."
    ),
    policy: list[str] | None = typer.Option(
        None, "--policy", help="Policy binding RESOURCE=POLICY (repeatable or comma-separated)."
    ),
    interactive: bool = typer.Option(False, "--interactive", help="Prompt for each worker field."),
) -> None:
    """Add a worker entry to config.yaml's workers list (not server enrollment)."""
    with error_boundary(ctx):
        entry_options = (
            entry_id,
            name,
            task,
            task_domain,
            concurrency,
            poll_interval_ms,
            max_poll_interval_ms,
            resource,
            policy,
        )
        auto_interactive = (
            not any(option is not None for option in entry_options)
            and not interactive
            and sys.stdin.isatty()
        )
        entry = _worker_entry(
            worker_id=entry_id,
            name=name,
            tasks=task,
            task_domain=task_domain,
            concurrency=concurrency,
            poll_interval_ms=poll_interval_ms,
            max_poll_interval_ms=max_poll_interval_ms,
            resources=resource,
            policies=policy,
            interactive=interactive or auto_interactive,
        )
        data = _write_worker_entry(ctx, entry)

        def render(payload: dict[str, Any]) -> None:
            Console().print(f"Added worker {payload['worker']['id']} to {payload['config_path']}")

        emit(ctx, data, render)


@worker_app.command("register", hidden=True)
def worker_register(
    ctx: typer.Context,
    worker_id: str = typer.Argument(..., help="Retired local-list alias; use 'worker add'."),
) -> None:
    """Retired: use 'worker add' for the local list or 'comex-worker register' to enroll."""
    with error_boundary(ctx):
        raise RequestValidationError(
            "'comex-worker worker register' is retired and no longer changes the local worker list; "
            f"use 'comex-worker worker add {worker_id}' for the local list or "
            "use 'comex-worker register' for server enrollment. "
            "No credential or configuration was changed."
        )


# ---- Supervisor -----------------------------------------------------------
@supervisor_app.command("run")
def supervisor_run(ctx: typer.Context) -> None:
    """Run the host supervisor in the foreground (used by Windows service/systemd/Docker)."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        config_path = config.source_path or state_from(ctx).config_path
        configure_logging(
            level=config.logging.level,
            log_file=config.logging.file,
            rotation_mb=config.logging.rotation_mb,
            backup_count=config.logging.backup_count,
            event_log=config.logging.event_log,
        )
        log = structlog.get_logger("comex_worker.supervisor")
        try:
            identity = load_or_create_host_identity(
                config.host.state_dir, configured_id=config.host.id
            )

            async def runner() -> None:
                supervisor = Supervisor(config, identity, config_path, allow_restart=True)

                def shutdown() -> None:
                    supervisor.request_shutdown()

                Supervisor.install_signal_handlers(shutdown)
                while True:
                    await supervisor.run()
                    updated = supervisor.restart_config
                    if updated is None:
                        return
                    supervisor = Supervisor(updated, identity, config_path, allow_restart=True)
                    configure_logging(
                        level=updated.logging.level,
                        log_file=updated.logging.file,
                        rotation_mb=updated.logging.rotation_mb,
                        backup_count=updated.logging.backup_count,
                        event_log=updated.logging.event_log,
                        force=True,
                    )

            asyncio.run(runner())
        except ComexError as exc:
            log.error(
                "supervisor.process_failed",
                error_code=exc.code.value,
                diagnostic_ref=exc.diagnostic_ref,
                error=exc.message,
                retryable=exc.retryable,
            )
            raise


@supervisor_app.command("restart")
def supervisor_restart(ctx: typer.Context) -> None:
    """Ask a running supervisor to drain workers and reload its configuration."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        try:
            result = control_request(config, "POST", "/restart")
        except NotFoundError as exc:
            raise ConflictError(
                "The running supervisor does not support this command yet. Restart it through "
                "its launcher once after upgrading.",
                diagnostic_ref=exc.diagnostic_ref,
            ) from exc
        emit(
            ctx,
            result,
            lambda _: Console().print(
                "Supervisor restart requested. Use 'comex-worker host status' to check readiness."
            ),
        )


# ---- Service --------------------------------------------------------------
@service_app.command("install")
def service_install(
    ctx: typer.Context,
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Print the service plan without changing the host."
    ),
    no_start: bool = typer.Option(False, "--no-start", help="Install but do not start."),
    env_file: Path | None = typer.Option(None, "--env-file", help="Linux EnvironmentFile path."),
    unit_dir: Path | None = typer.Option(None, "--unit-dir", help="systemd unit directory."),
    credential_source: Path | None = typer.Option(
        None, "--credential-source", help="Linux LoadCredential source file path."
    ),
) -> None:
    """Install the supervisor as a Windows service or Linux systemd unit."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        config_path = config.source_path or state_from(ctx).config_path
        result = install_service(
            config,
            config_path,
            dry_run=dry_run,
            start=not no_start,
            env_file=env_file,
            unit_dir=unit_dir,
            credential_source=credential_source,
        )

        def render(data: dict[str, Any]) -> None:
            console = Console()
            console.print(
                json.dumps(
                    {k: v for k, v in data.items() if k != "unit_content"}, indent=2, default=str
                )
            )
            if data.get("unit_content"):
                console.print(data["unit_content"])

        emit(ctx, result, render)


@service_app.command("uninstall")
def service_uninstall(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the removal plan only."),
    unit_dir: Path | None = typer.Option(None, "--unit-dir", help="systemd unit directory."),
) -> None:
    """Remove the OS service registration."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        result = uninstall_service(config, dry_run=dry_run, unit_dir=unit_dir)
        emit(
            ctx,
            result,
            lambda data: Console().print(json.dumps(data, indent=2, default=str)),
        )


@service_app.command("status")
def service_status_cmd(
    ctx: typer.Context,
    instance: str | None = typer.Option(
        None, "--instance", help="Instance id when no config is loaded."
    ),
) -> None:
    """Show OS service installation and runtime state."""
    with error_boundary(ctx):
        config_path = state_from(ctx).config_path
        config = load_app_config(ctx) if config_path.exists() else None
        result = service_status(config, instance_id=instance)
        emit(
            ctx,
            result,
            lambda data: Console().print(json.dumps(data, indent=2, default=str)),
        )


@service_app.command("start")
def service_start(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the service command only."),
) -> None:
    """Start this instance's OS service."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        result = start_service(config, dry_run=dry_run)
        emit(ctx, result, lambda data: Console().print(json.dumps(data, indent=2, default=str)))


@service_app.command("stop")
def service_stop(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the service command only."),
) -> None:
    """Stop this instance's OS service and drain workers."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        result = stop_service(config, dry_run=dry_run)
        emit(ctx, result, lambda data: Console().print(json.dumps(data, indent=2, default=str)))


@service_app.command("restart")
def service_restart(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the service command only."),
) -> None:
    """Restart this instance's OS service."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        result = restart_service(config, dry_run=dry_run)
        emit(ctx, result, lambda data: Console().print(json.dumps(data, indent=2, default=str)))


@service_app.command("preflight")
def service_preflight(ctx: typer.Context) -> None:
    """Check Windows service account, instance uniqueness and path isolation."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        config_path = config.source_path or state_from(ctx).config_path
        result = preflight_service(config, config_path)
        emit(ctx, result, lambda data: Console().print(json.dumps(data, indent=2, default=str)))
        if not result.get("ok"):
            raise typer.Exit(code=1)


@service_app.command("upgrade")
def service_upgrade(
    ctx: typer.Context,
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the upgrade plan only."),
    no_start: bool = typer.Option(
        False, "--no-start", help="Stop and back up, then leave the service stopped."
    ),
    backup_dir: Path | None = typer.Option(
        None, "--backup-dir", help="Optional explicit backup directory."
    ),
    artifact_dir: Path | None = typer.Option(
        None, "--artifact-dir", help="Optional installed artifact directory to snapshot."
    ),
) -> None:
    """Drain/stop, back up config and state, then restart this instance."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        config_path = config.source_path or state_from(ctx).config_path
        result = upgrade_service(
            config,
            config_path,
            dry_run=dry_run,
            start=not no_start,
            backup_dir=backup_dir,
            artifact_dir=artifact_dir,
        )
        if not dry_run and result.get("state") == "RUNNING":
            doctor = asyncio.run(run_doctor(config))
            result["doctor"] = {"healthy": doctor["healthy"], "summary": doctor["summary"]}
        emit(ctx, result, lambda data: Console().print(json.dumps(data, indent=2, default=str)))
        if result.get("doctor") and not result["doctor"]["healthy"]:
            raise typer.Exit(code=1)


@service_app.command("rollback")
def service_rollback(
    ctx: typer.Context,
    backup_dir: Path = typer.Option(..., "--backup-dir", help="Backup directory to restore."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the rollback plan only."),
    no_start: bool = typer.Option(
        False, "--no-start", help="Stop and restore, then leave the service stopped."
    ),
    artifact_dir: Path | None = typer.Option(
        None, "--artifact-dir", help="Installed artifact directory to restore when backed up."
    ),
) -> None:
    """Stop, restore config and state from a backup, then restart this instance."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        config_path = config.source_path or state_from(ctx).config_path
        result = rollback_service(
            config,
            config_path,
            backup_dir=backup_dir,
            dry_run=dry_run,
            start=not no_start,
            artifact_dir=artifact_dir,
        )
        if not dry_run and result.get("state") == "RUNNING":
            doctor = asyncio.run(run_doctor(config))
            result["doctor"] = {"healthy": doctor["healthy"], "summary": doctor["summary"]}
        emit(ctx, result, lambda data: Console().print(json.dumps(data, indent=2, default=str)))
        if result.get("doctor") and not result["doctor"]["healthy"]:
            raise typer.Exit(code=1)


# ---- Logs and metrics -----------------------------------------------------
@app.command()
def logs(
    ctx: typer.Context,
    lines: int = typer.Option(100, "--lines", "-n", min=1, max=10000),
    follow: bool = typer.Option(False, "--follow", "-f", help="Follow new log lines."),
    worker: str | None = typer.Option(None, "--worker", help="Filter to a worker id."),
    level: str | None = typer.Option(
        None, "--level", help="Minimum level (debug/info/warning/error)."
    ),
    request_id: str | None = typer.Option(None, "--request-id", help="Filter by request id."),
) -> None:
    """Read structured JSON logs from the configured rotating log files."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        if config.logging.file is None:
            raise NotFoundError(
                "No local log file is configured; use journalctl -u comex-worker or docker logs for stdout logging"
            )
        state = state_from(ctx)
        if follow:
            follow_logs(
                config.logging.file,
                worker=worker,
                level=level,
                request_id=request_id,
                json_output=state.json_output,
            )
            return
        records = collect_logs(
            config.logging.file,
            lines=lines,
            worker=worker,
            level=level,
            request_id=request_id,
        )
        emit(
            ctx,
            {"lines": records},
            lambda data: render_logs(data["lines"], json_output=False),
        )


@app.command()
def metrics(ctx: typer.Context) -> None:
    """Print Prometheus metrics, or JSON metrics with --json."""
    with error_boundary(ctx):
        config, status = _host_status(ctx)
        snapshot = compute_metrics(config, registry_for(config), status["workers"])
        if state_from(ctx).json_output:
            emit(ctx, snapshot)
        else:
            typer.echo(render_prometheus(snapshot), nl=False)


# ---- SQL ------------------------------------------------------------------
def _parse_bool_option(value: str, option: str) -> bool:
    normalized = value.strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    raise RequestValidationError(f"{option} must be true or false")


def _select_sql_resource_id(
    raw: dict[str, Any], resource_id: str | None, *, for_create: bool
) -> tuple[str, bool]:
    resources = raw.get("resources")
    if resources is None:
        if not for_create:
            raise NotFoundError(
                "No SQL resource is configured; run 'comex-worker sql config' to create one"
            )
        resources = {}
        raw["resources"] = resources
    if not isinstance(resources, dict):
        raise ConfigError("resources must be a mapping")
    if resource_id is not None:
        return resource_id, resource_id not in resources
    if len(resources) == 1:
        return str(next(iter(resources))), False
    mssql_ids = [
        str(item)
        for item, entry in resources.items()
        if isinstance(entry, dict) and entry.get("type", "mssql") == "mssql"
    ]
    if len(mssql_ids) == 1:
        return mssql_ids[0], False
    if not resources:
        if for_create:
            return "sql", True
        raise NotFoundError(
            "No SQL resource is configured; run 'comex-worker sql config' to create one"
        )
    raise RequestValidationError("Multiple SQL resources are configured; specify --resource-id")


@sql_app.callback(invoke_without_command=True)
def sql_root(
    ctx: typer.Context,
    enable: str | None = typer.Option(
        None,
        "--enable",
        metavar="BOOL",
        help="Enable or disable a configured SQL resource (true or false); writes config.yaml only.",
    ),
    resource_id: str | None = typer.Option(
        None, "--resource-id", help="SQL resource id to enable or disable."
    ),
) -> None:
    """SQL policy validation, connectivity probes and saved-config management."""
    if ctx.invoked_subcommand is not None:
        if enable is not None or resource_id is not None:
            with error_boundary(ctx):
                raise RequestValidationError(
                    "Use --enable and --resource-id with 'comex-worker sql --enable BOOL', "
                    "not with a subcommand"
                )
        return
    if enable is None:
        if resource_id is not None:
            with error_boundary(ctx):
                raise RequestValidationError("--resource-id requires --enable true|false")
        typer.echo(ctx.get_help())
        return
    with error_boundary(ctx):
        enabled = _parse_bool_option(enable, "--enable")
        config = load_app_config(ctx)
        path = _raw_config_path(config)
        raw = _read_raw_config(path)
        target_id, _ = _select_sql_resource_id(raw, resource_id, for_create=False)
        resources = raw.get("resources")
        if not isinstance(resources, dict):
            raise ConfigError("resources must be a mapping")
        entry = resources.get(target_id)
        if entry is None:
            raise NotFoundError(
                f"SQL resource {target_id!r} is not configured; run "
                f"'comex-worker sql config --resource-id {target_id} --server ... --database ...'"
            )
        if not isinstance(entry, dict):
            raise ConfigError(f"Resource {target_id!r} must be a mapping")
        entry["enabled"] = enabled
        validated = _write_raw_config(path, raw)
        resource = validated.resources[target_id].model_dump(mode="json")
        data = {
            "config_path": str(path),
            "resource_id": target_id,
            "created": False,
            "enabled": resource["enabled"],
            "resource": resource,
            "validated": True,
            "live_workers_changed": False,
        }

        def render(payload: dict[str, Any]) -> None:
            Console().print(
                f"SQL resource {payload['resource_id']} "
                f"enabled={str(payload['enabled']).lower()} in {payload['config_path']} "
                "(configuration validated; running workers were not changed)"
            )

        emit(ctx, data, render)


@sql_app.command("config")
def sql_config(
    ctx: typer.Context,
    resource_id: str | None = typer.Option(
        None, "--resource-id", help="SQL resource id; created when missing."
    ),
    server: str | None = typer.Option(None, "--server", help="SQL Server host name or address."),
    port: int | None = typer.Option(None, "--port", min=1, max=65535, help="SQL Server TCP port."),
    database: str | None = typer.Option(None, "--database", help="SQL Server database name."),
    driver: str | None = typer.Option(None, "--driver", help="ODBC driver name."),
    authentication: str | None = typer.Option(
        None, "--authentication", help="Authentication mode: integrated or sql."
    ),
    username: str | None = typer.Option(None, "--username", help="SQL login username."),
    password_ref: str | None = typer.Option(
        None,
        "--password-ref",
        help=(
            "Secret reference (env:, file:, systemd:, dpapi:) for the SQL password; "
            "raw passwords are rejected."
        ),
    ),
    enable: str | None = typer.Option(
        None,
        "--enable",
        metavar="BOOL",
        help="Optionally enable or disable the resource (true or false).",
    ),
) -> None:
    """Create or update a SQL resource in config.yaml and validate the saved result."""
    with error_boundary(ctx):
        updates = (server, port, database, driver, authentication, username, password_ref, enable)
        if all(value is None for value in updates):
            raise RequestValidationError(
                "Provide at least one of --server, --port, --database, --driver, "
                "--authentication, --username, --password-ref or --enable"
            )
        auth_value: str | None = None
        if authentication is not None:
            auth_value = authentication.strip().lower()
            if auth_value not in {"integrated", "sql"}:
                raise RequestValidationError("--authentication must be integrated or sql")
        enabled_value = _parse_bool_option(enable, "--enable") if enable is not None else None
        config = load_app_config(ctx)
        path = _raw_config_path(config)
        raw = _read_raw_config(path)
        target_id, created = _select_sql_resource_id(raw, resource_id, for_create=True)
        if created and (server is None or database is None):
            raise RequestValidationError("Creating a SQL resource requires --server and --database")
        resources = raw.get("resources")
        if not isinstance(resources, dict):
            raise ConfigError("resources must be a mapping")
        if created:
            entry: dict[str, Any] = {"type": "mssql"}
            resources[target_id] = entry
        else:
            existing = resources.get(target_id)
            if not isinstance(existing, dict):
                raise ConfigError(f"Resource {target_id!r} must be a mapping")
            entry = existing
        connection_update = any(
            value is not None
            for value in (server, port, database, driver, authentication, username, password_ref)
        )
        if connection_update and entry.get("type") != "mssql":
            entry["type"] = "mssql"
            entry.pop("synthetic", None)
        if server is not None:
            entry["server"] = server
        if port is not None:
            entry["port"] = port
        if database is not None:
            entry["database"] = database
        if driver is not None:
            entry["driver"] = driver
        if authentication is not None:
            entry["authentication"] = auth_value
        if username is not None:
            entry["username"] = username
        if password_ref is not None:
            entry["password_ref"] = password_ref
        if enabled_value is not None:
            entry["enabled"] = enabled_value
        if authentication is None and password_ref is not None:
            entry["authentication"] = "sql"
        if auth_value == "integrated" and password_ref is None:
            entry.pop("password_ref", None)
            if username is None:
                entry.pop("username", None)
        validated = _write_raw_config(path, raw)
        resource = validated.resources[target_id].model_dump(mode="json")
        data = {
            "config_path": str(path),
            "resource_id": target_id,
            "created": created,
            "enabled": resource["enabled"],
            "resource": resource,
            "validated": True,
            "live_workers_changed": False,
        }

        def render(payload: dict[str, Any]) -> None:
            action = "Created" if payload["created"] else "Updated"
            Console().print(
                f"{action} SQL resource {payload['resource_id']} in {payload['config_path']} "
                f"(enabled={str(payload['enabled']).lower()}, configuration validated; "
                "running workers were not changed)"
            )

        emit(ctx, data, render)


def _bound_policy_ids(config: Any, resource_id: str) -> list[str]:
    return sorted(
        {
            worker.policies[resource_id]
            for worker in config.workers
            if resource_id in worker.resources
        }
    )


@sql_app.command("validate")
def sql_validate(
    ctx: typer.Context,
    resource_id: str | None = typer.Option(
        None, "--resource-id", help="Configured SQL resource id."
    ),
    policy_id: str | None = typer.Option(
        None, "--policy-id", help="Policy id (defaults to bound policy)."
    ),
    template_id: str | None = typer.Option(
        None, "--template-id", help="Validate a registered template."
    ),
    template_version: int | None = typer.Option(None, "--template-version", min=1),
    sql: str | None = typer.Option(None, "--sql", help="Restricted read-only SQL text."),
    sql_file: Path | None = typer.Option(
        None, "--sql-file", help="Read restricted SQL from a file."
    ),
) -> None:
    """Validate SQL against the parsed policy (read-only; never executes SQL)."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        if template_id is not None:
            if sql is not None or sql_file is not None:
                raise RequestValidationError(
                    "--template-id cannot be combined with --sql/--sql-file"
                )
            templates = load_templates_for(config)
            template = templates.resolve(template_id, template_version)
            target_policy_id = policy_id or template.policy_id
            policy = config.policy(target_policy_id)
            if resource_id is not None and resource_id != template.resource_id:
                raise SqlPolicyError("Template belongs to a different resource")
            template.validate_sql(policy)
            info = validate_sql_policy(template.masked_sql, policy)
            data = {
                "valid": True,
                "mode": "template",
                "resource_id": template.resource_id,
                "policy_id": target_policy_id,
                "template_id": template.id,
                "template_version": template.version,
                "checksum": template.checksum(),
                "statement_types": list(info.statement_types),
                "tables": list(info.tables),
                "functions": list(info.functions),
                "parameters": [param.name for param in template.parameters],
            }
        else:
            if template_version is not None:
                raise RequestValidationError("--template-version requires --template-id")
            if not resource_id:
                raise RequestValidationError("--resource-id is required with restricted SQL")
            if sql is not None and sql_file is not None:
                raise RequestValidationError("Use only one of --sql or --sql-file")
            if sql_file is not None:
                try:
                    sql_text = sql_file.read_text(encoding="utf-8")
                except OSError as exc:
                    raise RequestValidationError("SQL file is not readable") from exc
            elif sql is not None:
                sql_text = sql
            else:
                if sys.stdin.isatty():
                    raise RequestValidationError("Provide --sql, --sql-file or SQL on stdin")
                sql_text = sys.stdin.read()
            if policy_id is not None:
                target_policy_id = policy_id
                policy = config.policy(policy_id)
                if policy.resource_id != resource_id:
                    raise SqlPolicyError("Policy belongs to a different resource")
            else:
                policies = _bound_policy_ids(config, resource_id)
                if not policies:
                    raise ConfigError("No configured worker binds a policy for this resource")
                if len(policies) > 1:
                    raise ConfigError("Multiple policies are bound; specify --policy-id")
                target_policy_id = policies[0]
                policy = config.policy(target_policy_id)
            if not policy.allow_restricted_sql:
                raise SqlPolicyError(
                    "Restricted SQL mode is disabled by this policy; use a registered query template"
                )
            info = validate_sql_policy(sql_text, policy)
            data = {
                "valid": True,
                "mode": "restricted",
                "resource_id": resource_id,
                "policy_id": target_policy_id,
                "statement_types": list(info.statement_types),
                "tables": list(info.tables),
                "functions": list(info.functions),
            }

        def render(payload: dict[str, Any]) -> None:
            console = Console()
            console.print(
                f"[green]SQL valid[/green] mode={payload['mode']} policy={payload['policy_id']} "
                f"resource={payload['resource_id']}"
            )
            console.print(f"tables={payload['tables']} functions={payload['functions']}")

        emit(ctx, data, render)


@sql_app.command("probe")
def sql_probe(
    ctx: typer.Context,
    resource_id: str = typer.Option(..., "--resource-id", help="Configured SQL resource id."),
) -> None:
    """Run the fixed read-only SQL connectivity probe (SELECT CAST(1 AS int))."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        if resource_id not in config.resources:
            raise NotFoundError("Unknown resource id")
        if not config.resources[resource_id].enabled:
            raise AuthorizationError("Resource is disabled in configuration")
        if not any(resource_id in worker.resources for worker in config.workers):
            raise RequestValidationError("Resource is not bound to any configured worker")
        connector = create_connector(resource_id, config.resources[resource_id], SecretResolver())
        try:
            latency_ms = asyncio.run(connector.probe())
        finally:
            asyncio.run(connector.aclose())
        data = {
            "resource_id": resource_id,
            "sql_ok": True,
            "latency_ms": round(latency_ms, 3),
            "probe": "read-only fixed SELECT CAST(1 AS int)",
        }
        emit(
            ctx,
            data,
            lambda payload: Console().print(
                f"SQL probe succeeded resource={payload['resource_id']} latency_ms={payload['latency_ms']}"
            ),
        )


# ---- Task validation and benchmark ---------------------------------------
@task_app.command("validate")
def task_validate(
    ctx: typer.Context,
    task_type: str = typer.Option(..., "--task-type", help="Conductor task type."),
    input_file: Path | None = typer.Option(
        None, "--file", help="JSON request file; '-' reads stdin."
    ),
    input_json: str | None = typer.Option(None, "--input", help="Inline JSON request."),
    worker_id: str | None = typer.Option(
        None, "--worker-id", help="Validate against a specific worker."
    ),
) -> None:
    """Validate a structured task request without executing it."""
    with error_boundary(ctx):
        config = load_app_config(ctx)
        templates = load_templates_for(config)
        if input_file is not None and input_json is not None:
            raise RequestValidationError("Use only one of --file or --input")
        try:
            if input_file is not None:
                raw = (
                    sys.stdin.read()
                    if str(input_file) == "-"
                    else input_file.read_text(encoding="utf-8")
                )
            elif input_json is not None:
                raw = input_json
            else:
                if sys.stdin.isatty():
                    raise RequestValidationError("Provide --input, --file or JSON on stdin")
                raw = sys.stdin.read()
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise RequestValidationError("Task request is not valid JSON or is unreadable") from exc
        result = validate_task_input(config, templates, task_type, data, worker_id=worker_id)
        emit(
            ctx,
            {"valid": True, **result},
            lambda payload: Console().print(
                f"[green]Task valid[/green] task_type={payload['task_type']} "
                f"worker={payload['worker_id']} mode={payload.get('mode')}"
            ),
        )


@app.command()
def benchmark(
    ctx: typer.Context,
    profiles: list[str] | None = typer.Option(
        None, "--profile", "-p", help=f"Profiles: {', '.join(ALL_PROFILES)}, all. Repeatable."
    ),
    rows: int | None = typer.Option(None, "--rows", min=1, help="Override row count."),
    batch_rows: int = typer.Option(5000, "--batch-rows", min=1, max=50_000),
    output: Path | None = typer.Option(None, "--output", help="Write JSON results to this path."),
    work_dir: Path | None = typer.Option(
        None, "--work-dir", help="Keep benchmark artifacts under this directory."
    ),
) -> None:
    """Run local synthetic benchmarks (small query, concurrency, 100k/1m Parquet extraction)."""
    with error_boundary(ctx):
        selected: list[str] = []
        for item in profiles or ["small-query", "concurrent-queries", "parquet-100k"]:
            if item == "all":
                selected.extend(ALL_PROFILES)
            elif item in PROFILES:
                selected.append(item)
            else:
                raise RequestValidationError(f"Unknown benchmark profile {item!r}")
        result = run_benchmark(
            list(dict.fromkeys(selected)),
            rows_override=rows,
            batch_rows=batch_rows,
            work_dir=work_dir,
        )
        if output is not None:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")

        def render(data: dict[str, Any]) -> None:
            table = Table(title="ComEx-Worker local benchmarks (synthetic connector)")
            for column in (
                "Profile",
                "Rows",
                "Wall ms",
                "Rows/sec",
                "Peak RSS MB",
                "RSS delta MB",
                "Format",
            ):
                table.add_column(column)
            for item in data["profiles"]:
                table.add_row(
                    item["profile"],
                    str(item.get("rows_processed", 0)),
                    f"{item['wall_ms']:.1f}",
                    f"{item.get('rows_per_second', 0):,.0f}",
                    f"{item['peak_rss_mb']:.1f}",
                    f"{item['rss_delta_mb']:.1f}",
                    f"{item['format']}/{item.get('compression') or 'none'}",
                )
            Console().print(table)
            Console().print(
                f"python={data['python']} cpu_count={data['cpu_count']} total_memory_mb={data['total_memory_mb']}"
            )

        emit(ctx, result, render)


def main() -> None:
    app(prog_name="comex-worker")


if __name__ == "__main__":
    main()
