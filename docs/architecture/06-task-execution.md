# W-06 - Task Execution

> **Current status:** built-in task execution was removed in #56. The worker
> ships with zero built-in task definitions; every task type is declared by an
> installed plugin and runs through a plugin runner process using the plugin
> runtime API. `runtime/worker.py` provides lifecycle, heartbeat and maintenance
> only and never polls or executes Conductor tasks; shared SQL, artifact,
> transform, storage and registry services remain for plugins. The module and
> contract sections below describe the shared services and the plugin delivery
> path unless marked historical.

## 1. Component identifier and name

`W-06` - Task dispatch, validation, execution and result reporting
(`runtime/worker.py` slots, `tasks/`, `conductor/client.py`).

## 2. Purpose and business objective

Execute only assigned, schema-validated, policy-approved tasks returned by
Conductor through the Worker Management adapter, and report exactly one result
per task claim without data loss or silent duplication. Conductor remains the
workflow and retry authority; the worker is an at-least-once execution consumer
with local idempotency and a durable result outbox. [V] architecture.md,
ADR-0003 / [P] adapter ownership rules (v3 §5, brief §49-§50).

## 3. Scope and explicit non-scope

In scope: task dispatch from poll responses, payload validation, task types and
handlers, execution state, result reporting (`update-v2`/`update-v1`), outbox
semantics, claim-next risk, at-least-once idempotency, timeout/cancellation,
large-output artifact references, audit/log correlation, tests. [V]/[P]

Non-scope: Conductor workflow definition, scheduling and retry policy; adapter
task-assignment persistence and authorization (platform W-10/C-06); SQL policy
internals (W-08); artifact writer/storage (W-09); heartbeat (W-05).

## 4. Responsibilities

- Accept tasks only from authenticated poll responses; verify task type is in
  configured/allowed set and no duplicate task ID is already active. [V]
- Validate input against typed Pydantic models and resource/policy bindings
  before any SQL or artifact operation. [V]
- Reserve idempotency, execute once, persist outcome/artifact, then report. [V]
- Report TaskResult via `POST /api/tasks/update-v2` (claim next) or `POST
  /api/tasks` (v1, no claim) and handle returned next task. [V]/[P]
- Persist failed result delivery in `pending_updates` and retry with v1. [V]
- Handle cancellation/drain and task timeouts safely. [V]
- Return artifact references only for large results; never exceed inline caps. [V]

## 5. Component architecture diagram

```mermaid
sequenceDiagram
  participant W as Worker
  participant C as Conductor client (W-04)
  participant A as WM adapter
  participant R as SQLite registry (idempotency/outbox)
  participant E as Executor + SQL policy (W-08)
  W->>C: GET /api/tasks/poll/batch/{taskType}?count=N&timeout=ms
  C->>A: apikey; workerid=canonical
  A->>A: authorize worker/task type; persist assignment; forward poll
  A-->>W: Task[] (taskId, workflowInstanceId, inputData, ...)
  W->>R: reserve idempotency (key, payload hash, token)
  alt completed duplicate
    W->>C: report cached result (no execution)
  else new task
    W->>E: validate payload/policy/destination; execute
    E-->>W: output or error
    W->>R: persist artifact manifest/result/complete idempotency
    W->>C: POST /api/tasks/update-v2 (TaskResult)
    C->>A: apikey; validate ownership/status; forward
    A->>A: persist assignment for returned next task before returning
    A-->>W: 204 or next Task (claim-next)
    opt delivery failure
      W->>R: upsert pending_updates(task payload)
      R->>C: background reporter POST /api/tasks (v1, no claim)
    end
  end
```

## 6. Internal module structure

