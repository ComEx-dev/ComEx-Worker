# ComEx-Worker Contracts (Consumer Index)

This directory is the **consumer-side** contract index for ComEx-Worker. The
authoritative platform contract is in the sibling repository `ComEx-Conductor`:

- `ComEx-Conductor/docs/contracts/openapi.yaml` - OpenAPI **1.0.0**
  for custom Worker Management, enrollment, heartbeat and worker runtime
  adapter endpoints. [V] brief §56, §76; platform-owned pinned baseline.
- `ComEx-Conductor/docs/contracts/README.md` - contract versioning
  and publication rules.
- Related platform contract docs: `endpoint-catalog.md`,
  `authentication-contract.md`, `enrollment-contract.md`,
  `worker-runtime-contract.md`, `heartbeat-contract.md`, `error-contract.md`,
  `database-contract.md`.

ComEx-Worker **does not duplicate** these schemas. This directory explains which
parts the worker consumes, the pinned version, and how the worker verifies
compatibility.

## Pinned contract version

- Contract version consumed: **1.0.0** (pinned baseline in
  `ComEx-Conductor/docs/contracts/`; release tag `contracts-v1.0.0`; the
  platform repository owns the schemas and publication). [V] contract README §3-§4
- Worker release consuming it: **`0.2.0`** (first contract-1.0.0 release, per
  platform contract README §6 and ADR-0016); `pyproject.toml`, package
  `__version__` and `core/constants.py` `VERSION` all report `0.2.0`. [V]
- Pin record: `docs/contracts/pin.json` records contract version, release tag
  `contracts-v1.0.0`, commit SHA, release-asset SHA-256, all published contract
  file checksums and `min_worker_version`; `scripts/check_contract_pin.py`
  verifies it. CI job `contract-pin` checks out `contracts-v1.0.0` from
  `ComEx-Conductor` and verifies the commit, file checksums, `SHA256SUMS` and
  OpenAPI version (no floating branch). [V] contract README §4
- Contract version is echoed at runtime: `contract_version` in exchange and
  heartbeat responses (`1.0.0`). Mismatch policy: exchange requires exact
  pinned `1.0.0` and refuses other/missing values; heartbeat same-major
  minor/patch drift warns and continues; different major or unparseable value
  refuses task claiming. [V] enrollment contract §5; heartbeat contract §3 /
  implementation tests
- Conductor native API facts are separately validated against Conductor
  `3.34.12` and `conductor-python==2.1.0` (see `tests/unit/test_conductor_contract.py`);
  custom worker endpoints are governed by the pinned platform contract. [V]

## Canonical platform decisions and constants (C-16 / contract 1.0.0)

These are the shared platform decisions the worker aligns to; C-16 is the
canonical env catalog and the platform contract owns wire details. [V]

- **Identity unit:** one enrolled worker identity + one API key per supervisor
  instance/service/container. Multiple local `workers[]` entries under one
  supervisor are task-execution entries sharing that instance identity and
  credential; multiple independent identities on one host require multiple
  instances/services/containers, each with its own enrollment, state dir,
  control port, service name, credential and limits. [P]
- **Enrollment / activation:** enrollment TTL 600 s (`WM_ENROLLMENT_TTL_SECONDS`,
  poll interval 5 s); activation verification leaves the new credential
  `pending` and enrollment `ready`; only exchange makes the new credential
  `active` and the worker `active`. Rotation request TTL 900 s
  (`WM_ROTATION_TTL_SECONDS`), overlap 300 s (`WM_OVERLAP_SECONDS`), minimum
  grace 30 s (`WM_ROTATION_MIN_GRACE_SECONDS`); rotation exchange marks the old
  credential `superseded` with overlap. APISIX route
  `consumer-restriction.whitelist` equals all rendered worker consumer names
  (pending, active, superseded). Gateway activation/revocation verification is
  internal (APISIX `Host: apisix-internal` -> WM `/internal/gateway/verify`
  with `X-Internal-Gateway-Token`; all APISIX->WM routed requests require that
  token except `/internal/healthz` and `/internal/metrics`); the worker never
  calls it. [V] contract / C-16.
