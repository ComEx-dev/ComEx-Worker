# W-07 - Concurrency and Resource Control

## 1. Component identifier and name

`W-07` - Bounded concurrency, capacity and resource controls across host,
supervisor, worker processes and SQL connections.

## 2. Purpose and business objective

Keep one corporate host within approved CPU, memory, disk and SQL Server
connection budgets while allowing multiple workers/task types and multiple
worker instances per host. Prevent self-inflicted overload and retry storms,
and give the platform truthful capacity/liveness signals. [V] architecture.md,
ADR-0005 / [P] adapter caps and WM heartbeat capacity (v3 §10, brief §49, §57).

## 3. Scope and explicit non-scope

In scope: host/worker concurrency limits, SQL connection pool budgeting, task
limits, backpressure, queue fairness, per-instance limits, local control
listener, stale heartbeat thresholds, scaling, resource formulas, tests/
benchmarks. [V]/[P]

Non-scope: Conductor scheduling/retry policy; adapter poll-count/timeout caps
implementation (platform W-10); SQL Server capacity/queries; artifact storage
capacity planning beyond worker limits; OS cgroups/systemd unit details (W-12).

## 4. Responsibilities

- Enforce config invariants at load, startup and scale time. [V]
- Allocate at most `concurrency` active task slots per worker. [V]
- Budget SQL connections across workers and resources. [V]
- Apply task row/byte/time/disk limits; fail closed on resource exhaustion. [V]
- Provide backpressure from SQL fetch through bounded queues to streaming
  writers/Conductor payloads. [V]
- Expose capacity/usage locally and in heartbeat; bound fairness between task
  types. [V]/[P]
- Detect stale heartbeats and surface unhealthy workers/instances. [V]/[P]

## 5. Component architecture diagram

```mermaid
flowchart TB
  HOST[Host capacity: max_workers / max_concurrent_tasks / max_sql_connections]
  HOST -->|config validation| W1[Worker A: slots semaphore = concurrency]
  HOST -->|config validation| W2[Worker B: slots semaphore = concurrency]
  W1 -->|round-robin poll task types count=available| GW[APISIX adapter]
  W2 --> GW
  W1 --> P1[SQL pool per resource: max_connections]
  W2 --> P2[SQL pool per resource: max_connections]
  W1 --> Q1[Bounded fetch queue (size 2) → streaming writer]
  W2 --> Q2[Bounded fetch queue (size 2) → streaming writer]
  W1 --> HB[WM heartbeat: active_tasks/capacity]
  W2 --> HB
  SUP[Supervisor: local heartbeat 5s / stale 20s; control 127.0.0.1] --> W1
  SUP --> W2
```

## 6. Internal module structure

| Module | Responsibility | Status |
|---|---|---|
| `core/config.py` `SupervisorConfig`, `LimitsConfig`, `SQLPolicyConfig`, `PoolConfig` | Limits and validators | [V] |
| `supervisor/supervisor.py` | Spawn/scale/validate overrides/restart | [V] |
| `runtime/worker.py` | Slots, poll count=available, active task set | [V] |
| `tasks/sql_engine.py`, `connectors/mssql/connector.py` | Pool, fetchmany, bounded queue, limits | [V] |
| `processing/`, `storage/manager.py` | Streaming writers, byte/disk checks | [V] |
| `runtime/heartbeat.py` (new) | Report active/capacity/state | [P] |
| `supervisor/status.py` | Capacity/usage views, staleness | [V] |

## 7. External dependencies

- SQL Server / ODBC Driver 18 connection limits and pool behavior. [V] code;
  live capacity pending. [O]
- Local disk for staging/artifacts (`max_temp_bytes`, `max_artifact_bytes`,
  `min_free_disk_bytes`). [V]
- APISIX adapter poll cap (explicit cap on `count` 0..N and timeout 0..5000 ms).
  [P] brief §50.
- Worker Management heartbeat thresholds (online within 90 s, offline after).
  [P] brief §49.

## 8. Interfaces and integration contracts

### 8.1 Current limits and invariants

