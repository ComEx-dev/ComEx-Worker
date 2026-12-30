# ComEx-Worker Architecture

## Purpose and scope

ComEx-Worker is a security and execution boundary between Conductor OSS and
corporate resources that must not be exposed directly to the orchestration VPS.
Initial production resource: Microsoft SQL Server. The design separates:

1. **Orchestration** — Conductor owns workflow and task state, queues, retries,
   timeouts and workflow outputs.
2. **Host lifecycle** — one supervisor per host owns process isolation,
   capacity, locking, restart/drain and the local registry.
3. **Task runtime** — worker processes poll Conductor, validate requests,
   enforce SQL/data policy, stream results and report outcomes.

No gRPC, WebSocket, VPN, inbound public port or additional distributed queue is
required. The supervisor's management listener binds `127.0.0.1` only.

## Component view

```mermaid
flowchart TB
  subgraph Control["Approved orchestration edge"]
    C["Conductor OSS 3.34.12"] -->|HTTPS/1.1 poll/update| T["Traefik → Nginx worker-edge<br/>Basic auth, allowed routes"]
    A["Admin / Dagster / agent gateway"] -->|workflow start/status| C
  end
  subgraph Host["Approved corporate host"]
    T <-->|outbound HTTPS/1.1| P
    subgraph Sup["Supervisor process"]
      P["Poll loop / REST client"]
      S["Supervisor: subprocess lifecycle,\nlock, restart, control"]
      R[("SQLite registry\nhost/worker/executions\nidempotency/outbox/artifacts")]
      S --- R
      CTRL["Loopback control listener\n127.0.0.1 + token"]
      CTRL --- S
    end
    subgraph Workers["Worker processes (isolated)"]
      W1["Worker 1\nbounded concurrency\nSQL pool"]
      W2["Worker 2\nbounded concurrency\nSQL pool"]
    end
    S -->|spawn, stdin control, backoff| W1
    S -->|spawn, stdin control, backoff| W2
    W1 --- R
    W2 --- R
    W1 -->|ODBC 18 TLS| SQL[("SQL Server\nread-only grants")]
    W2 -->|ODBC 18 TLS| SQL
    W1 -->|staging/commit| ART[("Local or approved S3\nartifact destination")]
    W2 -->|staging/commit| ART
  end
  CLI["comex-worker CLI / systemd / Windows SCM / Docker"] --> CTRL
```

Conductor stays the queue and state machine. The local registry records
execution metadata, idempotency keys, artifact manifests and pending result
updates. A local record never dispatches tasks to another worker.

## Internal components

| Component | Module | Responsibilities |
|---|---|---|
| Config | `core/config.py` | Pydantic schema, cross-field/capacity checks, env expansion, secret references |
| Errors | `core/errors.py` | Taxonomy, safe payload, stable CLI exit codes |
| Secrets/TLS | `security/secrets.py`, `security/tls.py` | `env/file/systemd/dpapi` references; verified TLS context |
| SQL policy | `security/sql_policy.py` | T-SQL AST parsing, fail-closed allowlists |
| Templates | `security/templates.py` | Versioned SQL templates, typed parameters, watermark/keyset metadata, placeholder-safe rendering |
| Connectors | `connectors/base.py`, `connectors/mssql/` | Async streaming interface, bounded thread pool, pools, error mapping, fixed probe |
| SQL engine | `tasks/sql_engine.py` | Plan resolution, effective limits, keyset paging, inline collection, artifact streaming, destination authorization |
| Artifacts | `processing/` | Streaming JSONL/CSV/Parquet writers/readers, type preservation, hashing, manifest |
| Storage | `storage/manager.py` | Staging, local atomic commit, S3 upload, deletion, stale staging cleanup, destination checks |
| Transform | `tasks/transform.py` | Typed streaming filter/select/rename/limit and local artifact export |
| Plugin runtime | `plugins/runner.py`, `plugins/runtime.py`, `plugin_api.py` | Plugin task loading, dispatch and documented runtime services |
| Worker | `runtime/worker.py` | Poll loop, concurrency, heartbeat, idempotency, outbox, cancellation, drain |
| Supervisor | `supervisor/` | Host identity, singleton lock, subprocess control, restart backoff, control/status, launcher |
| Registry | `registry/store.py` | SQLite/WAL metadata, idempotency, artifacts, pending updates, execution timings |
| Conductor | `conductor/client.py` | Async HTTP/1.1 transport, route/state validation, retries, circuit breaker, count=0 probes |
| Observability | `observability/` | JSON redacted logging, Prometheus metrics, doctor diagnostics, tracing |
| Services | `services/` | Windows pywin32 SCM service, Linux systemd unit rendering/install/status |
| CLI | `cli/` | Typer commands, JSON envelope, logs tailing, service management |