- **Heartbeat / version:** heartbeat 30 s / offline 90 s
  (`WM_HEARTBEAT_INTERVAL_SECONDS` / `WM_HEARTBEAT_OFFLINE_AFTER_SECONDS`,
  platform server env, delivered in the heartbeat response as
  `heartbeat_interval_seconds`/`offline_after_seconds`);
  `WM_MIN_WORKER_VERSION` default `0.2.0` confirmed, no `WM_SUPPORTED_WORKER_MAX`
  bound in v1 (platform server env, delivered as `min_worker_version`; worker
  release `0.2.0`); below minimum heartbeat stays 200 with
  `upgrade_required=true`, runtime returns 426 `WORKER_VERSION_UNSUPPORTED`,
  and the worker stops claiming without a restart loop. [V] contract /
  platform ADR-0016 / implementation.
- **Poll / update limits:** poll max count 10 (`WM_POLL_MAX_COUNT`; worker
  clamps `count` to <=10), max timeout 5000 ms (`WM_POLL_MAX_TIMEOUT_MS`);
  update body 131072 bytes (`WM_TASK_RESULT_MAX_BYTES`), `outputData` 65536
  bytes, `logs` 16384 bytes; worker migrated SQL policy `inline_max_bytes`
  from 1 MiB to a 32 KiB default (61440-byte maximum) and enforces serialized
  inline output <=65536 bytes, routing larger results to extract/artifact.
  [V] contract + worker code / [O] live adapter validation.
- **Body / gateway limits:** registration request/status/exchange, heartbeat,
  rotate and unregister bodies 16 KiB; management JSON 1 MiB; automation start
  32 KiB; APISIX worker upstream timeouts connect 5 s/read 20 s/send 10 s,
  management/enrollment/heartbeat/automation 30 s, native admin/UI 60 s,
  `retries: 0`; TLS terminates at Traefik. [V] C-16 / contract.
- **Security constants (platform; worker never validates Access JWT or calls
  management API):** CSRF TTL 7200 s, Access clock skew 30 s, JWKS cache
  3600 s. [V] C-16 / auth contract.
- **Platform env names (C-16 canonical, Worker Management server-side only):**
  `WM_WORKER_BASE_URL`, `WM_PUBLIC_BASE_URL`, `WM_MIN_WORKER_VERSION`,
  `WM_OVERLAP_SECONDS`, `WM_ROTATION_TTL_SECONDS`, `WM_ACCESS_*`,
  `WM_CSRF_*`, `WM_KEK*`, `WM_DB_*`, `WM_GATEWAY_*`, `WM_POLL_*`,
  `WM_TASK_*`, `WM_HEARTBEAT_*`, `WM_ROTATION_*`, `WM_ENROLLMENT_*`,
  `WM_INTERNAL_GATEWAY_TOKEN`. These are platform configuration, not worker
  env vars. Worker Management uses `WM_WORKER_BASE_URL` to generate the
  exchange response URLs (`server_url=<base>/api`,
  `heartbeat_url=<base>/heartbeat/v1`,
  `registration_url=<base>/registration`) and `WM_PUBLIC_BASE_URL` to generate
  `verification_uri` (`<base>/workers/register?code=...`); both must agree with
  the fixed worker endpoints. Platform values delivered to the worker arrive in
  runtime responses where applicable (`min_worker_version`,
  `heartbeat_interval_seconds`, `offline_after_seconds`,
  `contract_version`). [V] C-16.