| Module | Responsibility | Status |
|---|---|---|
| `conductor/models.py` | `ConductorTask`, `TaskResultPayload` fields/statuses | [V] |
| `runtime/worker.py` | Lifecycle, heartbeat, status, artifact maintenance | [V] |
| `tasks/models.py` | Shared SQL/transform request models for plugin services | [V] |
| `tasks/validation.py` | Plugin-only task type/worker assignment validation | [V] |
| `plugins/runner.py`, `plugins/runtime.py`, `plugin_api.py` | Plugin runner, shared services and API | [V] |
| `tasks/sql_engine.py` | SQL plan, streaming, inline/artifact choice | [V] |
| `tasks/transform.py` | Streaming transform/export | [V] |
| `registry/store.py` | `idempotency`, `pending_updates`, `executions` | [V] |
| `conductor/client.py` | Poll/update v2/v1, retries, next-task return | [V]/[P] |

## 7. External dependencies

- Conductor 3.34.12 worker routes (`/api/tasks/poll/batch/{taskType}`,
  `/api/tasks/update-v2`, `/api/tasks`); no ack route exists in SDK 2.1.0/
  Conductor 3.34.12. [V] brief §20; architecture.md.
- Worker Management runtime adapter (auth, policy, assignment, canonical
  workerid, forward/return mapping). [P]
- Local SQLite registry (WAL) and artifact storage. [V]

## 8. Interfaces and integration contracts

### 8.1 Task types and handlers (plugin-delivered; historical built-in rows)

| Task type | Input focus | Output | Status |
|---|---|---|---|
| `comex.sql.query` | template + typed params, inline bounded rows | Bounded JSON rows (`inline_max_rows`/`inline_max_bytes`; default policy 1000 / 32 KiB, policy max 60 KiB, serialized `outputData` cap 65536 bytes [V]) | [V] |
| `comex.sql.extract` | template + params, destination/format | Artifact manifest only | [V] |
| `comex.sql.procedure` | approved procedure + typed params | Inline JSON or artifact manifest | [V] |
| `comex.sql.healthcheck` | fixed probe | Read-only connectivity result | [V] |
| `comex.data.transform` | local artifact + operations | New artifact manifest | [V] |
| `comex.data.export` | local artifact + destination/format | New artifact manifest | [V] |
| `comex.worker.healthcheck` | none | Worker identity/status/task types/resources/readiness | [V] |

The task-type catalog source is the live Conductor task-definition catalog
(`GET /api/metadata/taskdefs`), which includes plugin-registered definitions.
Every task type, including the `comex.*` names above, is delivered by an
installed plugin that declares the task types it serves; ownership is exclusive
per host. The worker config accepts any valid identifier
`^[a-z][a-z0-9_.]{0,63}$`; a worker task type list may be empty and every
configured type must be served by exactly one installed plugin. There is no
built-in task registry, executor, poller or generated task schema, and no
hardcoded task type vocabulary. The legacy deployment task definition
`comex_sql_probe` is historical only. Approval delegates a wildcard or explicit
subset; the worker executes only types approved for its identity and in local
config, through the plugin runner assigned to the type. [V] contract / [P] brief §99.

### 8.2 Poll response intake

- Poll uses `count = min(available slots, 10)` (worker clamps to the contract
  cap 10; adapter cap `WM_POLL_MAX_COUNT` default 10 is platform server config,
  not worker env; 400 `POLL_COUNT_EXCEEDED` if exceeded),
  `timeout = poll_timeout_ms` (0-5000), optional `domain`; Conductor returns
  `Task[]`. [V] current code (no clamp yet) / [P] target clamp.
- Client validates task payload shape (`taskId`, `workflowInstanceId`, `taskType`,
  `inputData`, `retryCount`, `workerId`, `domain`, ...); malformed payload is a
  retryable network error (not executed). [V] `conductor/client.py:204-236`.
- Worker ignores tasks whose `taskType` is not in its configured task types,
  guards capacity, and skips a task ID already active. [V] `runtime/worker.py:391-414`.
