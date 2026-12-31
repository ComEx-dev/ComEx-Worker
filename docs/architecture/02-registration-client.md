# W-02 - Registration Client

## 1. Component identifier and name

`W-02` - Worker enrollment and lifecycle registration client (`registration/`
module inside ComEx-Worker, invoked by `comex-worker register`, `register --rotate`
and `unregister`).

## 2. Purpose and business objective

Move a worker from unenrolled to an active, minimally scoped runtime credential
without exposing long-lived credentials to humans or shell history. The worker
requests an enrollment, a human approves it through Cloudflare Access + Worker
Management, and the worker exchanges a one-time device secret for the server-
issued worker ID and API key. The same client drives credential rotation and
deregistration. [V] v3 §5-§6; contract 1.0.0 `enrollment-contract.md` / `[P]`
implementation.

## 3. Scope and explicit non-scope

In scope: request/status/exchange/rotate/unregister client behavior, device
secret handling, user-code display and browser/headless flow, polling/backoff/
expiry, response-loss recovery, rotation adoption, unregister wipe, error
mapping and secret-safe logging. [P]

Non-scope: human approval UI, Cloudflare Access JWT validation, RBAC,
gateway consumer reconciliation and APISIX config (completed by platform
components in ComEx-Conductor); credential storage format/permissions (W-03); TLS/proxy
mechanics (W-04); runtime poll/heartbeat loops (W-04, W-05); Conductor native
task endpoints (W-06). [P]

## 4. Responsibilities

- Build the enrollment request metadata (name, hostname, platform, worker
  version, requested task types) from local config. [P]
- POST request; display `user_code` and `verification_uri`; optionally open the
  browser; poll status until terminal; exchange once on `ready`. [P]
- Send the device secret only in the `X-Enrollment-Secret` request header and
  never in URLs, query strings, logs, argv or files. [V] brief §17; contract
  `enrollment-contract.md` §2, §10.
- Verify the delivered API key before committing it, then hand it to W-03 for
  atomic installation and config reference update. [P]
- Recover safely from lost/ambiguous request, rotate or exchange responses. [P]
- Rotate the credential through a replacement enrollment and adopt the new key
  atomically while keeping the old one valid until server-side overlap expiry.
  [P]
- Unregister with the current API key and wipe the local credential only after
  server acceptance (202, or 401/403 `WORKER_NOT_ACTIVE` on retry). [V]
  contract §8 / [P]
- Emit structured, secret-free progress/audit events. [P]

## 5. Component architecture diagram

```mermaid
sequenceDiagram
  participant CLI as Worker CLI (W-01/W-02)
  participant ST as Credential store (W-03)
  participant GW as APISIX / Worker host
  participant WM as Worker Management + DB
  participant H as Human browser (Cloudflare Access)
  CLI->>GW: POST /registration/v1/request {name, hostname, platform, worker_version, requested_task_types}
  GW->>WM: forward (no auth, rate limited)
  WM-->>CLI: 201 {enrollment_id, device_secret (es_...), user_code, verification_uri, expires_in=600, interval=5}
  CLI->>H: display verification_uri + user_code (browser optional)
  H->>WM: Access login; GET /workers/register?code=...; approve (RBAC worker.approve, CSRF)
  WM->>WM: pending -> approved -> provisioning -> ready (reconciler applies + verifies consumer; new credential remains pending until exchange)
  loop poll every interval (default 5s)
    CLI->>GW: POST /registration/v1/status (X-Enrollment-Secret, body {enrollment_id})
    GW->>WM: forward
    WM-->>CLI: {state: pending|approved|provisioning|ready|rejected|expired|failed}
  end
  CLI->>GW: POST /registration/v1/exchange (X-Enrollment-Secret, body {enrollment_id})
  WM-->>CLI: 200 {worker_id, api_key (cw_...), credential_version, server_url, heartbeat_url, registration_url, name, contract_version}
  CLI->>CLI: verify key (count=0 poll) then atomic install through W-03
  CLI->>ST: persist {worker_id, api_key, credential_version, fingerprint, server_url, ...}
```

Authoritative wire contract: `ComEx-Conductor/docs/contracts/enrollment-contract.md`
and `openapi.yaml` version 1.0.0 (pinned contract baseline 1.0.0, 2026-12-26;
platform repository owns the schemas). [V] contract text / [P] implementation.

## 6. Internal module structure

