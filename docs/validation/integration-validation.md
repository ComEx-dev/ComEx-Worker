# Worker Integration Validation

Scope: ComEx-Worker integration evidence with Conductor, the target APISIX/
Worker Management platform, corporate network/SQL, and OS service managers.
Platform-side evidence is in
`ComEx-Conductor/docs/validation/integration-validation.md`.

## 1. Current evidence (implemented, local)

| Integration | Evidence | Status |
|---|---|---|
| Conductor REST contract | `tests/unit/test_conductor_client.py`, `tests/unit/test_conductor_contract.py`; inspected Conductor 3.34.12 + SDK 2.1.0 | [V] local fake gateway; live gateway pending |
| Poll/update runtime flow | `tests/integration/test_runtime.py` (fake gateway) | [V] |
| Supervisor multi-worker lifecycle | `tests/e2e/test_supervisor_e2e.py`; `tests/integration/test_supervisor_guards.py` | [V] |
| CLI/config/task | `tests/e2e/test_cli.py`, `test_cli_registration.py` | [V] local (server register/switch/worker register local list) |
| CLI enrollment contract | `uv run pytest -q tests/integration/test_cli_endpoint_register.py` | [V] loopback gateway: enrollment request, status, exchange, and `count=0` credential verification before local install; documented errors, retry limits, and rejection of a nonempty probe response |
| Control plane | `tests/integration/test_control_plane.py` | [V] |
| Doctor network/TLS/proxy/SQL | `tests/integration/test_doctor.py`, `tests/security/test_tls_proxy.py` | [V] local mocks/self-signed |
| Conductor metadata/workflows | `scripts/validate_conductor_metadata.py`; `conductor/task-definitions`, `conductor/workflows` | [V] CI drift check |
| Docker build/CLI smoke | `.github/workflows/ci.yml` Docker job | [V] image build in CI, not deployed |
| Windows tests | Windows CI job | [V] configured; real Windows run pending |
| Benchmarks | `tests/performance/test_benchmark.py`; `docs/operations/benchmarks.md`; `benchmark-results-latest.json` | [V] synthetic Linux only |
| Conductor `/workers` route collision | Inspected Conductor v3.34.12 UI/source: no `/workers` route, so APISIX can route `/workers*` to WM; worker host never calls the human route | [V] |
| Target identity/env alignment | One enrolled identity + API key per supervisor instance/service/container (local `workers[]` entries share it); fixed worker endpoint config `CONDUCTOR_SERVER_URL=https://worker.hecvncomex.com/api`, `WORKER_MANAGEMENT_URL=https://conductor.hecvncomex.com/workers`, `WORKER_REGISTRATION_URL=https://worker.hecvncomex.com/registration`, `WORKER_HEARTBEAT_URL=https://worker.hecvncomex.com/heartbeat/v1` validated against canonical endpoints; platform env names per C-16 (`WM_WORKER_BASE_URL`, `WM_PUBLIC_BASE_URL`, `WM_MIN_WORKER_VERSION`, `WM_OVERLAP_SECONDS`) are Worker Management server config, not worker env; `WM_WORKER_BASE_URL`/`WM_PUBLIC_BASE_URL` generate exchange response URLs/`verification_uri` and must agree with fixed worker endpoints; min worker version `0.2.0` proposed delivered via responses | [V] canonical decisions / [P] impl |

Acceptance matrix items 1, 2, 4, 5, 8, 9, 13, 14, 16-18 summarise status; live
gateway, SQL, Zscaler and OS service checks remain pending. [V]

## 2. Live environment dependencies (cannot be verified here)

From [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md) [V]:

| Dependency | Required validation | Status |
|---|---|---|
| SQL Server path/login/grants/TLS | DNS/TCP 1433, ODBC Driver 18, read-only login, certificate trust, real query latency | Pending [O] |
| Zscaler/proxy and corporate CA | Outbound HTTPS/1.1, renewed root CA, proxy/NO_PROXY, doctor preflight/poll | Pending [O] |
| Deployed Conductor gateway | Worker credential, allowed routes, task defs/workflows, end-to-end dispatch/result | Pending [O] |
| Windows host/service account | pywin32 service, Event Log, proxy/CA/SQL/DPAPI under service account | Pending [O] |
| Linux host/systemd | install script, dedicated account, unit hardening, journald, graceful drain | Pending [O] |
| Docker/Dokploy | build from approved digest, mounts, limits, healthcheck, Zscaler path | Pending [O] |
| Artifact destination governance | local/S3 approval, TTL, encryption, egress | Pending [O] |
| Real SQL benchmark | approved read-only profiles, latency/throughput/memory | Pending [O] |
| Log/metrics/tracing collectors | scrape/ship/OTLP approval | Pending [O] |

