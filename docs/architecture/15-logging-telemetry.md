# W-15 — Logging and Telemetry

**Component:** W-15 Logging and Telemetry (structured logs, redaction, metrics, optional tracing, diagnostics and local audit).
**Status:** JSON logging, colored traceable interactive terminal rendering, redaction, Prometheus metrics, doctor diagnostics and optional OTLP tracing are implemented and locally tested; target WM heartbeat, request-ID correlation and support bundle are proposed. Evidence markers: `[V]` verified source, `[A]` assumption, `[P]` proposed, `[O]` open/needs validation.

## 1. Component identifier and name

**W-15 — Logging and Telemetry.** The worker-side observability contract: what is logged and where, how sensitive values are redacted, what metrics are exposed, how optional traces are exported, how health/diagnostics are produced, and how local audit/support evidence is collected.

## 2. Purpose and business objective

- Diagnose worker failures, Zscaler/TLS/proxy problems, task errors and credential/identity issues without exposing secrets or corporate data `[V]` `docs/security/threat-model.md` Log exfiltration, `observability/logging.py`.
- Give operators local health, readiness and capacity visibility (logs, `/health`, `/metrics`, `doctor`, `host status`) and target server-side liveness via WM heartbeat `[V]` `docs/operations/runbook.md` §9 `[P]` heartbeat contract.
- Correlate logs and audit by host/worker/task/workflow/request IDs across worker, gateway and WM `[P]` brief §53.
- Provide retention and support procedures suitable for corporate operations without adding an unapproved monitoring stack `[V]` brief §26 `[P]`.

## 3. Scope and explicit non-scope

**In scope:** structured JSON logs and fields plus colored traceable interactive terminal rendering; redaction and no-secrets/no-SQL-rows rules; log sinks (file, stdout/journald/Docker, Windows Event Log); rotation and retention; Prometheus text metrics and metric names; optional OTLP/HTTP tracing; request/worker/task correlation; heartbeat and health diagnostics (local and target WM heartbeat fields); local audit (registry/logs); support bundles; observability tests.
**Non-scope:** central monitoring/logging platform deployment (Beszel is current; no Prometheus/cAdvisor/custom metric ingestion exists — brief §26), gateway/WM audit logs (ComEx-Conductor C-15), SIEM policy, alert channel configuration, business audit ownership, W-16 recovery procedures (cross-linked), log-shipper implementation.

## 4. Responsibilities

| Area | Responsibility | Implementation |
|---|---|---|
| Structured logs | JSON via structlog/stdlib for files and non-TTY/piped output; colored traceable renderer on interactive TTY; context vars, exceptions | `observability/logging.py` |
| Redaction | Known secret values and credential patterns; sensitive keys | `core/redaction.py`, `_shared_processors` |
| Log sinks | stdout, rotating file, per-worker file, Event Log | `observability/logging.py`, `worker_log_file` |
| Metrics | Prometheus text from registry/supervisor state; CLI `metrics` | `observability/metrics.py`, `supervisor/control.py` |
| Tracing | Optional OpenTelemetry OTLP/HTTP spans with bounded attributes | `observability/tracing.py` |
| Diagnostics | `doctor` checks, causes, remediation, owner, evidence | `observability/diagnostics.py` |
| Health | Loopback `/health`, `host status --check`, heartbeats | `supervisor/control.py`, `supervisor/status.py`, `runtime/worker.py` |
| Local audit | executions/idempotency/outbox/artifacts rows | `registry/store.py` |
| Target telemetry | WM heartbeat + audit correlation + support bundle | `[P]` W-03/W-04/C-12/C-15 |

## 5. Component architecture diagram

```mermaid
flowchart LR
  W[WorkerRuntime] -->|event_dict + contextvars| R[redact_for_log]
  S[Supervisor] -->|logs| R
  R --> STDOUT[stdout JSON or interactive terminal renderer]
  R --> FILE[rotating file 0600]
  R --> EVT[Windows Event Log WARNING+]
  STDOUT --> J[systemd journald / Docker log driver]
  W --> REG[(scope:registry.sqlite3)]
  REG --> MET[compute_metrics / Prometheus text]
  SUP[supervisor control 127.0.0.1:<port>] --> HC[/health unauthenticated/]
  SUP --> M[/metrics unauthenticated loopback/]
  SUP --> STAT[/status + actions: X-Comex-Token/]
  CLI[comex-worker logs/metrics/host status/worker inspect/doctor] --> REG
  W -->|structured fields task_id, workflow_id, request_id| LOGS
  W -. target X-Request-Id, apikey .-> WM[APISIX/WM/Conductor]
  W -. optional OTLP/HTTP .-> OTEL[Approved collector]
  W -. target heartbeat 30s .-> WMHB[/heartbeat/v1/]
```

