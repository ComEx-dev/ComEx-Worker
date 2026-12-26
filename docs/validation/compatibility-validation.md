# Worker Compatibility Validation

Scope: validate ComEx-Worker against ComEx-Conductor Architecture v3, the
pinned platform contract **1.0.0** and the existing worker docs/code. This file
records compatibility findings and conflicts; it does not modify existing docs
and does not claim target implementation is done.

## 1. Current implementation vs v3 target (gap analysis)

| Topic | Current (verified) | v3 target | Compatibility verdict |
|---|---|---|---|
| Machine auth | HTTP Basic (`username` + `password_ref`); realm `ComEx worker` [V] | APISIX API key (`apikey` header), no Basic for workers [V] | **Breaking**; migration mode needed (W-03/W-04) |
| Worker identity | Shared Basic username sent as `workerid`; local `workers[].id` [V] | One server-issued worker UUID/consumer per supervisor instance/service/container; local `workers[]` entries share it; canonical `workerid`; 403 mismatch [P] | **Breaking**; credential/config changes |
| Enrollment | None; `worker register` only edits local `servers.<active>.workers` list [V] | Device-secret enrollment (201) + user code + Access approval; status/exchange with `X-Enrollment-Secret` + `enrollment_id`; rotate/unregister 202 [V] contract | **Gap/new**; `worker register` conflicts (W-01) |
| Heartbeat | Local supervisor heartbeat 5 s/stale 20 s only; no WM heartbeat [V] | `POST /heartbeat/v1` strict body (worker_version/platform/state/active_tasks/capacity), 30 s/offline 90 s, response `rotation_requested`/`min_worker_version`/`upgrade_required`/`contract_version` [V] contract | **Gap/new** |
| Conductor routes | `/api/tasks/poll/batch/{type}`, `/update-v2`, `/tasks`; count=0 probe; v2->v1 fallback [V] | Same routes via APISIX/adapter; poll single (204/200) available unused; ownership/lease; strict TaskResult; no ack [V] contract | **Path-compatible**, auth + adapter behavior/caps/strict fields breaking |
| Ack | Absent in SDK 2.1.0/Conductor 3.34.12; not used [V] | v3 lists ack as candidate only if SDK/version requires; verified absent -> not routed [V] brief §20 | **No change**; do not implement |
| Poll caps | Config enforces timeout 0-5000 ms, count=available (can exceed 10) [V] | Adapter caps timeout 0-5000, count 0..10 default (400 if exceeded, no clamp); worker clamps count <=10; empty 200 `[]` [V] contract | **Breaking for concurrency >10**; worker must clamp count |
| TaskResult | Fields/statuses per inspected TaskResult; outbox v1 [V] | Adapter accepts optional `logs` (<=16384 bytes) and optional `supportsCancellation` (pass-through), rejects `externalOutputPayloadStoragePath`/`subWorkflowId`/unknown fields (400), `outputData` <=65536 bytes (413), update body 131072 bytes, ownership/lease 403/409, duplicate terminal v2 409 / v1 200 no-op; ambiguous v2 response not blindly retried (v1 outbox) [V] contract | Compatible fields but stricter; new error handling; outbox must stay v1; inline cap enforced at 65536 bytes |
| CLI | Nested commands; `worker register` local; no top-level start/stop/restart/status/list/register/unregister [V] | Top-level `register/start/stop/restart/status/list/doctor/unregister` [V] | **Additive + conflict**; map/rename `worker register` |
| Task types | 7 dotted `comex.*` types [V] | Target catalog is the dotted set `comex.sql.healthcheck`, `comex.sql.query`, `comex.sql.extract`, `comex.sql.procedure`, `comex.data.transform`, `comex.data.export`, `comex.worker.healthcheck`; legacy `comex_sql_probe` historical only [V] | Naming resolved to dotted types; catalog source open |
| Conductor base URL | Must end `/api` (example `https://worker.hecvncomex.com/api`) [V] | Fixed worker env config: `CONDUCTOR_SERVER_URL=https://worker.hecvncomex.com/api`, `WORKER_MANAGEMENT_URL=https://conductor.hecvncomex.com/workers`, `WORKER_REGISTRATION_URL=https://worker.hecvncomex.com/registration`, `WORKER_HEARTBEAT_URL=https://worker.hecvncomex.com/heartbeat/v1`; worker validates canonical values. Platform `WM_WORKER_BASE_URL`/`WM_PUBLIC_BASE_URL` are Worker Management server config generating exchange response URLs/`verification_uri` and must agree; not worker env, no runtime derivation [V] v3 §10 / C-16 | Compatible |
| Zscaler/transport | HTTP/1.1, verify true, no redirects, proxy/CA env or config [V] | Preserve; renew root CA; 443 outbound; never disable TLS [V] | Compatible; must preserve in new clients |
| Config schema | `schema_version: 1`, `extra="forbid"`, `conductor.username/password_ref` required [V] | New auth/registration/credential fields [P] | **Migration required**; propose `schema_version: 2` (open) |
| Multi-worker host | Multiple processes share one config/host and one Basic identity [V] | One enrolled identity + API key per supervisor instance/service/container; local `workers[]` entries under one instance are task-execution entries sharing it; independent identities need separate instances/services/containers with own enrollment, state dir, control port, service name, credential and limits [V]/[P] | Partial: process isolation exists; per-instance identity/storage/ports new [P] |
| Secrets | `env/file/systemd/dpapi` refs; `dpapi:` user scope [V] | Credential store per platform; atomic rotate [P] | Generic refs reusable; credential store new |
| Legacy `comex-worker-cli` | Used for one verified production completion; Basic/Windows service [V] | Superseded by ComEx-Worker; freeze legacy [P] | Decision/approval needed (brief P0/P1); no code change here |
| Documentation | `architecture.md` master, ADR 0001-0007 accepted, docs as current [V] | W-00 master + W-01..W-16 target docs; no contradiction [P] | Existing docs remain accurate for current implementation; target docs mark [P] |

