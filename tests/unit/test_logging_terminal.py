from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
import structlog
from rich.text import Text

from comex_worker.core.redaction import GLOBAL_REDACTOR
from comex_worker.observability.logging import (
    configure_logging,
    is_interactive_terminal,
    terminal_colors_enabled,
)


class _TTYStream(io.StringIO):
    def isatty(self) -> bool:
        return True


class _UnreadableTTYStream(io.StringIO):
    def isatty(self) -> bool:
        raise OSError("no terminal")


class _SpanContext:
    def __init__(self, trace_id: int, span_id: int, *, valid: bool = True) -> None:
        self.trace_id = trace_id
        self.span_id = span_id
        self.is_valid = valid


class _Span:
    def __init__(self, context: _SpanContext) -> None:
        self._context = context

    def get_span_context(self) -> _SpanContext:
        return self._context


def _plain(text: str) -> str:
    return Text.from_ansi(text).plain


@pytest.fixture(autouse=True)
def _isolated_logging(tmp_path: Path) -> Iterator[None]:
    # Depending on tmp_path closes handlers before pytest removes log files on Windows.
    del tmp_path
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    saved_structlog = structlog.get_config()
    yield
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    for handler in saved_handlers:
        root.addHandler(handler)
    root.setLevel(saved_level)
    if hasattr(root, "_comex_configured"):
        del root._comex_configured
    structlog.configure(**saved_structlog)


def test_is_interactive_terminal_detects_tty_and_safe_fallbacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert is_interactive_terminal(_TTYStream()) is True
    assert is_interactive_terminal(io.StringIO()) is False
    assert is_interactive_terminal(_UnreadableTTYStream()) is False
    monkeypatch.setattr("comex_worker.observability.logging.sys.stdout", _TTYStream())
    assert is_interactive_terminal() is True