## Conductor 3.34.12 contract validation

Validated by inspecting the `conductor-oss/conductor` tag `v3.34.12` source
(`TaskResource.java`, `TaskServiceImpl.java`, `ExecutionService.java`,
`PostgresQueueDAO.java`, `TaskResult.java`, `Task.java`) and pinned
`conductor-python==2.1.0`:

- Allowed worker gateway routes: `GET /api/tasks/poll/batch/{tasktype}`,
  `POST /api/tasks/update-v2`, `POST /api/tasks`.
- `ExecutionService.poll` throws if long-poll timeout > 5000 ms. Config
  validates `0 <= poll_timeout_ms <= 5000` and read timeout exceeds it.
- `PostgresQueueDAO.pollMessages` returns immediately for `count <= 0`.
  Therefore an authenticated `GET ...?count=0&timeout=0` checks gateway
  credentials without claiming tasks. `doctor` uses this; no manual
  authenticated poll is required.
- `TaskResource.updateTaskV2`: after updating the task, returns `204` unless
  the updated task is terminal; if terminal it polls and may return a next
  `Task`. The HTTP client therefore returns that next task to the same worker
  slot for processing. A `404/405` on v2 falls back to `POST /api/tasks` (v1).
- `TaskResult` requires non-empty `workflowInstanceId`, `taskId`, and accepts
  statuses `IN_PROGRESS`, `FAILED`, `FAILED_WITH_TERMINAL_ERROR`, `COMPLETED`,
  `CANCELED`; it includes `workerId`, `outputData`,
  `reasonForIncompletion`, `callbackAfterSeconds`, `extendLease`,
  `supportsCancellation`.
- No worker registration, heartbeat or progress API exists on this gateway.
  ComEx-Worker implements those locally.
- `update-v2` is not used for outbox retries (`claim_next=False`) so a retry
  cannot claim a task the worker is not ready to execute; the v1 route is used.

SDK compatibility: `conductor-python 2.1.0` is pinned as a dev dependency and
checked by `tests/unit/test_conductor_contract.py`; the runtime deliberately
uses an async HTTPX transport (see ADR-0001).

## Worker runtime flow

1. **Register**: worker writes `STARTING` row with PID, version, task types and
   effective concurrency. Heartbeat loop begins.
2. **Poll**: poll loop computes available slots (`concurrency - active`), polls
   one configured task type round-robin with `count=available` and the
   configured long-poll timeout. Empty polls and errors back off exponentially
   with jitter; transport errors mark the worker `DEGRADED` without exiting.
3. **Claim/slot**: up to `concurrency` tasks run in an asyncio task slot. A task
   returned by `update-v2` continues in the same slot.
4. **Idempotency reserve**: key is `idempotency_key` (or `request_id` / task id
   fallback); payload hash detects conflicting reuse. Completed keys return the
   cached output without SQL execution. In-progress duplicates return a
   retryable conflict; stale reservations can be taken over.
5. **Validate**: Pydantic input model, resource/policy binding, template or SQL
   policy/plan, destination authorization and effective limits (all caps are
   minimums of policy, template, request and host limits).
6. **Execute**: SQL stream or artifact transform. Blocking ODBC writes happen in
   a bounded connector executor; the producer uses a bounded async queue for
   backpressure. SQL cursor timeout is set; cancellation calls `cursor.cancel()`
   where supported and closes the stream.
