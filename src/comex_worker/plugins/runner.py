from __future__ import annotations

import argparse
import importlib.util
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any, TextIO
from urllib.parse import quote

import httpx
import structlog

from comex_worker.connectors.base import SqlConnector
from comex_worker.core.config import AppConfig, load_config
from comex_worker.core.constants import USER_AGENT
from comex_worker.core.errors import (
    AuthenticationError,
    AuthorizationError,
    ComexError,
    ConfigError,
    NetworkError,
    RequestValidationError,
)
from comex_worker.credentials.store import CredentialStore
from comex_worker.observability.logging import configure_logging
from comex_worker.plugins.install import (
    installed_plugin_required_env,
    load_installed_plugins,
    record_task_schemas,
    record_task_types,
    require_plugin_env,
)
from comex_worker.plugins.runtime import RuntimeAdapter, wrap_plugin_function
from comex_worker.security.templates import TemplateRegistry
from comex_worker.security.tls import build_ssl_context, resolve_ca_bundle
from comex_worker.security.worker_management import ManagedTemplateSource

logger = structlog.get_logger(__name__)

MAX_PLUGIN_POLL_COUNT = 10
_ENTRY_MODULE_PREFIX = "comex_plugin_entry"


def resolve_worker_credential(config: AppConfig, worker_id: str) -> tuple[str, str]:
    if config.conductor.auth_mode != "api_key":
        raise ConfigError("Plugin runner requires api_key Conductor authentication")
    credential = CredentialStore.default(config, worker_id=worker_id).read()
    if credential is None:
        raise ConfigError(f"Worker {worker_id!r} has no enrolled credential")
    expected = config.registration.worker_id
    if expected is not None and credential.worker_id != expected.lower():
        raise ConfigError("Credential worker_id does not match registration.worker_id")
    return credential.worker_id, credential.api_key