Existing docs are not contradicted: `architecture.md`, README, ADRs and threat
model continue to describe the implemented Basic-auth runtime; target docs
distinguish implemented vs target and call out the gap above. [V]

## 2. Conductor / SDK compatibility

- Conductor OSS **3.34.12** verified from source (`TaskResource.java`,
  `TaskServiceImpl.java`, `ExecutionService.java`, `PostgresQueueDAO.java`,
  `TaskResult.java`, `Task.java`) and pinned `conductor-python==2.1.0` [V]
  architecture.md.
- Verified: poll timeout >5000 rejected; `count <= 0` returns immediately
  (count=0 auth probe); update-v2 returns next task only when updated task
  terminal, else 204; 404/405 on v2 falls back v1; no worker registration/
  heartbeat/progress API; no ack endpoint. [V]
- Runtime uses async HTTPX, not sync SDK; SDK stays dev-only compatibility
  check (ADR-0001). [V]
- Upgrade policy: re-validate the route/field matrix and SDK contract test on any
  Conductor/SDK change; `min_worker_version` gates worker claiming (platform). [V]/[P]
- Open: Conductor 3.34.12 task update ownership/stale-attempt semantics (shared
  blocker brief §50); update-v2 ambiguous response target is resolved (v1
  outbox, no blind v2 retry). [O]/[P]
- `/workers` UI collision verified: no `/workers` route in Conductor v3.34.12
  UI, so `/workers*` routes to WM; worker never calls it. [V]

## 3. Platform contract compatibility

- Pinned custom contract: **1.0.0** (pinned baseline 2026-12-26 in
  `ComEx-Conductor/docs/contracts/`, with `openapi.yaml`; worker release `0.2.0`
  is the first supported build). Worker does not duplicate schemas. [V]
  contract README §3-§6 / platform ADR-0016.