- Target adapter: only returns tasks for assigned task types/domain; `workerid`
  query optional, if present must equal authenticated canonical worker UUID
  (mismatch 403 `WORKER_ID_MISMATCH`); adapter forwards canonical ID; policy
  domain is enforced (client `domain` absent or equal; policy null + client
  domain -> 403 `DOMAIN_NOT_ALLOWED`). Poll batch `count` 0..`WM_POLL_MAX_COUNT`
  (platform server env, default 10; worker clamps `count` to contract cap <=10), `timeout` 0..`WM_POLL_MAX_TIMEOUT_MS` (platform server env, default 5000); out of
  range 400 `POLL_COUNT_EXCEEDED`/`POLL_TIMEOUT_EXCEEDED`; empty result 200 `[]`.
  Single poll (unused initially) takes no count/timeout (400 `INVALID_INPUT`),
  returns 204/200. Trailing task returned by update-v2 is only returned after
  assignment persistence. [V] worker-runtime contract §2-§5 / [P]

### 8.3 Validation boundary

- Input is untrusted data: Pydantic models, bounded strings/arrays/numbers,
  resource/template/policy/destination authorization, effective limits are
  minimums of policy/template/request/host limits. [V] architecture.md.
- `requester`/`requester`-like metadata is audit-only and never authorizes. [V]
  ADR-0007.
- Target payload size cap: adapter rejects unknown TaskResult fields 400
  `UNSUPPORTED_FIELD`; `outputData` serialized <= `WM_TASK_OUTPUT_MAX_BYTES`
  (platform server env, default 65536) else 413 `PAYLOAD_TOO_LARGE`; `reasonForIncompletion` <=1024
  chars; adapter total request body 131072 bytes (128 KiB); `logs` field <=16384
  bytes. Worker enforces a 65536-byte serialized `outputData` cap at task
  result validation: SQL policies default `inline_max_bytes` to 32768 and
  reject values above 61440 (4096-byte envelope/column reserve, migrated from
  the 1 MiB default), and the executor rejects larger serialized outputs with
  `E_RESOURCE_LIMIT` pointing to `comex.sql.extract`/artifact before the
  result update is sent; manifests stay well under the cap. [V] worker code /
  [O] live adapter validation.
- Unknown task type or payload with unexpected fields: reject with
  `FAILED_WITH_TERMINAL_ERROR` (no blind execution); input field strictness
  follows existing Pydantic models. [V]/[P]
- Adapter validates TaskResult ownership, allowed status transitions, lease
  (`assigned|in_progress`, `now <= expires_at + grace`), worker/credential active;
  rejects task IDs not actively assigned to that worker. [V] contract §5 / [P]

### 8.4 Result reporting: update-v2 / update-v1

`TaskResultPayload` fields: `workflowInstanceId`, `taskId`, `status`,
`outputData`, `reasonForIncompletion`, `callbackAfterSeconds`, `workerId`,
`supportsCancellation`, `extendLease`; statuses `IN_PROGRESS`, `FAILED`,
`FAILED_WITH_TERMINAL_ERROR`, `COMPLETED`, `CANCELED`. [V] `conductor/models.py:7-49`.
Adapter-1.0.0 accepts `supportsCancellation` as an optional field and passes it
through (canonical resolved decision; current worker may keep sending it),
accepts optional `logs` (total <=16384 bytes) and `callbackAfterSeconds`
0..3600 (extends lease when status IN_PROGRESS); rejects
`externalOutputPayloadStoragePath` and `subWorkflowId` 400
`UNSUPPORTED_FIELD` (unless platform feature enabled) and unknown fields 400.
Current worker model does not send `logs`; it never sends the rejected fields.
[V] worker-runtime contract §5 / [P] optional supportsCancellation accepted/passed through.

- Normal completion/failure uses `POST /api/tasks/update-v2` with
  `claim_next=True`; Conductor returns `204` or, if the updated task is
  terminal, may return a next `200` `Task` to the same slot. [V] architecture.md;
  `conductor/client.py:239-256`; adapter contract §5.