## 3. Target integration validations (v3 / brief / contract 1.0.0)

Contract 1.0.0 (pinned baseline) defines exact wire details; worker
release `0.2.0` is the proposed first supporting build. The items below must be
tested against those contracts; exact fields are authoritative in
`ComEx-Conductor/docs/contracts/`.


### 3.1 Enrollment and credential lifecycle

1. Worker `register` -> APISIX `/registration/v1/request` (201) -> WM creates
   enrollment; browser Access approval (CSRF/RBAC); reconciler provisions
   consumer; activation verified leaves new credential `pending` and status
   `ready`; only exchange makes credential/worker `active` (rotation exchange
   marks old credential `superseded` with overlap); exchange returns
   `{worker_id, api_key, credential_version, server_url, heartbeat_url,
   registration_url, contract_version}`; exchange response URLs must match the
   fixed worker endpoints (`CONDUCTOR_SERVER_URL`, `WORKER_HEARTBEAT_URL`,
   `WORKER_REGISTRATION_URL`) and are validated before install; credential
   installed; runtime heartbeat online. APISIX consumer-restriction whitelists equal all rendered worker
   consumer names (pending, active, superseded). One enrollment per supervisor
   instance; local `workers[]` entries share the instance credential. [V] contract / [P] impl / [O] live
2. Reject/expire/replay paths: 409/410, no credential; expired unexchanged
   enrollment triggers provisioned-credential revocation (platform). [P]
3. Rotation: admin rotate → worker `register --rotate` → replacement enrollment →
   exchange → new key verified/adopted → old consumer valid only during overlap
   → revoked. Failure keeps old key. [P]
4. Unregister: 202 → local wipe; platform removes consumer; audit retained. [P]

### 3.2 Runtime through gateway + adapter + Conductor

5. Poll batch (and single separately if enabled) with API key -> APISIX
   key-auth + consumer restriction -> adapter authorizes worker policy/task
   type/domain, enforces count 0..10/timeout 0..5000 (400 on excess, not clamp),
   worker clamps `count` to <=10, canonical server-issued workerid ->
   Conductor 3.34.12 returns tasks (batch empty
   200 `[]`; single empty 204). [V] contract / [P]
6. Update-v2 with TaskResult -> adapter validates ownership/lease/status and
   strict fields (optional `supportsCancellation` accepted/passed through,
   `outputData` <=65536 bytes, `logs` <=16384 bytes, update body 131072 bytes,
   no unsupported fields), forwards;
   next task assignment persisted before return; 204 when none; 409
   `STALE_ATTEMPT`/`TASK_ALREADY_TERMINAL`; 503 `ASSIGNMENT_PERSIST_FAILED`
   Retry-After 1; lost/ambiguous response not blindly retried as v2 (v1
   outbox). Worker enforces inline output <=65536 bytes serialized and migrated
   the 1 MiB default/cap. [V] contract + worker code / [O] live adapter
   validation.
7. Update-v1 outbox retry with `claim_next=False`; no accidental claim. [V]
   existing behavior + [P] API key.
8. Ownership/security negatives: cross-worker update 403, stale/revoked 401/403,
   mismatched `workerid` 403, unassigned task type denied, admin routes denied. [P]
9. No ack route called; verify gateway 404 for unknown paths. [V]/[P]

### 3.3 Heartbeat and observability