| Setting | Default | Bounds | Evidence |
|---|---|---|---|
| `supervisor.max_workers` | 8 | 1-64 | [V] config.py |
| `supervisor.max_concurrent_tasks` | 32 | 1-512 | [V] |
| `supervisor.max_sql_connections` | 32 | 1-256 | [V] |
| `workers[].concurrency` | 1 | 1-64 | [V] |
| `resources.*.pool.max_connections` | 4 | 1-64 | [V] |
| `resources.*.pool.acquire_timeout_seconds` | 15 | 0.1-300 | [V] |
| `limits.max_task_seconds` | 900 | 1-86400 | [V] |
| `limits.max_artifact_bytes` / `max_temp_bytes` | 5 GiB / 5 GiB | <=1 TiB | [V] |
| `limits.max_batch_rows` | 5000 | 1-500000 | [V] |
| `limits.min_free_disk_bytes` | 128 MiB | >=0 | [V] |
| `limits.idempotency_stale_seconds` | 1800 | >= max_task_seconds + 300 | [V] ADR-0003 |
| `supervisor.heartbeat_interval_seconds` / `heartbeat_stale_seconds` | 5 / 20 | stale >= 2x interval | [V] |
| `supervisor.memory_max_mb` | none | >=64 | [V] |

Enforced at config load, scale time and startup override validation: [V]
architecture.md; unit tests:

1. `len(workers) <= max_workers`.
2. Sum of effective worker concurrency `<= max_concurrent_tasks`.
3. Sum over workers/resources of per-worker pool maxima `<= max_sql_connections`.
4. Runtime scale override is persisted and revalidated on startup; if config
   lowers capacity the worker fails closed.

### 8.2 Worker slot/task admission

- Available slots = `concurrency - len(active)`. Poll uses `count=available`
  (min 0) and long-poll `timeout`. [V] `runtime/worker.py:314-422`.
- Each returned task runs in one asyncio slot; update-v2 next task continues in
  the same slot. [V]
- Guard: if more tasks return than slots, excess is logged/skipped (capacity
  guard) and task type is checked; unexpected type skipped; duplicate active
  task ID skipped. [V]
- Task types are polled round-robin per worker (one type per poll, index
  rotates). [V] `runtime/worker.py:315-328`.
- Target adapter caps: `count` 0..`WM_POLL_MAX_COUNT` (platform server env, default 10) and
  `timeout` 0..`WM_POLL_MAX_TIMEOUT_MS` (platform server env, default 5000 ms); out-of-range returns
  400 `POLL_COUNT_EXCEEDED`/`POLL_TIMEOUT_EXCEEDED` (adapter does not clamp).
  Worker MUST request `count = min(available_slots, 10)` (contract cap; not read
  from platform env) and a timeout within the cap, and handle 400/403. A worker configured with
  concurrency >10 can still reach its configured concurrency over successive
  polls of up to 10 tasks. [V] worker-runtime contract §3 / [P]

### 8.3 Fairness

- Within a worker: round-robin across configured task types; no strict per-
  workflow or per-tenant fairness. [V]
- Across workers: Conductor queue dispatch and each worker's poll cadence; the
  platform does not guarantee fair distribution; adapter may restrict by task
  type/domain. [V] existing / [P] adapter.
- Across instances: independent workers/credentials; a busy instance does not
  block another except via shared SQL Server/network/disk/CPU resources. [P]
- Long-running tasks occupy slots; per-task timeout bounds starvation. [V]

### 8.4 Backpressure chain

1. Conductor poll requests only `available` tasks; no prefetch beyond slots.
2. SQL fetch uses `fetchmany(max_batch_rows)` (default 5000) in a bounded
   connector thread executor; async queue size 2. [V]
3. Streaming writer enforces row/byte/time limits; disk/space pre-checks;
   partial files removed on failure. [V]
4. Inline outputs bounded by policy inline caps; larger outputs become
   artifacts. [V]
5. Result reporting bounded retries then outbox; outbox reporter limited batch
   (20). [V]
6. On repeated poll/transport errors, exponential backoff with jitter, circuit
   breaker (5 failures / 15 s reset). [V]

### 8.5 Local control listener

