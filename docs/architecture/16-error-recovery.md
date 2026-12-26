# W-16 — Error Recovery

**Component:** W-16 Error Recovery (error taxonomy, retries, outbox, fail-closed behaviour and operator recovery).
**Status:** Current error taxonomy, retry/backoff/circuit breaker, idempotency, outbox, supervisor restart and drain are implemented and locally tested; target API-key, enrollment, WM/APISIX failure modes and several recovery procedures are proposed and unverified. Evidence markers: `[V]` verified source, `[A]` assumption, `[P]` proposed, `[O]` open/needs validation.

## 1. Component identifier and name

**W-16 — Error Recovery.** The cross-cutting error contract and recovery design for ComEx-Worker: stable error codes and exit codes, retry/backoff/circuit rules, result outbox, idempotent redelivery, graceful drain/crash restart, fail-closed security behaviour, and operator recovery for credential, network, dependency and host failures.

## 2. Purpose and business objective

- Never lose a completed task result or silently execute a task twice after failure: durable outbox, idempotency and Conductor retry ownership `[V]` `docs/adr/0003-local-registry-idempotency-outbox.md`, `runtime/worker.py`.
- Fail closed on authorization, TLS, policy and credential problems while surviving transient Conductor/WM/network/SQL outages without exiting `[V]` `docs/security/threat-model.md`, `runtime/worker.py`, `conductor/client.py`.
- Give operators deterministic signals (error codes, exit codes, `diagnostic_ref`, doctor, logs, status) and safe recovery procedures `[V]` `core/errors.py`, `observability/diagnostics.py`, `docs/operations/runbook.md`.
- Cover target identity failures: revoked/rotated API key, enrollment expiry, lost credentials and version mismatch `[P]` W-02/W-03, platform contracts.

## 3. Scope and explicit non-scope

**In scope:** error taxonomy/exit codes; retry/backoff/circuit breaker; Conductor poll/update failure handling; outbox replay; idempotency; crash/restart/drain; auth 401/403, revocation/rotation; enrollment expiry/credential loss; Conductor/WM/APISIX/Zscaler/SQL outages; disk full; clock skew; version mismatch; operator recovery; fail-closed rules; evidence gaps.
**Non-scope:** Conductor workflow retry/timeout policy (Conductor authority), WM reconciler rollback and config validation (ComEx-Conductor C-09), WM/APISIX/DB server-side recovery (platform docs), corporate Zscaler/DNS restoration (Corporate IT), backup/restore of Conductor database (infrastructure), application-level retry of SQL tasks (not performed by worker).

## 4. Responsibilities

| Area | Responsibility | Implementation |
|---|---|---|
| Error model | Typed `ErrorCode`, safe message, retryable, IDs, timestamp, `diagnostic_ref`; CLI exit codes | `core/errors.py` |
| Retry/backoff/circuit | Poll/update backoff+jitter, update retries, circuit breaker | `core/resilience.py`, `conductor/client.py` |
| Task failure classification | Map SQL/TLS/auth/storage to retryable/terminal status; no re-execution | `connectors/mssql/connector.py`, `tasks/executor.py`, `runtime/worker.py` |
| Outbox | Persist result payload on report failure; replay via v1 without claim | `registry/store.py`, `runtime/worker.py` `_report_result`, `_pending_reporter_loop` |
| Idempotency | Reserve/complete/fail keys; cached output; stale takeover | `registry/store.py`, `runtime/worker.py` `_execute_one` |
| Supervision | Crash detection, restart backoff, drain/stop, stale heartbeat, lock release | `supervisor/supervisor.py`, `supervisor/status.py` |
| Auth/identity recovery | Current Basic 401; target revoke/rotate/enroll/expiry | `conductor/client.py` `[P]` W-02/W-03 |
| Operator recovery | Runbook, doctor, status/inspect, logs, service commands | `observability/diagnostics.py`, `cli/app.py`, `docs/operations/runbook.md` §10 |

## 5. Component architecture diagram

```mermaid
flowchart TB
  E[Failure: SQL / Conductor / WM / APISIX / Zscaler / disk / crash / auth] --> C[Classify: ComexError code + retryable + diagnostic_ref]
  C -->|task execution error| R1[Report FAILED or FAILED_WITH_TERMINAL_ERROR to Conductor]
  C -->|poll/transport error| B[Exponential backoff + jitter; DEGRADED; circuit check]
  C -->|update/report error| O[Persist payload in pending_updates outbox]
  C -->|authorization/TLS/policy| F[Fail closed: nonretryable; no bypass]
  C -->|process crash| S[Supervisor marks CRASHED; restart backoff]
  O --> P[Reporter loop: POST /tasks v1 claim_next=False]
  P -->|success| D[Delete outbox row]
  P -->|failure| O
  B -->|recovery| W[Return to IDLE/BUSY]
  S -->|redelivery| I[Idempotency cache or stale takeover]
  F --> OP[Operator: doctor/logs/status; rotate/re-enroll/revoke; fix CA/SQL/disk]
```