- **Fixed worker endpoint config (v3, names preserved):**
  `CONDUCTOR_SERVER_URL=https://worker.hecvncomex.com/api`,
  `WORKER_MANAGEMENT_URL=https://conductor.hecvncomex.com/workers`,
  `WORKER_REGISTRATION_URL=https://worker.hecvncomex.com/registration`,
  `WORKER_HEARTBEAT_URL=https://worker.hecvncomex.com/heartbeat/v1`. Worker
  config uses them directly and validates they match the canonical endpoints;
  it does not derive URLs from platform `WM_*` env at runtime. Current code
  uses `CONDUCTOR_SERVER_URL` (it always did); target adds API key transport
  (`apikey` header). [V] v3 §10 / [P].

## Contracts consumed by the worker

| Contract (ComEx-Conductor) | Worker consumer | Used for | Status |
|---|---|---|---|
| `authentication-contract.md` | W-02, W-04, W-03 | `apikey` header only (key `cw_` + 43 base64url; query/cookie/Basic not accepted) on runtime/heartbeat/rotate/unregister; device secret `es_` + 43 in `X-Enrollment-Secret` on status/exchange; consumer `worker-<uuid>-v<N>`; no Cloudflare Access on worker host | [V] contract / [P] |
| `enrollment-contract.md` | W-02 | request (201)/status/exchange (`X-Enrollment-Secret` + body `enrollment_id`), rotate (202, approved start, no user code), unregister (202); states, error codes, expiry/interval, rate limits | [V] contract / [P] |
| `worker-runtime-contract.md` | W-04, W-06 | poll batch/single, update-v2/v1 request/response, ownership/lease rules, canonical workerid/domain rules, poll caps (count<=10 default, timeout<=5000), strict TaskResult fields, optional `supportsCancellation` accepted/passed through by the adapter, `outputData` <=65536 bytes / `logs` <=16384 bytes, no ack | [V] contract / [P] |
| `heartbeat-contract.md` | W-05 | `POST /heartbeat/v1` body (`worker_version`, `platform`, `state`, `active_tasks`, `capacity`, optional `instance_id`/`host_id`/`service_name`), response (`worker_id`, `server_time`, `heartbeat_interval_seconds`, `offline_after_seconds`, `rotation_requested`, `min_worker_version`, `contract_version`, `upgrade_required`), liveness rules | [V] contract / [P] |
| `error-contract.md` | W-01, W-02, W-04 | HTTP error envelope `{"error":{code,message,request_id}}`, full code registry (e.g. `INVALID_ENROLLMENT_SECRET`, `ENROLLMENT_NOT_READY`, `ENROLLMENT_CONSUMED`, `ENROLLMENT_EXPIRED`, `WORKER_ID_MISMATCH`, `WORKER_NOT_ACTIVE`, `WORKER_VERSION_UNSUPPORTED`, `POLL_COUNT_EXCEEDED`, `ASSIGNMENT_PERSIST_FAILED`), status meanings, retry guidance | [V] contract / [P] |
| `database-contract.md` | none | Platform-owned management DB; worker does not access it | N/A worker |
| `openapi.yaml` 1.0.0 | CI contract tests | Authoritative machine-readable schema | [P] |

## Endpoint mapping: current (verified) → target (v3)

Base: current `conductor.base_url` (example `https://worker.hecvncomex.com/api`)
must end `/api` [V] `core/config.py`. Target fixed worker endpoints are worker
env config: `CONDUCTOR_SERVER_URL=https://worker.hecvncomex.com/api`,
`WORKER_MANAGEMENT_URL=https://conductor.hecvncomex.com/workers`,
`WORKER_REGISTRATION_URL=https://worker.hecvncomex.com/registration`,
`WORKER_HEARTBEAT_URL=https://worker.hecvncomex.com/heartbeat/v1`; worker config
uses them directly and validates they match the canonical endpoints, without
deriving from platform env. Platform `WM_WORKER_BASE_URL`/`WM_PUBLIC_BASE_URL`
are Worker Management server config that generate the exchange response URLs
and `verification_uri` (`/workers/register?code=...`) and must agree with the
fixed worker endpoints; exchange response URLs must match them. [V] C-16 / v3 §10.

