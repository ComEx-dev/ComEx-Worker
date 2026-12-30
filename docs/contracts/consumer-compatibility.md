# Consumer Compatibility and Migration (ComEx-Worker)

This document covers ComEx-Worker as a **consumer** of the ComEx-Conductor
contracts: what changes relative to the current worker, the migration plan and
how compatibility is validated in CI. The authoritative schemas are
`ComEx-Conductor/docs/contracts/openapi.yaml` version **1.0.0**; this
file does not copy them. [V] brief §56, §76.

## 1. Scope and pinned versions

| Item | Current (verified) | Target |
|---|---|---|
| Contract | none pinned; ComEx-Conductor contracts did not exist when the worker was built [V] brief §14 | Custom contract **1.0.0** (pinned baseline 2026-12-26), pinned in worker repo (see [README.md](README.md)) |
| Worker version | `0.2.0` [V] `pyproject.toml` | **`0.2.0`** (first contract-1.0.0 worker release per platform contract README §6 and ADR-0016) |
| Conductor engine | OSS `3.34.12` [V] | OSS `3.34.12` (unchanged) [V] v3 |
| Conductor SDK (dev only) | `conductor-python==2.1.0` [V] | Keep pinned; runtime remains async HTTPX adapter [V] ADR-0001 |
| Worker auth | HTTP Basic (shared username + `password_ref`) [V] | APISIX API key; one per enrolled worker [P] |
| Worker identity | config `workers[].id` local + shared Basic username sent as `workerid` [V] | Server-issued worker ID per worker; one credential per worker; canonical workerid |
| Base URLs | `conductor.base_url` ends `/api` [V] | Fixed worker env config: `CONDUCTOR_SERVER_URL=https://worker.hecvncomex.com/api`, `WORKER_MANAGEMENT_URL=https://conductor.hecvncomex.com/workers`, `WORKER_REGISTRATION_URL=https://worker.hecvncomex.com/registration`, `WORKER_HEARTBEAT_URL=https://worker.hecvncomex.com/heartbeat/v1`; worker validates they match canonical endpoints. Platform `WM_WORKER_BASE_URL`/`WM_PUBLIC_BASE_URL` are Worker Management server config generating exchange response URLs/`verification_uri` and must agree; exchange response URLs must match fixed worker endpoints; not worker env, no runtime derivation [V] v3 §10 / C-16 |

## 2. Endpoint mapping current → target