## 6. Internal module structure

| Module | Path | Behaviour |
|---|---|---|
| Errors | `src/comex_worker/core/errors.py` | `ErrorCode` StrEnum; `EXIT_CODES`; `ErrorInfo`; `ComexError` + subclasses with default retryable; `new_diagnostic_ref` (uuid4 hex[:12]); `with_context`; `error_from_code` |
| Resilience | `src/comex_worker/core/resilience.py` | `backoff_seconds` bounded exponential with jitter (SystemRandom); `CircuitBreaker` threshold/reset; `sleep_backoff` |
| Conductor client | `src/comex_worker/conductor/client.py` | Poll/update error mapping and retries; breaker; v2->v1 fallback; count=0 probe; preflight; `_tls_failure`/proxy classification |
| Worker runtime | `src/comex_worker/runtime/worker.py` | Slot execution, idempotency, task failure reporting, outbox store/replay, drain/cancel, poll backoff, maintenance, heartbeat |
| Registry | `src/comex_worker/registry/store.py` | Idempotency transactions, pending updates, executions, artifacts |
| Supervisor | `src/comex_worker/supervisor/supervisor.py`, `status.py`, `lock.py` | Worker spawn/watch/restart, drain, stale detection, lock, status/readiness |
| SQL connector | `src/comex_worker/connectors/mssql/connector.py` | Safe error mapping (`map_db_error`) to auth/TLS/timeout/deadlock/connection with safe messages |
| Secrets/TLS | `src/comex_worker/security/secrets.py`, `tls.py` | Config/TLS/DPAPI failures as `ConfigError`/`TlsError` |
| Diagnostics | `src/comex_worker/observability/diagnostics.py` | Doctor checks, remediation and owner |
| CLI/services | `src/comex_worker/cli/app.py`, `services/` | Exit codes, service status/restart, logs |

## 7. External dependencies

- Conductor OSS 3.34.12 worker routes and retry/timeout authority; `update-v2` semantics and v1 fallback `[V]` `docs/architecture/architecture.md`, `docs/adr/0001-conductor-rest-transport.md`.
- Target Worker Management/APISIX/DB for auth/enrollment/heartbeat/runtime adapter; their availability and error semantics are platform dependencies `[P]` ComEx-Conductor failure recovery doc.
- Corporate Zscaler/proxy/CA/DNS and SQL Server availability (Corporate IT/DBA) `[V]` `docs/operations/corporate-dependencies.md`.
- Local filesystem space for state/artifacts, OS clock/NTP, OS service manager (SCM/systemd/Docker) `[V]` W-11/W-12/W-13.
- Remote S3 endpoint/credentials for artifact upload/delete `[V]` `storage/manager.py`.

## 8. Interfaces and integration contracts

**Error envelope (CLI/JSON/logs):** `{code, message, retryable, request_id, correlation_id, worker_id, timestamp, diagnostic_ref}`; messages are safe (no secrets/SQL/rows); `diagnostic_ref` is a 12-hex random reference correlated with logs `[V]` `core/errors.py`.
**Exit codes:** 0 success; 1 internal / SQL execution / storage / data processing; 2 validation / config; 3 SQL policy / authorization; 4 not found; 5 conflict / worker runtime / unhealthy (`host status --check`); 6 auth / TLS; 7 proxy / network / DB connection / query timeout / resource limit; 8 cancelled `[V]` `core/errors.py`, `docs/operations/runbook.md` §8. Doctor returns 1 for any failed check `[V]` `cli/app.py`.
**Task result statuses:** `COMPLETED`; `FAILED` when the error is retryable; `FAILED_WITH_TERMINAL_ERROR` when not; `CANCELED` during drain timeout; reason string includes code/message/diagnostic ref; Conductor owns subsequent retry policy `[V]` `runtime/worker.py`, `docs/architecture/architecture.md` Worker runtime flow.
**Conductor retry contract:** poll timeout capped 0..5000 ms; poll errors backoff; update retries for network/proxy/429/5xx (attempts = `update_retries` + 1, default 4) with backoff; no retry on 401/403/TLS; `update-v2` fallback to `POST /api/tasks` on 404/405; a lost/ambiguous update-v2 response (timeout/504/503 `ASSIGNMENT_PERSIST_FAILED`) must not be blindly retried as v2 — persist the result and deliver via v1 outbox with `claim_next=False`; outbox replay uses v1 with `claim_next=False`; no ack route in SDK 2.1.0 / Conductor 3.34.12 `[V]` contract / `[P]` client change `conductor/client.py`, brief §20.
**Target auth error contract:** worker sends `apikey`; 401 = missing/invalid/revoked credential; 403 = consumer restriction/worker not allowed/task type or ownership denial; 410 = expired enrollment (status/exchange); 409 = conflict/concurrent approve; 429 = rate limit; 503 = WM/DB/reconciler unavailable. Exact codes/bodies are owned by `error-contract` and `enrollment-contract`; worker must not auto-retry auth errors in a tight loop `[P]` `[O]`.
**Outbox schema:** `pending_updates(id, worker_id, task_id, workflow_id, payload_json, attempts, last_error_code, created_at, updated_at, UNIQUE(worker_id, task_id))`; replay loop selects up to 20 per worker; deletes on success; records attempts/error code on failure `[V]` `registry/store.py`, `runtime/worker.py` `_pending_reporter_loop`.
**Idempotency contract:** key precedence `idempotency_key` from task input, else `request_id`, else task ID; payload hash detects conflicting reuse; states acquired/completed/in_progress/conflict; stale reservation takeover after `idempotency_stale_seconds` (>= `max_task_seconds` + 300) `[V]` `runtime/worker.py` `_execute_one`, `registry/store.py`.
**Heartbeat/health target:** one heartbeat per supervisor instance (aggregate active/capacity across its `workers[]` entries) every 30 s / offline 90 s; response `rotation_requested`, `min_worker_version` (Worker Management server env `WM_MIN_WORKER_VERSION`, default 0.2.0 proposed, delivered in the response — not worker env), `upgrade_required` and `contract_version` trigger operator/worker action; local supervisor heartbeat remains `[P]` `[O]` heartbeat contract.