10. Heartbeat every server-advertised interval (30 s) with strict body
    (`worker_version`, `platform`, `state`, `active_tasks <= capacity`, optional
    `instance_id`/`host_id`/`service_name` only; Docker reports `platform: docker`)
    -> WM updates `worker_health`;
    offline after 90 s; recovery on next heartbeat; response fields handled
    (`worker_id`, `server_time`, `heartbeat_interval_seconds`, `offline_after_seconds`,
    `rotation_requested`, `min_worker_version` (0.2.0 proposed; Worker Management server env `WM_MIN_WORKER_VERSION`, delivered in the response, not worker env), `contract_version`,
    `upgrade_required`); version below min -> heartbeat 200 upgrade_required and
    runtime 426. [V] contract / [P]
11. Structured logs correlate request ID/worker ID/task ID/workflow ID across
    APISIX → WM → adapter → Conductor → worker without secrets/SQL/rows. [P]
12. Metrics/logs: enrollment failures, heartbeat age, poll errors, task latency,
    revocation failures; Beszel container health only today (no custom metric
    ingestion) - logs/health primary. [V] brief §26, §53 / [O] alerting.

### 3.4 Failure and recovery

13. APISIX bad config keeps previous/restores last-known-good; enrollment only
    `ready` after activation verified; revocation fails closed at adapter even
    before config removal (platform). [P]/[O]
14. WM down: registration/heartbeat 503; runtime polling still reaches Conductor
    if adapter is in WM → adapter unavailable means workers cannot poll (fail
    closed). Worker backs off, outbox retains results; admin UI path independent. [P]
15. Conductor down: adapter 503/504; worker backoff/DEGRADED; heartbeat continues. [P]
16. Worker crash/restart: supervisor restart, idempotency/outbox; lost exchange
    response → new enrollment + orphan revoke. [V]/[P]
17. Clock skew: TLS failure classification; heartbeat server_time diagnostics. [P]
18. Backup/restore platform DB + gateway state; worker re-enrollment; restore
    drill. [P]/[O]

### 3.5 Corporate path and platforms

19. Windows/Linux/Docker workers enroll and poll through approved Zscaler with
    verified TLS; proxy env/CA bundle works; no inbound port. [O]
20. Multiple independent instances per host independently poll; local
    `workers[]` entries under one instance share its identity/credential;
    service/containers restart gracefully; drain works during deployment. [P]/[O]

## 4. Integration test plan (worker repo, proposed)

| Test | Type | Dependency | Status |
|---|---|---|---|
| Registration/rot/revoke state machine | mock HTTP server | none | [P] |
| Heartbeat loop/response handling | fake WM + fake Conductor | none | [P] |
| API-key header/401/403/429/503 | mock APISIX/gateway | none | [P] |
| Poll/update via fake adapter incl. claim-next + 503 | fake adapter + fake Conductor | none | [P] |
| Outbox retry v1 + no-claim | existing fakes | none | [V] |
| Multi-instance isolation | supervisor e2e | local | [P] |
| Contract validation job | ComEx-Conductor 1.0.0 artifact | CI network/mirror | [P] |
| Pilot end-to-end | real Conductor + APISIX + WM + corporate Zscaler | corporate/platform | [O] |
| Real SQL/task workflow | approved SQL Server + workflow | corporate | [O] |

## 5. Release/rollout gates

- Gate A (worker unit/security/contract): all local tests + pin valid; no live
  dependency. [P]
- Gate B (platform staging): enrollment, heartbeat, poll/update through APISIX
  + adapter + Conductor with mock/corporate test task. [P]/[O]
- Gate C (pilot host): Windows + Linux + Docker path through Zscaler, CA, SQL;
  rotation/revocation/outbox/drain observed; rollback to Basic tested before
  revoking old identity. [O]
- Gate D (production rollout per worker): see
  [../contracts/consumer-compatibility.md](../contracts/consumer-compatibility.md)
  §5. [P]

## 6. References

- [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md)
- [security-validation.md](security-validation.md),
  [compatibility-validation.md](compatibility-validation.md)
- [../operations/runbook.md](../operations/runbook.md),
  [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md)
- Platform: `ComEx-Conductor/docs/validation/integration-validation.md`,
  `ComEx-Conductor/docs/validation/security-validation.md`
- Architecture: [../architecture/01-cli-design.md](../architecture/01-cli-design.md) ..
  [08-sql-server-integration.md](../architecture/08-sql-server-integration.md)