- During drain/stop the worker reports through v1 (`claim_next=False`) so a
  finishing in-flight task does not claim another task. [V] `runtime/worker.py`;
  `tests/integration/test_runtime.py`.
- 404/405 on update-v2 falls back to `POST /api/tasks` (v1) and disables v2 for
  the client. [V]
- Outbox retries use v1 with `claim_next=False` so a retry cannot claim work the
  worker is not ready to execute; v1 duplicate identical terminal result from the
  same active owner is a 200 no-op (safe retry), differing result 409
  `TASK_ALREADY_TERMINAL`; update-v2 duplicate terminal is 409
  `TASK_ALREADY_TERMINAL` (use v1). [V] contract §5-§6 / [P]
- On success the outbox row for `(worker_id, task_id)` is deleted; delivery
  failure retains exact payload and increments attempts/last_error_code. [V]
- A lost/ambiguous update-v2 response (timeout/504/503 `ASSIGNMENT_PERSIST_FAILED`)
  must not be blindly retried as v2; persist the result and deliver via v1
  (`claim_next=False`), where a duplicate terminal is an idempotent 200 no-op.
  Current `update_retries` 3+backoff loop must exclude v2 retries on ambiguous
  responses. [V] contract §5 / [P]
- Adapter validates ownership/lease/status and rejects: 403 `TASK_NOT_OWNED`
  (no row/other owner), 403 `WORKER_NOT_ACTIVE`, 403 `WORKER_ID_MISMATCH`,
  409 `STALE_ATTEMPT` (expired/generation changed), 409 `TASK_NOT_ACTIVE`,
  409 `TASK_ALREADY_TERMINAL`, 400 `INVALID_TASK_UPDATE` (Conductor 400); 426
  `WORKER_VERSION_UNSUPPORTED`; 503 `ASSIGNMENT_PERSIST_FAILED`; 504
  `UPSTREAM_TIMEOUT`; 502 `UPSTREAM_ERROR`. [V] contract §5, §10 / error-contract
- Lost update-v2 200/204 response is ambiguous (update may be applied and/or
  next task claimed); workers must not blindly retry v2; use v1/outbox and
  reconciliation. [V] contract §5

### 8.5 Claim-next risk

`update-v2` combines update and poll. The adapter persists the assignment
`{task_id, worker_id, workflow_id, attempt_generation, retry_count, poll_count,
lease_state, assigned_at, expires_at}` before returning any task (including the
next task from update-v2); if persistence fails it returns 503
`ASSIGNMENT_PERSIST_FAILED` (Retry-After 1) and does not return the next task.
[V] contract §3, §5; brief §22, §50. Consequences: [P]

- Client may receive 503/504 instead of a task; Conductor task timeout/retry
  recovers the unreturned task. Worker treats update failure as a result
  delivery failure (outbox path) and never assumes claim succeeded.
- Worker must process the returned next task in the same slot without
  double-counting capacity; current code returns it from `_execute_one` and
  runs it in the same slot. [V]
- If assignment persistence fails after the Conductor update is applied, the
  current task's result may already be applied while the next task remains
  queued for timeout redelivery; document operationally and monitor adapter
  errors. The lost v2 response is ambiguous; do not blindly retry v2. [V]
  contract §5 / [O] residual
- No worker retry of the returned task can create a second claim; only one
  active slot processes it.

### 8.6 Outbox semantics

- Table `pending_updates`: `worker_id`, `task_id`, `workflow_id`, `payload_json`,
  `attempts`, `last_error_code`, `created_at`, `updated_at`, UNIQUE
  `(worker_id, task_id)`. [V] `registry/store.py:117-133`.
- Background reporter polls up to 20 pending rows, retries via v1 every
  min(5 s, heartbeat_interval) (minimum 0.5 s), deletes on success. [V]
  `runtime/worker.py:986-1021`.
- Reporting failure never re-executes the task; completed idempotency cache
  returns the same output on duplicate delivery. [V]