- `127.0.0.1` only, default port 8765; `/health` and `/metrics` unauthenticated
  on loopback; status/mutation routes require per-start random `X-Comex-Token`
  from a 0600 token file. [V] ADR-0005; architecture.md.
- `supervisor.memory_max_mb` optional; systemd unit uses `MemoryMax` when set. [V]
  runbook §5.
- Multiple instances need distinct control ports; conflict validation is
  needed (proposed). [P]/[O]

### 8.6 Stale heartbeat thresholds

| Heartbeat | Interval | Stale/offline | Consequence |
|---|---|---|---|
| Local supervisor | 5 s (`heartbeat_interval_seconds`) | 20 s (`heartbeat_stale_seconds`) | `UNHEALTHY`; readiness false; no restart on staleness alone (supervisor keeps monitoring process) | [V] |
| Worker Management | 30 s | 90 s (server) | One heartbeat per supervisor instance (aggregate active/capacity across its `workers[]` entries); platform marks worker offline; liveness separate from lifecycle; tasks may still run | [P] brief §49, identity unit |
| Conductor poll | long-poll <= 5 s; backoff on errors | connectivity flag in status | `DEGRADED` until poll succeeds | [V] |

### 8.7 Scaling

- `comex-worker worker scale <id> --concurrency N` persists a
  `concurrency_override`, validates host budget, restarts affected worker. [V]
- Scale does not change SQL pool maxima (`pool.max_connections`); host
  connection budget is validated from configured pools. [V] architecture.md
  known limit.
- Target `start/stop/restart/status/list --instance` per W-01; starting a new
  instance must revalidate host capacity if instances share a config/budget. [P]
- Scale up is capacity-bounded; scale down drains/restarts worker. [V]

### 8.8 Resource formulas (proposed guidance)

- Host concurrency ≤ `max_concurrent_tasks` = Σ worker concurrency.
- Host SQL connections ≤ `max_sql_connections` = Σ over workers and resources
  of `pool.max_connections` (per-worker pool maximum). Every running query or
  streaming cursor can hold a connection; size pools at least concurrency per
  SQL-backed worker, otherwise tasks wait up to `acquire_timeout_seconds`.
- Memory ≈ supervisor + workers×(base Python/PyArrow ~100-200 MiB) + bounded
  queues + per-task writer buffers; set `memory_max_mb` with OS headroom.
- Disk ≈ `max_temp_bytes` (S3 staging/temp) + artifact destination reserve;
  keep `min_free_disk_bytes` (128 MiB) free; TTL cleanup every 300 s.
- Per-instance limits follow the same formulas with its own worker count, SQL
  pools, state dir and control port; shared host OS/SQL limits still apply. [P]

## 9. Data models and state transitions (where applicable)

N/A (control values) - capacity is derived from config and live registry views;
worker control rows keep `desired_state` and `concurrency_override`; supervisor
restart state machine is in W-05. [V]

## 10. Configuration and environment variables

See 8.1. Additional existing: `workers[].poll_interval_ms` (100-60000),
`max_poll_interval_ms` (100-300000), `limits.cleanup_interval_seconds` (300),
`limits.execution_retention_days` (30), `supervisor.shutdown_timeout_seconds`
(30), `supervisor.restart_initial_seconds` / `restart_max_seconds` /
`stable_seconds` (1 / 60 / 60), `supervisor.control_port` (8765). [V]

Target: `heartbeat.interval_seconds` 30 (per supervisor instance, server-advertised), server
`offline_after_seconds` 90; adapter poll count cap default 10 and timeout cap
5000 ms (out of range 400, worker clamps count); per-instance config isolation.
[V] worker-runtime/heartbeat contracts / [P]

## 11. Authentication and authorization

- Local control listener token + loopback bind protects mutations; unauthenticated
  `/health`/`/metrics` only on loopback. [V]
- Runtime concurrency limits are not an authorization mechanism; platform
  adapter/policy controls which task types a worker may poll. [P]
- SQL connection pools use approved least-privilege credentials per resource. [V]
- Credential/identity unit: one enrolled worker identity + one API key per
  supervisor instance/service/container; local `workers[]` entries under one
  supervisor are task-execution entries sharing that instance credential and
  concurrency budget. Multiple independent identities on one host require
  multiple instances/services/containers, each with its own enrollment, state
  dir, control port, service name, credential and limits. [P] W-05/W-10.