## 6. Internal module structure

| Module | Path | Behaviour |
|---|---|---|
| Logging | `src/comex_worker/observability/logging.py` | `_shared_processors`: contextvars, level, logger, ISO UTC timestamp, stack, exception, redaction; `JsonFormatter`; `configure_logging` interactive-TTY detection via `is_interactive_terminal`/`terminal_colors_enabled` (honors `NO_COLOR`, `TERM=dumb`) and colored structlog `ConsoleRenderer` for TTY stdout, JSON for files/non-TTY/piped stdout; trace fields `host_id`, `worker_id`, `trace_id`, `span_id`, `workflow_id`, `task_id`, `task_type`, `request_id`, `correlation_id` ordered first in terminal output with trace IDs from the active OpenTelemetry span; RotatingFileHandler(rotation_mb, backup_count, 0600) + `NTEventLogHandler('ComEx-Worker')` at WARNING on Windows; quiet noisy libs; `worker_log_file` per worker |
| Redaction | `src/comex_worker/core/redaction.py` | `GLOBAL_REDACTOR`; sensitive key parts list; exact keys `sql`, `parameters`, `params`, `payload`, `body`; text patterns for Basic/Bearer, connection strings, password assignments, URL userinfo, query tokens; registered secret values |
| Metrics | `src/comex_worker/observability/metrics.py` | `compute_metrics` snapshot + `render_prometheus`; `compact_metrics_json`; labels bounded |
| Tracing | `src/comex_worker/observability/tracing.py` | `TracingHandle` OTLP/HTTP exporter, `ParentBased(TraceIdRatioBased)`, bounded scalar attributes only, failures degrade to warning/disabled |
| Diagnostics | `src/comex_worker/observability/diagnostics.py` | `run_doctor` checks, collectors, pass/fail/skip/warn, owners, remediation, `identity`; offline and skip-sql modes |
| Supervisor control | `src/comex_worker/supervisor/control.py` | `/health`, `/metrics` loopback unauthenticated; `/status`, `/shutdown`, `/restart`, `/workers/...` require `X-Comex-Token`; constant-time compare |
| Registry | `src/comex_worker/registry/store.py` | executions (stage timings JSON), workers heartbeat fields, pending_updates, idempotency, artifacts; metrics derive from it |
| CLI | `src/comex_worker/cli/app.py` | `logs --lines --follow --worker --level --request-id`; `metrics`; `host status/inspect`; `worker inspect`; `comex-worker --json doctor --offline --skip-sql` |

## 7. External dependencies

- Python stdlib `logging` rotation, structlog, and Windows `nteventlog`/pywin32 for Event Log; no external log collector is bundled `[V]` `observability/logging.py`, `pyproject.toml`.
- OpenTelemetry SDK/OTLP/HTTP exporter optional; no approved collector or credentials exist in the current infrastructure `[V]` `pyproject.toml`, `docs/operations/corporate-dependencies.md` (Log/metrics/tracing collectors pending) `[O]`.
- Journald (systemd hosts), Docker logging driver, Windows Event Log as external sinks with their own retention `[V]` W-12/W-13/W-11.
- SDWAN/Zscaler/proxy/TLS paths for OTLP endpoint and WM heartbeat; OTLP endpoint must be approved and network-reachable `[V]`/`[P]` `[O]`.
- Current infrastructure monitoring: Beszel v0.21.2 with read-only Docker socket proxy; no Prometheus/cAdvisor/custom metric ingestion; alert channel may be unconfigured `[V]` brief §26. Do not assume a Prometheus scraper exists `[O]`.

## 8. Interfaces and integration contracts