| Purpose | Current worker call | Target worker call | Auth change | Notes |
|---|---|---|---|---|
| Poll batch | `GET {base}/tasks/poll/batch/{taskType}?workerid=<username>&count&timeout[&domain]` | `GET https://worker.hecvncomex.com/api/tasks/poll/batch/{taskType}?workerid=<canonical uuid>&count&timeout[&domain]` | Basic → `apikey` | Path unchanged; `workerid` optional, if present must equal canonical UUID (403 `WORKER_ID_MISMATCH`); `count` 0..10 default, `timeout` 0..5000 (`POLL_COUNT_EXCEEDED`/`POLL_TIMEOUT_EXCEEDED`); `domain` absent or equal policy domain; empty -> 200 `[]` |
| Poll single | not used | `GET /api/tasks/poll/{taskType}` (available, not used initially) | `apikey` | No count/timeout (400 `INVALID_INPUT`); task 200 / no task 204; same policy/ownership |
| Update v2 | `POST {base}/tasks/update-v2` | `POST https://worker.hecvncomex.com/api/tasks/update-v2` | Basic → `apikey` | TaskResult strict fields (unknown -> 400 `UNSUPPORTED_FIELD`; `externalOutputPayloadStoragePath`/`subWorkflowId` rejected; optional `supportsCancellation` accepted/passed through; `outputData` <=65536 bytes / `logs` <=16384 bytes; update body 131072 bytes; over output -> 413); 200 next Task or 204; adapter persists assignment before returning; duplicate terminal -> 409 `TASK_ALREADY_TERMINAL`; lost/ambiguous response not blindly retried as v2 (use v1 outbox) |
| Update v1 | `POST {base}/tasks` | `POST https://worker.hecvncomex.com/api/tasks` | Basic → `apikey` | Fallback and outbox (`claim_next=False`); identical duplicate terminal -> 200 no-op; differing -> 409 `TASK_ALREADY_TERMINAL` |
| Ack | none | none (not routed) | - | Verified absent in SDK 2.1.0 / Conductor 3.34.12; do not call `/api/tasks/{taskId}/ack` |
| Heartbeat | none (local registry only) | `POST https://worker.hecvncomex.com/heartbeat/v1` | `apikey` | New; 30 s interval; worker ID derived from consumer |
| Enrollment request | none | `POST https://worker.hecvncomex.com/registration/v1/request` | none | 201; rate limited 10/min/IP; body ≤16 KiB; fields name/hostname/platform/worker_version/requested_task_types; lost 201 -> new enrollment |
| Enrollment status | none | `POST https://worker.hecvncomex.com/registration/v1/status` | `X-Enrollment-Secret` + body `enrollment_id` | 200 state/expiry/interval; 401 bad secret; 429/lockout; no secret in query |
| Enrollment exchange | none | `POST https://worker.hecvncomex.com/registration/v1/exchange` | `X-Enrollment-Secret` + body `enrollment_id` | 200 `{worker_id, api_key, credential_version, server_url, heartbeat_url, registration_url, name, contract_version}`; `Cache-Control: no-store`; 409 `ENROLLMENT_CONSUMED` on replay; response loss -> new enrollment |
| Rotate | none | `POST https://worker.hecvncomex.com/registration/v1/rotate` | `apikey` (current key) | 202 `{enrollment_id, device_secret, kind:rotation, expires_in:900, interval:5, credential_version_expected}`; body <=16 KiB; requires admin rotation request; then status/exchange; overlap 300 s default, min grace 30 s |
| Unregister | none | `POST https://worker.hecvncomex.com/registration/v1/unregister` | `apikey` | 202 `{operation_id, worker_id, state:revoking}`; body <=16 KiB; local wipe after 202 or 401/403 `WORKER_NOT_ACTIVE` |
| Human management API/UI | `GET /workers/api/v1/workers` for `list --registered`; UI for enrollment approval | One page per CLI invocation (`host`, `limit`, `cursor`); no runtime calls | Human Cloudflare Access application JWT via `CF-Access-Token` to the edge; `worker.read` for listing | Never uses a worker key or falls back to local inventory |

