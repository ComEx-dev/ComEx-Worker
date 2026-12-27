from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import structlog

from comex_worker.core.config import load_config
from comex_worker.core.constants import default_config_path
from comex_worker.core.errors import ComexError, ConfigError
from comex_worker.core.identity import load_or_create_host_identity, read_host_identity
from comex_worker.observability.logging import configure_logging
from comex_worker.registry.store import Registry
from comex_worker.runtime.worker import WorkerRuntime
from comex_worker.security.secrets import SecretResolver


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="comex-worker-process")
    parser.add_argument("config_path", nargs="?", default=None)
    parser.add_argument("--worker-id", required=True)
    parser.add_argument("--host-id", default=None)
    parser.add_argument("--concurrency", type=int, default=None)
    parser.add_argument("--stdin-control", action="store_true")
    parser.add_argument("--log-file", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = load_config(args.config_path or default_config_path())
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
    log = structlog.get_logger(__name__)
    try:
        if args.host_id:
            persisted = read_host_identity(config.host.state_dir)
            if persisted is not None and persisted.host_id != args.host_id:
                raise ConfigError("Worker host id does not match the persisted host identity")
            host_id = args.host_id
        else:
            host_id = load_or_create_host_identity(
                config.host.state_dir, configured_id=config.host.id
            ).host_id
        secrets = SecretResolver()
        registry = Registry(config.host.state_dir / "registry.sqlite3")
        runtime = WorkerRuntime(
            config,
            args.worker_id,
            host_id,
            registry=registry,
            secrets=secrets,
            concurrency=args.concurrency,
        )

        async def runner() -> None:
            runtime.install_signal_handlers()
            if args.stdin_control:
                runtime.attach_control_stream(sys.stdin)
            await runtime.run()

        asyncio.run(runner())
        return 0
    except KeyboardInterrupt:
        return 0
    except ComexError as exc:
        log.error(
            "worker.process_failed",
            error_code=exc.code.value,
            diagnostic_ref=exc.diagnostic_ref,
            error=exc.message,
            retryable=exc.retryable,
        )
        return exc.exit_code
    except Exception as exc:
        log.error(
            "worker.process_unexpected_error",
            error_type=type(exc).__name__,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