**Log record fields (structlog JSON):** `event`, `level` (lowercase), `logger`, `timestamp` (ISO 8601 UTC), `exception` when present; bound context `host_id`, `worker_id`; task log fields observed include `task.id`, `task_id`, `workflow_id`, `request.id`, `request_id`, `correlation.id`, `correlation_id`, `worker_id`, `host_id` `[V]` `runtime/worker.py` lines binding/logging, `logging.py`. Stdlib-bypass `JsonFormatter` emits `event`, `level`, `logger`, `timestamp`, `exception` only `[V]` `logging.py`.
**Interactive terminal view:** when stdout is a TTY, `configure_logging` renders records with structlog `ConsoleRenderer` colored by level and orders worker/task/correlation/trace fields first (`host_id`, `worker_id`, `trace_id`, `span_id`, `workflow_id`, `task_id`, `task_type`, `request_id`, `correlation_id`); active OpenTelemetry span context supplies `trace_id`/`span_id` for the terminal view only. `NO_COLOR` or `TERM=dumb` keeps the human-readable view without ANSI colors. Files and non-TTY/piped stdout remain unchanged JSON; redaction runs before either renderer `[V]` `logging.py`.
**Log sinks:** stdout (interactive TTY colored view; Docker/journald/piped non-TTY JSON); rotating file always JSON when `logging.file` configured; per-worker rotating file always JSON when supervisor spawns (`<stem>-<worker_id><suffix>`, default 10 MB x 5, example 20 MB x 10, POSIX mode 0600); Windows Event Log JSON when `logging.event_log: true` and Windows with source `ComEx-Worker` at WARNING+ `[V]` `logging.py`, `core/config.py`, Windows example.
**Metrics interface:** Prometheus text from `render_prometheus` on loopback `GET /metrics` (unauthenticated on 127.0.0.1) and `comex-worker metrics`; JSON with `--json`. Metric names: `comex_worker_running_workers`, `comex_worker_healthy_workers`, `comex_worker_active_tasks`, `comex_worker_workers{state}`, `comex_worker_task_throughput_per_second{window=5m|1h}`, `comex_worker_task_success_rate{window}`, `comex_worker_task_failure_rate{window}`, `comex_worker_task_retry_rate{window}`, `comex_worker_rows_processed_total{worker_id}`, `comex_worker_bytes_processed_total{worker_id}`, `comex_worker_worker_active_tasks{worker_id}`, `comex_worker_heartbeat_age_seconds{worker_id}` (-1 if unknown), `comex_worker_cpu_percent{worker_id}`, `comex_worker_memory_bytes{worker_id}`, `comex_worker_ready{worker_id}`, `comex_worker_sql_pool_in_use{worker_id,resource_id}`, `comex_worker_sql_pool_max_connections{worker_id,resource_id}`, `comex_worker_sql_pool_utilization{worker_id,resource_id}`, `comex_worker_stage_duration_seconds{stage,quantile=p50|p95|p99,window=1h}`, `comex_worker_pending_updates` `[V]` `observability/metrics.py`.
**Quantile contract:** stage latency quantiles are emitted only when sample minimums are met in the last hour: p50 >= 2, p95 >= 20, p99 >= 100; do not invent percentiles from tiny samples `[V]` `docs/operations/runbook.md` §9, `docs/operations/benchmarks.md`.
**Tracing interface:** `tracing.enabled`, `tracing.endpoint` (http/https OTLP traces URL), `service_name` default `comex-worker`, `sample_ratio` 0.1; span attributes limited to scalar task/worker IDs and status; never SQL/parameters/rows/secrets; exporter failure is warning/disabled `[V]` `observability/tracing.py`, `core/config.py`.
**Health/control interface:** `GET /health` unauthenticated on loopback; `GET /metrics` unauthenticated; all status/mutation routes require header `X-Comex-Token` equal to per-start token file `state_dir/control.token` (0600) using constant-time compare; body/header limits; no CORS; `host status --check` exit 5 if unhealthy; doctor exit 1 if any failed check `[V]` `supervisor/control.py`, `cli/app.py`, `docs/operations/runbook.md` §8.
**Target heartbeat contract:** one heartbeat loop per supervisor instance POSTs `/heartbeat/v1` with `apikey`; strict body `worker_version`, `platform`, `state`, `active_tasks`, `capacity` (instance aggregates across its `workers[]` entries), optional `instance_id`/`host_id`/`service_name`, plus optional `plugins` installed inventory (max 32 records: `id`, `repo`, `commit`, `task_definition_name`, `entry_point`) only (Docker reports `platform: docker`); interval 30 s, offline after 90 s; response `worker_id`, `server_time`, `heartbeat_interval_seconds`, `offline_after_seconds`, `rotation_requested`, `min_worker_version` (default 0.2.0 proposed), `contract_version`, `upgrade_required`; heartbeat liveness is separate from lifecycle; self-reported not proof `[V]` contract / `[P]` impl, brief §17, §49. Local supervisor heartbeat (5 s interval/20 s stale default) remains separate `[V]` `supervisor/status.py`.
**Request ID contract (target):** APISIX `request-id` plugin sets/forwards `X-Request-Id` (uses non-empty client header if supplied), includes it in access logs/response; worker generates a unique ID per HTTP request, sends it, logs it with task/worker context; WM logs/error bodies include `request_id` `[P]` brief §53; current worker does not bind an HTTP request ID (only task `request_id` from input) `[V]` `conductor/client.py` `[O]`.
**Local audit interface:** rows in `executions` (`request_id`, `workflow_id`, `task_id`, `worker_id`, `task_type`, `template_id`, `correlation_id`, `idempotency_key`, `status`, `retry_count`, `started_at`, `finished_at`, `duration_ms`, `rows`, `bytes`, `error_code`, `retryable`, `timings_json`, `error_message`), `idempotency`, `pending_updates`, `artifacts` `[V]` `registry/store.py`.