- Target: heartbeat reports active_tasks/capacity; outbox does not affect
  heartbeat liveness. Outbox retries MUST use v1 (`POST /api/tasks`), never v2
  (v2 duplicate terminal returns 409 `TASK_ALREADY_TERMINAL`); v1 identical
  duplicate terminal is idempotent 200 no-op. A lost/ambiguous v2 response
  (transport timeout/504/503 `ASSIGNMENT_PERSIST_FAILED`) should be persisted to
  outbox and delivered via v1 rather than retried as v2; current
  `update_retries` loop must be changed accordingly. [V] contract §5 / [P] Stale/revoked worker outbox
  delivery fails 401/403 (`WORKER_NOT_ACTIVE`/`STALE_ATTEMPT`/`TASK_NOT_OWNED`)
  and remains for operator/re-enrollment handling. [V] contract §5-§6 / [P]/[O]

### 8.7 Timeouts and cancellation

- Task-level limit `limits.max_task_seconds` (default 900); policy/query
  timeout also enforced; SQL cursor timeout set and stream closed on
  cancellation. [V]
- Drain timeout (`supervisor.shutdown_timeout_seconds`, default 30 s) cancels
  active tasks; worker stores `CANCELED` result in outbox and fails idempotency
  reservation. [V]
- `TaskResult` supports `CANCELED` and `supportsCancellation`/`extendLease`;
  adapter allows `IN_PROGRESS` updates with `callbackAfterSeconds` 0..3600
  (extends lease when >0) and `extendLease`; current worker does not send
  periodic `IN_PROGRESS` lease extensions, so task `responseTimeoutSeconds` must
  be sized above expected duration or worker extended later. [V] contract §5;
  [O] design decision
- Conductor may redeliver a task whose lease expired while the worker still
  runs it; idempotency returns completed cache or retryable in-progress conflict.
  [V]

### 8.8 Large output artifact reference

- Inline output only within inline row/byte caps; otherwise result contains an
  artifact manifest reference (`artifact_id`, `artifact_ref`, destination,
  format, row count, size, SHA-256, schema, timestamps, expiry). [V]
  architecture.md, ADR-0004.
- Artifacts are finalized atomically before completion is recorded/reported;
  deterministic keys from task type + idempotency key; TTL enforced. [V]
- Conductor payload carries a reference, not row data; Conductor output size
  limits remain protected. [V]
- Target: artifact decisions unchanged; adapter `outputData` cap 65536 bytes
  (413 `PAYLOAD_TOO_LARGE`) plus 128 KiB request body means even manifests/error
  messages must remain well under ~64 KiB; manifests should contain references,
  counts, checksum and schema summary, not full row data. Worker enforces the
  serialized cap before report and never truncates large results. [V] contract
  §5 + worker code / [O] live adapter validation.

### 8.9 Audit/log correlation

- Execution row stores `execution_id`, `request_id`, `workflow_id`, `task_id`,
  `worker_id`, `task_type`, `template_id`, `correlation_id`, `idempotency_key`,
  status, retry_count, rows, bytes, error code, retryable, timings JSON. [V]
  `registry/store.py:66-87`.
- Logs bind `workflow_id`, `task_id`, `request_id`, `correlation_id`; task
  result `reasonForIncompletion` is a safe message + diagnostic ref, never SQL/
  params/rows. [V]
- Target propagate `X-Request-Id`/platform request_id from adapter/gateway;
  include `worker_id` canonical; audit platform-side. [P]

## 9. Data models and state transitions (where applicable)

Idempotency key = `idempotency_key` or `request_id` or task ID fallback; payload
hash SHA-256 of canonical input JSON. States: reserve `in_progress` (token) →
`completed` (result/artifact) or failed (removed/reusable) or stale takeover
after `idempotency_stale_seconds` (>= `max_task_seconds + 300`, default 1800).
[V] ADR-0003; `registry/store.py:628-707`.

Execution statuses observed: `running`/completed/failed/canceled in local
execution rows; report statuses as above. [V]