Full table in [README.md](README.md#endpoint-mapping-current-verified--target-v3).
Summary of compatibility impact:

| Area | Current | Target | Compatibility |
|---|---|---|---|
| Poll batch/single | Conductor native path with Basic, `workerid=<username>`, `count=available` (can exceed 10) [V] | Same path via APISIX, `apikey`, `workerid` optional canonical UUID, `domain` policy rule, `count<=10`/`timeout<=5000` (400 if exceeded), empty `200 []` [V] contract | Path-compatible; auth/identity/caps breaking |
| Update v2/v1 | Native paths with Basic [V] | Same paths with `apikey`; strict TaskResult fields (`logs` optional <=16384 bytes; optional `supportsCancellation` accepted/passed through; `externalOutputPayloadStoragePath`/`subWorkflowId` rejected; `outputData` <=65536 -> 413; update body 131072), adapter ownership/lease/status validation, 409/426; ambiguous v2 not blindly retried (v1 outbox) [V] contract | Path-compatible; auth breaking; stricter validation |
| Ack | absent in SDK/engine [V] | not routed [P] | No change; do not implement |
| Heartbeat | none (local registry only) [V] | `POST /heartbeat/v1` key-auth [P] | New required call |
| Enrollment | none [V] | request/status/exchange (+ rotate/unregister) [P] | New required flow before runtime |
| Human management | not called by worker [V] | not called by worker [P] | No change |

## 3. Breaking changes

1. **Authentication**: Basic auth is removed for worker runtime routes. Worker
   config `conductor.username` / `password_ref` are replaced by `auth_mode:
   api_key` + credential store (W-03). Existing deployments must enroll and
   switch. A temporary `auth_mode: basic` migration mode may keep old behavior
   during rollout; it is not the target and must be removed at the next major.
   [P]
2. **Worker identity**: the worker no longer self-asserts an arbitrary ID/
   username for polling. The platform issues one worker UUID/consumer per
   enrolled supervisor instance; the worker stores it (W-03); all local
   `workers[]` entries under that supervisor are task-execution entries
   sharing that instance identity and send `workerid` equal to it; adapter
   rejects mismatch with 403. Multiple independent identities on one host
   require multiple instances/services/containers, each with its own
   enrollment, state dir, control port, service name, credential and limits.
   Local `workers[].id` remains the local task-execution entry label/task
   settings, not the server worker ID. [P]
3. **Enrollment prerequisite**: a worker cannot poll without a credential record
   installed via `comex-worker register`; first start is unregistered. [P]
4. **Heartbeat**: runtime must call Worker Management `POST /heartbeat/v1`
   every 30 s (server `heartbeat_interval_seconds`); platform offline after 90 s;
   body `worker_version/platform/state/active_tasks/capacity` (+ optional
   `instance_id`/`host_id`/`service_name`); response includes
   `rotation_requested`, `min_worker_version`, `upgrade_required`,
   `contract_version`. Existing local supervisor heartbeat (5 s/20 s) remains
   for local readiness only. [V] heartbeat contract / [P] impl
5. **Adapter ownership/stale/version rules**: cross-worker/stale/revoked/
   mismatched-ID updates rejected (`TASK_NOT_OWNED`, `STALE_ATTEMPT`,
   `WORKER_NOT_ACTIVE`, `WORKER_ID_MISMATCH`, `TASK_ALREADY_TERMINAL`); update-v2
   may return 503 `ASSIGNMENT_PERSIST_FAILED` (Retry-After 1); poll count/timeout
   capped 10/5000 with 400 errors (worker clamps count to <=10); TaskResult
   accepts optional `supportsCancellation` and passes it through; below
   `WM_MIN_WORKER_VERSION` (platform server env, delivered as `min_worker_version`; `0.2.0`, no max bound in v1) runtime returns 426
   `WORKER_VERSION_UNSUPPORTED` while heartbeat returns 200 with
   `upgrade_required`. [V] contracts / [P]
6. **Rate limits/body limits**: registration request 10/min/IP; status/exchange
   60/min/IP + per-enrollment lockout (10 failures/5 min -> 300 s); rotate/
   unregister 10/min/consumer; heartbeat 4/s burst; registration/heartbeat/
   rotate/unregister bodies 16 KiB; worker control update body 131072 bytes
   with `outputData` <=65536 bytes and `logs` <=16384 bytes; management 1 MiB;
   automation start 32 KiB. Worker must handle 429/413. [V] contracts / brief
   §57 / [P] client handling.
7. **CLI conflicts**: target top-level `register`/`unregister`; current
   `worker register <id>` (local server list) conflicts and must be deprecated/
   renamed; `server register/switch` stay server config. [V] brief §108 / [P]
8. **Errors**: WM JSON errors use `{"error":{code,message,request_id}}`;
   APISIX-native 401/403/429/413 rejections have no envelope. Worker maps codes
   (400/401/403/404/409/410/412/413/415/426/429/500/502/503/504) to `E_*`/exit
   codes (W-01, W-02, W-04, W-06) and must handle both envelope and native
   bodies. [V] error-contract / [P]
9. **Config schema additions**: `registration.*`, `conductor.auth_mode`,
   `conductor.credential_ref`, heartbeat URL, `registration.worker_id`; fixed
   worker endpoint env config (`CONDUCTOR_SERVER_URL`,
   `WORKER_MANAGEMENT_URL`, `WORKER_REGISTRATION_URL`,
   `WORKER_HEARTBEAT_URL`) uses canonical values directly and validates them;
   platform `WM_WORKER_BASE_URL`/`WM_PUBLIC_BASE_URL` are Worker Management
   server config (exchange URLs/`verification_uri`) and must agree, not worker
   env; one enrolled identity + API key per worker; no raw keys in YAML. Current code uses `CONDUCTOR_SERVER_URL` (it always did) and adds API
   key transport. [P]
10. **Legacy `comex-worker-cli`**: deployed old CLI used Basic/Windows service
    for the one verified production completion; v3 assigns worker
    responsibilities to ComEx-Worker. Freeze legacy and migrate only after
    explicit approval (P0/P1 finding in the brief). [V] brief §24 / [O]
    approval.

Non-breaking preserved behavior: base URL path ending `/api`; outbound HTTPS/1.1;
TLS verification mandatory; proxy/CA config; Conductor poll long-poll timeout
≤5000 ms; update-v2/v1 route shapes and TaskResult fields; local SQL/artifact/
idempotency/outbox semantics; JSON CLI envelope and exit codes. [V]

## 4. Worker support matrix (target)

| Worker build | Contract 1.0.0 | Conductor 3.34.12 | Notes |
|---|---|---|---|
| Current API-key build `0.2.0` | Yes (pinned 1.0.0) | Yes | Requires platform enrollment + WM heartbeat + adapter; runtime 426 on version gate |
| Worker < `min_worker_version` | Depends | Depends | Heartbeat 200 `upgrade_required`; runtime 426 `WORKER_VERSION_UNSUPPORTED`; worker surfaces incompatible (W-05) |

## 5. Migration plan

Phased, no big-bang; per-worker rollback exists until Basic identity is revoked.
[P]

**Phase 0 - Platform readiness (ComEx-Conductor)**
- Create ComEx-Conductor repo, publish contract 1.0.0, deploy APISIX gateway,
  Worker Management, adapter, management DB; verify enrollment/approval/
  rotation and key-auth routes. [O] brief blocker 1/4/6.
- Conductor `/workers` SPA collision verified: no `/workers` route in the
  Conductor v3.34.12 UI, so APISIX can route `/workers*` to WM without
  colliding (worker never calls the human route) `[V]`; adapter ownership
  semantics live validation and `WM_MIN_WORKER_VERSION` first-release value
  (0.2.0 proposed) remain `[O]`.

**Phase 1 - Worker implementation**
- Implement W-02/W-03/W-04/W-05: API key header, credential store, enrollment
  CLI, heartbeat, canonical workerid; add contract tests; add config migration
  validation. Keep `auth_mode: basic` behind explicit flag. [P]
- Add doctor checks (registration/heartbeat/credential/API key). [P]

**Phase 2 - Pilot**
- Enroll one Linux and one Windows/Docker worker (or as approved) with test
  task types; verify poll/update/heartbeat/rotation/revocation through Zscaler
  path and approved CA. [P]/[O]
- Run existing workflows on pilot worker; confirm artifacts/results; monitor
  logs/metrics. [P]

**Phase 3 - Controlled rollout**
- For each worker: `register` → `doctor` → switch config to `auth_mode: api_key`
  → restart → verify tasks → remove `password_ref`/env → revoke old Basic
  worker identity. [P]
- Keep old credential/env until verification; no parallel polling with two
  keys beyond controlled overlap. [P]
- Rotate keys via `register --rotate`; verify old consumer revoked after
  overlap. [P]

**Phase 4 - Cleanup**
- Remove Basic mode from worker at next major; remove old Nginx worker-edge
  and control container per platform migration; freeze legacy
  `comex-worker-cli`; update docs/runbook. [P]/[O] approval.

**Rollback**
- Before Basic identity revocation: revert config to `auth_mode: basic` and
  previous worker version (no data loss; local registry unchanged). [P]
- After revocation: re-enroll/reissue Basic or API-key credential via platform;
  platform supports credential provisioning. [P]
- Platform/config rollback (APISIX last-known-good, DB restore) handled by
  ComEx-Conductor; worker backoff/outbox tolerates outage. [V] brief §54.

## 6. Contract validation in CI

Implemented job `contract-pin` in `.github/workflows/ci.yml` (alongside existing
lint, mypy, drift checks, pytest, Windows tests, Docker smoke [V]): [P]

1. Check out ComEx-Conductor at pinned tag `contracts-v1.0.0` using the
   `COMEX_CONDUCTOR_READ_TOKEN` repository secret; `scripts/check_contract_pin.py`
   verifies the commit SHA, all file checksums, `SHA256SUMS`, and `openapi.yaml`
   version `1.0.0`. Fail on mismatch.
2. Generate/validate request/response fixtures for: poll batch/single, update
   v2/v1, heartbeat, request/status/exchange/rotate/unregister, error envelope.
3. Run schema validation tests (`tests/contract/` new) plus the existing
   `tests/unit/test_conductor_contract.py` (SDK field compatibility).
4. Test negative cases: unknown fields, oversized body, bad auth header, missing
   `X-Enrollment-Secret`, expired enrollment, 409/410/429/503 handling, no retry
   of exchange after ambiguous failure.
5. Assert redaction: captured logs/stdout contain no `apikey`/device-secret/API
   key values.
6. Publish test report; contract version bump requires updating
   `docs/contracts/README.md` and this file.

## 7. Open compatibility questions

1. Contract 1.0.0 is the pinned baseline (2026-12-26); platform owns any
   revision. Worker docs align with it; re-run contract tests on contract
   version change. [V]
2. Adapter returns Conductor Task fields unchanged (subset contract; consumers
   tolerate unknown fields); confirm explicit mapping of `workerId` echoes and
   any assignment metadata in OpenAPI. [V] contract §8 / [O]
3. `auth_mode: basic` migration support and removal release; whether deployed
   workers can be cut over individually. [O]
4. Config shape for mapping local supervisor instance IDs to server-issued
   worker IDs and enrollment update; resolved identity unit is one credential
   per supervisor instance shared by its `workers[]` entries (no per-entry
   enrollment); multi-instance config shape remains open. [V] heartbeat
   contract §6 / [P] identity / [O] config shape
5. Resolved: `min_worker_version` is SemVer `0.2.0` (no max bound in v1);
   enforcement: 426 on runtime, `upgrade_required` heartbeat, worker stops
   claiming without restart loop. [V] contract / platform ADR-0016 / worker tests
6. Whether Conductor 3.34.12 `/api/tasks/poll/{taskType}` single poll is needed
   (available, 204/200 semantics); worker initially uses batch poll only. [V]/[O]
7. Ack absence confirmed for SDK 2.1.0; re-validate if Conductor/SDK upgrade. [V]/[O]
8. Legacy `comex-worker-cli` freeze/migration approval and ownership. [O]
9. Artifact/result payload compatibility with the 64 KiB `outputData` cap and
   128 KiB adapter body cap; worker rejects serialized task results above
   65536 bytes before reporting and manifests stay well under 64 KiB. [V]
   worker code / [O] live adapter validation.
10. Proxy/CA config changes required for new worker host path if any (hostname
    unchanged `worker.hecvncomex.com`). [O]
11. `completion` response for v2 vs v1 duplicate terminal (v2 409 vs v1 200
    no-op): worker outbox must strictly use v1; a lost/ambiguous v2 response
    must not be blindly retried as v2. [V] contract / [P]
12. **Resolved TaskResult field:** adapter accepts optional
    `supportsCancellation` and passes it through; current worker may keep
    sending it. [V] canonical decision / [P] adapter.
13. **Resolved task-type naming:** the live Conductor task-definition catalog
    (`GET /api/metadata/taskdefs`, read by Worker Management at
    enrollment/approval) is the task-type source of truth; any valid identifier
    matching `^[a-z][a-z0-9_.]{0,63}$` (for example plugin type `hello_work`)
    is accepted by worker config, scaffold and enrollment. Retained template
    definitions `comex.sql.healthcheck`, `comex.sql.query` and
    `comex.worker.healthcheck` keep working where already provided;
    `comex.sql.extract`, `comex.sql.procedure`, `comex.data.transform`,
    `comex.data.export` and the SQL mutation types are plugin-provided going
    forward; legacy `comex_sql_probe` is historical only. Old names stay
    syntactically valid but need a plugin or retained template definition; when
    absent from the live catalog enrollment fails with `UNKNOWN_TASK_TYPE`
    and message guidance to install the plugin or use the template definition. [V]
14. **Resolved inline output cap:** target inline output <=65536 bytes
    serialized; worker migrated `inline_max_bytes` from 1 MiB to a 32 KiB
    default with 61440-byte policy maximum (4096-byte envelope/column reserve),
    rejects serialized outputs above 65536 bytes with `E_RESOURCE_LIMIT`, and
    routes larger results to `comex.sql.extract`/artifact. [V] worker code +
    contract / [O] live adapter validation.

See [../validation/compatibility-validation.md](../validation/compatibility-validation.md)
for evidence status and [README.md](README.md) for the endpoint index.