## 9. Data models and state transitions

**Worker/service state values observable in logs/metrics:** `STARTING`, `IDLE`, `BUSY`, `DEGRADED`, `DRAINING`, `STOPPING`, `STOPPED`, plus supervisor-derived `UNHEALTHY`, `CRASHED`; readiness requires fresh heartbeat, live process, ready state and Conductor connectivity `[V]` `core/constants.py`, `supervisor/status.py`.
**Health derivation:** `build_host_status` returns `healthy` only when supervisor running, at least one expected-running worker, and all expected-running workers `ready`; `host status --check` exits 5 otherwise `[V]` `supervisor/status.py`, `cli/app.py`.
**Metric snapshot:** registry-derived windows (5m/1h), per-worker, pools and stage latency; quantiles omitted until thresholds `[V]` `metrics.py` `compute_metrics`.
**Retention states:** execution rows pruned after `limits.execution_retention_days` (30); idempotency stale/takeover at `idempotency_stale_seconds` (1800); pending updates persist until delivery; artifacts expire at TTL; log files rotate by size/count `[V]` `runtime/worker.py`, `core/config.py`, `logging.py`.
**Target heartbeat state:** worker sends state/capacity/version every 30 s; WM marks offline >90 s; `rotation_requested` triggers rotation flow; `min_worker_version` may require upgrade `[P]` heartbeat contract `[O]` exact liveness transitions in C-12.

## 10. Configuration and environment variables

| Setting | Default / example | Notes |
|---|---|---|
| `logging.level` | `INFO` | DEBUG/INFO/WARNING/ERROR `[V]` |
| `logging.file` | path (examples `/var/log/comex-worker/comex-worker.log`, Windows `C:/ProgramData/ComEx/Worker/logs/comex-worker.log`) | Optional; stdout always used `[V]` |
| `logging.rotation_mb` | 10 | 1..4096 MiB `[V]` |
| `logging.backup_count` | 5 | 0..100 `[V]` |
| `logging.event_log` | false (true in Windows example) | Windows WARNING+ Event Log `[V]` |
| `tracing.enabled` | false | Requires endpoint when true `[V]` |
| `tracing.endpoint` | optional | http/https URL `[V]` |
| `tracing.service_name` | `comex-worker` | Resource service.name `[V]` |
| `tracing.sample_ratio` | 0.1 | 0.0..1.0 `[V]` |
| `supervisor.heartbeat_interval_seconds` | 5 | Local registry heartbeat; 0.5..60 `[V]` |
| `supervisor.heartbeat_stale_seconds` | 20 | Must be >= 2x interval `[V]` |
| `supervisor.control_host` / `control_port` | `127.0.0.1` / 8765 | Fixed loopback host literal; port range 1024..65535 `[V]` |
| `limits.cleanup_interval_seconds` | 300 | Maintenance loop `[V]` |
| `limits.execution_retention_days` | 30 | Registry prune `[V]` |
| env `COMEX_WORKER_*` | path defaults | State/queries/artifacts/log paths `[V]` config examples |