## 9. Data models and state transitions

**Worker runtime states:** `STARTING` -> `IDLE` <-> `BUSY`; any poll/transport failure -> `DEGRADED`; shutdown -> `DRAINING` -> `STOPPING` -> `STOPPED`; supervisor sets `UNHEALTHY` (live but stale heartbeat) or `CRASHED` (unexpected exit); readiness requires live process, fresh heartbeat, ready state and Conductor connectivity `[V]` `core/constants.py`, `runtime/worker.py`, `supervisor/status.py`.

```mermaid
stateDiagram-v2
  [*] --> STARTING
  STARTING --> IDLE
  IDLE --> BUSY: task assigned
  BUSY --> IDLE: done
  IDLE --> DEGRADED: poll/auth/TLS/network failure
  BUSY --> DEGRADED: poll failure
  DEGRADED --> IDLE: poll succeeds
  IDLE --> DRAINING: SIGTERM / STOP / DRAIN
  BUSY --> DRAINING: drain requested
  DRAINING --> STOPPING
  STOPPING --> STOPPED
  BUSY --> CRASHED: process exit
  IDLE --> UNHEALTHY: heartbeat stale
```

**Execution/idempotency states:** idempotency `acquired -> completed` (cached result) or `failed`; stale `in_progress` taken over; execution row records status/rows/bytes/timings/error `[V]` `registry/store.py`.
**Pending update lifecycle:** `stored -> retried -> deleted` on success (or deleted if payload invalid); invalid payload is dropped; attempts increment on failure; no TTL/attempt limit `[V]` `runtime/worker.py` `_pending_reporter_loop` `[O]` unbounded age risk.
**Target identity states:** enrollment `pending -> approved -> provisioning -> ready -> consumed`; `pending/approved/ready -> expired`; `pending -> rejected`; `pending/approved -> cancelled`; rotation replacement path; credential `pending -> active -> superseded/revoked`; worker lifecycle `provisioning -> active -> revoking -> revoked -> deregistered`; liveness separate online/offline/unknown. Canonical platform lifecycle: activation verification leaves the new credential `pending` and enrollment `ready`; only exchange makes the new credential `active` and worker `active`; rotation exchange marks the old credential `superseded` with the overlap window (default 300 s, minimum grace 30 s). Identity unit: one enrolled worker identity + one API key per supervisor instance/service/container; local `workers[]` entries are task-execution entries sharing that credential; multiple independent identities on one host require multiple instances/services/containers. `[P]` brief §67-69, enrollment/credential lifecycle docs, canonical reconciliation.
**Circuit breaker state:** closed -> open after threshold consecutive recorded failures -> half-open/closed after reset seconds by time check (implementation resets failures when reset_seconds elapsed) `[V]` `core/resilience.py`.

## 10. Configuration and environment variables