| Module (proposed) | Responsibility |
|---|---|
| `registration/models.py` | Request/response/status models, state enum, local session |
| `registration/client.py` | HTTPS transport calls, retry/polling logic, header injection |
| `registration/enroll.py` | `register` orchestration: request -> display -> poll -> exchange -> install |
| `registration/rotate.py` | `register --rotate` orchestration and adoption |
| `registration/unregister.py` | authenticated unregister and local wipe |
| `registration/recovery.py` | response-loss classification and operator guidance |

Implemented building blocks reused: `security/secrets.py` `SecretResolver` refs
(not for device secret), `cli/common.py` error envelope, `core/errors.py` codes,
W-04 HTTP client configuration and W-03 credential store. [V]/[P]

## 7. External dependencies

- Worker host `https://worker.hecvncomex.com` registration endpoints (APISIX
  gateway), rate limits, TLS/HTTP1.1 via W-04. Contract base URL:
  `https://worker.hecvncomex.com/registration/v1`. [V] contract §2 / [P]
- Worker Management service + PostgreSQL (states, device-secret hash, approval,
  exchange, rotation request, audit) - platform side. [P]
- Cloudflare Access human login and RBAC for approval - browser side only. [P]
- Local credential store (W-03) and config file writer (existing
  `_write_raw_config`, atomic replace + validation). [V] `cli/app.py:225-236`.
- System clock (TLS validation; expiry uses monotonic time after response). [P]

## 8. Interfaces and integration contracts

Fixed worker endpoints (target, worker env contract; names preserved):
`CONDUCTOR_SERVER_URL=https://worker.hecvncomex.com/api`,
`WORKER_MANAGEMENT_URL=https://conductor.hecvncomex.com/workers`,
`WORKER_REGISTRATION_URL=https://worker.hecvncomex.com/registration`,
`WORKER_HEARTBEAT_URL=https://worker.hecvncomex.com/heartbeat/v1`. Worker
config uses these directly and validates they match the canonical endpoints;
it does not derive URLs from platform `WM_*` env at runtime. [V] v3 §10.
Platform-side Worker Management env `WM_WORKER_BASE_URL=https://worker.hecvncomex.com`
and `WM_PUBLIC_BASE_URL=https://conductor.hecvncomex.com` are server
configuration used to generate the exchange response URLs and
`verification_uri` and must agree with these fixed worker endpoints; they are
not worker env vars. [V] C-16 / [P]

| Operation | Method/path | Auth | Notes |
|---|---|---|---|
| Request enrollment | `POST /registration/v1/request` | none; IP rate limit 10/min | Body: `name`, `hostname`, `platform`, `worker_version`, `requested_task_types`; max 16 KiB; returns **201** `{enrollment_id, device_secret, user_code, verification_uri, expires_in, interval}` + `Cache-Control: no-store` |
| Poll status | `POST /registration/v1/status` | `X-Enrollment-Secret: es_...` | Body `{"enrollment_id":"<uuid>"}`; 200 with `state`, `user_code`, `expires_in`, `interval`; rejected includes `rejection_reason`, failed includes `error_code` |
| Exchange | `POST /registration/v1/exchange` | `X-Enrollment-Secret: es_...` | Body `{"enrollment_id":"<uuid>"}`; one-time; returns `{worker_id, api_key, credential_version, server_url, heartbeat_url, registration_url, name, contract_version}`; `Cache-Control: no-store` |
| Rotate (worker-initiated) | `POST /registration/v1/rotate` | `apikey: <current API key>` | Requires open admin rotation request (TTL default 900 s); returns **202** `{enrollment_id, device_secret, kind:"rotation", expires_in=900, interval=5, credential_version_expected}`; same status/exchange follow; no user code/approval step |
| Unregister | `POST /registration/v1/unregister` | `apikey: <current API key>` | Optional `Idempotency-Key` and body `{reason?}`; returns **202** `{operation_id, worker_id, state:"revoking"}` |

Device secret is sent only in the dedicated header, never a query string. [V]
contract §2, §10. User code is a lookup handle, not an authorization secret. [V]

### 8.1 Request fields and validation