**Target:** request ID header propagation, WM heartbeat URL/auth/credential, heartbeat interval/offline threshold from contract, support bundle options, OTLP endpoint/credentials via env for approved collector `[P]` `[O]`.

## 11. Authentication and authorization

- **Log/metrics access:** local metrics `/metrics` and `/health` are unauthenticated on loopback only; status/mutations require `X-Comex-Token`; no public exposure; bind `127.0.0.1` literal `[V]` `supervisor/control.py`, `core/config.py`.
- **No secrets in telemetry:** authorization headers, `apikey`, Basic credentials, proxy credentials, SQL passwords, S3 keys, connection strings and known secret values are redacted; sensitive keys (`sql`, `parameters`, `params`, `payload`, `body`) are replaced entirely; never log rows or raw SQL `[V]` `core/redaction.py`, `observability/logging.py`.
- **Target WM heartbeat/OTLP auth:** heartbeat uses each worker's API key (`apikey`), one enrolled identity + key per worker; OTLP credentials (if any) come from approved environment/collector config, not YAML; no secret in span attributes `[P]` `[O]`.
- **Audit access:** local registry files protected by OS ACLs/service account; logs file mode 0600; Event Log/journald/Docker access controlled by host; admin/SYSTEM can read everything (accepted host trust) `[V]` `docs/security/threat-model.md` `[P]` ACLs W-11/W-12.
- **Operator verification:** `doctor` checks identity (`service_account`), connectivity, gateway auth (`count=0` probe) and SQL TLS; no credentials are returned in output; owner hints identify corporate-it vs platform `[V]` `diagnostics.py` `[P]` target API-key probe.

## 12. Error handling and failure scenarios

| Condition | Behaviour / evidence |
|---|---|
| Log file not writable / disk full | `configure_logging` or handler errors can break logging; `comex-worker logs` fails if file unconfigured; never fall back to logging secrets `[V]` `logging.py` `[O]` disk-full behavior |
| Event Log handler unavailable | Warning `windows_event_log_unavailable`; stdout/file continue `[V]` `logging.py` |
| OTLP collector unreachable | Warning/disable tracing; worker unaffected `[V]` `tracing.py` |
| Redaction misses a secret | Residual risk; third-party exceptions/untracked fields can leak; keep payload/SQL out of logs and test patterns `[V]` `docs/security/threat-model.md` `[O]` |
| Metrics endpoint port unavailable | Supervisor control server start fails; host status/metrics/worker actions unavailable; healthcheck unhealthy `[V]` `supervisor/supervisor.py` `[O]` clear error |
| Registry unavailable/corrupt | Metrics/status may fail or show stale data; worker task paths fail closed via exceptions; repair/restore per W-16 `[V]` `registry/store.py` `[P]` |
| Heartbeat stale | Worker marked `UNHEALTHY`; host not ready; host status `--check` exits 5 `[V]` `supervisor/status.py` |
| Clock skew | Log timestamps ISO UTC from local clock; cert validity/expiry and JWT/enrollment TTL affected; no NTP check in doctor `[V]` `logging.py` `[O]` target doctor check |
| zscaler/TLS outage | Logs `worker.poll_failed` with `error_code`, `retryable`, `diagnostic_ref`, `backoff_seconds`; DEGRADED; outbox `[V]` `runtime/worker.py` |
| Log rotation failure | RotatingFileHandler may error; no separate alarm; monitor disk and handler warnings `[O]` |
| Logs/support contain secrets | Never share raw registry/outbox/env files; use redacted logs and `config show` (refs only); manual review required `[V]` `cli/app.py`, `[P]` support bundle |

## 13. Logging, monitoring and audit requirements