7. **Persist output**:
   - Inline: JSON rows accumulated only under inline row/byte caps.
   - Artifact: staged file written by a streaming writer under row/byte/time
     limits; closed; SHA-256 computed; manifest built; storage committed
     atomically (local rename or S3 upload); artifact metadata registered.
8. **Complete idempotency** before reporting. If the worker crashes after
   completion, redelivery returns the cached result.
9. **Report**: payload `TaskResultPayload` to Conductor; `update-v2` may return
   the next task. Failure reporting/retry:
   - SQL/task error: classify retryable (`FAILED`) vs nonretryable
     (`FAILED_WITH_TERMINAL_ERROR`); Conductor retry policy remains authoritative.
   - Report transport failure: persist payload in `pending_updates`; background
     reporter retries via v1 without re-executing the task.
   - Cancel during drain timeout: mark idempotency failed, store a `CANCELED`
     payload in outbox, finish execution as `canceled`, and exit.
10. **Finish**: update execution audit/timings; update worker counters/logs.

### Lifecycle states

`STARTING → IDLE ⇄ BUSY`, with `DEGRADED` on Conductor polling failures,
`DRAINING → STOPPING → STOPPED` on graceful shutdown, and supervisor-owned
`UNHEALTHY` (alive but stale heartbeat) / `CRASHED` (process exited
unexpectedly). Process liveness is not readiness: `ready` requires fresh
heartbeat, live process, `IDLE`/`BUSY` state and Conductor connectivity.

## Supervisor and local registry

- **Host identity**: persistent UUID in `state_dir/host.json`; config `host.id`
  must match if set. A mismatch fails closed instead of forking identity.
- **Singleton lock**: OS advisory lock (`flock`/`msvcrt.locking`) on
  `state_dir/supervisor.lock`; automatically released on process death.
- **Worker processes**: `python -m comex_worker.runtime.worker_process ...` with
  stdin pipe for `STOP`/`DRAIN` control, inherited stdout/stderr (Docker/journald)
  and per-worker rotating log file. Supervisor never shares memory with workers.
- **Restart policy**: unexpected exit → `CRASHED` row, restart after jittered
  exponential backoff (`restart_initial_seconds..restart_max_seconds`), attempts
  reset after `stable_seconds`; intentional stop/drain does not restart.
- **Drain/stop**: desired state in `worker_controls`; `STOP`/`DRAIN` sent via
  stdin; supervisor waits `shutdown_timeout_seconds + 5`, then terminates/kills.
- **Scale**: persists `concurrency_override`; validates sum of effective
  concurrency against `max_concurrent_tasks`; restarts the worker to apply.
  On startup persisted overrides are revalidated (fail closed if config changed
  to a lower capacity).
- **Stale detection**: supervisor marks a live worker `UNHEALTHY` when its
  heartbeat exceeds `heartbeat_stale_seconds`; status derives `UNHEALTHY` for
  stale live processes and does not report readiness.
- **Control API**: loopback `127.0.0.1`; `/health` and `/metrics` are
  unauthenticated on loopback; all status/mutation routes require per-start
  random `X-Comex-Token` (mode 0600 token file). `/shutdown` and `/restart` are
authenticated.
- **Registry schema**: hosts, workers, controls, executions, idempotency,
  artifacts, pending_updates; WAL mode and busy timeout for multi-process
  access. `executions` stores stage timings for metrics.

Host limits:

- configured workers ≤ `max_workers`;
- sum of effective worker concurrency ≤ `max_concurrent_tasks` (enforced at
  config load, scale time and startup override validation);
- sum over workers/resources of per-worker connection pool maxima ≤
  `max_sql_connections` (enforced at config load; each worker's pool also
  enforces its own maximum at runtime).

## SQL security boundary

Three modes:

1. **Registered query template** (default): YAML template `id@version` bound to
   `resource_id` and `policy_id`, SHA-256 checksum available. Template SQL must
   be a single read-only statement over allowlisted tables/views and functions.
   Parameters are typed, bounded, validated against defaults/enums/pattern and
   bound positionally after a literal-aware placeholder scanner rewrites
   `:name` to `?`. Placeholders inside strings/comments/brackets are ignored.
   Optional keyset pagination requires `key_column`, optional `after_key`
   parameter and optional integer `limit_parameter`; watermark templates map
   `since`/`until` task fields to declared parameters and record max observed
   value in the manifest.
