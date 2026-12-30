from __future__ import annotations

import random

from comex_worker.core.resilience import backoff_seconds


def test_backoff_is_bounded_for_huge_attempt() -> None:
    rng = random.Random(0)
    for attempt in (1023, 1024, 10_000, 1_000_000):
        delay = backoff_seconds(attempt, initial=1.0, maximum=60.0, jitter=0.2, rng=rng)
        assert 0.0 <= delay <= 72.0