`name` 1-128 chars; `hostname` 1-255 self-reported; `platform` enum
`windows|linux|darwin|docker`; `worker_version` SemVer; `requested_task_types`
1-16 unique `^[a-z][a-z0-9_.]{0,63}$`, each present in the live Conductor
task-definition catalog read by Worker Management (unknown -> 400
`UNKNOWN_TASK_TYPE`; old built-in names need a plugin or retained template
definition). Worker config and enrollment emit only explicitly configured or
installed plugin task types, never a built-in default vocabulary. Additional fields
rejected. [V] contract §3.
Docker containers must report `platform: docker` explicitly (platform enum maps
Docker containers to `docker`, not host-detected `linux`). [V] contract / [P]
Each local `workers[]` entry enrolls separately (request `name` distinguishes
display when multiple workers exist), yielding its own server-issued worker
ID/credential; multiple instances/services/containers remain isolated by their
own config and state dir. [P]

### 8.2 Display, browser vs headless

- Interactive: print `verification_uri` (includes `?code=<user_code>`) and
  `user_code`, then attempt to open the URL with the platform browser unless
  `--no-browser`/`--headless`; browser failures are non-fatal. The browser URL
  appends the resolved enrollment name as a URL-encoded, non-secret `name`
  query parameter. [P]
- Headless: print URL and code; poll until expiry/approval. No Access login is
  attempted on the worker host. [V] contract §1 / [P]
- The CLI displays the server-provided URL verbatim and never adds secrets to
  it. [P]

### 8.3 Polling, backoff and expiry

- Request response gives `expires_in` (default 600 s) and `interval` (default
  5 s). Poll at `interval`; never faster. [V] contract §3-§4 / [P]
- On 429/5xx/network errors: backoff with jitter from `interval`, cap 30 s;
  honor `Retry-After`; 429 lockout (`ENROLLMENT_LOCKED`, 300 s default after 10
  secret failures in 5 min) stops retrying that enrollment immediately. [V]
  contract §4, §11 / [P]
- Expiry enforced locally with monotonic time from response receipt and by
  server: 410 `ENROLLMENT_EXPIRED`; stop polling. [V] contract §5 / [P]
- Poll stops on terminal states: `ready` -> exchange; `rejected` (403
  `ENROLLMENT_REJECTED`), `expired`, `failed`, `consumed` -> non-zero exit. [V]
  contract §5 / [P]
- Request is not idempotent: lost 201 cannot be recovered; start a new
  enrollment; do not retry a timed-out request more than once with backoff. [V]
  contract §3 / [P]

### 8.4 Exchange and atomic credential install

1. On `ready`, POST `/registration/v1/exchange` with device secret and
   `enrollment_id` once. Use a local lock file in the state dir to prevent
   concurrent local exchange. [P]
2. Receive the exchange response; validate its strings/types, `server_url` ends
   `/api` and equals fixed `CONDUCTOR_SERVER_URL`, `heartbeat_url` equals fixed
   `WORKER_HEARTBEAT_URL`, `registration_url` equals fixed
   `WORKER_REGISTRATION_URL`, `contract_version` is same-major compatible with
   1.0.0 (minor/patch drift warns; unsupported major stops), `name` allowed.
   Do not write if validation fails. [V]
   contract §5 / [P]
3. Verify the key with an authenticated safe probe (`GET` poll with `count=0`,
   `timeout=0`, W-04) — claims no task. If verification fails, do not install;
   report (the enrollment is consumed). [P]
4. Install atomically via W-03: record includes `worker_id`, `api_key`, `credential_version`,
   `fingerprint: sha256:<hex>`, `server_url`, `consumer_name`
   (`worker-<uuid>-v<N>`), `heartbeat_url`, `registration_url`, `contract_version`,
   `installed_at`. Exactly one credential record per configured worker;
   each worker process reads only its own record. [V]
   contract §5, authentication-contract §5.1 / [P] W-03
5. Update config (`registration.worker_id`, credential reference) using the
   existing validate-then-atomic-replace pattern. If this step fails, the
   installed credential is unreferenced but not harmful; report the path and
   remediation. Do not leave the old Basic reference active. [P]
6. Log only worker ID, credential version, fingerprint prefix and timestamp. [P]

### 8.5 Response-loss recovery

- **Exchange response lost:** server consumed the enrollment atomically; retry
  returns 409 `ENROLLMENT_CONSUMED` and the key is not re-delivered. Do not
  retry blindly. The CLI exits non-zero with a safe message containing only
  non-secret context (`enrollment_id`, worker `name`, hostname, UTC time); the
  operator finds the orphan in Worker Management `/workers` (by name/hostname/
  time or the enrollment/audit view), revokes/deregisters the orphan worker,
  rejects or lets any pending enrollment expire, then runs `comex-worker
  register` again for a fresh enrollment. `409 ENROLLMENT_CONSUMED` is reported
  as consumed and never retried. [V] contract §5, v3 §5 / [P] ADR-0010
  / [P]