2. **Approved stored procedure**: exact schema/procedure allowlist and ordered
   typed `ParameterSpec`; SQL is constructed as bracketed identifiers with
   bound `@param = ?` values. No dynamic SQL. DBA grants must restrict the
   procedure to read-only behavior; approval is a trusted-configuration action.
3. **Restricted read-only SQL**: enabled only by
   `allow_restricted_sql: true`; disabled in production examples. Parsed with
   `sqlglot` T-SQL; exactly one statement; root must be SELECT/UNION/INTERSECT/
   EXCEPT; fail closed on parse errors, DML/DDL/commands/transactions, `INTO`,
   `FOR XML`, `OPTION`, parameters/variables, CTEs, system catalogs,
   cross-database/catalog/linked-server table references, schema-less tables,
   disallowed functions (including `OPENROWSET`, `OPENQUERY`,
   `OPENDATASOURCE`, `OPENXML`, `xp_cmdshell`, `sp_executesql`, OLE
   automation/file functions), and tables/views not exactly allowlisted
   (case-sensitive names; schemas must match). Comments are parsed as comments
   and cannot change the AST policy. There is no parameter binding in this mode.

Function allowlist defaults to a conservative set (`count`, `sum`, `avg`,
`min`, `max`, `cast`, `coalesce`, `isnull`, `dateadd`, `datediff`, `getdate`,
string/date/window helpers, `iif`); unknown functions are rejected unless
explicitly added by the policy. Database-level read-only credentials and grants
remain the non-bypassable boundary.

## Data and artifact pipeline

- Extract batches are pulled via `fetchmany(batch_rows)`, queued with a bounded
  queue (size 2) and written incrementally. Rows/bytes/time limits are enforced
  by the writer and wrapper; partial staging files are removed on failure.
- Parquet schema is built from `ColumnMeta` (`int32/int64/float64/bool/string/
  binary/date/time/timestamp/decimal(precision, scale)`), preserving Decimal
  precision (up to 38 digits), nulls, dates/times and binary data. JSON/CSV
  encode binary as base64, timestamps as ISO and Decimals as strings.
- Columns with duplicates/control characters are normalized deterministically.
  CSV `null` becomes empty field; string empties remain empty strings.
- Artifact keys are deterministic from task type + idempotency key; file
  extensions include `.gz` for compressed JSONL/CSV. Manifest includes
  `artifact_id`, `artifact_ref`, `destination_id`, `format`, `compression`,
  `row_count`, `size_bytes`, `sha256`, `schema`, timestamps, parent
  `source_artifacts`, `watermark`, `operation`, `transform_operations`.
- Local staging lives inside the destination root's `.staging` directory and is
  atomically renamed into place. S3 staging lives under the state temp directory
  and is uploaded with SHA-256 metadata then deleted. Local files are mode 0640
  (POSIX) and paths are resolved against the configured root to prevent
  traversal.
- Destinations authorize resources and formats explicitly; S3 additionally
  requires `allow_egress: true`. Expired artifacts are deleted by worker
  maintenance; stale staging is pruned.
- `comex.data.transform` supports only `filter` (`eq`, `ne`, `gt`, `gte`, `lt`,
  `lte`, `in`, `not_in`, `is_null`, `not_null`), `select`, `rename`, `limit` in
  order, streaming batches. Input must be a local artifact (initial release).

## Error handling and retries

Taxonomy (`E_*`): validation, config, auth, authorization, not found, conflict,
SQL policy, DB connection, SQL execution, query timeout, resource limit,
network, proxy, TLS, storage, data processing, worker runtime, cancellation,
internal. Each error carries safe message, retryable flag, timestamp,
diagnostic reference and request/correlation/worker context when available.

- SQL/task failures: single execution attempt; retryability is reported to
  Conductor, which owns retry policy. No application-level re-execution.