| Setting | Default | Role |
|---|---|---|
| `conductor.poll_timeout_ms` | 1000 | 0..5000; read timeout must exceed by >=1 s `[V]` |
| `conductor.update_retries` | 3 | Retries for update transport/5xx after first attempt `[V]` |
| `conductor.backoff_initial_seconds` / `backoff_max_seconds` | 1 / 30 | Update/backoff base (jitter 0.25) `[V]` |
| `conductor.circuit_failure_threshold` / `circuit_reset_seconds` | 5 / 15 | Breaker `[V]` |
| `conductor.connect_timeout_seconds` / `read_timeout_seconds` | 10 / 30 | Transport timeouts `[V]` |
| worker `poll_interval_ms` / `max_poll_interval_ms` | 1000 / 10000 (example 30000) | Empty-poll backoff bounds `[V]` |
| `supervisor.restart_initial_seconds` / `restart_max_seconds` / `stable_seconds` | 1 / 60 / 60 | Worker crash restart `[V]` |
| `supervisor.heartbeat_interval_seconds` / `heartbeat_stale_seconds` | 5 / 20 | Local liveness `[V]` |
| `supervisor.shutdown_timeout_seconds` | 30 | Drain grace; supervisor kills children at timeout+5 `[V]` |
| `limits.idempotency_stale_seconds` | 1800 | Must be >= max task + 300 `[V]` |
| `limits.max_task_seconds` | 900 | Task timeout cap `[V]` |
| `limits.min_free_disk_bytes` / `cleanup_interval_seconds` / `execution_retention_days` | 128 MiB / 300 s / 30 | Disk/maintenance/retention `[V]` |
| `limits.max_artifact_bytes` / `max_bytes` policy | 5 GiB / 256 MiB | Failure on limit `[V]` |
| service recovery (Windows) | restart 5 s, 15 s, 60 s, reset 86400 | SCM actions `[V]` |
| target heartbeat interval/offline | 30 s / 90 s | WM liveness `[P]` |
| target enrollment TTL / rotation window | 600 s / 15 min | Expiry and 410/409 outcomes `[P]` brief §10, §43 |

## 11. Authentication and authorization

- **401 (current Basic; target API key):** invalid/revoked credential -> `E_AUTH`, exit 6; nonretryable for update; poll marks DEGRADED and backs off; do not loop without delay `[V]` `conductor/client.py` `[P]` context.
- **403:** target consumer restriction/revoked worker/forbidden route/task type/ownership -> `E_AUTHORIZATION`, exit 3; fail closed; operator checks WM worker state, policy/delegated scope, route allowlist and API key version `[P]` brief §39, §50.
- **Revocation fails closed at adapter immediately even if APISIX config lags:** adapter checks active credential/DB state and denies; in-flight SQL cannot be undone; revocation does not cancel a running query unless operator kills task/process `[V]` brief §22 `[P]` ADR-0004.
- **Rotation:** new versioned consumer/key with overlap default 300 s (minimum grace 30 s); rotation request TTL 900 s; only exchange activates the new credential/worker and marks the old credential `superseded` with overlap; new key must work before old revoked; failure of new key keeps old; suspected compromise revokes immediately and re-enrolls; worker adopts new key atomically and swaps credential store; old 401 after overlap requires operator action `[P]` brief §43, W-03.
- **Enrollment expiry:** `pending/approved/ready` expire at TTL; approve after expiry -> 410; consumed/expired replay rejected; lost exchange response -> new enrollment and revoke orphan; no plaintext device secret stored `[P]` enrollment contract.
- **Credential loss:** missing credential file/DPAPI failure -> `E_CONFIG` start failure or 401; cannot recover an unknown key; operator revokes worker and re-enrolls; local state can be kept but host/worker identity changes if re-enrolled `[P]` `[O]` procedure.
- **Local authorization:** policy/template/destination checks fail closed; dest `allow_egress` required; TLS verification mandatory; no verification bypass on failure `[V]` `docs/adr/0007-authorization-and-trust.md`, `security/tls.py`.
- **Operator permissions:** human actions (approve/revoke/rotate) require Cloudflare Access + RBAC in WM; worker cannot manage identities; CLI supports current-key rotate/unregister `[P]` brief §45.

## 12. Error handling and failure scenarios

**Error taxonomy and default exit codes:**

| Code | Exit | Retryable default | Typical cause |
|---|---|---|---|
| `E_VALIDATION` | 2 | false | bad task input/schema |
| `E_CONFIG` | 2 | false | invalid config/route/missing pointer |
| `E_AUTH` | 6 | false | 401/SQL login failed |
| `E_AUTHORIZATION` | 3 | false | policy/403/DB permission |
| `E_NOT_FOUND` | 4 | false | unknown worker/resource/file |
| `E_CONFLICT` | 5 | false | duplicate supervisor/idempotency conflict |
| `E_SQL_POLICY` | 3 | false | disallowed SQL/table/function/template |
| `E_DB_CONNECTION` | 7 | true | SQL unreachable/pool timeout |
| `E_SQL_EXECUTION` | 1 | false (deadlock mapped true) | SQL failure |
| `E_QUERY_TIMEOUT` | 7 | true | query/cursor timeout |
| `E_RESOURCE_LIMIT` | 7 | false | row/byte/disk/task cap |
| `E_NETWORK` | 7 | true | DNS/connect/TCP/5xx/429/timeout |
| `E_PROXY` | 7 | true | proxy connect/DNS/timeout |
| `E_TLS` | 6 | false | cert/hostname/trust failure |
| `E_STORAGE` | 1 | true | staging/upload/delete/local path |
| `E_DATA_PROCESSING` | 1 | false | schema/encoding/serialization |
| `E_WORKER_RUNTIME` | 5 | false | supervisor/worker runtime/lifecycle |
| `E_CANCELLED` | 8 | false | drain/cancel |
| `E_INTERNAL` | 1 | false | unexpected internal |

