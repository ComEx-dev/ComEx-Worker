from __future__ import annotations

import json
import logging
import logging.handlers
import os
import sys
from pathlib import Path
from typing import Any, TextIO

import structlog

from comex_worker.core.redaction import redact_for_log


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
    """Configure JSON logs for the process.

    Same output goes to stdout (Docker/systemd journal) and, when configured, a
    rotating file. Every record passes through the redaction processor.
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
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(serializer=json.dumps, sort_keys=True, default=str),
        ],
    )
    stdout_handler = logging.StreamHandler(stream or sys.stdout)
    stdout_handler.setFormatter(formatter)
    logger.addHandler(stdout_handler)
    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_file,
            maxBytes=max(1, rotation_mb) * 1024 * 1024,
            backupCount=max(0, backup_count),
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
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