## 10. Configuration and environment variables

| Setting | Default | Purpose | Status |
|---|---|---|---|
| `workers[].task_types`, `task_domain` | required | Polled types/domain | [V] |
| `workers[].concurrency`, `poll_interval_ms`, `max_poll_interval_ms` | 1, 1000, 10000 | Slots/poll backoff | [V] |
| `conductor.poll_timeout_ms` | 1000 (0-5000) | Long-poll | [V] |
| `conductor.update_retries` | 3 | Report retries before outbox | [V] |
| `limits.max_task_seconds`, `idempotency_stale_seconds` | 900 / 1800 | Execution/idempotency bounds | [V] |
| `sql_policies.*.inline_max_rows/bytes` | 1000 / 32 KiB default; max 61440 bytes | Inline vs artifact; serialized result cap 65536 bytes enforced [V] |
| `sql_policies.*.max_rows/max_bytes/timeout_seconds/max_batch_rows` | policy | Execution limits | [V] |
| `storage.destinations`.allowed_* | required | Artifact authorization | [V] |
| `conductor.auth_mode` / `credential_ref` | api_key / credential:default | Auth target | [P] |
| `registration.worker_id` | server-issued | Canonical worker ID | [P] |

## 11. Authentication and authorization

- Runtime auth via API key through APISIX (W-04); adapter derives worker
  identity and authorizes task type/policy/domain/ownership. [P]
- Worker task execution authorized by local worker config + SQL policy +
  destination policy; payload metadata never grants authorization. [V] ADR-0007.
- Database grants remain final SQL boundary. [V] W-08.
- Cross-worker, stale, revoked and unassigned updates rejected by adapter;
  worker must handle 403/401 as terminal/degraded. [V] brief §50 / [P]
- Identity unit: one enrolled worker identity + one API key per worker.
  Every worker process polls, heartbeats and reports TaskResult with its own
  server-issued `worker_id`; `domain` is omitted or equal to the server policy
  domain. [P] canonical identity decision; W-05/W-10.

## 12. Error handling and failure scenarios

| Scenario | Behavior | Status |
|---|---|---|
| Malformed task payload | Validate/reject; never execute; report terminal where possible | [V] |
| SQL/policy/task error | Classify retryable (`FAILED`) vs nonretryable (`FAILED_WITH_TERMINAL_ERROR`); Conductor retry policy authoritative | [V] |
| Report transport failure | Retry bounded, else outbox; background reporter via v1; no re-execution | [V] |
| update-v2 404/405 | Fallback v1 for update; disable v2 | [V] |
| update-v2 returns next task, adapter fails assignment persist | Adapter 503 `ASSIGNMENT_PERSIST_FAILED` Retry-After 1; Conductor timeout/retry; worker treats as delivery failure; no blind v2 retry | [V] contract / [P] |
| Adapter rejects TaskResult (unsupported field/oversize/ownership/stale) | 400 `UNSUPPORTED_FIELD`/`INVALID_TASK_UPDATE`/413, 403 `TASK_NOT_OWNED`/`WORKER_ID_MISMATCH`/`WORKER_NOT_ACTIVE`, 409 `STALE_ATTEMPT`/`TASK_NOT_ACTIVE`/`TASK_ALREADY_TERMINAL`; no blind retry except v1 outbox for delivery failures | [V] contract / [P] |
| Worker crash mid-task | Conductor retry; idempotency prevents duplicate side effects if persisted; artifacts atomic | [V]/[P] |
| Duplicate delivery while in progress | Retryable conflict (`FAILED`) | [V] |
| Duplicate delivery after completion | Cached output reported without re-execution | [V] |
| Cancel during drain | Cancel SQL/stream; store CANCELED outbox | [V] |
| Key revoked (401) | Stop reporting/polling; outbox retained; surface auth failure | [P] |
| Oversized inline output | Enforce caps: summarise/artifact or fail resource limit | [V] |