`[V]` `core/errors.py`, `connectors/mssql/connector.py` `map_db_error`.

**Auth 401/403, revoked/rotated, enrollment expiry, credential loss:** see §11; target error mapping and loop suppression are contractual and must be validated against APISIX/WM `[O]`.

**Crash/restart:** unexpected worker exit -> supervisor marks CRASHED and restarts after jittered exponential backoff (1 s..60 s; attempts reset after 60 s stable); deliberate stop/drain does not restart; supervisor lock is released on process death; supervisor is itself restarted by OS service; in-flight tasks that lost their worker are redelivered by Conductor timeout/retry and go through idempotency cache/stale takeover `[V]` `supervisor/supervisor.py`, `supervisor/lock.py`, `docs/architecture/architecture.md` Supervisor and local registry.

**Outbox replay:** report failure stores exact payload; reporter retries every `max(0.5, min(5, heartbeat_interval))` seconds with v1 (`claim_next=False`) so it cannot claim new work; success deletes row; invalid payload dropped; failed attempts record `last_error_code` and break to retry later; outbox is not re-executed; if local state is lost, outbox and idempotency cache are lost and Conductor may redeliver, causing duplicate execution (read-only extracts rewrite deterministic artifact keys; downstream should dedupe by plan/request identity) `[V]` `runtime/worker.py`, `docs/adr/0003-local-registry-idempotency-outbox.md`, `docs/operations/runbook.md` §10.

**Conductor down:** poll transport/429/5xx -> `E_NETWORK`, worker DEGRADED, exponential backoff + jitter, circuit breaker on repeated 429/5xx; update retries then outbox; worker stays alive; recovers automatically; do not scale/duplicate work while unreachable `[V]` `conductor/client.py`, `runtime/worker.py`, `runbook.md` §10.

**WM/APISIX/DB down (target):** WM or DB unavailable -> registration/heartbeat/status 503, runtime adapter denies/returns 503/504, worker treats as retryable network/5xx (backoff/outbox, DEGRADED); APISIX down or bad config -> ingress 502/503; APISIX reconciler keeps last-known-good and rolls back bad file; revocation config failure -> adapter denies via DB immediately; admin path through APISIX to Conductor may still work. These target flows are not implemented in ComEx-Worker yet `[P]` brief §22, §54, ComEx-Conductor failure recovery doc `[O]`.

**Zscaler/proxy/TLS outage:** `E_PROXY`/`E_NETWORK` retryable; `E_TLS` nonretryable but poll loop still backs off with DEGRADED; update TLS failure -> outbox; operator fixes bundle/proxy, never disables verification; doctor gives owner/remediation `[V]` `conductor/client.py`, `security/tls.py`, `comex-infrastructure/docs/guildes/conductor-worker-connectivity.md` `[O]` live outage test.

**SQL outage:** connection/pool timeout retryable -> task `FAILED` (Conductor retries); query timeout retryable; deadlock/transient mapped retryable; TLS/auth/policy/permission nonretryable; broken connections discarded; pool recreates lazily; probe/doctor separate from tasks `[V]` `connectors/mssql/connector.py`, `tasks/executor.py` `[O]` real SQL outage.

**Disk full:** staging precheck `_check_disk` uses free minus expected minus `min_free_disk_bytes`; write ENOSPC (errno 28 or 122) -> `E_RESOURCE_LIMIT`; partial files aborted/removed; maintenance deletes expired artifacts and stale staging (>3600 s) each cleanup interval; SQLite/registry write failures when disk full can break state/idempotency/outbox writes (outbox store failure only logged) -> result loss risk; operator frees space or increases approved disk; no destructive auto-purge `[V]` `storage/manager.py`, `processing/artifacts.py`, `runtime/worker.py` `_maintenance_once` `[O]` state-volume full untested.

**Clock skew:** local wall clock affects TLS cert validity, artifact TTL (`expires_at`), idempotency stale, enrollment/rotation expiry and log times; poll/backoff use monotonic time; `diagnostic_ref`/timestamps ISO UTC; no doctor clock check exists today; target NTP requirement and skew check; skew can cause `E_TLS` (not yet valid/expired) and wrong 410/409 timing `[V]` `core/errors.py`, `storage/manager.py` `[O]` W-14/W-15.

**Version mismatch:** target WM checks `worker_version` against supported range and returns `min_worker_version` in heartbeat; contract version pinned by worker; Conductor SDK 2.1.0/3.34.12 compatibility tested (update-v2 fallback v1, poll timeout <=5000 ms); registry refuses unknown schema version; incompatible upgrades must roll back before state schema changes; current worker has no server-side version negotiation and unknown polled task types are logged and skipped (may leave task unacked until timeout) `[V]` `core/config.py`, `registry/store.py`, `tests/unit/test_conductor_contract.py` `[P]` brief §50, §56 `[O]`.

