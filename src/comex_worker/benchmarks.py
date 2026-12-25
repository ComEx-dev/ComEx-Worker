from __future__ import annotations

import asyncio
import json
import shutil
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import psutil
import yaml

from comex_worker.core.config import (
    AppConfig,
    SyntheticColumn,
    SyntheticConfig,
    load_config,
)
from comex_worker.core.constants import TASK_SQL_EXTRACT, TASK_SQL_QUERY
from comex_worker.core.errors import ComexError
from comex_worker.core.scaffold import dev_config
from comex_worker.observability.logging import configure_logging
from comex_worker.registry.store import Registry
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.templates import load_templates
from comex_worker.storage.manager import StorageManager
from comex_worker.tasks.executor import TaskExecutor


class _PeakRssSampler:
    def __init__(self, interval: float = 0.02) -> None:
        self._process = psutil.Process()
        self._interval = interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.peak_bytes = 0
        self.baseline_bytes = self._process.memory_info().rss

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                rss = self._process.memory_info().rss
            except psutil.Error:
                break
            self.peak_bytes = max(self.peak_bytes, rss)
            self._stop.wait(self._interval)

    def stop(self) -> int:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        try:
            self.peak_bytes = max(self.peak_bytes, self._process.memory_info().rss)
        except psutil.Error:
            pass
        return self.peak_bytes


PROFILES: dict[str, dict[str, Any]] = {
    "small-query": {
        "mode": "query",
        "rows": 1000,
        "format": "json",
        "compression": None,
        "concurrency": 1,
        "description": "Single bounded inline query (1,000 synthetic rows)",
    },
    "concurrent-queries": {
        "mode": "concurrent",
        "rows": 1000,
        "format": "json",
        "compression": None,
        "concurrency": 4,
        "tasks": 4,
        "description": "Four concurrent bounded queries against one resource",
    },
    "extract-100k": {
        "mode": "extract",
        "rows": 100_000,
        "format": "jsonl",
        "compression": "gzip",
        "concurrency": 1,
        "description": "Streaming 100,000-row JSONL/gzip extraction",
    },
    "extract-1m": {
        "mode": "extract",
        "rows": 1_000_000,
        "format": "jsonl",
        "compression": "gzip",
        "concurrency": 1,
        "description": "Streaming 1,000,000-row JSONL/gzip extraction",
    },
    "parquet-100k": {
        "mode": "extract",
        "rows": 100_000,
        "format": "parquet",
        "compression": "zstd",
        "concurrency": 1,
        "description": "Streaming 100,000-row Parquet/zstd extraction",
    },
    "parquet-1m": {
        "mode": "extract",
        "rows": 1_000_000,
        "format": "parquet",
        "compression": "zstd",
        "concurrency": 1,
        "description": "Streaming 1,000,000-row Parquet/zstd extraction",
    },
}

ALL_PROFILES = tuple(PROFILES)


def _benchmark_config(root: Path, *, rows: int, concurrency: int) -> tuple[Path, AppConfig]:
    config = dev_config(root)
    root / "state"
    config["host"]["environment"] = "development"
    config["supervisor"]["heartbeat_interval_seconds"] = 1.0
    config["supervisor"]["heartbeat_stale_seconds"] = 5.0
    config["limits"]["max_batch_rows"] = 50_000
    config["limits"]["max_artifact_bytes"] = 2 * 1024**3
    config["limits"]["max_task_seconds"] = 900
    config["limits"]["min_free_disk_bytes"] = 64 * 1024**2
    config["resources"] = {
        "demo-sales": {
            "type": "synthetic",
            "synthetic": {
                "rows": rows,
                "start_id": 1,
                "columns": [
                    {"name": "sale_id", "type": "int64"},
                    {"name": "territory", "type": "string"},
                    {"name": "amount", "type": "decimal", "precision": 12, "scale": 2},
                    {"name": "sold_at", "type": "timestamp"},
                ],
            },
        }
    }
    config["sql_policies"] = {
        "bench-read": {
            "resource_id": "demo-sales",
            "allowed_schemas": ["dbo"],
            "allowed_tables": ["dbo.demo_sales"],
            "allowed_templates": ["bench_extract"],
            "allow_restricted_sql": False,
            "allow_procedures": False,
            "max_rows": 2_000_000,
            "max_bytes": 2 * 1024**3,
            "timeout_seconds": 900,
            "max_batch_rows": 50_000,
            "inline_max_rows": 1000,
            "inline_max_bytes": 8 * 1024**2,
        }
    }
    config["workers"] = [
        {
            "id": "bench-worker-1",
            "name": "Benchmark Worker",
            "task_types": ["comex.sql.query", "comex.sql.extract"],
            "concurrency": concurrency,
            "poll_interval_ms": 500,
            "max_poll_interval_ms": 10_000,
            "resources": ["demo-sales"],
            "policies": {"demo-sales": "bench-read"},
        }
    ]
    config["storage"]["destinations"][0]["root"] = str((root / "artifacts").resolve())
    config["storage"]["destinations"][0]["allowed_formats"] = ["jsonl", "csv", "parquet"]
    queries_dir = root / "queries"
    queries_dir.mkdir(parents=True, exist_ok=True)
    template = {
        "id": "bench_extract",
        "version": 1,
        "title": "Benchmark extraction",
        "resource_id": "demo-sales",
        "policy_id": "bench-read",
        "sql": (
            "SELECT sale_id, territory, amount, sold_at\nFROM dbo.demo_sales\nORDER BY sale_id\n"
        ),
        "parameters": [],
        "limits": {
            "max_rows": max(rows, 1000),
            "max_bytes": 2 * 1024**3,
            "timeout_seconds": 900,
        },
    }
    (queries_dir / "bench_extract.yaml").write_text(
        yaml.safe_dump(template, sort_keys=False), encoding="utf-8"
    )
    config_path = root / "comex-worker.yaml"
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return config_path, load_config(config_path)