**Logging requirements:** JSON in files, Windows Event Log, journald/Docker and non-TTY/piped stdout; colored traceable human-readable view on an interactive terminal; UTC ISO timestamps; level; logger; event; correlation/trace fields; exceptions with stack; no SQL text/rows/secrets; redaction mandatory in both renderers; consistent event names (`worker.poll_failed`, `task.result_report_failed`, `supervisor.started`, etc.) `[V]` `logging.py`, `runtime/worker.py`. Log volume: rotation bounded per file (`rotation_mb` x (`backup_count` + 1)); examples 20 MB x 11 ≈ 220 MB main plus per-worker copies; no global cap; journald/Event Log/Docker retention external `[V]` `core/config.py` `[P]` retention policy.
**Monitoring requirements:** local loopback `/metrics` and CLI metrics; `comex_worker_healthy_workers == 0` (5m), active tasks near capacity, heartbeat age > stale, pending updates > 0 for 15m, failure/retry-rate spikes, stage p95/p99 near timeout, pool utilization near max, CPU/memory near limits, local disk free below `min_free_disk_bytes` `[V]` `runbook.md` §9. No Prometheus server/cAdvisor exists currently; Beszel is container health only; target WM heartbeat provides server-side liveness/metrics and WM has internal Prometheus text endpoint `[V]` brief §26, §53 `[P]`.
**Diagnostics requirements:** `comex-worker --json doctor` includes `healthy`, summary counts, checks with `status` (`pass/fail/skip/warn`), category, detail, `cause`, `remediation`, `owner`, `retryable`, `evidence` (`measured`/`unavailable`), `identity`, timestamp. Checks include `service_account`, `runtime`, `templates`, `odbc_driver`, `storage:*`, `proxy`, `dns_conductor`, `tcp_conductor`, `tls_conductor`, `conductor_auth`, `sql_network:*`, `sql_connectivity:*`, `sql_tls:*`; offline mode skips network; doctor returns 1 for any failed check `[V]` `diagnostics.py`, `cli/app.py`, `runbook.md` §7-8.
**Audit requirements:** local execution/idempotency/outbox/artifact rows; target WM audit covers enrollment/approval/rotation/revocation/authorization denials and management mutations; worker logs complement but do not replace WM append-only audit; audit retention 365d proposed in WM, worker execution retention 30d `[V]` brief §51 `[P]`; no worker audit export exists `[O]`.
**Correlation requirements:** every task log should carry `task_id`, `workflow_id`, worker/correlation/request IDs; every HTTP request target carries `X-Request-Id`; APISIX access logs and WM logs carry the same ID; gateway/WM error responses include request ID `[V]` partial `[P]` brief §53.
**Support bundle (implemented minimal JSON):** `comex-worker support-bundle [--offline] [--skip-sql] [-o PATH]` emits a redacted JSON bundle containing version, platform facts, config references (`config show` form), and `doctor` output including classified failures and redacted `network` facts/timings. It excludes credentials, tokens, DPAPI blobs, env files, raw logs, registry SQLite files, outbox payloads, inline rows, SQL text/parameters and artifact data; output file is written mode 0600 and operator reviews before sharing. Raw log/metrics/host-status sections remain operator-collected, not auto-included `[V]` `observability/diagnostics.py`, `cli/app.py` `[P]` `[O]`.

## 14. Performance and resource constraints

- Logging is synchronous on the event loop for file/stdout; high-volume DEBUG can affect latency; rotation bounds disk; noisy libraries set to WARNING (`httpx`, `httpcore`, `urllib3`, `botocore`, `boto3`) `[V]` `logging.py`.
- Per-worker log files multiply disk usage by active worker entries; size volumes/host accordingly `[V]` `logging.py` `[P]` retention sizing.
- Metrics computation is registry-derived on demand; stage quantiles require minimum samples; no high-cardinality task IDs in metric labels `[V]` `metrics.py`.
- Tracing sampling default 0.1; Batching exporter adds background memory/network; disabled by default; collector availability pending `[V]` `tracing.py` `[O]`.
- Doctor performs DNS/TCP/TLS preflight, authenticated count=0 poll, SQL probes and storage checks; may be slow over Zscaler; supports `--offline` and `--skip-sql`; avoid running concurrently with critical work or manual polls `[V]` `diagnostics.py`, `runbook.md` §7 `[P]`.
- Supervisor control server request body/header limits and timeouts protect local listener; metrics response size scales with worker/pool/stage count; bounded by config `[V]` `supervisor/control.py` `[A]`.

## 15. Security considerations