**Operator recovery procedures:**

| Symptom | Immediate action | Command / reference |
|---|---|---|
| Any connectivity/auth/SQL failure | Collect `doctor --json` under service identity; record `diagnostic_ref` | `comex-worker --config <path> doctor --json`; `runbook.md` §7 |
| Worker not ready / stale | Inspect host/worker state and recent executions | `host status`; `worker list`; `worker inspect <id>`; `logs --lines 200` |
| Incorrect/down service | Check OS service and restart; wait drain | `systemctl status/restart`; `service status`; `Start-Service`/`Restart-Service` |
| Conductor/WM outage | Do not scale/duplicate; wait recovery; outbox replays; monitor pending | `metrics`; `pending_updates`; `logs` |
| Zscaler/TLS | Verify bundle/root, proxy/DNS; fix trust; never verify=false | `openssl s_client`; doctor; `conductor-worker-connectivity.md` |
| SQL outage | DBA/network fix; check read-only login/TLS; retry after recovery | `sql probe`; doctor `sql_*` |
| Disk full | Free approved disk; maintenance removes expired artifacts; check state volume | `host inspect`; metrics |
| 401/403 (target) | Check WM worker/credential state, rotate/re-enroll or revoke; fix route policy | `register --rotate`; WM UI/API; contracts |
| Enrollment expired/lost | Start new enrollment (and revoke orphan); approve; exchange; restart | `comex-worker register`; WM |
| Lost credential | Revoke worker in WM; re-enroll; restore config if needed | WM revoke + `comex-worker register` |
| Upgrade failure | Stop instance, restore previous wheel/image and config, start, doctor; avoid schema downgrade | W-10/W-11/W-12/W-13 |

**Fail-closed behaviours (must not be relaxed):** TLS verification never disabled; disallowed SQL/tables/functions/templates rejected `E_SQL_POLICY`; destination not allowlisted/egress not approved rejected `E_AUTHORIZATION`; missing secret refs/config errors exit 2; DPAPI on non-Windows/decrypt failure `E_CONFIG`; revoked/expired credential rejected; unknown/invalid task schema rejected; task result ownership/type/state checked by adapter; quota/limit failures stop writing; no fallback to Basic or Service Tokens `[V]`/`[P]` `docs/security/threat-model.md`, brief §22.

## 13. Logging, monitoring and audit requirements

- Every failure logs safe error code/message, diagnostic_ref, retryable, worker/task/workflow/request/correlation IDs, attempt/backoff, component; never secrets/SQL/rows; redaction applies `[V]` `core/errors.py`, `core/redaction.py`, `runtime/worker.py`.
- Events of note: `worker.poll_failed`, `task.result_report_failed`, `worker.pending_report_failed`, `task.result_outbox_store_failed`, `worker.drain_timeout`, `worker.heartbeat_failed`, `task.cancelled`, `supervisor.started/stopping` `[V]` `runtime/worker.py`, `supervisor/supervisor.py`.
- Alerts: healthy workers = 0 for 5m; heartbeat age > stale; pending updates > 0 for 15m; auth/TLS failures; disk free below min; state/outbox growth; repeated restarts; target WM offline 90 s, revocation failures, reconciliation failures `[V]` `runbook.md` §9 `[P]`.
- Audit: local executions/idempotency/outbox; target WM audit for enroll/approve/rotate/revoke/authorization denials; operator recovery actions (revoke/re-enroll) should be audited in WM; local state not tamper-evident `[V]` `registry/store.py` `[P]`.
- Retain `diagnostic_ref` in tickets; correlate with server logs (APISIX/Traefik/WM) via request ID when target correlation lands `[P]`.

## 14. Performance and resource constraints

- Backoff+jitter prevents synchronized retry storms across workers; defaults initial 1 s, max 30 s for Conductor, 0.25 jitter; empty poll backoff 1 s..30 s example `[V]` `core/resilience.py`, `runtime/worker.py`.
- Update retries bounded (`update_retries` 0..10); outbox replay rate capped at 20 rows per loop per worker; v1 prevents claim amplification; no local re-execution `[V]` `runtime/worker.py`.
- Circuit breaker avoids hammering failing Conductor; reset seconds; threshold configurable `[V]` `core/resilience.py`.
- Drain timeout bounds task cancellation; supervisor kills children at shutdown_timeout + 5 s; systemd/Docker escalate after 45 s `[V]` `supervisor/supervisor.py`, W-12/W-13.
- Disk limits/cleanup bound state; outbox/registry growth under prolonged outage can fill state volume; no max outbox size/age; consider alert/backpressure `[V]` `registry/store.py` `[O]` retention for pending updates.
- Long SQL/artifact work holds concurrency slots/SQL connections; failures release slots and connections; idempotency prevents duplicate work but consumes local disk for cached results `[V]` `runtime/worker.py`.

## 15. Security considerations

