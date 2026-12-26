# Benchmarks

## Current local evidence

Artifact: [benchmark-results-latest.json](benchmark-results-latest.json)

Environment: Python 3.12.14 (`uv` managed), 8 logical CPUs, 15.8 GiB RAM,
local NVMe, Linux. The engine used its **synthetic development connector**
(generated typed rows, no SQL Server/ODBC/network); timings mostly measure the
streaming/artifact pipeline and synthetic fetch loop, not database execution.

_Historical note: the inline `small-query`/`concurrent-queries` results below
predate the 64 KiB inline output cap and used 1,000 rows; those profiles now
run 100 rows (with policy `inline_max_bytes` 32 KiB, max 61440 bytes)._

| Profile | Rows | Wall | Rows/s | RSS delta | Peak RSS | Output bytes | Format |
|---|---:|---:|---:|---:|---:|---:|---|
| `small-query` | 1,000 | 11.2 ms | 91,415 | +0.78 MiB | 84.1 MiB | 53,784 | inline JSON |
| `concurrent-queries` (4) | 4,000 | 36.8 ms | 109,066 | +1.02 MiB | 85.2 MiB | 215,136 | inline JSON |
| `extract-100k` | 100,000 | 1,050 ms | 95,229 | +3.50 MiB | 88.7 MiB | 1,105,749 | JSONL gzip |
| `extract-1m` | 1,000,000 | 10,622 ms | 94,145 | +1.88 MiB | 90.6 MiB | 10,997,509 | JSONL gzip |
| `parquet-100k` | 100,000 | 512 ms | 195,280 | +8.40 MiB | 97.1 MiB | 1,224,072 | Parquet zstd |
| `parquet-1m` | 1,000,000 | 5,099 ms | 196,120 | +4.17 MiB | 100.1 MiB | 12,541,621 | Parquet zstd |

Observations: RSS delta stays under 9 MiB and does not scale from 100k to 1M
rows, confirming bounded batch streaming. JSONL/gzip is CPU-bound on Python
serialization; Parquet is faster and more compact. The 100k Parquet case is
covered by the default test suite; 1M evidence above was run explicitly.

## How to reproduce

```bash
uv run comex-worker benchmark --profile all
uv run comex-worker --json benchmark --profile all --output /tmp/benchmarks.json
# Focused:
uv run comex-worker benchmark --profile parquet-1m --rows 1000000 --batch-rows 5000
```

Or call `python -m comex_worker.benchmarks`.
Keep `docs/operations/benchmark-results-latest.json` updated with hardware and
command context when making material performance changes.

## Required performance dimensions

| Dimension | Evidence status |
|---|---|
| Small queries | Synthetic 1k inline collected; 11 ms |
| Concurrent queries | 4 concurrent 1k inline collected; 37 ms |
| 100,000-row extraction | Synthetic JSONL gzip and Parquet measured |
| 1,000,000-row extraction | Synthetic JSONL gzip and Parquet measured |
| Large Parquet exports | Synthetic Parquet measured; staging/commit included |
| Multiple worker instances | E2E test verifies two isolated worker processes, distinct PIDs, shared task type consumption; not a throughput benchmark |
| Recovery after network/process interruption | E2E crash restart and runtime auth-degrade-recover/outbox tests; not a performance benchmark |
| Real SQL Server query/fetch/upload | **Pending approved corporate SQL Server/ODBC access** |

## Performance expectations and caveats

- The runtime enforces bounded batches, bounded writer queues, row/byte/time
  limits, connection pools, concurrency, max temp disk checks and cleanup.
- Real SQL Server latency, network throughput, ODBC driver buffering, TLS
  inspection and Zscaler proxy overhead can dominate; do not extrapolate the
  synthetic rows/s above to production SQL workloads.
- p50/p95/p99 lifecycle quantiles are exposed in `/metrics` only when sample
  minimums are met. Production dashboards should collect at least 100 samples
  for p99 and use the execution timings (`queue_wait`, `poll`, `validation`,
  `db_connect`, `sql_execute`, `fetch`, `artifact_write`, `artifact_upload`,
  `report`, `e2e`).
- Planned SQL benchmark profiles (pending access): `comex.sql.query` inline,
  concurrent queries with bounded pool, 100k/1M-row SQL extraction, Parquet
  export, multiple workers and recovery after network interruption. Use a
  non-production approved test database and non-destructive read-only queries;
  record hardware, SQL Server version, row width, ODBC driver, network path and
  batch size.