- **Request response lost:** enrollment exists but its secret was never
  received; it expires; start a new request. [V] contract §3
- **Rotate response lost:** old key remains valid and the local record is kept;
  the CLI never retries exchange and reports the rotation outcome as unknown
  with `worker_id`/enrollment metadata and next steps. The operator checks the
  worker's credential version/rotation state in Worker Management, lets the
  rotation request/enrollment expire or has the admin revoke the orphan new
  credential, then starts a new rotation request and reruns `register --rotate`
  while the old key is valid. If the old key was already revoked the worker
  stops/degraded; admin-assisted rotation or re-enrollment is required. No
  secret recovery path exists. [V] contract §7 / [P] ADR-0010
- CLI error output states the unknown outcome and recovery steps; no key
  material is printed. [P]

### 8.6 Rotation adoption

- Admin initiates rotation: `POST /workers/api/v1/workers/{id}/rotate` (WM UI/
  API, 15 min TTL request + audit). Worker operator runs
  `comex-worker register --rotate` within the window. [V] contract §7
- Client sends `POST /registration/v1/rotate` with the current `apikey`; 202
  returns replacement enrollment context (`enrollment_id`, `device_secret`,
  `kind=rotation`, `expires_in`, `interval`, `credential_version_expected`).
  Rotation enrollment starts `approved` (admin request is approval). [V] contract §7
- Poll status and exchange exactly as normal enrollment using the rotation
  enrollment's device secret + id; policy is copied and cannot expand. [V]
  contract §7
- Adoption: verify the new key (count=0 poll), then atomically replace the
  credential record (version N+1) while retaining the previous key material in
  the bounded `previous` block (version/fingerprint/valid_until) for revert
  until server-side overlap ends (default 300 s, minimum grace 30 s, or first
  observed use of new key); scrub `previous` before/at overlap expiry. Adoption
  is hot reload at the next credentialed request via the credential provider;
  no supervisor/worker restart is required for default stores (ADR-0010).
  Static read-only systemd/Docker secret mounts require operator replacement +
  restart. If the new key receives 401/403 during overlap and `previous` is
  valid, one bounded retry with `previous` may revert the record; otherwise
  fail closed and surface auth failure without tight retries. If any step fails
  before commit, keep the old key active and report; do not delete it. [V]
  contract §7, authentication-contract §5.3 / [P] ADR-0010
- Suspected compromise: admins revoke immediately (no overlap) and the worker
  re-enrolls with a new identity; the CLI surfaces 401/403 clearly. [V] v3 §6

### 8.7 Unregister

`comex-worker unregister` sends `POST /registration/v1/unregister` with the
current API key (optional `Idempotency-Key`, optional body reason ≤256 chars). [P]

- 202 `{operation_id, worker_id, state:"revoking"}`: wipe the local credential
  record and remove the credential reference; log worker ID and operation ID only.
  [V] contract §8 / [P]
- On retry, 401 (APISIX, key already gone) or 403 `WORKER_NOT_ACTIVE` means
  access is already removed; treat as unregistered and wipe locally. [V]
  contract §8
- 5xx/network: keep the local credential; report; operator retries. [P]
- Unregister does not delete Conductor task history; platform keeps audit
  events. [V] contract §8

### 8.8 Error/status mapping