Everything else on the worker host is denied by APISIX (default 404). [V]
brief §64 / [P] gateway config. The human host `conductor.hecvncomex.com` is
Cloudflare Access-protected and is never called by worker runtime code. [V]
brief §16.

## Error envelope and status codes consumed

Target platform error body: `{"error":{"code":"...","message":"...",
"request_id":"..."}}` (WM JSON responses); APISIX-native 401/403/429/413
rejections do **not** use this envelope. [V] error-contract §1, §6. Status
meanings: 400 invalid input, 401 missing/invalid credential, 403 authenticated
but not permitted/state denies, 404 unknown/concealed, 409 state conflict
(`ENROLLMENT_NOT_READY`/`ROTATION_IN_PROGRESS` retryable with `Retry-After`),
410 expired, 412 precondition, 413 body too large, 415 media type, 426 worker
version unsupported, 429 rate limit/locked out (`Retry-After`), 500/502/503/504
server/upstream failures (retry with backoff where safe). [V] error-contract §3.
Worker maps these to its own `E_*` codes as described in W-01/W-02/W-04; it
must not parse or depend on platform-internal error strings beyond `code` for
diagnostics. [P]

## Versioning and compatibility rules

- Additive minor, breaking major, deprecation window, supported worker versions
  with `min_worker_version` enforced by Worker Management/heartbeat. [V] brief
  §56, §49.
- Worker pins the contract version it was built/tested against; a contract
  minor upgrade requires re-running contract tests and a compatible worker
  release; a major upgrade requires a new worker major/minor and migration
  notes. [P]
- Conductor native routes may change on Conductor upgrades; the worker currently
  pins compatibility tests to `conductor-python==2.1.0` and inspected Conductor
  3.34.12 and must re-validate on upgrade. [V] ADR-0001.
- `min_worker_version` from the platform gates runtime task claiming (W-05). [P]

## Contract validation in CI

1. Resolve the pinned contract version/artifact (tag/release from ComEx-Conductor
   or approved mirror); verify digest; do not silently track `main`. Implemented
   by `.github/workflows/ci.yml` job `contract-pin` using the
   `COMEX_CONDUCTOR_READ_TOKEN` repository secret (read access to the private
   platform repository) and `scripts/check_contract_pin.py`. [P]
2. Schema conformance: validate worker request/response fixtures (poll/update
   payloads, enrollment, heartbeat) against the pinned OpenAPI schemas. [P]
3. Negative conformance: unknown/extended fields, missing required fields, wrong
   content type, body-size limits. [P]
4. Mock server tests for enrollment/status/exchange/rotate/unregister/heartbeat
   with real error statuses; assert no secret logging. [P]
5. Keep existing `tests/unit/test_conductor_contract.py` and
   `scripts/validate_conductor_metadata.py` in CI; add contract job to
   `.github/workflows/ci.yml` (currently lint, mypy, drift checks, tests, build,
   Windows tests, Docker smoke). [V] `.github/workflows/ci.yml`
6. Failing contract test blocks release; contract version bump triggers
   `consumer-compatibility.md` review. [P]

## Worker documentation cross-reference

- [../architecture/02-registration-client.md](../architecture/02-registration-client.md)
- [../architecture/04-http-transport.md](../architecture/04-http-transport.md)
- [../architecture/05-worker-runtime.md](../architecture/05-worker-runtime.md)
- [../architecture/06-task-execution.md](../architecture/06-task-execution.md)
- [consumer-compatibility.md](consumer-compatibility.md)
- [../validation/compatibility-validation.md](../validation/compatibility-validation.md)