## 12. Error handling and failure scenarios

| Scenario | Behavior |
|---|---|
| Config exceeds host budget | Config load fails closed (`E_CONFIG`), exit 2. [V] |
| Persisted override exceeds new config budget | Startup fails closed. [V] |
| SQL pool exhausted | Acquire timeout → `DatabaseConnectionError` (retryable); task fails retryable; no deadlock. [V] |
| Disk below minimum / ENOSPC | Resource limit error; partial staging cleaned. [V] |
| Query exceeds row/byte/time limits | Stop/cancel, fail or artifact per policy; classify retryable as appropriate. [V] |
| Poll returns more tasks than slots | Capacity guard skips/ignores excess. [V] |
| Poll count/timeout above adapter cap | Adapter 400 `POLL_COUNT_EXCEEDED`/`POLL_TIMEOUT_EXCEEDED`; worker clamps count to cap and validates config. [V] contract / [P] |
| Worker stale local heartbeat | Derived `UNHEALTHY`; not ready. [V] |
| WM heartbeat stale | Platform offline after 90 s; worker continues/drains per W-05. [P] |
| Too many workers/instances started | Config/supervisor validation rejects or requires stop of another; control port conflict surfaces. [P] |
| Task starvation from long task | Per-task max timeout bounds slot occupancy; polling continues for free slots. [V] |

## 13. Logging, monitoring and audit requirements

- Capacity/status views: configured workers vs max, concurrency total vs max,
  SQL pools total vs max, active tasks, per-worker heartbeats, pending updates.
  [V] `supervisor/status.py`.
- Metrics: running/healthy workers, state counts, active tasks, throughput, rows/
  bytes, pool utilization, heartbeat age, pending updates, latency quantiles,
  stage timings. [V] architecture.md.
- Warnings for capacity guard, unexpected task type, duplicate task, drain
  timeout, backpressure/limit hits, pool exhaustion, resource errors. [V]
- No metric labels with unbounded values (worker IDs from config only). [V]

## 14. Performance and resource constraints

- Synthetic benchmarks (not SQL Server claims): 100k rows Parquet zstd in
  512 ms (~195k rows/s), 1M in 5.1 s, RSS delta ~4.2 MiB; 1M JSONL/gzip in
  10.6 s; 4 concurrent 1k queries 36.8 ms total. [V] `docs/operations/benchmarks.md`.
- Local Linux host 8 CPUs / 15.8 GiB; real SQL performance and capacity tuning
  pending approved corporate benchmark. [V]/[O]
- Concurrency defaults conservative; increase only after measuring SQL Server
  and network; adapter/gateway caps may lower effective counts. [P]

## 15. Security considerations

- Resource limits are a DoS control for malicious/oversized task inputs (bytes,
  rows, time, disk, connections). [V] threat model.
- No arbitrary SQL/agent queries; SQL policy and DB grants remain boundary. [V]
- Control listener loopback-only, token-authenticated, no CORS; trust_env=False
  so proxy env cannot redirect local control calls. [V] threat model.
- Per-instance credential isolation limits blast radius. [P]
- Thread/queue bounds prevent unbounded memory; temp files cleaned. [V]

## 16. Testing and acceptance criteria

Current: `tests/unit/test_config.py` (host invariants/bounds), `tests/integration/
test_runtime.py` (slots/concurrency), `tests/integration/test_supervisor_guards.py`
(scale/limits), `tests/unit/test_supervisor_service.py`, `tests/performance/
test_benchmark.py`; acceptance matrix items 6, 10. [V]

Target tests: [P]

1. Adapter poll count/timeout caps: worker requests `min(available, 10)` and
   timeout within 0..5000; 400 `POLL_COUNT_EXCEEDED`/`POLL_TIMEOUT_EXCEEDED`
   and 403 handled.
2. Heartbeat capacity/active_tasks are per-instance aggregates across its
   `workers[]` entries, active_tasks <= capacity under concurrent tasks; two
   instances do not exceed per-instance limits.