| Server/transport result | CLI behavior | Error code / exit |
|---|---|---|
| 400 `INVALID_INPUT`/`UNKNOWN_TASK_TYPE` | no retry; show safe field error | `E_VALIDATION` 2 |
| 401 `INVALID_ENROLLMENT_SECRET` / 401 apikey | terminal; no credential change; lockout rules | `E_AUTH` 6 |
| 403 `ENROLLMENT_REJECTED` / `WORKER_NOT_ACTIVE` | terminal; show reason/state | `E_AUTHORIZATION` 3 |
| 404 unknown | terminal | `E_NOT_FOUND` 4 |
| 409 `ENROLLMENT_CONSUMED`/`ENROLLMENT_FAILED`/`ENROLLMENT_CANCELLED`/`NO_ACTIVE_ROTATION_REQUEST`/`ROTATION_IN_PROGRESS` | terminal or bounded retry per `Retry-After`; show next step | `E_CONFLICT` 5 |
| 409 `ENROLLMENT_NOT_READY` | continue polling; `Retry-After: 5` | (retry) |
| 410 `ENROLLMENT_EXPIRED`/`ROTATION_REQUEST_EXPIRED` | terminal; no credential change | `E_CONFLICT` 5 |
| 413/415 | no retry; fix body/content type | `E_VALIDATION` 2 |
| 429 `RATE_LIMITED`/`ENROLLMENT_LOCKED` | honor `Retry-After`; bounded retries; lockout stop | `E_NETWORK` 7 |
| 503 `SERVICE_UNAVAILABLE` | bounded retry with backoff during poll; exchange ambiguity handled per §8.5 | `E_NETWORK` 7 |
| TLS / proxy / connect failure | classified per W-04; doctor remediation | `E_TLS`/`E_PROXY`/`E_NETWORK` 6/7 |
| Version below `min_worker_version` (from exchange/heartbeat) | stop and instruct upgrade | `E_CONFIG` 2 |

[V] errors contract 1.0.0 `error-contract.md` / [P] CLI mapping.

## 9. Data models and state transitions (where applicable)

Enrollment states: `pending -> approved -> provisioning -> ready -> consumed`;
`pending`/`approved`/`provisioning`/`ready` -> `expired`; `approved`/
`provisioning` -> `failed`; `pending` -> `rejected`; `pending`/`approved` ->
`cancelled` (internal only). Rotation enrollments start `approved` after the
authenticated rotate claim. Canonical platform lifecycle: activation
verification leaves the new credential `pending` and enrollment `ready`; only
exchange atomically consumes the enrollment and makes the credential `active`
and worker `active` (rotation exchange marks the old credential `superseded`
with overlap; consumer-restriction whitelists include all rendered consumer
names pending/active/superseded). [V] platform contracts / canonical reconciliation.

Local in-memory session model (device secret never persisted): [P]

```text
EnrollmentSession
  enrollment_id, user_code, verification_uri, expires_at_monotonic
  interval_seconds, state, last_status_at, attempts
  device_secret (memory only; zeroized on exit)
```

Exchange result -> W-03 `CredentialRecord`; no enrollment secret is written to
disk. The local config gains/updates only the worker ID and credential
reference. [P]

## 10. Configuration and environment variables

| Setting | Default | Purpose |
|---|---|---|
| `WORKER_REGISTRATION_URL` (worker env, fixed; config `registration.base_url`) | `https://worker.hecvncomex.com/registration` | Registration client base; validated against canonical endpoint |
| `WORKER_MANAGEMENT_URL` (worker env, fixed; config `registration.management_url`) | `https://conductor.hecvncomex.com/workers` | Printed/referenced verification origin; not called by worker; validated against canonical endpoint |
| `CONDUCTOR_SERVER_URL` (worker env, fixed; config `conductor.base_url`) | `https://worker.hecvncomex.com/api` | Runtime API base; must end `/api`; validated against canonical endpoint |
| `WORKER_HEARTBEAT_URL` (worker env, fixed; config `conductor.heartbeat_url`) | `https://worker.hecvncomex.com/heartbeat/v1` | Returned at exchange; used by W-05; validated against canonical endpoint |
| `registration.connect_timeout_seconds` | 10 | Per-request connect timeout |
| `registration.read_timeout_seconds` | 30 | Per-request read timeout |
| `registration.poll_max_seconds` | 30 | Backoff cap for status polling |
| `registration.verify_timeout_seconds` | 10 | Post-exchange key verification budget |
| `--headless` / `--no-browser` | false | Suppress browser launch |
| `--timeout` | server `expires_in` | Local wait bound |
| Proxy/CA | `conductor.*`, `HTTPS_PROXY`/`NO_PROXY`/`SSL_CERT_FILE` | Shared with W-04; same host/path |

Retries: request only on 429/503 with `Retry-After` (max 3, no ambiguous timeout
retry loop); status poll retries network/429/503 with backoff; exchange never
auto-retries after an ambiguous failure; rotate one-shot per invocation;
unregister retries only on 429/503/TLS-connect before a response, bounded. [P]

## 11. Authentication and authorization

Five identities are separated: human (Access subject approving), worker
(server-issued worker UUID/APISIX consumer), host (self-reported metadata),
enrollment credential (one-time `es_` device secret), runtime credential (`cw_`
API key). [V] v3 §6; authentication-contract §1.

