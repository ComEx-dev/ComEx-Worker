from __future__ import annotations

from pathlib import Path

import pytest

from comex_worker.benchmarks import run_benchmark


@pytest.mark.performance
def test_parquet_100k_streams_with_bounded_rss(tmp_path: Path) -> None:
    result = run_benchmark(["parquet-100k"], work_dir=tmp_path)
    profile = result["profiles"][0]
    assert profile["rows_requested"] == 100_000
    assert profile["rows_processed"] == 100_000
    assert profile["format"] == "parquet"
    assert profile["artifact_ids"]
    assert profile["rows_per_second"] > 0
    # Bounded batch processing must not scale resident memory with dataset size.
    assert profile["rss_delta_mb"] < 200.0
    assert profile["wall_ms"] < 60_000