- **No secrets/data in logs:** allowlist fields; redact sensitive keys and patterns; never log SQL text/parameters/rows, request bodies for enrollment/exchange, authorization headers, API keys, passwords, tokens, connection strings; known secret values registered at resolution `[V]` `core/redaction.py`, `security/secrets.py`, `docs/security/threat-model.md`.
- **Redaction limits:** pattern/key-based redaction is best-effort; use safe error messages and avoid passing untrusted payloads to logs; review new log events for leakage in code review/tests `[V]`/`[O]`.
- **File/local permissions:** log files chmod 0600 on POSIX; state dir/registry protected by ACLs; Windows Event Log readable by local users (never log secrets); Docker logs accessible to Docker admins `[V]` `logging.py`, `[P]` ACLs W-11/W-12.
- **Control listener:** loopback-only, token-protected mutations/status, unauthenticated health/metrics for local checks; constant-time token compare; no CORS; body/header limits; do not publish port `[V]` `supervisor/control.py`, W-13.
- **OTLP/tracing:** endpoint must be approved HTTPS hub; span attributes bounded; no payload/rows; collector credentials in approved env; unapproved exporters should remain disabled `[V]` `tracing.py` `[P]`.
- **Support bundles:** exclude raw config secrets and data; manual review; distribution channel approved; no automatic upload `[P]`.
- **Retention:** logs may contain task/workflow IDs and error metadata; retain per policy; purge/rotate; Event Log/journald/Docker host retention `[P]` `[O]`.
- **Audit integrity:** local registry not tamper-evident; host admin can alter; central WM audit is the authoritative human/identity audit; worker local audit supports operations only `[V]` `docs/adr/0003-local-registry-idempotency-outbox.md` `[P]`.

## 16. Testing and acceptance criteria

**Existing evidence:** structlog JSON/redaction tests including terminal renderer, TTY detection, colored output, JSON fallback, redaction and trace-context tests (`tests/unit/test_logging_terminal.py`); CLI logs/metrics tests (Prometheus text via CLI metrics); timing fields in runtime/e2e tests; doctor tests with fake gateway/self-signed TLS/proxy failure; optional tracing code; Windows Event Log handler code is present but not validated on Windows `[V]` `tests/unit/test_errors_redaction_secrets.py`, `tests/unit/test_conductor_client.py`, `tests/e2e/test_cli.py`, acceptance matrix row 14; `docs/architecture/architecture.md` Observability.
**Gaps:** Windows Event Log actual behavior/source; OTLP export against a collector; target WM heartbeat and offline transitions; request-ID propagation across APISIX/WM/worker; expanded support-bundle log/metrics/host sections; log retention sizing; disk-full/log-write failure; redaction coverage for new API-key credential fields; metric scraping in deployed environment `[O]`.
**Target acceptance criteria:** (1) JSON logs carry worker/task/workflow/request correlation without secrets or rows in a sampled audit; (2) `comex-worker --json doctor` run under the service identity provides actionable owner/remediation; (3) `/metrics` matches registry state and stays loopback-only; (4) heartbeat interval/offline/liveness reflected by WM; (5) request IDs match APISIX/WM/worker records; (6) `logs`/journald/Event Log/Docker paths verified per platform; (7) retention and rotation verified for a burst and 24h; (8) support bundle contains no secrets/data; (9) redaction tests cover API key header and credential fields `[P]`.

## 17. Architecture decisions and alternatives

- Structured JSON logs over plain text: machine-readable, redaction at processor boundary, works across file/journald/Docker/Event Log; an interactive-terminal-only colored human view wraps the same records without changing JSON sinks `[V]` `logging.py`.
- In-process redaction (known values + patterns + sensitive keys) over collector-only redaction: defense before reaching any sink; collector redaction not relied on `[V]` `core/redaction.py` `[A]`.
- stdlib `logging` + structlog over third-party JSON logger; optional `NTEventLogHandler` at WARNING+ `[V]` `logging.py`.
- Prometheus text `/metrics` over a new metrics SDK: zero dependency, registry-derived, exposes established names; optional OTLP tracing for spans only `[V]` `metrics.py`, `tracing.py`.
- No built-in central log shipper: use platform logging driver/forwarder/collector; avoids hidden network dependency and secret-forwarding surface `[V]` `docs/architecture/architecture.md` Observability, `runbook.md` §9.
- Loopback unauthenticated `/health`/`/metrics` with token-protected actions: preserves Docker healthcheck/local scrape without exposing management; token per start `[V]` `supervisor/control.py`, ADR-0005.
- Target heartbeat to WM separate from local supervisor heartbeat: server-side liveness/rotation/version negotiation while local health remains for host operations `[P]` brief §17.
- **Proposed:** request-ID propagation as contract (X-Request-Id), support bundle command, and no worker-side Prometheus server exposure. Alternatives rejected: public metrics port, direct central DB audit from worker, logging full payloads for debugging `[P]`.