async def _run_once(
    executor: TaskExecutor,
    profile: dict[str, Any],
    *,
    rows: int,
    batch_rows: int,
) -> dict[str, Any]:
    mode = profile["mode"]
    started = time.perf_counter()
    max_rows = min(rows, 2_000_000)
    tasks = int(profile.get("tasks", 1)) if mode == "concurrent" else 1
    results: list[Any] = []
    base_payload: dict[str, Any] = {
        "resource_id": "demo-sales",
        "template_id": "bench_extract",
        "parameters": {},
        "limits": {
            "max_rows": max_rows,
            "timeout_seconds": 900,
            "batch_rows": batch_rows,
            "max_bytes": 2 * 1024**3,
        },
    }
    if mode == "extract":
        base_payload.update(
            {
                "output_format": profile["format"],
                "compression": profile["compression"],
                "destination_id": "local-artifacts",
                "expires_in_seconds": 3600,
            }
        )
        task_type = TASK_SQL_EXTRACT
    else:
        duplicate = dict(base_payload)
        duplicate.update(
            {
                "output_format": "json",
                "limits": {**base_payload["limits"], "max_rows": min(rows, 1000)},
            }
        )
        base_payload = duplicate
        task_type = TASK_SQL_QUERY
    if tasks == 1:
        token = uuid.uuid4().hex[:16]
        payload = {
            **base_payload,
            "request_id": f"bench-{token}",
            "idempotency_key": f"bench-{token}",
        }
        results.append(
            await executor.execute(
                task_type,
                payload,
                task_id=f"bench-task-{token}",
                workflow_id=f"bench-workflow-{token}",
                correlation_id=f"bench-corr-{token}",
                idempotency_key=f"bench-{token}",
            )
        )
    else:

        async def run_task(index: int) -> Any:
            token = f"{uuid.uuid4().hex[:12]}-{index}"
            payload = {
                **base_payload,
                "request_id": f"bench-{token}",
                "idempotency_key": f"bench-{token}",
            }
            return await executor.execute(
                task_type,
                payload,
                task_id=f"bench-task-{token}",
                workflow_id=f"bench-workflow-{token}",
                correlation_id=f"bench-corr-{token}",
                idempotency_key=f"bench-{token}",
            )

        results = list(await asyncio.gather(*(run_task(i) for i in range(tasks))))
    duration_ms = (time.perf_counter() - started) * 1000.0
    row_total = sum(outcome.rows for outcome in results)
    byte_total = sum(outcome.bytes for outcome in results)
    return {
        "tasks": tasks,
        "rows_processed": row_total,
        "bytes_processed": byte_total,
        "duration_ms": round(duration_ms, 3),
        "rows_per_second": round(row_total / (duration_ms / 1000.0), 2) if duration_ms > 0 else 0.0,
        "task_durations_ms": [outcome.timings.get("total_ms", 0.0) for outcome in results],
        "task_timings": [outcome.timings for outcome in results],
        "artifact_ids": [outcome.artifact_id for outcome in results if outcome.artifact_id],
    }