- Worker consumes: enrollment, authentication, worker runtime, heartbeat, error
  contracts. The exact field names/status codes are proposed in W-01..W-06
  pending the platform contract; any mismatch is a release blocker. [P]/[O]
- Endpoint mapping and breaking-change matrix:
  [../contracts/README.md](../contracts/README.md),
  [../contracts/consumer-compatibility.md](../contracts/consumer-compatibility.md).
- Conductor native API vs platform adapter: adapter must preserve Task/TaskResult
  shapes expected by the worker/SDK while adding authorization; exact
  transformation (e.g. `workerId`, assignment metadata) is open. [O]

## 4. Runtime/platform compatibility matrix

| Dimension | Supported current | Target compatibility | Status |
|---|---|---|---|
| Python | 3.12+ (CI 3.12/3.13 classifiers) [V] | same | [V] |
| OS | Windows (SCM service), Linux (systemd), Docker | same + enrollment/Zscaler | [V] code / [O] live |
| Proxy/CA | explicit proxy, `trust_env`, `ca_bundle`, `SSL_CERT_FILE`; renewed Zscaler root | preserve for registration/heartbeat clients | [V] current / [P] new clients |
| HTTP | HTTP/1.1 forced, verify true, no redirects | same | [V] |
| Config | `schema_version: 1`; `extra=forbid` | target fields; decide schema version | [O] |
| Platform env names | — | C-16 canonical `WM_*` names are Worker Management server configuration (not worker env): `WM_WORKER_BASE_URL`, `WM_PUBLIC_BASE_URL` generate exchange response URLs/`verification_uri` and must agree with fixed worker endpoints; `WM_MIN_WORKER_VERSION` (0.2.0, no max bound in v1), `WM_HEARTBEAT_*`, `WM_CONTRACT_VERSION` reach the worker via runtime responses (`min_worker_version`, `heartbeat_interval_seconds`, `offline_after_seconds`, `contract_version`); `WM_OVERLAP_SECONDS`, `WM_ROTATION_TTL_SECONDS`, poll/body caps are platform-side. Fixed worker endpoint env config: `CONDUCTOR_SERVER_URL`, `WORKER_MANAGEMENT_URL`, `WORKER_REGISTRATION_URL`, `WORKER_HEARTBEAT_URL`; current code uses `CONDUCTOR_SERVER_URL` (it always did), target adds API key transport | [V] contract/C-16 / platform ADR-0016 |
| Local state | SQLite `schema_version: 1` registry; host.json | unchanged (optional status/metrics fields) | [V]/[P] |
| Dependency pinning | `conductor-python==2.1.0` dev; `httpx`, `pyodbc`, `sqlglot`, `pyarrow`, etc. | keep; contract test additions | [V] |
| Windows service real run | CI configured; no real Windows run | must validate service account/DPAPI/proxy/CA | [O] |
| Linux systemd real run | unit rendering/dry-run; not installed | must validate on target host | [O] |
| Docker | image build/CLI smoke in CI; not deployed | validate volume/secret/UID/Zscaler | [V]/[O] |

## 5. Backward compatibility of document/contract changes

- Existing CLI commands, JSON envelope and exit codes stay unchanged where
  not conflicting; in issue #6 `worker register` was retired immediately with
  an `E_VALIDATION` error pointing to `worker add` (no config mutation), rather
  than kept behind a warning window. [V]
- Existing config `schema_version: 1` should remain readable through the
  migration window (either additive optional fields or explicit migration to v2
  with validation error guiding conversion). Decision open. [P]/[O]
- Existing SQL/task payload contracts are unchanged by the transport/auth
  change; task type catalog naming is open. [V]/[O]
- Existing docs remain authoritative for implemented behavior until code lands;
  README should be updated when target features ship (not in this docs-only
  phase). [P]

## 6. Validation status and next validation

