from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, TextIO

import typer
from rich.console import Console

_LEVELS = {"debug": 10, "info": 20, "warning": 30, "warn": 30, "error": 40, "critical": 50}


def _candidate_files(log_file: Path, worker: str | None) -> list[Path]:
    parent = log_file.parent
    if not parent.is_dir():
        return []
    stem = log_file.stem
    pattern = f"{stem}*.log*"
    files = sorted(
        path
        for path in parent.glob(pattern)
        if path.is_file() and (path.name == log_file.name or path.name.startswith(stem))
    )
    if worker:
        safe_worker = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in worker)
        files = [path for path in files if f"-{safe_worker}" in path.name]
    return files


def _matches(
    record: dict[str, Any],
    *,
    worker: str | None,
    level: str | None,
    request_id: str | None,
) -> bool:
    if level:
        minimum = _LEVELS.get(level.lower())
        if minimum is not None:
            record_level = _LEVELS.get(str(record.get("level", "info")).lower(), 20)
            if record_level < minimum:
                return False
    if request_id and record.get("request_id") != request_id:
        return False
    return not (worker and record.get("worker_id") not in (None, worker))


def _human_line(record: dict[str, Any]) -> str:
    timestamp = str(record.get("timestamp", ""))[:19]
    level = str(record.get("level", "info")).upper()
    event = str(record.get("event", record.get("message", "")))
    extras = []
    for key in (
        "worker_id",
        "task_id",
        "request_id",
        "status",
        "error_code",
        "duration_ms",
    ):
        if key in record and record[key] is not None:
            extras.append(f"{key}={record[key]}")
    suffix = " " + " ".join(extras) if extras else ""
    return f"{timestamp} {level:<7} {event}{suffix}"


def _read_json_lines(path: Path, max_lines: int | None) -> list[tuple[float, str, dict[str, Any]]]:
    entries: list[tuple[float, str, dict[str, Any]]] = []
    try:
        stat = path.stat()
    except OSError:
        return entries
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines() if max_lines is None else handle.readlines()[-max_lines:]
    except OSError:
        return entries
    for line in lines:
        raw = line.strip()
        if not raw:
            continue
        try:
            record = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        timestamp = str(record.get("timestamp", ""))
        entries.append((stat.st_mtime, timestamp, record))
    return entries


def collect_logs(
    log_file: Path,
    *,
    lines: int = 100,
    worker: str | None = None,
    level: str | None = None,
    request_id: str | None = None,
) -> list[dict[str, Any]]:
    files = _candidate_files(log_file, worker)
    entries: list[tuple[float, str, dict[str, Any]]] = []
    for path in files:
        entries.extend(_read_json_lines(path, max(lines * 5, 100)))
    filtered = [
        entry
        for entry in entries
        if _matches(entry[2], worker=worker, level=level, request_id=request_id)
    ]
    filtered.sort(key=lambda item: (item[1], item[0]))
    return [entry[2] for entry in filtered][-max(1, lines) :]


def render_logs(records: list[dict[str, Any]], *, json_output: bool) -> None:
    if json_output:
        for record in records:
            typer.echo(json.dumps(record, default=str))
        return
    console = Console()
    for record in records:
        level = str(record.get("level", "info")).lower()
        color = {
            "debug": "dim",
            "info": "cyan",
            "warning": "yellow",
            "error": "red",
            "critical": "bold red",
        }.get(level, "white")
        console.print(f"[{color}]{_human_line(record)}[/{color}]", highlight=False)


def follow_logs(
    log_file: Path,
    *,
    worker: str | None,
    level: str | None,
    request_id: str | None,
    json_output: bool,
    stream: TextIO | None = None,
) -> None:
    files = _candidate_files(log_file, worker)
    if not files:
        typer.echo("No matching log files yet; waiting for logs...", err=True)
    offsets: dict[Path, int] = {}
    for path in files:
        try:
            offsets[path] = path.stat().st_size
        except OSError:
            offsets[path] = 0
    console = Console(file=stream) if stream is not None else Console()
    try:
        while True:
            for path in _candidate_files(log_file, worker):
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                offset = offsets.get(path, 0)
                if size < offset:
                    offset = 0
                if size == offset:
                    offsets[path] = offset
                    continue
                try:
                    with path.open("r", encoding="utf-8", errors="replace") as handle:
                        handle.seek(offset)
                        for line in handle:
                            raw = line.strip()
                            if not raw:
                                continue
                            try:
                                record = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(record, dict) or not _matches(
                                record, worker=worker, level=level, request_id=request_id
                            ):
                                continue
                            if json_output:
                                typer.echo(json.dumps(record, default=str))
                            else:
                                console.print(_human_line(record), highlight=False)
                        offsets[path] = handle.tell()
                except OSError:
                    continue
            time.sleep(0.5)
    except KeyboardInterrupt:
        return
