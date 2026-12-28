from __future__ import annotations

import os
import sys
from collections.abc import Callable, Sequence

from rich.console import Console, Group
from rich.live import Live
from rich.text import Text

from comex_worker.core.errors import RequestValidationError


def _read_key_windows() -> str:
    import msvcrt

    char = msvcrt.getwch()  # type: ignore[attr-defined]
    if char in ("\x00", "\xe0"):
        code = msvcrt.getwch()  # type: ignore[attr-defined]
        if code == "H":
            return "up"
        if code == "P":
            return "down"
        return "other"
    if char == " ":
        return "space"
    if char == "\x03":
        raise KeyboardInterrupt
    if char in ("\r", "\n"):
        return "enter"
    return "other"


def _read_key_posix() -> str:
    import termios
    import tty

    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    tty.setraw(fd)
    try:
        while True:
            char = os.read(fd, 1)
            if not char:
                return "enter"
            if char == b"\x1b":
                second = os.read(fd, 1)
                if second in (b"[", b"O"):
                    code = os.read(fd, 1)
                    if code == b"A":
                        return "up"
                    if code == b"B":
                        return "down"
                return "other"
            if char == b" ":
                return "space"
            if char == b"\x03":
                raise KeyboardInterrupt
            if char in (b"\r", b"\n"):
                return "enter"
            return "other"
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def _render(
    title: str, options: Sequence[str], cursor: int, selected: set[str], message: str
) -> Group:
    lines = [
        Text(title, style="bold"),
        Text("Use Up/Down to move, Space to select, Enter to confirm.", style="dim"),
    ]
    for index, option in enumerate(options):
        active = index == cursor
        mark = "x" if option in selected else " "
        lines.append(
            Text(f"{' >' if active else '  '} [{mark}] {option}", style="reverse" if active else "")
        )
    if message:
        lines.append(Text(message, style="yellow"))
    return Group(*lines)


def select_many(
    options: Sequence[str],
    *,
    title: str = "Select workers",
    key_reader: Callable[[], str] | None = None,
) -> list[str]:
    choices = list(options)
    if not choices:
        raise RequestValidationError("No workers are available to select")
    if key_reader is None:
        if not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise RequestValidationError(
                "No interactive terminal is available; pass --worker WORKER_NAME"
            )
        key_reader = _read_key_windows if os.name == "nt" else _read_key_posix

    selected: set[str] = set()
    cursor = 0
    message = ""
    console = Console()
    with Live(
        _render(title, choices, cursor, selected, message),
        console=console,
        auto_refresh=False,
        transient=True,
    ) as live:
        while True:
            key = key_reader()
            if key == "up":
                cursor = (cursor - 1) % len(choices)
            elif key == "down":
                cursor = (cursor + 1) % len(choices)
            elif key == "space":
                choice = choices[cursor]
                if choice in selected:
                    selected.remove(choice)
                else:
                    selected.add(choice)
                message = ""
            elif key == "enter":
                if not selected:
                    message = "Select at least one worker with Space."
                else:
                    return [choice for choice in choices if choice in selected]
            live.update(_render(title, choices, cursor, selected, message), refresh=True)