- **Fail closed, never fail open:** auth/authz/TLS/policy/config errors stop or deny; no TLS bypass, no Basic fallback, no egress without approval `[V]` `docs/security/threat-model.md` `[P]` target.
- **Revocation semantics:** adapter denies new work immediately on revocation; in-flight SQL cannot be undone; operator can stop instance/kill task; local outbox may still contain results that are rejected (403/401) until credential fixed/revoked; do not leak results to unauthorized destinations `[P]` brief §22.
- **Replay/duplicate execution:** outbox replay is same result; idempotency caches completed outputs; stale takeover and local-state loss can re-execute read-only tasks; downstream dedupe by request/plan identity; procedure/side-effect approval is restricted read-only `[V]` `docs/adr/0003-local-registry-idempotency-outbox.md`, `docs/adr/0007-authorization-and-trust.md`.
- **Outbox data protection:** `pending_updates` may contain inline rows or manifest and task IDs; protect state volume ACLs/backups; do not include outbox in support bundles; clear on `unregister`/decommission per retention `[V]` `registry/store.py` `[P]`.
- **Credential/rotation:** never log/expose device secret/API key; atomic credential swap; old key overlap bounded; lost exchange response -> revoke orphan; stolen key impersonates worker until revoked (accepted risk) `[P]` ADR-0006, W-03.
- **Clock/time:** wrong clock breaks TLS/expiry; NTP required; no clock bypass `[V]`/`[O]`.
- **Operator recovery risk:** do not delete state volumes casually (loses idempotency/outbox); backup before destructive steps; cleanup/uninstall keeps state unless explicit `PURGE=1`/`down -v` `[V]` `install.sh`/`uninstall.sh` `[P]`.

## 16. Testing and acceptance criteria

**Existing evidence:** error codes/redaction/secrets tests; conductor client tests (auth/network/backoff/circuit/v1 fallback/count=0); runtime tests for auth degrade/recover and outbox; supervisor crash restart e2e; drain/cancel; idempotency completed/conflict/stale; TLS/proxy failure classification; storage/processing limits; acceptance matrix rows 12 and 13 (`worker/network failures recoverable` locally verified; Zscaler outage pending) `[V]` `tests/unit/test_errors_redaction_secrets.py`, `tests/unit/test_conductor_client.py`, `tests/integration/`, `tests/e2e/test_supervisor_e2e.py`, `tests/security/test_tls_proxy.py`, `docs/architecture/acceptance-matrix.md`.
**Gaps/untested:** target API-key 401/403/410/409/429/503 semantics and no-tight-loop behavior; WM/APISIX/DB outage; revocation fail-closed at adapter; rotation adoption/overlap expiry; enrollment expiry/lost exchange/credential loss; outbox unbounded age/auth failure; disk-full on state volume; clock skew; version mismatch handling; Windows service recovery/reboot; Zscaler outage; Conductor update ownership/stale attempt semantics (SDK has no attempt token/ack — residual stale-worker risk) `[O]` brief §50.
**Target acceptance criteria:** (1) revoked/invalid API key denied at gateway/adapter and worker enters controlled DEGRADED/backoff without tight loop; (2) WM/DB/APISIX/Conductor outages fail closed for runtime authorization, queue results in outbox and recover automatically; (3) rotation keeps old key until new works, fails back safely, revokes after overlap; (4) enrollment expiry/replay/expired exchange return documented 410/409/429 and no secrets leak; (5) crash/drain tests with active tasks produce cached/outbox/CANCELED outcome and no duplicate side effect; (6) disk full fails closed with cleanup; (7) clock skew/version mismatch detected/alarmed; (8) operator recovery runbook commands verified `[P]`.

## 17. Architecture decisions and alternatives

- ADR-0001/0003: async HTTPX with bounded retries, circuit breaker, v1 fallback for outbox, durable SQLite outbox/idempotency, no worker re-execution of SQL task `[V]`.
- Conductor remains retry/timeout authority: worker classifies retryable and reports; avoids retry amplification and duplicate side effects `[V]` `docs/architecture/architecture.md`, `docs/adr/0001-conductor-rest-transport.md`.
- Update-v2 with persisted next-task assignment is target; v1 fallback ensures compatibility; outbox never claims new work (`claim_next=False`) `[V]`/`[P]` brief §22.
- No ack endpoint: verified absent in SDK 2.1.0/Conductor 3.34.12; do not design around it; document stale-worker residual risk `[V]` brief §20, §50.
- Target fail-closed adapter and revocation in DB rather than waiting for APISIX reload; reconciler last-known-good; credentials encrypted `[P]` brief §41, §54, ADR-0004/0008.
- Alternatives rejected: exponential retries inside worker for SQL tasks (amplifies and duplicates), disk-spooled task queue on worker, ignoring outbox (loss), trusting APISIX key-auth alone for task ownership (insufficient), disabling TLS to recover connectivity (prohibited) `[P]` `[V]` ADR-0004/0007.

## 18. Open questions and technical blockers