## 18. Open questions and technical blockers

1. **Correlation implementation:** exact header name/ID generation and whether the worker should accept `X-Request-Id` from WM for heartbeat/registration; binding to outbox retries and task logs `[O]` brief §53.
2. **Heartbeat metric integration:** WM endpoint/fields/intervals and whether worker should include pool/stage metrics in heartbeat body; WM metrics/alerting for offline/rotation/min-version `[O]` C-12.
3. **Approved collector/tracing:** no OTLP collector, Prometheus server or central log sink exists; need approval, credentials and network path; keep disabled until then `[O]` `docs/operations/corporate-dependencies.md`.
4. **Windows Event Log specifics:** source registration, event IDs, size/retention, service-account permissions, JSON payload support in Event Log `[O]` W-11.
5. **Support bundle format/scope:** redaction allowlist, size limits, OS commands, whether registry/outbox rows can be safely included after scrubbing, distribution channel `[O]`.
6. **Retention policy:** log retention/archival beyond local rotation; execution/idempotency pruning vs legal/audit needs; WM audit retention alignment `[O]`.
7. **Redaction completeness:** new API key/credential fields, envelope/error bodies from APISIX/WM, exception text from ODBC/HTTPX; add tests and field allowlist `[O]`.
8. **Alert channel:** what actual alerting exists today (Beszel only, mail relay) and how to notify on worker offline/auth failure/pending outbox `[O]`.
9. **Clock/time sync:** add doctor skew check and document NTP requirement `[O]` W-16.
10. **Local audit tamper-evidence:** if operational audit must be durable/tamper-evident, ship events to WM/central rather than relying on local SQLite `[O]`.

## 19. Dependencies on other architecture documents

- Runtime/transport: [architecture.md](architecture.md) (W-00), [04-http-transport.md](04-http-transport.md), [05-worker-runtime.md](05-worker-runtime.md), [06-task-execution.md](06-task-execution.md), [07-concurrency-resource-control.md](07-concurrency-resource-control.md).
- Credentials/errors/data: [03-credential-storage.md](03-credential-storage.md), [16-error-recovery.md](16-error-recovery.md), [09-large-data-processing.md](09-large-data-processing.md).
- Platforms/connectivity: [11-windows-service.md](11-windows-service.md), [12-linux-systemd.md](12-linux-systemd.md), [13-docker-runtime.md](13-docker-runtime.md), [14-zscaler-compatibility.md](14-zscaler-compatibility.md), [10-multi-instance-management.md](10-multi-instance-management.md).
- Evidence/ops: [../operations/runbook.md](../operations/runbook.md) §8-9, [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md), [../security/threat-model.md](../security/threat-model.md), [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md) row 14, [../operations/benchmarks.md](../operations/benchmarks.md).
- Platform observability/audit (sibling repo): `ComEx-Conductor/docs/contracts/heartbeat-contract.md`, `ComEx-Conductor/docs/contracts/error-contract.md`, `ComEx-Conductor/docs/architecture/15-observability-audit.md`, `ComEx-Conductor/docs/architecture/12-worker-heartbeat-monitoring.md`.
- Local contracts: [../contracts/README.md](../contracts/README.md), [../contracts/consumer-compatibility.md](../contracts/consumer-compatibility.md).

## 20. Component owner and implementation boundary

**Owner:** Worker Runtime Agent (observability/diagnostics) with Cross-platform Packaging Agent for platform log sinks; platform/observability and security owners approve collectors, retention and log sharing. **Implementation boundary:** ComEx-Worker owns log/metrics/tracing/diagnostics code, CLI log/metrics/doctor commands and tests/docs. ComEx-Conductor owns WM logs, audit, heartbeat ingestion and internal metrics; infrastructure owns logging drivers, journald/Event Log policy, Beszel/monitoring and alert channels. This document is design only; no logging pipeline, collector or policy was changed.