async def _run_profile_async(
    profile_name: str,
    profile: dict[str, Any],
    *,
    rows_override: int | None,
    batch_rows: int,
    work_dir: Path | None,
) -> dict[str, Any]:
    rows = rows_override if rows_override is not None else int(profile["rows"])
    temporary = None
    if work_dir is None:
        temporary = tempfile.TemporaryDirectory(prefix="comex-bench-")
        root = Path(temporary.name)
    else:
        root = work_dir / profile_name
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True, exist_ok=True)
    try:
        _, config = _benchmark_config(
            root, rows=rows, concurrency=int(profile.get("concurrency", 1))
        )
        templates = load_templates(config.host.queries_dir or root / "queries", config.sql_policies)
        registry = Registry(config.host.state_dir / "registry.sqlite3")
        storage = StorageManager(config, SecretResolver())
        synthetic = SyntheticConfig(
            rows=rows,
            start_id=1,
            columns=[
                SyntheticColumn(name="sale_id", type="int64"),
                SyntheticColumn(name="territory", type="string"),
                SyntheticColumn(name="amount", type="decimal", precision=12, scale=2),
                SyntheticColumn(name="sold_at", type="timestamp"),
            ],
        )
        from comex_worker.connectors.synthetic import SyntheticConnector

        connector = SyntheticConnector("demo-sales", synthetic)
        executor = TaskExecutor(
            config,
            config.workers[0],
            config.host.id or "bench-host",
            registry,
            templates,
            storage,
            secrets=SecretResolver(),
            connectors={"demo-sales": connector},
        )
        sampler = _PeakRssSampler()
        sampler.start()
        started = time.perf_counter()
        try:
            result = await _run_once(executor, profile, rows=rows, batch_rows=batch_rows)
        finally:
            peak_rss = sampler.stop()
            wall_ms = (time.perf_counter() - started) * 1000.0
            await executor.aclose()
        return {
            "profile": profile_name,
            "description": profile["description"],
            "rows_requested": rows,
            "format": profile["format"],
            "compression": profile["compression"],
            "batch_rows": batch_rows,
            "concurrency": int(profile.get("concurrency", 1)),
            "wall_ms": round(wall_ms, 3),
            "peak_rss_mb": round(peak_rss / (1024 * 1024), 2),
            "rss_delta_mb": round((peak_rss - sampler.baseline_bytes) / (1024 * 1024), 2),
            **result,
        }
    finally:
        if temporary is not None:
            temporary.cleanup()


def run_benchmark(
    profiles: list[str] | None = None,
    *,
    rows_override: int | None = None,
    batch_rows: int = 5000,
    work_dir: Path | None = None,
) -> dict[str, Any]:
    selected = profiles or ["small-query"]
    results: list[dict[str, Any]] = []
    for name in selected:
        if name not in PROFILES:
            raise ComexError(f"Unknown benchmark profile {name!r}")
        if batch_rows < 1 or batch_rows > 50_000:
            raise ComexError("batch_rows must be between 1 and 50000")
        results.append(
            asyncio.run(
                _run_profile_async(
                    name,
                    PROFILES[name],
                    rows_override=rows_override,
                    batch_rows=batch_rows,
                    work_dir=work_dir,
                )
            )
        )
    return {
        "profiles": results,
        "python": __import__("platform").python_version(),
        "cpu_count": psutil.cpu_count(),
        "total_memory_mb": round(psutil.virtual_memory().total / (1024 * 1024), 1),
    }


def main() -> int:
    import argparse

    configure_logging(level="WARNING")
    parser = argparse.ArgumentParser(description="ComEx-Worker local synthetic benchmarks")
    parser.add_argument(
        "--profile",
        action="append",
        choices=list(ALL_PROFILES),
        help="Benchmark profile (repeatable); default small-query",
    )
    parser.add_argument("--rows", type=int, default=None)
    parser.add_argument("--batch-rows", type=int, default=5000)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--work-dir", type=Path, default=None)
    args = parser.parse_args()
    result = run_benchmark(
        args.profile,
        rows_override=args.rows,
        batch_rows=args.batch_rows,
        work_dir=args.work_dir,
    )
    output = json.dumps(result, indent=2, default=str)
    print(output)
    if args.output is not None:
        args.output.write_text(output + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
