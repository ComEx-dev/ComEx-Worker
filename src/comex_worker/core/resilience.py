from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from typing import NoReturn

from comex_worker.core.errors import NetworkError


def backoff_seconds(
    attempt: int,
    *,
    initial: float = 1.0,
    maximum: float = 30.0,
    jitter: float = 0.25,
    rng: random.Random | None = None,
) -> float:
    """Exponential backoff with bounded jitter. attempt is zero-based."""
    # Cap the exponent before float math: 2 ** ~1024 overflows to inf and
    # initial * inf raises OverflowError, killing the caller's retry loop.
    exponent = min(max(0, attempt), 64)
    base = min(maximum, initial * (2**exponent))
    random_source = rng or random.SystemRandom()
    return max(0.0, base * (1.0 + random_source.uniform(-jitter, jitter)))


@dataclass(slots=True)
class CircuitBreaker:
    """Small in-process breaker for outbound Conductor calls."""

    failure_threshold: int = 5
    reset_seconds: float = 15.0
    _failures: int = 0
    _opened_at: float | None = None
    _clock: float = 0.0

    def now(self) -> float:
        return time.monotonic()

    def is_open(self) -> bool:
        if self._opened_at is None:
            return False
        if self.now() - self._opened_at >= self.reset_seconds:
            self._opened_at = None
            self._failures = 0
            return False
        return True

    def record_success(self) -> None:
        self._failures = 0
        self._opened_at = None

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.failure_threshold:
            self._opened_at = self.now()

    def check(self) -> None:
        if self.is_open():
            raise NetworkError("Conductor circuit is open after repeated failures", retryable=True)

    def __post_init__(self) -> None:
        self._clock = self.now()


async def sleep_backoff(
    attempt: int,
    *,
    initial: float = 1.0,
    maximum: float = 30.0,
    jitter: float = 0.25,
) -> None:
    await asyncio.sleep(backoff_seconds(attempt, initial=initial, maximum=maximum, jitter=jitter))


def unreachable(value: NoReturn) -> NoReturn:  # pragma: no cover - typing helper
    raise AssertionError(f"unreachable: {value!r}")