- Request endpoint is unauthenticated by design; abuse handled by IP rate limit
  and human approval. [V] v3 §5
- Status/exchange prove possession of device secret via header + enrollment_id;
  user code or worker ID is not accepted as authorization. [V] contract §4-§5
- Approver must hold `worker.approve`, be authenticated via Cloudflare Access
  JWT validated by WM, and requested task types must be inside the approver's
  delegated scope/catalog. [V] contract §6
- Rotate/unregister require an active worker API key through APISIX; rotation
  cannot expand permissions. [V] contract §7-§8
- The CLI never approves, never submits an Access JWT, and never stores a human
  session. [P]
- Accepted residual risk: possession of the API key is worker identity until
  revoked; no hardware-bound attestation. [V] v3 §12

## 12. Error handling and failure scenarios

- Worker Management or DB unavailable -> 503 `SERVICE_UNAVAILABLE`; CLI backs
  off and reports; no partial credential. [P]
- Reconciler/config activation failure -> enrollment `failed`; CLI reports
  safe code from status; no raw YAML/secrets. [P]
- Concurrent approvals: first wins; second 409 `ENROLLMENT_STATE_CONFLICT`; CLI
  shows state. [V] contract §6
- Expiry during poll -> 410/local timer; no credential. [V]/[P]
- Lost exchange/rotate/request response -> recovery per §8.5. [P]
- Rotation request absent/expired -> 409 `NO_ACTIVE_ROTATION_REQUEST` / 410
  `ROTATION_REQUEST_EXPIRED`; current key stays valid. [V] contract §7
- Clock skew -> expiry uses monotonic time; TLS still validates system clock;
  doctor reports clock/skew (platform JWT validation uses 30 s skew; worker
  never validates Access JWT). [V] auth contract / [P]
- Local disk full/permission error during credential write -> atomic temp
  failure, no partial file, old credential intact. [P]

## 13. Logging, monitoring and audit requirements

- CLI logs: event, enrollment_id, user_code, state transitions, worker_id,
  credential_version, fingerprint prefix, HTTP status, request_id, latency;
  never device_secret, api_key, Authorization, X-Enrollment-Secret or response
  body. [P]
- Never log request/response bodies of request, exchange of secrets; redact
  known values; no key material in exception text. [P]
- Platform records audit for approve/reject/rotate/revoke/deregister; CLI does
  not write platform audit. [V] contract §11 / [P]
- Worker metrics: enrollment attempts/failures, last state, credential version;
  no key material. [P]

## 14. Performance and resource constraints

- Request/status/exchange/rotate/unregister bodies are small (registration
  routes 16 KiB body limit; worker control 128 KiB; heartbeat 16 KiB). [V]
  contract / brief §57.
- One enrollment flow per supervisor instance (enrolled worker identity) at a time; local lock prevents
  concurrent exchange/rotate in the same state directory. [P]
- Polling default 5 s for up to 600 s; overlap default 300 s; rotation TTL
  default 900 s; negligible CPU/network; waits interruptible (Ctrl-C). [V]
  contract / [P]

## 15. Security considerations

- Device secret `es_` + 32 random bytes base64url, returned once; server stores
  only SHA-256 hash; 256-bit entropy. [V] authentication-contract §5.1
- Never put secrets in URLs or query strings (including verification URL);
  header/body only; no browser history or proxy URL logs leak the key. [P]
- TLS verification mandatory, HTTP/1.1, no redirects; proxy/CA per W-04. [V]
- Exchange response `Cache-Control: no-store`/`Pragma: no-cache`; CLI must not
  cache or log bodies. [V] contract §5
- User code low entropy, not authentication; enumeration prevented by rate
  limits, lockout and the status/exchange secret. [V] contract §4, §11 / [P]
- Avoid symlink/TOCTOU on credential writes: O_EXCL mode 0600 in 0700 dir,
  fsync, rename (W-03). [P]
- Abandoned enrollments must not leave usable keys; platform cleans expired
  provisioned credentials. [V] contract §9 / [P]
- Credential wipe only after confirmed revoke or 202; server revocation is the
  security boundary (local wipe best effort). [P]

## 16. Testing and acceptance criteria

Target tests (mock registration server, no live platform dependency): [P]