1. **Conductor update ownership/attempt semantics:** 3.34.12 behavior for stale/retried tasks without attempt token/ack; adapter assignment record + same-worker stale-attempt residual; decide mitigation/validation `[O]` brief §50, §90.
2. **Target error mapping and retry policy:** exact APISIX vs WM 401/403/410/409/426/503 bodies, which are retryable, backoff for auth failures, and when to stop polling `[O]` error contract.
3. **Revocation/in-flight:** confirm operational procedure to stop/kill running SQL when immediate revocation is required; adapter cannot undo `[O]`.
4. **Lost exchange/credential loss:** finalize operator run, orphan revocation, local state/credential handling, and whether re-enrollment preserves host ID `[O]`.
5. **Outbox limits:** add max age/attempts/alerts or size guard; define behavior when credentials stay invalid; backup/restore procedure `[O]`.
6. **WM/APISIX/DB outage drills and evidence:** no integrated failure test for target stack; define failure injection and success criteria with ComEx-Conductor `[O]`.
7. **Disk-full state volume:** SQLite/outbox failure behavior and recovery; ensure no silent result loss; monitor free space `[O]`.
8. **Clock skew:** implement doctor/check; define NTP requirement and skew tolerance `[O]` W-14/W-15.
9. **Version negotiation:** resolved by platform ADR-0016: `WM_MIN_WORKER_VERSION=0.2.0`, no maximum bound in v1 (delivered to worker as response field `min_worker_version`; not worker env); heartbeat stays 200 with `upgrade_required=true`; runtime poll/update returns 426 `WORKER_VERSION_UNSUPPORTED`; worker stops claiming, stays `DEGRADED`, retains outbox results and surfaces upgrade/rollback guidance in status/doctor without restart loop. Contract mismatch: same-major drift warns, different major refuses claiming; exchange requires exact `1.0.0`. [V] contract / implementation / local tests. Current unknown task type handling (task left until timeout) remains current behavior.
10. **Windows service recovery/exit codes:** configure proper service error exit so SCM recovery acts on fatal errors `[O]` W-11.

## 19. Dependencies on other architecture documents

- Transport/runtime: [architecture.md](architecture.md) (W-00), [04-http-transport.md](04-http-transport.md), [05-worker-runtime.md](05-worker-runtime.md), [06-task-execution.md](06-task-execution.md), [07-concurrency-resource-control.md](07-concurrency-resource-control.md).
- Identity: [02-registration-client.md](02-registration-client.md), [03-credential-storage.md](03-credential-storage.md); platforms: [10-multi-instance-management.md](10-multi-instance-management.md), [11-windows-service.md](11-windows-service.md), [12-linux-systemd.md](12-linux-systemd.md), [13-docker-runtime.md](13-docker-runtime.md).
- Data/logs/connectivity: [09-large-data-processing.md](09-large-data-processing.md), [14-zscaler-compatibility.md](14-zscaler-compatibility.md), [15-logging-telemetry.md](15-logging-telemetry.md).
- Ops/security/acceptance: [../operations/runbook.md](../operations/runbook.md) §10, [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md), [../security/threat-model.md](../security/threat-model.md), [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md) rows 12-13, [../adr/0001-conductor-rest-transport.md](../adr/0001-conductor-rest-transport.md), [../adr/0003-local-registry-idempotency-outbox.md](../adr/0003-local-registry-idempotency-outbox.md), [../adr/0005-supervision-and-services.md](../adr/0005-supervision-and-services.md), [../adr/0007-authorization-and-trust.md](../adr/0007-authorization-and-trust.md).
- Platform contracts (sibling repo): `ComEx-Conductor/docs/contracts/error-contract.md`, `ComEx-Conductor/docs/contracts/enrollment-contract.md`, `ComEx-Conductor/docs/contracts/worker-runtime-contract.md`, `ComEx-Conductor/docs/contracts/heartbeat-contract.md`; platform failure recovery `ComEx-Conductor/docs/architecture/18-failure-recovery.md`, runtime authorization `ComEx-Conductor/docs/architecture/10-runtime-authorization.md`, credential lifecycle `ComEx-Conductor/docs/architecture/08-credential-lifecycle.md`.
- Existing connectivity troubleshooting: `comex-infrastructure/docs/guildes/conductor-worker-connectivity.md`.

## 20. Component owner and implementation boundary

**Owner:** Worker Runtime Agent (error/recovery behaviour) with Cross-platform Packaging Agent for service recovery; ComEx-Conductor owns gateway/adapter/WM error contracts and failure recovery; Corporate IT owns Zscaler/DNS, DBA owns SQL availability/grants, infrastructure owns backups/monitoring. **Implementation boundary:** ComEx-Worker owns error taxonomy, retry/backoff/circuit, idempotency/outbox, supervisor recovery, drain, doctor and worker recovery runbook. Platform owns identity/enrollment/rotation/revocation states and adapter ownership checks. This document is design and procedures only; no production code, configuration or deployment was changed.