## 13. Logging, monitoring and audit requirements

- Structured task logs: event, worker_id, task_id, workflow_id, task_type,
  request_id, correlation_id, idempotency key hash (not raw if sensitive),
  status, duration, rows/bytes, error code, retryable, diagnostic_ref,
  report_ok/report_ms. [V]
- Metrics: task throughput/success/failure/retry, rows/bytes, stage timings,
  outbox pending count, poll/report latency. [V] architecture.md.
- Audit: local `executions`, platform audit/assignments; no secrets/SQL/rows in
  logs; result reason safe. [V]

## 14. Performance and resource constraints

- Up to `concurrency` tasks per worker; streaming fetch with bounded batch
  (`max_batch_rows` 5000), bounded queue (size 2), no full result in memory;
  inline caps protect Conductor payloads. [V]
- Synthetic benchmarks: 1M rows Parquet zstd ~5.1 s, ~196k rows/s, RSS delta
  ~4.2 MiB; real SQL pending. [V] `docs/operations/benchmarks.md`.
- Outbox reporter batch 20; bounded retries/backoff; task max 900 s default. [V]

## 15. Security considerations

- Task payloads untrusted; no LLM inside worker; strict schema and SQL policy. [V]
- Result output never includes SQL text, parameters, secrets; inline rows are
  intentional bounded output; artifact destinations authorized. [V]
- Reject cross-worker updates, worker ID spoofing and stale attempts at
  adapter; worker must send canonical ID. [P]
- Revocation cannot undo in-flight SQL; document accepted. [V] brief §22.
- Idempotency key/payload hash avoids duplicate side effects; stale takeover
  could allow duplicate execution if first worker still alive past stale window
  - stale threshold must exceed max task duration + margin. [V] ADR-0003.

## 16. Testing and acceptance criteria

Current tests: `tests/unit/test_conductor_contract.py` (SDK payload fields),
`tests/unit/test_conductor_client.py` (poll/update/v2-v1 fallback/retries),
`tests/integration/test_runtime.py` (dispatch/idempotency/outbox/drain),
`tests/unit/test_registry.py`, `tests/unit/test_templates.py`, `tests/security/
test_sql_policy.py`. [V]

Target tests: [P]

1. API-key poll/update; canonical workerid; TaskResult workerId set correctly.
2. Adapter 403 cross-worker/stale/revoked update handled without outbox loop
   (or outbox retained and surfaced).
3. update-v2 returns next task; assignment-persist failure 503
   `ASSIGNMENT_PERSIST_FAILED` handled; lost 200/204 ambiguity not blindly
   retried; retry via Conductor timeout path.
4. Outbox v1 retry with `claim_next=False` still never claims work; duplicate
   delivery after completion returns cached result.
5. Oversized output switches/fails per caps; artifact manifest only in output.
6. Cancel/drain and task timeout paths; CANCELED result stored; no leaked task.
7. Request-id/log correlation across gateway/adapter/Conductor; no secrets/rows
   in logs (redaction test).
8. Live end-to-end with deployed Conductor + adapter pending corporate/
   platform validation. [O]

## 17. Architecture decisions and alternatives

- Conductor is workflow/retry authority; worker never re-executes on SQL/task
  failure (reports retryability). [V] ADR-0001/0007.
- Conductor official SDK not used at runtime (sync loop, Basic headers); async
  HTTPX adapter implements exact routes. [V] ADR-0001.
- Local idempotency + outbox instead of distributed queue (Redis/Celery). [V]
  ADR-0003.
- update-v2 used for normal path (fewer round trips) + v1 for outbox retries;
  fallback avoids coupling to one Conductor version. [V]
- No ack route (not present in pinned Conductor/SDK); rely on update and
  adapter assignment records. [V] brief §20.
- Large output always artifact reference, never oversized inline JSON. [V]
  ADR-0004.

## 18. Open questions and technical blockers