3. Local control port conflict prevents second instance start with clear error.
4. Load test with multiple workers/task types shows bounded queue/pool and no
   unbounded memory; backpressure under slow SQL/writer.
5. Real SQL Server capacity benchmark (pending approval): latency, connections,
   throughput and timeout behavior. [O]

## 17. Architecture decisions and alternatives

- Fixed process isolation per worker (ADR-0005) with config-time host budget
  rather than a central cross-process semaphore; simpler, no new service. [V]
  Known limit: no central runtime SQL connection semaphore beyond allocation. [V]
- Poll only as many tasks as free slots (no prefetch) to bound work-in-progress.
  [V]
- Backpressure via bounded queues/streaming limits instead of buffering full
  result sets; alternatives (celery/redis) rejected in ADR-0003. [V]
- Local heartbeat and WM heartbeat kept separate due to different readers/
  thresholds. [P]
- Scale requires worker restart to apply new concurrency; simpler than dynamic
  slot resizing. [V]

## 18. Open questions and technical blockers

1. Worker concurrency vs adapter `WM_POLL_MAX_COUNT` default 10: resolved target
   requirement is worker requests `count = min(available_slots, 10)` (clamps;
   contract rejects excess count with 400 rather than clamping). Operational
   guidance for concurrency >10 (multiple successive polls) remains tuning. [V] contract / [P] clamp / [O] tuning
2. Heartbeat `capacity` is defined as configured concurrency capacity and
   `active_tasks <= capacity`; confirm reporting when draining/starting. [V]
   contract / [O]
3. Multiple instances sharing one host: resolved identity unit means one
   supervisor instance per enrolled identity; separate configs are validated
   per instance, and host-level over-subscription remains an operator/guard
   question (no cross-instance semaphore). [P] / [O]
4. Whether a central cross-process SQL connection limit is needed; current
   allocation-only enforcement documented as limit. [O]
5. Pool sizing guidance for query vs extract workloads; per-task connection
   hold time during streaming. [O]
6. `memory_max_mb` hard enforcement across platforms and behavior under OOM.
   [O]
7. Control port allocation/defaults for multi-instance; Windows service names
   and ports. [O]
8. Adapter `outputData` cap 64 KiB (65536 bytes) vs worker SQL policy
   `inline_max_bytes`: worker migrated the default from 1 MiB to 32 KiB,
   rejects policy caps above 61440 bytes, and rejects serialized task outputs
   above 65536 bytes with `E_RESOURCE_LIMIT` before reporting; larger results
   route to extract/artifact. Live platform enforcement remains [O] until the
   adapter is available. [V] worker code + contract / [O] live validation.
9. Fairness expectations across task types/workflows on one worker or host. [O]

## 19. Dependencies on other architecture documents

- W-00 [architecture.md](architecture.md) (host limits, supervisor, registry).
- [05-worker-runtime.md](05-worker-runtime.md) - slots/heartbeat lifecycle.
- [06-task-execution.md](06-task-execution.md) - task admission/outbox.
- [08-sql-server-integration.md](08-sql-server-integration.md) - pools/limits.
- [09-large-data-processing.md](09-large-data-processing.md),
  [10-multi-instance-management.md](10-multi-instance-management.md).
- [11-windows-service.md](11-windows-service.md), [12-linux-systemd.md](12-linux-systemd.md), [13-docker-runtime.md](13-docker-runtime.md), [14-zscaler-compatibility.md](14-zscaler-compatibility.md)
- Platform `ComEx-Conductor/docs/architecture/10-runtime-authorization.md`,
  `ComEx-Conductor/docs/architecture/12-worker-heartbeat-monitoring.md`,
  brief §57 timeout/caps summary.
- Existing [../operations/benchmarks.md](../operations/benchmarks.md),
  [../operations/runbook.md](../operations/runbook.md).

## 20. Component owner and implementation boundary

Owner: Worker Runtime / SQL Server Integration Agent. Boundary: config
validators, supervisor scale/validation, worker slot logic, pool/streaming
limits, heartbeat fields. No gateway/adapter cap implementation; cap values are
agreed with ComEx-Conductor and then enforced client-side. [P]
