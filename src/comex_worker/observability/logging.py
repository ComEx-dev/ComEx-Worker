from __future__ import annotations

import json
import logging
import logging.handlers
import os
import sys
from collections.abc import MutableMapping
from pathlib import Path
from typing import Any, TextIO

import structlog
import structlog.dev

from comex_worker.core.redaction import redact_for_log

_TERMINAL_TRACE_FIELDS = (
    "host_id",
    "worker_id",
    "trace_id",
    "span_id",
    "workflow_id",
    "task_id",
    "task_type",
    "request_id",
    "correlation_id",
)


def is_interactive_terminal(stream: TextIO | None = None) -> bool:
    """True when the stream is attached to an interactive terminal."""
    target = stream if stream is not None else sys.stdout
    try:
        return bool(target.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def terminal_colors_enabled(stream: TextIO | None = None) -> bool:
    """True when terminal output should include ANSI color codes."""
    if not is_interactive_terminal(stream):
        return False
    if os.environ.get("NO_COLOR"):
        return False
    return os.environ.get("TERM", "").lower() != "dumb"


def _current_trace_context() -> tuple[str, str] | None:
    try:
        from opentelemetry import trace

        span_context = trace.get_current_span().get_span_context()
        if not span_context.is_valid:
            return None
        trace_id = int(span_context.trace_id)
        span_id = int(span_context.span_id)
    except Exception:
        return None
    return f"{trace_id:032x}", f"{span_id:016x}"


def _prepare_terminal_event(
    logger: Any, method_name: str, event_dict: MutableMapping[str, Any]
) -> dict[str, Any]:
    del logger, method_name
    # Trace IDs are terminal-only so file and non-TTY JSON output stay unchanged.
    if "trace_id" not in event_dict or "span_id" not in event_dict:
        context = _current_trace_context()
        if context is not None:
            trace_id, span_id = context
            event_dict.setdefault("trace_id", trace_id)
            event_dict.setdefault("span_id", span_id)
    ordered: dict[str, Any] = {}
    for key in _TERMINAL_TRACE_FIELDS:
        if key in event_dict:
            ordered[key] = event_dict[key]
    for key in sorted(event_dict):
        if key not in ordered:
            ordered[key] = event_dict[key]
    return ordered


def _shared_processors() -> list[Any]:
    return [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        redact_for_log(),
    ]


class JsonFormatter(logging.Formatter):
    """JSON formatter for stdlib records that bypass structlog."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "event": record.getMessage(),
            "level": record.levelname.lower(),
            "logger": record.name,
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(redact_for_log()(None, "", payload), default=str, sort_keys=True)


def _chmod_private(path: Path) -> None:
    if os.name != "nt" and path.exists():
        try:
            path.chmod(0o600)
        except OSError:
            pass


def worker_log_file(log_file: Path | None, worker_id: str) -> Path | None:
    """Per-worker rotating log beside the configured supervisor log."""
    if log_file is None:
        return None
    safe_worker = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in worker_id)
    return log_file.with_name(f"{log_file.stem}-{safe_worker}{log_file.suffix}")


def _json_formatter(shared: list[Any]) -> structlog.stdlib.ProcessorFormatter:
    return structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(serializer=json.dumps, sort_keys=True, default=str),
        ],
    )


def _terminal_formatter(shared: list[Any], *, colors: bool) -> structlog.stdlib.ProcessorFormatter:
    return structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            _prepare_terminal_event,
            structlog.dev.ConsoleRenderer(
                colors=colors,
                sort_keys=False,
                # Rich's default traceback formatter renders local variables.
                exception_formatter=structlog.dev.plain_traceback,
            ),
        ],
    )


def configure_logging(
    *,
    level: str = "INFO",
    log_file: Path | None = None,
    rotation_mb: int = 10,
    backup_count: int = 5,
    event_log: bool = False,
    stream: TextIO | None = None,
    force: bool = False,
) -> None:
    """Configure process logging.

    Interactive terminals receive a colored, traceable terminal view; files,
    non-TTY streams and piped output keep JSON records. Every record passes
    through the redaction processor before rendering.
    """
    logger = logging.getLogger()
    if getattr(logger, "_comex_configured", False) and not force:
        return
    numeric_level = getattr(logging, level.upper(), logging.INFO)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    shared = _shared_processors()
    json_formatter = _json_formatter(shared)
    stdout_stream = stream or sys.stdout
    stdout_handler = logging.StreamHandler(stdout_stream)
    if is_interactive_terminal(stdout_stream):
        stdout_handler.setFormatter(
            _terminal_formatter(shared, colors=terminal_colors_enabled(stdout_stream))
        )
    else:
        stdout_handler.setFormatter(json_formatter)
    logger.addHandler(stdout_handler)
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=max(1, rotation_mb) * 1024 * 1024,
            backupCount=max(0, backup_count),
            encoding="utf-8",
        )
        file_handler.setFormatter(json_formatter)
        _chmod_private(log_file)
        logger.addHandler(file_handler)
    if event_log and os.name == "nt":
        try:
            nt_handler = logging.handlers.NTEventLogHandler("ComEx-Worker")
            nt_handler.setLevel(logging.WARNING)
            nt_handler.setFormatter(JsonFormatter())
            logger.addHandler(nt_handler)
        except Exception:
            logging.getLogger(__name__).warning("windows_event_log_unavailable")
    logger.setLevel(numeric_level)
    for noisy in ("httpx", "httpcore", "urllib3", "botocore", "boto3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    structlog.configure(
        processors=[*shared, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    logger._comex_configured = True  # type: ignore[attr-defined]