1. Request 201 -> pending -> approved -> provisioning -> ready -> exchange
   succeeds; credential installed with correct fields; second exchange 409
   `ENROLLMENT_CONSUMED`.
2. Display URL/code; browser launch suppressed under `--headless`; no Access
   login attempted; status/exchange carry `X-Enrollment-Secret` + enrollment_id.
3. Expiry (local and 410) leaves no credential and exits non-zero; rejected 403
   and failed/expired states clear.
4. Lost exchange response: no retry loop, no credential, recovery message
   contains new-enrollment and orphan-revoke guidance; lost request/rotate
   behavior per §8.5.
5. 409 `ENROLLMENT_NOT_READY` retries per `Retry-After: 5`; 429/lockout honors
   `Retry-After`; 503 bounded; 401/403 terminal.
6. Rotation happy path: 202 -> status -> exchange -> new key verified/atomically
   adopted, version incremented, `consumer_name` updated; failure keeps old key;
   expired/absent request leaves old key; lost rotate response leaves old key.
7. Unregister 202 wipes; 401/403 `WORKER_NOT_ACTIVE` on retry wipes; 5xx keeps
   credential.
8. Output (text/JSON) and logs never contain device secret or API key (scan
   captured output/log files).
9. Concurrent local `register` invocations serialize on the lock and cannot
   double-exchange.
10. `doctor` uses no mutating registration endpoints.

## 17. Architecture decisions and alternatives

- Device secret + user code + Cloudflare Access human approval (platform
  ADR-0005); CLI implements only the client side. [V]/[P]
- Polling status instead of long-poll/WebSocket: simpler through corporate
  proxies/Zscaler and APISIX; 5 s interval acceptable. [P]
- No automatic retry of exchange: avoids duplicate/replayed credential delivery
  and aligns with atomic consumption. [P]
- Credential adoption via verify-then-atomic-replace; old key retained until
  server overlap expiry. [P]
- Rotation via `register --rotate` rather than a separate binary command;
  matches v3 CLI list and reuses enrollment flow. [P]

## 18. Open questions and technical blockers

1. Contract 1.0.0 is the pinned baseline; platform may revise fields in a
   later contract version. Re-validate on contract revision. [V]
2. Resolved by ADR-0010: orphan recovery uses a safe CLI message with
   enrollment_id/name/hostname/time; the operator revokes/deregisters the orphan
   in Worker Management and starts a fresh enrollment/rotation. The CLI never
   retries exchange or recovers secrets. [V]
3. Resolved by ADR-0010: adoption is hot reload at the next credentialed
   request; default stores need no restart, static read-only mounts require
   operator replacement + service/container restart. [V]
4. ~~Task-type catalog source~~ — **Resolved:** Worker Management reads the live
   Conductor task-definition catalog (`GET /api/metadata/taskdefs`) and worker
   config accepts any valid identifier `^[a-z][a-z0-9_.]{0,63}$`; the three
   retained template types remain definitions, not a worker allowlist. [V]
5. Library/algorithm for zeroizing device secret in Python memory (best effort).
   [O]
6. Headless/CI registration beyond the 600 s window (no device-secret
   persistence in first release). [O]
7. Exact expected `contract_version` handling when platform minor advances
   (warn vs refuse). [O]

## 19. Dependencies on other architecture documents

- W-00 [architecture.md](architecture.md); platform
  `ComEx-Conductor/docs/architecture/07-worker-registration-enrollment.md`,
  `ComEx-Conductor/docs/architecture/08-credential-lifecycle.md`.
- [01-cli-design.md](01-cli-design.md), [03-credential-storage.md](03-credential-storage.md),
  [04-http-transport.md](04-http-transport.md), [05-worker-runtime.md](05-worker-runtime.md).
- Contracts: `ComEx-Conductor/docs/contracts/enrollment-contract.md`,
  `authentication-contract.md`, `error-contract.md`, `openapi.yaml`; local
  [../contracts/README.md](../contracts/README.md).
- Existing [../operations/runbook.md](../operations/runbook.md),
  [../security/threat-model.md](../security/threat-model.md).

## 20. Component owner and implementation boundary

Owner: Worker Runtime (registration client). Implementation boundary: new
`src/comex_worker/registration/` and CLI wiring; no platform-side code. Platform
enrollment/approval/reconciliation remains owned by ComEx-Conductor. Any
deviation from the pinned contract requires an ADR/contract change in
ComEx-Conductor before implementation. [P]