| Check | Evidence | Status |
|---|---|---|
| Local test suite | README/acceptance matrix: 224 tests pass on Linux; CI lint/mypy/drift/tests/build | [V] |
| Conductor contract test | `tests/unit/test_conductor_contract.py` | [V] exists; re-run in CI |
| Windows suite | CI job `-m "not e2e and not performance"` | [V] configured / [O] real host |
| Target contract tests | New tests against pinned 1.0.0 | [P] |
| Version compatibility / minimum worker version | `tests/unit/test_versioning.py`, `tests/unit/test_heartbeat.py`, `tests/integration/test_runtime.py`; tested worker `0.2.0`, contract `1.0.0`; below-minimum (`0.1.9`, response min `0.9.0`), in-range (`0.2.0`), above exclusive max (`0.3.0` with max `0.3.0`), missing/invalid versions (`None`, `""`, malformed), contract drift (`1.1.0` warn, `2.0.0` refuse), runtime 426 poll/update stop-claiming | [V] local tests; live adapter/platform gate [O] |
| Live end-to-end | Corporate/platform pilot | [O] |

See [integration-validation.md](integration-validation.md) and
[security-validation.md](security-validation.md).

## 7. Open compatibility questions (carried from brief)

1. Authoritative worker: legacy `comex-worker-cli` (verified deployed) vs
   ComEx-Worker (target) - explicit approval to freeze legacy needed. [O]
2. Conductor 3.34.12 ownership/stale-attempt behavior; ambiguous update-v2
   target behavior resolved (persist/v1 outbox, no blind v2 retry); live
   adapter validation open. [O]/[P]
3. Contract 1.0.0 (pinned baseline) defines headers/fields/status codes; task
   type naming resolved to the dotted `comex.*` set (legacy `comex_sql_probe`
   historical only); catalog source/subset approval remains open. [V]/[O]
4. Basic migration mode scope/removal and config schema version. [O]
5. Local instance/task-entry IDs vs server-issued worker IDs/config shape;
   identity unit resolved: one enrolled identity + API key per supervisor
   instance/service/container (local `workers[]` entries share it), multiple
   independent identities need multiple instances/services/containers. [V]/[P] identity / [O] config shape
6. Resolved by platform ADR-0016: `WM_MIN_WORKER_VERSION=0.2.0`, no maximum
   bound in v1; enforcement 426 runtime / `upgrade_required` heartbeat; first
   worker release `0.2.0`. Worker stops claiming without restart loop and
   surfaces upgrade guidance in status/doctor. [V] contract / implementation /
   local tests
7. Legacy CLI freeze/migration ownership. [O]
8. Whether platform adapter returns Conductor Task unchanged. [O]
9. **Resolved TaskResult field:** adapter accepts optional
   `supportsCancellation` and passes it through; current worker payload includes
   `supportsCancellation: false` and may keep sending it. [V] canonical decision / [P] adapter.
10. **Resolved task-type naming:** target is the dotted set
    `comex.sql.healthcheck`, `comex.sql.query`, `comex.sql.extract`,
    `comex.sql.procedure`, `comex.data.transform`, `comex.data.export`,
    `comex.worker.healthcheck`; legacy `comex_sql_probe` historical only. [V]
11. **Resolved inline output cap:** target inline output <=65536 bytes
    serialized; worker migrated `inline_max_bytes` default/validation from
    1 MiB (32 KiB default, 61440-byte maximum) and rejects serialized outputs
    above 65536 bytes with `E_RESOURCE_LIMIT`, routing larger results to
    extract/artifact. [V] worker code + contract / [O] live adapter validation.

## 8. References

- v3 attachment; brief §103-§112.
- [../architecture/architecture.md](../architecture/architecture.md) (W-00)
- [../contracts/consumer-compatibility.md](../contracts/consumer-compatibility.md)
- [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md)
- Platform `ComEx-Conductor/docs/validation/compatibility-validation.md`.