- Conductor update failures: bounded update retries for transient statuses;
  after exhaustion the payload is persisted in the outbox and retried without
  re-executing, avoiding retry amplification.
- Conductor polls: exponential backoff + jitter; circuit breaker opens after
  repeated failures to fail fast; worker stays alive in `DEGRADED` and recovers.
- DB deadlock/lock conflicts: retryable execution error; connection failures
  retryable; TLS/auth/policy/validation nonretryable.
- Connection pool creates connections lazily up to max; reports timeout is
  `DatabaseConnectionError`; broken connections are discarded.
- Temp disk is checked before staging; ENOSPC is mapped to resource limit;
  partial files are cleaned on all failure paths.

## Observability

- **Logs**: JSON via structlog/stdlib; rotating file handler with redaction
  processor; stdout for Docker/systemd journal; Windows Event Log handler for
  warnings/errors; per-worker files enabled by supervisor. Redaction covers
  known resolved secret values, Authorization/Basic/Bearer, credential URL
  userinfo, connection strings and sensitive keys.
- **Metrics**: `/metrics` on supervisor control listener and `comex-worker
  metrics` produce Prometheus text; registry-derived metrics include running/
  healthy workers, state counts, active tasks, throughput (5m/1h), success/
  failure/retry rates, rows/bytes, per-worker heartbeat age/CPU/memory/pool
  utilization, pending updates and stage latency quantiles (emitted only when
  sample minimums are met: p50 ≥2, p95 ≥20, p99 ≥100). Worker IDs are bounded
  labels from configured workers.
- **Timings** recorded per execution: queue wait, poll duration, validation,
  DB connect/pool, SQL execute, fetch, artifact write/upload, report, total,
  end-to-end; stored as JSON on execution rows.
- **Tracing**: optional OpenTelemetry OTLP/HTTP span exporter; spans carry only
  bounded IDs/status, never SQL, parameters or data.
- **Doctor**: checks service account identity vs config, Python/platform,
  template policy validation, ODBC driver availability, storage accessibility,
  optional proxy DNS/TCP, Conductor DNS/TCP, certificate verification + HTTP/1.1
  gateway 401 challenge, authenticated count=0 poll, SQL TCP, SQL read-only
  probe and TLS trust classification. Evidence statuses are `pass`/`fail`/
  `skip` with remediation and owner hints.

Optional centralized log export: JSON logs are emitted to non-interactive
stdout and local files (an interactive terminal receives a colored view);
Docker logging drivers, journald/rsyslog forwarders, or a file collector
can ship them centrally without adding a worker-side network dependency. Log
shipping is a deployment-layer choice and is not enabled by default.

## Deployment topology

- **Windows**: pywin32 service runs the supervisor under a dedicated service
  account (via `pythonservice.exe`); config pointer stored under ProgramData;
  service recovery restarts on failure. Interactive account is not the trust
  boundary; `verify-connectivity.ps1 -Credential` runs doctor under the service
  account.
- **Linux**: systemd unit generated with `User`, resource limits, journald
  stdout, `NoNewPrivileges`, `ProtectSystem=full`, timeout > shutdown grace.
- **Docker**: non-root UID/GID 10001, read-only root filesystem, dropped caps,
  no-new-privileges, tini signal forwarding; one-worker-per-container for
  isolation or supervisor-managed multi-worker for density. Docker image
  includes ODBC Driver 18 and unixODBC.

## Known architectural limits

- Worker gateway identity is one Conductor username per config; multiple local
  workers share it. Their unique identity is local (`worker_id` in registry,
  logs, metrics).
- Restricted SQL mode does not support CTEs/temp tables/parameters; use
  templates for complex read-only queries.
- Transform/export reads only local artifacts; direct S3 download/read and
  cross-worker artifact transfer are not implemented. Artifacts can be uploaded
  to S3.
- Host-level connection limits are enforced via per-worker pool maxima sum at
  config load; there is no central cross-process SQL connection semaphore
  beyond that allocation. Scale overrides do not change connection maxima.
- Windows service/SCM, systemd installation and real ODBC driver behavior are
  not validated in this build environment; local tests use fakes/plans.