def build_http_client(config: AppConfig, api_key: str) -> httpx.Client:
    conductor = config.conductor
    ssl_context: Any = True
    if conductor.base_url.startswith("https://"):
        ssl_context = build_ssl_context(
            conductor.ca_bundle,
            allow_cert=conductor.allow_cert,
            client_cert=conductor.client_cert,
            client_key=conductor.client_key,
        )
    timeout = httpx.Timeout(
        timeout=conductor.read_timeout_seconds,
        connect=conductor.connect_timeout_seconds,
        read=conductor.read_timeout_seconds,
        write=conductor.read_timeout_seconds,
        pool=conductor.connect_timeout_seconds,
    )
    kwargs: dict[str, Any] = {
        "http2": False,
        "follow_redirects": False,
        "verify": ssl_context,
        "trust_env": conductor.trust_env,
        "headers": {
            "apikey": api_key,
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        "timeout": timeout,
    }
    if conductor.client_cert is not None and conductor.client_key is not None:
        kwargs["cert"] = (str(conductor.client_cert), str(conductor.client_key))
    if conductor.proxy:
        kwargs["proxy"] = conductor.proxy
    return httpx.Client(**kwargs)


def build_sdk_configuration(config: AppConfig, api_key: str) -> Any:
    from conductor.client.configuration.configuration import Configuration

    conductor = config.conductor
    configuration = Configuration(server_api_url=conductor.base_url, log_level=config.logging.level)
    configuration.authentication_settings = None
    configuration.AUTH_TOKEN = None
    configuration.verify_ssl = True
    ca_bundle = resolve_ca_bundle(conductor.ca_bundle)
    configuration.ssl_ca_cert = str(ca_bundle) if ca_bundle is not None else None
    configuration.cert_file = (
        str(conductor.client_cert) if conductor.client_cert is not None else None
    )
    configuration.key_file = str(conductor.client_key) if conductor.client_key is not None else None
    configuration.proxy = conductor.proxy
    configuration.register_schema = False
    configuration.http_connection = build_http_client(config, api_key)
    return configuration


def installed_plugin_entry(state_dir: Path, plugin_id: str, entry_point: str) -> Path:
    if not plugin_id or "/" in plugin_id or "\\" in plugin_id or plugin_id in {".", ".."}:
        raise ConfigError("Installed plugin id is invalid")
    root = (state_dir / "plugins" / plugin_id).resolve()
    relative = PurePosixPath(entry_point)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise ConfigError("Installed plugin entry point is invalid")
    entry = (root / relative).resolve()
    if entry != root and root not in entry.parents:
        raise ConfigError("Installed plugin entry point escapes the plugin directory")
    if not entry.is_file():
        raise ConfigError("Installed plugin entry point is missing")
    return entry


def active_plugin_count(config: AppConfig, worker_id: str) -> int:
    worker = config.worker(worker_id)
    enabled = set(worker.task_types)
    records = load_installed_plugins(config.host.state_dir)
    return max(
        1,
        sum(
            1
            for plugin_id, record in records.items()
            if enabled.intersection(record_task_types(record, plugin_id))
        ),
    )


def load_plugin_workers(
    config: AppConfig,
    record: dict[str, Any],
    worker_uuid: str,
    *,
    worker_id: str,
    plugin_count: int = 1,
    templates: TemplateRegistry | None = None,
    connector_cache: dict[str, SqlConnector] | None = None,
    connector_lock: threading.Lock | None = None,
) -> list[Any]:
    from conductor.client.automator.task_handler import _decorated_functions
    from conductor.client.http.models.task_def import TaskDef
    from conductor.client.worker.worker import Worker

    require_plugin_env(installed_plugin_required_env(record), ConfigError)
    plugin_id = _record_text(record, "plugin_id")
    entry_point = _record_text(record, "entry_point")
    worker = config.worker(worker_id)
    task_types = [
        task_type
        for task_type in record_task_types(record, plugin_id)
        if task_type in worker.task_types
    ]
    task_schemas = record_task_schemas(record, plugin_id)
    if not task_types:
        raise ConfigError(
            f"Plugin {plugin_id!r} declares no task type configured for worker {worker_id!r}"
        )
    entry = installed_plugin_entry(config.host.state_dir, plugin_id, entry_point)
    module_name = f"{_ENTRY_MODULE_PREFIX}_{plugin_id.replace('.', '_')}"
    spec = importlib.util.spec_from_file_location(module_name, entry)
    if spec is None or spec.loader is None:
        raise ConfigError("Plugin entry point cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    shared_connectors = connector_cache if connector_cache is not None else {}
    shared_lock = connector_lock if connector_lock is not None else threading.Lock()
    workers: list[Any] = []
    for task_name in task_types:
        matches = [item for item in _decorated_functions.items() if item[0][0] == task_name]
        if not matches:
            raise ConfigError(f"Plugin entry point does not declare {task_name!r}")
        adapter = RuntimeAdapter(
            config,
            worker_id=worker_id,
            worker_instance_id=worker_uuid,
            plugin_id=plugin_id,
            task_definition_name=task_name,
            templates=templates,
            connector_cache=shared_connectors,
            connector_lock=shared_lock,
            connection_shares=plugin_count,
        )
        for (name, _domain), definition in matches:
            thread_count = int(definition.get("thread_count") or 1)
            thread_count = min(max(1, thread_count), MAX_PLUGIN_POLL_COUNT)
            task_def_template = definition.get("task_def")
            overwrite_task_def = bool(definition.get("overwrite_task_def", True))
            schema = task_schemas.get(task_name)
            if task_def_template is None and schema is not None:
                task_def_template = TaskDef(
                    name=name,
                    input_keys=list(schema["input_keys"]),
                    output_keys=list(schema["output_keys"]),
                )
                overwrite_task_def = False
            workers.append(
                Worker(
                    task_definition_name=name,
                    execute_function=wrap_plugin_function(definition["func"], adapter),
                    poll_interval=definition.get("poll_interval", 100),
                    domain=definition.get("domain"),
                    worker_id=worker_uuid,
                    thread_count=thread_count,
                    register_task_def=bool(definition.get("register_task_def", False)),
                    poll_timeout=int(definition.get("poll_timeout", 100)),
                    lease_extend_enabled=bool(definition.get("lease_extend_enabled", False)),
                    task_def_template=task_def_template,
                    overwrite_task_def=overwrite_task_def,
                    strict_schema=bool(definition.get("strict_schema", False)),
                    register_schema=bool(definition.get("register_schema", False)),
                )
            )
    return workers


def _record_text(record: dict[str, Any], field: str) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value:
        raise ConfigError(f"Installed plugin record is missing {field}")
    return value


def read_task_definition(client: httpx.Client, config: AppConfig, task_name: str) -> bool:
    url = f"{config.conductor.base_url.rstrip('/')}/metadata/taskdefs/{quote(task_name, safe='')}"
    try:
        response = client.get(url)
    except httpx.HTTPError as exc:
        raise NetworkError("Conductor task definition read-back failed") from exc
    if response.status_code == 404:
        return False
    if response.status_code == 401:
        raise AuthenticationError("Conductor rejected the worker credential on read-back")
    if response.status_code == 403:
        raise AuthorizationError("Conductor denied task definition read-back")
    if response.status_code >= 400:
        raise NetworkError(
            f"Conductor task definition read-back failed with status {response.status_code}"
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise RequestValidationError(
            "Conductor task definition read-back was not valid JSON"
        ) from exc
    if not isinstance(payload, dict) or payload.get("name") != task_name:
        raise RequestValidationError("Conductor task definition read-back did not match")
    return True


def _load_record(config: AppConfig, plugin_id: str) -> dict[str, Any]:
    records = load_installed_plugins(config.host.state_dir)
    record = records.get(plugin_id)
    if record is None:
        raise ConfigError(f"Plugin {plugin_id!r} is not installed")
    return record


def run_plugin_runner(
    config_path: Path,
    worker_id: str,
    plugin_id: str,
    *,
    control_stream: TextIO | None = None,
    stop_event: threading.Event | None = None,
) -> int:
    from conductor.client.automator.task_runner import TaskRunner

    config = load_config(config_path)
    worker = config.worker(worker_id)
    record = _load_record(config, plugin_id)
    task_types = record_task_types(record, plugin_id)
    if not any(task_type in worker.task_types for task_type in task_types):
        raise ConfigError(
            f"Plugin {plugin_id!r} declares no task type configured for worker {worker_id!r}"
        )
    worker_uuid, api_key = resolve_worker_credential(config, worker_id)
    configuration = build_sdk_configuration(config, api_key=api_key)
    managed_templates: ManagedTemplateSource | None = None
    if config.host.template_source == "worker_management":
        managed_templates = ManagedTemplateSource(config, worker_id)
        managed_templates.load_or_refresh()
    plugin_count = active_plugin_count(config, worker_id)
    workers = load_plugin_workers(
        config,
        record,
        worker_uuid,
        worker_id=worker_id,
        plugin_count=plugin_count,
        templates=managed_templates,
    )
    runners = [TaskRunner(worker_item, configuration) for worker_item in workers]
    stop = stop_event or threading.Event()
    failures: list[BaseException] = []
    threads: list[threading.Thread] = []

    def execute(runner: TaskRunner) -> None:
        try:
            runner.run()
        except BaseException as exc:
            failures.append(exc)
        finally:
            stop.set()

    for worker_item, runner in zip(workers, runners, strict=True):
        thread = threading.Thread(
            target=execute,
            args=(runner,),
            name=f"plugin-{worker_item.task_definition_name}",
            daemon=True,
        )
        threads.append(thread)
        thread.start()

    if managed_templates is not None:

        def refresh_templates() -> None:
            interval = max(1.0, float(config.host.template_refresh_seconds))
            while not stop.wait(interval):
                try:
                    managed_templates.refresh()
                except Exception as exc:
                    logger.warning(
                        "plugin.template_refresh_failed",
                        plugin_id=plugin_id,
                        worker_id=worker_id,
                        error_type=type(exc).__name__,
                    )

        threading.Thread(
            target=refresh_templates, name="plugin-template-refresh", daemon=True
        ).start()

    if control_stream is not None:

        def watch_control() -> None:
            try:
                for line in control_stream:
                    if line.strip().upper() in {"STOP", "DRAIN", "TERMINATE", "QUIT"}:
                        stop.set()
                        return
            except (OSError, ValueError):
                pass
            finally:
                stop.set()

        threading.Thread(target=watch_control, name="plugin-control", daemon=True).start()

    while not stop.wait(0.2):
        if any(not thread.is_alive() for thread in threads):
            stop.set()
            break
    for runner in runners:
        runner.stop()
    deadline = time.monotonic() + max(1.0, config.supervisor.shutdown_timeout_seconds)
    for thread in threads:
        thread.join(timeout=max(0.0, deadline - time.monotonic()))
    http_client = configuration.http_connection
    if isinstance(http_client, httpx.Client):
        with suppress(Exception):
            http_client.close()
    if failures:
        logger.error(
            "plugin.runner_failed",
            plugin_id=plugin_id,
            worker_id=worker_id,
            error_type=type(failures[0]).__name__,
        )
        return 1
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="comex-plugin-runner")
    parser.add_argument("config_path", nargs="?", default=None)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--plugin-id", required=True)
    parser.add_argument("--stdin-control", action="store_true")
    parser.add_argument("--log-file", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    from comex_worker.core.constants import default_config_path

    config_path = Path(args.config_path) if args.config_path else default_config_path()
    try:
        config = load_config(config_path)
    except ComexError as exc:
        print(f"{exc.code.value}: {exc.message}", file=sys.stderr)
        return exc.exit_code
    log_file = Path(args.log_file) if args.log_file else config.logging.file
    configure_logging(
        level=config.logging.level,
        log_file=log_file,
        rotation_mb=config.logging.rotation_mb,
        backup_count=config.logging.backup_count,
        event_log=config.logging.event_log,
    )
    stop_event = threading.Event()
    import signal

    def handle(signum: int, _frame: Any) -> None:
        del signum
        stop_event.set()

    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handle)
        except (ValueError, OSError):
            continue
    try:
        return run_plugin_runner(
            config_path,
            args.worker_id,
            args.plugin_id,
            control_stream=sys.stdin if args.stdin_control else None,
            stop_event=stop_event,
        )
    except ComexError as exc:
        logger.error(
            "plugin.runner_failed",
            plugin_id=args.plugin_id,
            worker_id=args.worker_id,
            error_code=exc.code.value,
            diagnostic_ref=exc.diagnostic_ref,
            error=exc.message,
        )
        return exc.exit_code
    except Exception as exc:
        logger.error(
            "plugin.runner_unexpected_error",
            plugin_id=args.plugin_id,
            worker_id=args.worker_id,
            error_type=type(exc).__name__,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