def test_terminal_colors_respect_tty_no_color_and_dumb_term(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    tty = _TTYStream()
    assert terminal_colors_enabled(tty) is True
    assert terminal_colors_enabled(io.StringIO()) is False

    monkeypatch.setenv("NO_COLOR", "1")
    assert terminal_colors_enabled(tty) is False

    monkeypatch.delenv("NO_COLOR")
    monkeypatch.setenv("TERM", "dumb")
    assert terminal_colors_enabled(tty) is False


def test_interactive_terminal_renders_colored_traceable_view(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    stream = _TTYStream()
    configure_logging(level="INFO", stream=stream, force=True)
    log = structlog.get_logger("comex_worker.supervisor")
    log.warning(
        "supervisor.worker_crashed",
        host_id="host-1",
        worker_id="worker-1",
        workflow_id="wf-1",
        task_id="task-1",
        task_type="sql-query",
        request_id="req-1",
        correlation_id="corr-1",
        exit_code=2,
    )
    raw = stream.getvalue()
    assert "\x1b[" in raw
    assert "\x1b[33m" in raw
    assert '"event"' not in raw
    plain = _plain(raw)
    assert "supervisor.worker_crashed" in plain
    assert "worker_id=worker-1" in plain
    assert "workflow_id=wf-1" in plain
    assert "task_id=task-1" in plain
    assert "task_type=sql-query" in plain
    assert "request_id=req-1" in plain
    assert "correlation_id=corr-1" in plain
    ordered = [
        plain.index("host_id=host-1"),
        plain.index("worker_id=worker-1"),
        plain.index("workflow_id=wf-1"),
        plain.index("task_id=task-1"),
        plain.index("task_type=sql-query"),
        plain.index("request_id=req-1"),
        plain.index("correlation_id=corr-1"),
        plain.index("exit_code=2"),
    ]
    assert ordered == sorted(ordered)


def test_configure_logging_detects_default_stdout_tty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    fake_stdout = _TTYStream()
    monkeypatch.setattr("comex_worker.observability.logging.sys.stdout", fake_stdout)
    configure_logging(level="INFO", force=True)
    log = structlog.get_logger("comex_worker.supervisor")
    log.info("supervisor.started", worker_id="worker-1")
    assert "\x1b[" in fake_stdout.getvalue()
    assert "worker_id=worker-1" in _plain(fake_stdout.getvalue())


def test_terminal_no_color_stays_human_readable_without_ansi(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    stream = _TTYStream()
    configure_logging(level="INFO", stream=stream, force=True)
    log = structlog.get_logger("comex_worker.supervisor")
    log.info("supervisor.started", worker_id="worker-1")
    raw = stream.getvalue()
    assert "\x1b[" not in raw
    assert not raw.lstrip().startswith("{")
    assert "supervisor.started" in raw
    assert "worker_id=worker-1" in raw


def test_non_tty_stdout_and_log_file_keep_json(tmp_path: Path) -> None:
    stream = io.StringIO()
    log_file = tmp_path / "logs" / "comex-worker.log"
    configure_logging(level="INFO", stream=stream, log_file=log_file, force=True)
    log = structlog.get_logger("comex_worker.supervisor")
    log.info(
        "supervisor.started",
        host_id="host-1",
        worker_id="worker-1",
        task_id="task-1",
    )
    raw = stream.getvalue()
    assert "\x1b[" not in raw
    lines = raw.splitlines()
    assert len(lines) == 1
    record = json.loads(lines[0])
    assert set(record) == {
        "event",
        "level",
        "logger",
        "timestamp",
        "host_id",
        "worker_id",
        "task_id",
    }
    assert record["event"] == "supervisor.started"
    assert record["worker_id"] == "worker-1"

    file_text = log_file.read_text(encoding="utf-8")
    assert "\x1b[" not in file_text
    file_lines = file_text.splitlines()
    assert len(file_lines) == 1
    assert file_lines[0] == lines[0]


def test_interactive_terminal_keeps_log_file_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    stream = _TTYStream()
    log_file = tmp_path / "comex-worker.log"
    configure_logging(level="INFO", stream=stream, log_file=log_file, force=True)
    log = structlog.get_logger("comex_worker.worker")
    log.info(
        "task.completed",
        worker_id="worker-1",
        task_id="task-1",
        trace_id="a" * 32,
        span_id="b" * 16,
    )
    assert "\x1b[" in stream.getvalue()
    plain = _plain(stream.getvalue())
    assert f"trace_id={'a' * 32}" in plain
    assert f"span_id={'b' * 16}" in plain
    file_text = log_file.read_text(encoding="utf-8")
    assert "\x1b[" not in file_text
    record = json.loads(file_text.splitlines()[0])
    assert record["event"] == "task.completed"
    assert record["task_id"] == "task-1"
    assert record["trace_id"] == "a" * 32
    assert record["span_id"] == "b" * 16


def test_terminal_renderer_redacts_secrets_sensitive_fields_and_tracebacks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    secret = "cw_" + "R" * 43
    GLOBAL_REDACTOR.register_secret(secret)
    stream = _TTYStream()
    configure_logging(level="INFO", stream=stream, force=True)
    log = structlog.get_logger("comex_worker.worker")
    log.error(
        "task.failed",
        worker_id="worker-1",
        password="hunter2",
        authorization=f"Bearer {secret}",
        error=f"token={secret}",
    )
    try:
        raise RuntimeError(f"boom {secret}")
    except RuntimeError:
        log.exception("task.unexpected_error", worker_id="worker-1")
    logging.getLogger("comex_worker.control").warning("auth failure for %s", secret)

    raw = stream.getvalue()
    assert "\x1b[" in raw
    plain = _plain(raw)
    assert secret not in plain
    assert "hunter2" not in plain
    assert "[REDACTED]" in plain
    assert "RuntimeError" in plain


def test_terminal_renderer_adds_active_trace_context_without_changing_json(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    trace_value = int("0123456789abcdef0123456789abcdef", 16)
    span_value = int("0123456789abcdef", 16)
    span = _Span(_SpanContext(trace_value, span_value))
    monkeypatch.setattr("opentelemetry.trace.get_current_span", lambda: span)

    terminal = _TTYStream()
    log_file = tmp_path / "comex-worker.log"
    configure_logging(level="INFO", stream=terminal, log_file=log_file, force=True)
    log = structlog.get_logger("comex_worker.worker")
    log.info("task.started", worker_id="worker-1", task_id="task-1", request_id="req-1")

    plain = _plain(terminal.getvalue())
    assert "trace_id=0123456789abcdef0123456789abcdef" in plain
    assert "span_id=0123456789abcdef" in plain
    assert (
        plain.index("worker_id=worker-1")
        < plain.index("trace_id=0123456789abcdef0123456789abcdef")
        < plain.index("span_id=0123456789abcdef")
        < plain.index("task_id=task-1")
        < plain.index("request_id=req-1")
    )
    file_record = json.loads(log_file.read_text(encoding="utf-8").splitlines()[0])
    assert "trace_id" not in file_record
    assert "span_id" not in file_record

    json_stream = io.StringIO()
    configure_logging(level="INFO", stream=json_stream, force=True)
    log.info("task.started", worker_id="worker-1", task_id="task-1")
    json_record = json.loads(json_stream.getvalue().splitlines()[0])
    assert "trace_id" not in json_record
    assert "span_id" not in json_record


def test_terminal_renderer_ignores_invalid_trace_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    span = _Span(_SpanContext(0, 0, valid=False))
    monkeypatch.setattr("opentelemetry.trace.get_current_span", lambda: span)
    stream = _TTYStream()
    configure_logging(level="INFO", stream=stream, force=True)
    log = structlog.get_logger("comex_worker.worker")
    log.info("task.started", worker_id="worker-1", task_id="task-1")
    plain = _plain(stream.getvalue())
    assert "trace_id=" not in plain
    assert "span_id=" not in plain
    assert "task_id=task-1" in plain