1. Same-worker stale attempt residual: TaskResult has no attempt token/ack; a
   stale process from the same worker is indistinguishable from the current
   owner using TaskResult alone. Adapter uses lease expiry/owner check/
   terminal-status no-op; potential future `X-ComEx-Attempt-Generation` header
   or SDK extension only after Conductor semantics validation. [V] contract §7 /
   [O] shared blocker (brief §50).
2. update-v2 lost-response recovery: resolved target is no blind v2 retry;
   persist to outbox and deliver via v1 (`claim_next=False`). Exact
   reconciliation of a returned-but-lost next-task claim remains a documented
   residual with Conductor timeout redelivery. [V] contract §5 / [P]
3. Whether/how to send periodic `IN_PROGRESS`/`extendLease` for long tasks to
   avoid lease expiry while task runs; `supportsCancellation` itself is resolved
   as optional accepted/pass-through by the adapter. [O] policy / [P] field.
4. ~~Task type catalog source and allowed task-type subsets/approval delegation~~
   — **Resolved:** live Conductor task-definition metadata is the catalog source;
   Worker Management delegates `*` (all catalog types) or an explicit subset;
   old names stay syntactically valid but need a plugin or retained template
   definition. [V]
5. Worker mapping of adapter errors to outbox vs terminal failure (which codes
   are retryable for result delivery). [O]
6. Heartbeat `active_tasks` semantics relative to claim-next slot. [O]
7. Artifact reference delivery to downstream systems within the 64 KiB
   `outputData` cap. [O]
8. **Resolved:** `TaskResult` `supportsCancellation` is optional and accepted/
   passed through by the adapter; worker may keep sending it. Current worker
   `TaskResultPayload.payload()` sends `supportsCancellation: false`
   (`conductor/models.py:45-49`). [V] canonical decision / [P] adapter.
9. **Resolved:** current worker sends `callbackAfterSeconds: 0` and
   `extendLease: false` by default; adapter accepts explicit false/0. [V] contract.
10. **Resolved naming:** target task types are dotted `comex.sql.*` /
    `comex.data.*` / `comex.worker.healthcheck`; legacy `comex_sql_probe` is
    historical only and is not a target catalog name. [V] canonical decision.
11. **Resolved target inline cap:** adapter `outputData` max is 65536 bytes
    (`WM_TASK_OUTPUT_MAX_BYTES`, 413 over). Worker migrated its SQL policy
    default `inline_max_bytes` from 1 MiB to 32 KiB, rejects caps above
    61440 bytes (4096-byte envelope/column reserve), and rejects any task output
    whose serialized `outputData` exceeds 65536 bytes with `E_RESOURCE_LIMIT`
    before reporting; larger results route to extract/artifact. [V] worker
    code + contract / [O] live adapter limit validation.

## 19. Dependencies on other architecture documents

- W-00 [architecture.md](architecture.md) - implemented task pipeline.
- [04-http-transport.md](04-http-transport.md) - headers/retries/timeouts.
- [05-worker-runtime.md](05-worker-runtime.md) - slots, heartbeat, lifecycle.
- [07-concurrency-resource-control.md](07-concurrency-resource-control.md)
- [08-sql-server-integration.md](08-sql-server-integration.md)
- [09-large-data-processing.md](09-large-data-processing.md),
  [10-multi-instance-management.md](10-multi-instance-management.md)
- Platform `ComEx-Conductor/docs/architecture/10-runtime-authorization.md`,
  `ComEx-Conductor/docs/architecture/13-conductor-integration.md`,
  `ComEx-Conductor/docs/contracts/worker-runtime-contract.md`.
- Existing ADR-0001, ADR-0003, ADR-0004, ADR-0007.

## 20. Component owner and implementation boundary

Owner: Worker Runtime / SQL Server Integration Agent. Boundary: `runtime/worker.py`
task path, `tasks/`, conductor client update semantics, registry outbox. No
Conductor engine or adapter changes; adapter contract changes are coordinated
with ComEx-Conductor. [P]
