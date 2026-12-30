# W-05 - Worker Runtime

> **Current status (#56):** the worker runtime no longer polls or executes
> Conductor tasks and has no built-in task executor. Plugin runners perform all
> task polling and completion; the worker process provides lifecycle,
> heartbeat, status and maintenance for the assigned plugin task types.

## 1. Component identifier and name

`W-05` - Host supervisor, worker processes and runtime lifecycle. Includes the
new Worker Management (WM) heartbeat loop in addition to the existing local
supervisor heartbeat and Conductor poll loop.

## 2. Purpose and business objective

Run one or more worker processes per supervisor instance under a supervisor that
owns process isolation, capacity, locking, restart/drain and the local registry.
Each configured worker holds its own enrolled worker identity and API
key; its worker process polls Conductor and heartbeats to Worker Management as
that identity. The supervisor still owns lifecycle, state and local control;
the design keeps every worker outbound-only and independent of any inbound port. [V]
(architecture.md, ADR-0005) / [P] API key + WM heartbeat (v3 §5, §10; brief §49)

## 3. Scope and explicit non-scope

In scope: host supervisor and worker process lifecycle, registration state as
seen by the runtime, heartbeat loops (WM heartbeat vs local supervisor heartbeat
vs Conductor poll), graceful drain/shutdown, restart/backoff, crash recovery,
outbox/idempotency links, cancellation, version reporting/min version, multiple
instances, current-vs-target modules. [V]/[P]

Non-scope: enrollment protocol details (W-02), credential file format (W-03),
HTTP wire retries/TLS (W-04), task payload execution (W-06), concurrency math
(W-07), SQL policy (W-08), OS service packaging (W-11/W-12/W-13). [P]

## 4. Responsibilities

- Supervisor: singleton lock, persistent host identity, spawn/monitor/restart
  worker processes, desired state, control listener, local registry ownership. [V]
  ADR-0005.
- Worker: resolve its own worker credential, report version/capabilities, poll
  assigned task types, execute within limits, persist results/outbox, report to
  Conductor, heartbeat its own active/capacity counts, drain and exit. Each
  worker process has its own credential and heartbeat loop. [V]/[P]
- Runtime: enforce server-assigned identity (worker ID from credential) and
  configured task types/policies; honor `min_worker_version` and revocation. [P]
- Runtime: never dispatch from the local registry; Conductor remains the queue
  and source of truth. [V] architecture.md.

## 5. Component architecture diagram

```mermaid
flowchart TB
  subgraph Host[Corporate worker host]
    SVC[OS service: Windows SCM / systemd / Docker] --> SUP[Supervisor]
    CLI[CLI W-01] -->|loopback control + token| SUP
    SUP -->|spawn, stdin STOP/DRAIN, backoff| W1[Worker process A]
    SUP -->|spawn, stdin STOP/DRAIN, backoff| W2[Worker process B]
    SUP --- REG[(SQLite registry: hosts/workers/executions/idempotency/outbox/artifacts)]
    W1 --- REG
    W2 --- REG
    W1 --> CRED1[Slot credential record 1]
    W2 --> CRED2[Slot credential record 2]
  end
  W1 -->|poll/update-v2/v1 apikey| GW[APISIX worker gateway]
  W2 -->|poll/update-v2/v1 apikey| GW
  W1 -->|POST /heartbeat/v1 apikey (own identity)| WM[Worker Management]
  W2 -->|POST /heartbeat/v1 apikey (own identity)| WM[Worker Management]
  GW -->|adapter| CO[Conductor 3.34.12]
  WM --> DB[(PostgreSQL management DB)]
```

Solid lines show the target per-worker identity topology; API-key auth and WM
heartbeat are implemented per worker, with legacy supervisor rollup only
when an old instance credential exists. Current migration fallback may use
Traefik → Nginx worker-edge → Conductor Basic credentials [V]
(architecture.md; brief §16-§17).

## 6. Internal module structure

| Module | Responsibility | Status |
|---|---|---|
| `supervisor/supervisor.py` | Spawn/monitor/restart, drain, control HTTP server | [V] |
| `supervisor/control.py` | Loopback client/server, token auth | [V] |
| `supervisor/status.py` | Derived host/worker views and readiness | [V] |
| `supervisor/launcher.py` | Ensure supervisor for CLI actions | [V] |
| `runtime/worker.py` | Poll loop, slots, heartbeat, drain, outbox, idempotency | [V] |
| `runtime/worker_process.py` | Worker process entry (`python -m ...`) | [V] |
| `conductor/client.py` | Conductor poll/update | [V] API-key changes [P] |
| `runtime/heartbeat.py` (new) | WM heartbeat loop/body/response state | [P] |
| `credentials/` (new) | Resolve/unwrap credential at startup | [P] |
| `registration/` (new) | Enrollment/rotation CLI; runtime consumes result | [P] |
| `core/identity.py` | `state_dir/host.json` persistent host ID | [V] |
| `registry/store.py` | SQLite WAL metadata/idempotency/outbox | [V] |
| `services/` | Windows pywin32 SCM / Linux systemd | [V] |

## 7. External dependencies

- Conductor 3.34.12 via APISIX adapter: poll, update-v2, update-v1. [V]
  Conductor contract; [P] gateway.
- Worker Management `POST /heartbeat/v1` with API key; response carries
  `server_time`, `offline_after_seconds`, `rotation_requested`, `min_worker_version`.
  [V] brief §49 / [O] exact schema by platform contract.
- Credential store (W-03) for worker identity/API key. [P]
- OS service manager (Windows SCM/systemd) or Docker entrypoint. [V]
- SQLite registry file under `state_dir`; OS advisory lock. [V]

## 8. Interfaces and integration contracts

### 8.1 Three independent heartbeat/traffic loops

| Loop | Interval | Reader | Purpose | Status |
|---|---|---|---|---|
| Conductor poll | long-poll timeout `conductor.poll_timeout_ms` (0-5000 ms; default 1000), empty-poll backoff 1-30 s | Conductor via adapter | Claim work; connectivity signal | [V] |
| Local supervisor heartbeat | `supervisor.heartbeat_interval_seconds` default 5 s; stale at `heartbeat_stale_seconds` default 20 s | Local supervisor registry/status | Detect hung/UNHEALTHY worker process; readiness | [V] |
| WM heartbeat | Server-advertised interval 30 s (`heartbeat_interval_seconds`); offline after 90 s (`offline_after_seconds`) | Worker Management | Worker health/liveness, version, capacity, rotation hint, min version | [V] heartbeat contract §6 / [P] impl |

These must remain separate: a failure of one must not silently clear the other.
WM heartbeat is self-reported liveness, not proof of host identity. [V] v3 §5;
brief §49.

### 8.2 WM heartbeat (target)

`POST https://worker.hecvncomex.com/heartbeat/v1` (fixed `WORKER_HEARTBEAT_URL`)
with `apikey` header, body
≤16 KiB, strict schema (unknown fields -> 400 `INVALID_INPUT`): [V] heartbeat
contract §1-§2 / [P] impl

```json
{"worker_version":"0.2.0","platform":"windows","state":"running",
 "active_tasks":2,"capacity":4,"instance_id":"inst-01",
 "host_id":"CORP-PC-01","service_name":"comex-worker-sql-01"}
```

Required: `worker_version` (SemVer, self-reported), `platform`
(`windows|linux|darwin|docker`; Docker containers report `docker` explicitly), `state` (`starting|running|draining|degraded|
stopped`), `active_tasks` (0..1000, <=`capacity`), `capacity` (0..1000,
configured concurrency). Optional: `instance_id`, `host_id`, `service_name`, and `plugins` (installed plugin inventory from the local installed record, max 32 entries of `id`, `repo`, `commit`, `task_types`, `entry_point`; omitted when no installed record exists; `[]` when the record is explicitly empty; never includes installed-record extras, secrets or host paths).
No `worker_id`, top-level `task_types`, secrets or arbitrary metadata; worker ID is
derived server-side from the authenticated consumer. [V] contract §2
Identity unit: one heartbeat loop per worker; `active_tasks` and
`capacity` are that worker's counts and each heartbeat is sent with the worker's
credential and server-issued worker ID. Sibling workers send their own heartbeats. [P] canonical identity unit

Response 200: `{worker_id, server_time, heartbeat_interval_seconds (30),
offline_after_seconds (90), rotation_requested, min_worker_version (0.2.0),
contract_version (1.0.0), upgrade_required}`. [V] contract §3

State mapping: local `STARTING` -> `starting`; `IDLE|BUSY` -> `running`;
`DEGRADED` -> `degraded`; `DRAINING` -> `draining`; `STOPPING|STOPPED` ->
`stopped`. Initial heartbeat after credential load and on transition to
`running`; send immediately on drain/stopped where practical. Heartbeat
scheduling uses the server-advertised interval and monotonic clock; if local-
server skew >60 s warn (never use client time for auth). [V] contract §2, §6 /
[P]

### 8.3 Startup sequence

1. Supervisor acquires singleton lock and loads/creates `host.json` identity
   (fail closed if config `host.id` mismatches). [V]
2. Spawns worker process with config path, worker ID, host ID, concurrency and
   stdin control. [V]
3. Worker resolves credential (W-03); if missing/invalid, exits with clear
   `E_AUTH`/`E_CONFIG`; supervisor reports state and backs off/restarts per
   policy (no tight loop). [P]
4. Supervisor/instance starts one WM heartbeat loop and each worker entry starts
   its Conductor poll loop and registers a local worker row (`STARTING` →
   `IDLE/BUSY`). [V] local; [P] WM loop.
5. First heartbeat response: if `upgrade_required=true` / `worker_version` below
   `min_worker_version`, stop claiming tasks (runtime adapter also returns 426
   `WORKER_VERSION_UNSUPPORTED`), continue heartbeat so the platform still sees
   the worker, and surface upgrade warning in `status`/`doctor`; do not loop
   against runtime. [V] contract §3, §7 / [P]
6. `rotation_requested` response: surface to operator; rotation itself is W-02
   (`register --rotate`); old key stays valid until new key activation/overlap;
   runtime may log/status rotation flag but does not rotate autonomously. [V]
   heartbeat contract §7 / [P]

### 8.4 Graceful drain and shutdown

- Supervisor sends `DRAIN`/`STOP` via stdin; worker sets `_drain_requested`,
  stops polling new tasks, waits for active tasks up to
  `supervisor.shutdown_timeout_seconds` (default 30), then cancels and stores
  `CANCELED` result in outbox. [V] `runtime/worker.py:243-311`.
- During drain, the instance heartbeat sends state `draining` (env acceptance
  requires immediate state-change heartbeat where practical); on exit `stopped`
  if sent before shutdown, best effort. [V] heartbeat contract §2, §6 / [P]
- Supervisor waits `shutdown_timeout_seconds + 5` before terminate/kill. [V]
  architecture.md.
- On exit, worker updates local registry status `STOPPED`, process_alive false;
  final heartbeat best effort (bounded timeout, no blocking shutdown). [V]/[P]
- Intentional stop/drain is not a crash and is not restarted. [V]

### 8.5 Retry, backoff and crash recovery

- Poll/transport errors: exponential backoff with jitter, worker stays
  `DEGRADED`, recovers automatically. [V]
- Unexpected worker exit: supervisor records `CRASHED`, restarts with jittered
  exponential backoff (`restart_initial_seconds` 1 → `restart_max_seconds` 60,
  reset after `stable_seconds` 60). [V]
- Worker crash mid-task: in-flight task lost locally; Conductor retry/timeout
  policy redelivers; adapter assignment reconciliation; worker idempotency
  outbox prevents duplicate reporting where persisted. [V] ADR-0003; [P] adapter.
- Outbox: failed result reports persisted in `pending_updates` and retried by
  background reporter via v1 (`claim_next=False`) without re-execution. [V]
- WM heartbeat failure: one attempt per interval; on 5xx/network retry after
  min(interval, 10 s) with jitter up to 2 attempts, then next interval; does not
  crash worker or block task polling/updates; platform marks worker offline
  after 90 s from last accepted heartbeat (server clock). [V] contract §7 / [P]
- 401 from gateway (revoked/invalid key) or 403 `WORKER_NOT_ACTIVE`: stop
  heartbeat/runtime, surface revoked/unauthorized; do not delete local
  credential automatically (confirmed revoke/operator action; W-02/W-03). [V]
  heartbeat contract §7 / [P]
- Local SQLite busy/lock errors: WAL + busy timeout; fail task/report path
  safely. [V]
- Clock skew: server ignores client clock; response `server_time` compared to
  local clock, warn >±60 s in status/doctor; heartbeat scheduling uses monotonic
  client clock and never skips on local clock jumps. [V] contract §6 / [P]

### 8.6 Version reporting and minimum version

- Worker reports `worker_version` (package `VERSION` = `0.2.0`) in enrollment
  metadata and heartbeat, and pins contract `1.0.0` in exchange validation,
  credential metadata, `comex-worker version` and status output. Platform
  returns `min_worker_version` (`0.2.0`; Worker Management env
  `WM_MIN_WORKER_VERSION`, delivered in the response — not a worker env),
  `contract_version` (`1.0.0`) and `upgrade_required`. Supported window:
  worker `>= 0.2.0`, no exclusive upper bound in v1 (`WM_SUPPORTED_WORKER_MAX`
  unset). [V] contract README §6 / platform ADR-0016
- If local version is below `min_worker_version` or the platform sets
  `upgrade_required`: heartbeat stays 200; worker persists
  `claiming_allowed=false`; runtime stops claiming and stays `DEGRADED` while
  the supervisor heartbeat continues (no restart loop); `status`/`doctor` show
  version/upgrade guidance. Runtime poll/update 426
  `WORKER_VERSION_UNSUPPORTED` has the same stop-claiming effect and retains
  results in the outbox for post-upgrade replay. [V] contract §3, §7; error
  contract §3 / implementation
- Contract-version mismatch policy: enrollment exchange requires exact pinned
  contract `1.0.0` and refuses any other or missing value; heartbeat same-major
  minor/patch drift (for example `1.1.0`) warns and keeps claiming allowed; a
  different major or unparseable `contract_version` refuses task claiming
  (`claiming_allowed=false`, no restart loop). [V] implementation / tests
  `tests/unit/test_versioning.py`, `tests/unit/test_heartbeat.py`
- Worker upgrade/rollback is operator-driven per instance (drain/stop, back up
  state/config, replace artifact, run `doctor`, start; roll back only within
  the supported window and compatible state schema); see
  `docs/operations/runbook.md` §5/§6/§10-§11 and ADR-0010 §4. [V] runbook /
  ADR-0010
- Version comparison is SemVer `MAJOR.MINOR.PATCH` (optional pre-release/build
  per request regex); worker parses and compares versions consistently in
  `core/versioning.py`. [V] contract §3 request fields / implementation

### 8.7 Registration state at runtime

| Local state | Meaning |
|---|---|
| `unregistered` | No credential record / no server worker ID; runtime refuses to poll |
| `enrolling` | CLI registration in progress; runtime not started |
| `registered` | Credential active; runtime polls/heartbeats |
| `rotating` | CLI rotation in progress; old key still valid/overlap |
| `revoked` | Server rejected key (401) or operator revoked; polling stopped |
| `deregistered` | Unregister complete; local credential wiped |

Platform worker lifecycle (authoritative): `provisioning → active → revoking →
revoked → deregistered`; failure variants `failed`. Liveness is separate:
`online` if `last_seen_at` within threshold and lifecycle `active`; else
`offline`/`unknown`. [V] brief §67-§70.

### 8.8 Multiple instances

Each configured worker enrolls separately and gets its own server-issued
worker ID and API key/credential record. One supervisor instance hosts several
workers with one config, state dir, control port and log file; a separate
instance/service/container adds a separate state/control boundary. Host ID
(`host.json`) is shared host metadata, not worker identity. [V] v3 §10; [P] layout.

| Per instance | Value |
|---|---|
| instance ID | local config key (e.g. `win-sql-01`, `win-sql-02`) |
| worker ID | server-issued UUID (one per worker enrollment) |
| credential | one record per worker under W-03 path `credentials/<instance>/workers/<worker_id>/` |
| state dir | `state_dir/<instance>` or configured distinct path |
| control port | distinct loopback port (`8765`, `8766`, ...) |
| service name | `comex-worker` single or `comex-worker-<instance>` |
| concurrency/task types | per-instance config, host limits enforce totals |

## 9. Data models and state transitions (where applicable)

Local runtime states: `STARTING → IDLE ⇄ BUSY`; `DEGRADED` on poll/auth/
transport failures (recovers to IDLE/BUSY); `DRAINING → STOPPING → STOPPED`;
supervisor-derived `UNHEALTHY` (process alive, stale heartbeat) and `CRASHED`
(process exited unexpectedly). Readiness requires fresh heartbeat, live process,
IDLE/BUSY and Conductor connectivity. [V] architecture.md; `supervisor/status.py`.

Target adds `INCOMPATIBLE` (below min version) and `REVOKED`/auth-blocked
operational states; exact names to be confirmed. [P]/[O]

## 10. Configuration and environment variables

| Setting | Default | Status |
|---|---|---|
| `host.state_dir`, `host.id`, `host.queries_dir`, `host.service_account` | required/optional | [V] |
| `supervisor.max_workers` / `max_concurrent_tasks` / `max_sql_connections` | 8 / 32 / 32 | [V] |
| `supervisor.heartbeat_interval_seconds` / `heartbeat_stale_seconds` | 5 / 20 | [V] local only |
| `supervisor.shutdown_timeout_seconds` | 30 | [V] |
| `supervisor.restart_initial_seconds` / `restart_max_seconds` / `stable_seconds` | 1 / 60 / 60 | [V] |
| `supervisor.control_host` / `control_port` | `127.0.0.1` / 8765 | [V] |
| `supervisor.memory_max_mb` | none | [V] |
| `conductor.base_url` / `auth_mode` / `credential_ref` | see W-04 | [V]/[P] |
| `heartbeat.interval_seconds` (proposed local default; server response authoritative) | 30 | [P] |
| `heartbeat.offline_after_seconds` (server response, default 90) | 90 | [P] |
| `WM_HEARTBEAT_INTERVAL_SECONDS` / `WM_HEARTBEAT_OFFLINE_AFTER_SECONDS` / `WM_MIN_WORKER_VERSION` / `WM_CONTRACT_VERSION` | 30 / 90 / 0.2.0 / 1.0.0 | platform Worker Management server env (C-16 canonical), NOT worker env; values delivered to worker via runtime responses (heartbeat response carries `heartbeat_interval_seconds`, `offline_after_seconds`, `min_worker_version`, `contract_version`); [V] contract |
| `registration.worker_id` | server-issued | [P] |
| `limits.max_task_seconds`, `idempotency_stale_seconds`, etc. | see W-07 | [V] |
| fixed `~/.comex/config.yaml`; fixed worker env URLs: `CONDUCTOR_SERVER_URL=https://worker.hecvncomex.com/api`, `WORKER_MANAGEMENT_URL=https://conductor.hecvncomex.com/workers`, `WORKER_REGISTRATION_URL=https://worker.hecvncomex.com/registration`, `WORKER_HEARTBEAT_URL=https://worker.hecvncomex.com/heartbeat/v1` (config `conductor.base_url`, `registration.management_url`, `registration.base_url`, `conductor.heartbeat_url`) | config | [V] fixed config path; [V] fixed endpoints validated against canonical |

Worker config uses the fixed worker env endpoints directly and validates they
match the canonical endpoints; it does not derive URLs from platform `WM_*` env
at runtime. Platform `WM_WORKER_BASE_URL`/`WM_PUBLIC_BASE_URL` are Worker
Management server configuration used to generate the exchange response URLs and
`verification_uri`; they must agree with the fixed worker endpoints, and the
exchange response URLs must match them. Current code uses `CONDUCTOR_SERVER_URL`
(it always did); the target adds API key transport. [P]

## 11. Authentication and authorization

- Worker poll/update/heartbeat: API key header `apikey` (APISIX key-auth);
  platform derives worker identity from the authenticated consumer; one
  `apikey`/credential per worker; each worker process sends its own key and
  `workerid`/`workerId` must equal that worker's server-issued worker ID. [V] v3 §5 / [P] worker code.
- Local CLI/supervisor control: loopback + per-start random `X-Comex-Token`
  from mode-0600 file; `/health` and `/metrics` unauthenticated on loopback. [V]
- Enrollment device secret only in CLI registration process (W-02); runtime
  never handles device secret after exchange. [P]
- SQL/artifact credentials resolved as secret references; never in task payload. [V]
  ADR-0007.

## 12. Error handling and failure scenarios

| Scenario | Behavior |
|---|---|
| Host identity/config mismatch | Fail closed at startup (`E_CONFIG`); no identity fork. [V] |
| Second supervisor on same host/state | Blocked by OS singleton lock. [V] |
| Worker exceeds heartbeat stale threshold | Supervisor marks `UNHEALTHY`; readiness false. [V] |
| Worker crash | Supervisor `CRASHED`, backoff restart; Conductor retry policy. [V] |
| Conductor/gateway down | Poll backoff, `DEGRADED`; outbox retains results; heartbeat continues. [V]/[P] |
| Worker Management down | Heartbeat fails (retry); task polling/execution may continue; platform marks offline. [P] |
| API key revoked (401) or 403 `WORKER_NOT_ACTIVE` | Stop heartbeat/polling; mark revoked/auth failure; log; operator re-enrolls/rotates. [V] contract / [P] |
| Credential missing/corrupt | Worker exits with `E_AUTH`/`E_CONFIG`; supervisor does not tight-loop; doctor shows fix. [P] |
| Version below minimum | Heartbeat 200 `upgrade_required`; runtime 426 `WORKER_VERSION_UNSUPPORTED`; stop claiming tasks; operator upgrades. [V] contract / [P] |
| Drain timeout | Cancel active tasks, persist `CANCELED` outbox, exit. [V] |
| Outbox report fails repeatedly | Retained in `pending_updates`; metrics/logs show pending count; no re-execution. [V] |
| Rotation requested | Heartbeat response flag surfaced; operator runs rotation; old key remains valid during overlap. [P] |
| Clock skew | TLS may fail (reported as TLS); heartbeat server_time available for diagnostics. [P] |

## 13. Logging, monitoring and audit requirements

- Structured JSON logs with `host_id`, `worker_id`, `task_id`, `workflow_id`,
  `request_id`/`correlation_id`, event name, status, error code, diagnostic_ref.
  [V] existing structlog contextvars; [P] add WM heartbeat fields/request id.
- Events: startup, poll error/recovery, task start/success/failure/cancel,
  outbox enqueue/delivery/failure, heartbeat failure/recovery, drain, shutdown,
  credential resolution, version incompatibility, revocation. [V]/[P].
- Existing Prometheus metrics on supervisor `/metrics` and `comex-worker metrics`
  include workers running/healthy, states, active tasks, throughput, heartbeat
  age, pending updates, latency quantiles. [V] architecture.md.
- Target metrics: WM heartbeat age/success, credential version, enrollment
  state, min-version refusal, auth failures. [P]
- Platform audit/health stored in management DB (`worker_health`); heartbeat
  timestamps/state are server-recorded. [V] brief §49, §51.

## 14. Performance and resource constraints

- One supervisor + one process per configured worker; defaults bounded
  (`max_workers` 8, `max_concurrent_tasks` 32, `max_sql_connections` 32). [V]
- Heartbeat every 30 s adds one small HTTPS POST per supervisor instance
  (aggregate across its `workers[]` entries); negligible. [P]
- No busy loops: empty polls/backoff; supervisor restart backoff; drain waits.
  [V]
- Worker crash does not take down other worker processes; supervisor isolation. [V]
- Windows/Linux/Docker: service/container restarts supervisor on failure;
  systemd `Restart=on-failure`, SCM recovery, Docker restart policy. [V] runbook.

## 15. Security considerations

- Outbound HTTPS/1.1 only; no inbound port; loopback control listener only. [V]
- Supervisor never shares memory with workers; stdin control and process
  isolation. [V] ADR-0005.
- Per-worker API keys limit blast radius of one credential; worker ID is
  server-issued not user-chosen; adapter enforces ownership. [P]
- Revocation: adapter denies immediately (DB check) even if APISIX config lags;
  worker sees 401/403. Revocation cannot undo in-flight SQL. [V] brief §22 / [P]
- Heartbeat is self-reported liveness, not host proof; do not use for
  authorization decisions. [V] v3 §5.
- No LLM inside worker; task input treated as data. [V] threat model.
- Local state/token/log protections (0700/0600, ACLs). [V] threat model.

## 16. Testing and acceptance criteria

Current: `tests/integration/test_supervisor_guards.py`, `tests/integration/
test_runtime.py`, `tests/e2e/test_supervisor_e2e.py` (two workers, drain/cancel,
crash restart), `tests/integration/test_control_plane.py`, `tests/e2e/test_cli.py`.
[V] Acceptance matrix items 4, 5, 13. Live gateway/Zscaler pending. [V]

Target acceptance: [P]

1. Each worker with its W-03 credential starts, sends its own heartbeat
   with API key, polls with its canonical worker ID, and reports healthy online
   in WM.
2. Heartbeat failure/interval recovery: missed heartbeats mark offline after
   90 s server-side; recovery resumes; task execution unaffected.
3. 401 key response stops polling and surfaces revoked status within one backoff.
4. `min_worker_version` above local version gives heartbeat 200 with
   `upgrade_required=true`, runtime 426; stops task claiming; upgrade message in
   doctor/status. [V] local tests `tests/unit/test_heartbeat.py`,
   `tests/integration/test_runtime.py`
5. Rotation request flag surfaced; after CLI rotation, runtime uses new key
   after adoption/restart; old key valid during overlap.
6. Two instances on one host: separate worker IDs/credentials/state/ports;
   stopping one does not stop the other.
7. Graceful drain preserves active task completion within timeout and stores
   CANCELED outbox on timeout.
8. WM down does not crash worker; heartbeat retries; outbox depth/metrics visible.
9. All existing supervisor/runtime tests continue to pass (no regression on
   local registry/control behavior).

## 17. Architecture decisions and alternatives

- Keep one host supervisor + isolated worker processes (ADR-0005) rather than
  one process per host or OS-native threads; supervisor owns lifecycle and local
  registry. [V]
- Separate WM heartbeat from Conductor poll and local supervisor heartbeat: each
  has different consumer, failure semantics and intervals. [V]/[P]
- Conductor stays workflow authority; WM owns worker registry/health but does
  not dispatch tasks. [V] v3 §5; platform ADR-0009.
- Heartbeat via short HTTPS POST rather than long-lived connection/WebSocket:
  proxy-friendly, stateless, matches v3. [P]
- Slot identity server-issued; local `workers[].id` is the worker label and each
  worker enrolls separately. One enrolled identity + one API key per worker;
  several workers share a host supervisor/config while keeping independent
  credentials, rotation and revocation. [P]

## 18. Open questions and technical blockers

1. Contract 1.0.0 is the pinned baseline; heartbeat fields/state enum are
   defined there and must be re-validated on any contract revision. [V]
2. Resolved by ADR-0010: stop Conductor polling and WM heartbeat on 401/403,
   surface `revoked`/`DEGRADED` in status/doctor and use bounded backoff;
   resume only after the credential record changes or operator restart. Never
   auto-delete the credential or tight-loop restarts. [V]
3. Resolved: below minimum version the worker stays alive sending heartbeat
   `upgrade_required`, stops runtime claiming and remains `DEGRADED` until an
   operator upgrades/restarts; the supervisor does not exit or restart-loop.
   [V] contract / ADR-0010 / implementation
4. Resolved by ADR-0010: hot reload at the next credentialed request; no
   supervisor restart for default stores. `rotation_requested` remains
   informational only. [V]
5. How `worker_id` is stored/updated in config after enrollment (conflict with
   local instance IDs; multi-instance naming); resolved identity unit is one
   credential per supervisor instance shared by its `workers[]` entries; exact
   config field shape remains open. [V] heartbeat contract §6 / [O] config shape
6. Whether host ID is sent in heartbeat (`host_id` self-reported metadata) and
   how it maps to existing `host.json`; contract allows optional `host_id`,
   `instance_id`, `service_name` only. [V] contract §2 / [O] mapping
7. Conductor 3.34.12 update ownership/stale attempt semantics without ack/attempt
   token (shared blocker). [O] brief §50.
8. Windows service account DPAPI access to credential (W-03 open question). [O]
9. Heartbeat `capacity` is defined as configured concurrency capacity and
   `active_tasks <= capacity`; confirm reporting when draining. [V] contract §2 /
   [O]
10. `platform` field: heartbeat/enrollment enum is `windows|linux|darwin|docker`;
    platform enum maps Docker containers to `docker` explicitly (via config or
    container detection), never host-detected `linux`. Resolved target rule;
    implementation validation open. [V] contract §2 / [P]
11. `instance_id`, `host_id`, `service_name` optional heartbeat fields: map from
    existing config instance key / `host.json` / OS service name; values defined
    per instance (Docker container/service name); live validation open. [V] contract §2 / [P]/[O]

## 19. Dependencies on other architecture documents

- W-00 [architecture.md](architecture.md) - implemented supervisor/runtime.
- [01-cli-design.md](01-cli-design.md) - start/stop/status commands.
- [02-registration-client.md](02-registration-client.md) - enrollment/rotation.
- [03-credential-storage.md](03-credential-storage.md) - credential resolution.
- [04-http-transport.md](04-http-transport.md) - heartbeat/poll transport.
- [06-task-execution.md](06-task-execution.md) - tasks, outbox, idempotency.
- [07-concurrency-resource-control.md](07-concurrency-resource-control.md)
- [11-windows-service.md](11-windows-service.md), [12-linux-systemd.md](12-linux-systemd.md), [13-docker-runtime.md](13-docker-runtime.md)
- Platform `ComEx-Conductor/docs/architecture/12-worker-heartbeat-monitoring.md`,
  `ComEx-Conductor/docs/contracts/heartbeat-contract.md`,
  `ComEx-Conductor/docs/architecture/10-runtime-authorization.md`.
- Existing [../operations/runbook.md](../operations/runbook.md),
  [../security/threat-model.md](../security/threat-model.md),
  ADR-0005 [../adr/0005-supervision-and-services.md](../adr/0005-supervision-and-services.md),
  ADR-0003 [../adr/0003-local-registry-idempotency-outbox.md](../adr/0003-local-registry-idempotency-outbox.md).

## 20. Component owner and implementation boundary

Owner: Worker Runtime / Cross-platform Packaging. Boundary: `supervisor/`,
`runtime/`, new heartbeat module, credential resolution hook, local registry
schema if needed. No platform task scheduling or gateway code. [P]
