# W-04 - HTTP Transport

## 1. Component identifier and name

`W-04` - Outbound HTTPS transport layer for Conductor runtime routes,
heartbeat and registration (`conductor/client.py` plus new registration/
heartbeat clients).

## 2. Purpose and business objective

Provide a single, hardened HTTPS/1.1 outbound client path from corporate hosts
through Zscaler/proxy to the worker gateway. Current worker traffic uses HTTP
Basic auth to a Conductor/Nginx edge. The target path authenticates runtime
calls with APISIX API keys (`apikey` header), uses the device secret header only
on registration routes, never disables TLS verification, and supports Windows,
Linux and Docker proxy/CA configurations (v3 §1, §5, §10; brief §23, §55). [P]

## 3. Scope and explicit non-scope

In scope: protocol version, outbound port, headers, TLS trust, proxy handling
(HTTPX env/config vs WinHTTP), redirects, timeouts, retries/backoff/circuit
breaker, DNS behavior, secret-in-URL prohibition, proxy-aware diagnostics,
mapping of existing `conductor/client.py` to target behavior. [V]/[P]

Non-scope: APISIX route/plugin configuration (platform W-03 / C-03), actual
enrollment/credential decisions (W-02/W-03), task payload semantics (W-06), the
human Conductor UI/admin path (Cloudflare Access, not used by workers). [P]

## 4. Responsibilities

- Own the HTTPX `AsyncClient` configuration: HTTP/1.1 only (`http2=False`),
  `verify=True` literal, `follow_redirects=False`, explicit timeouts, proxy and
  CA bundle. [V] `conductor/client.py:98-120`.
- Inject `apikey` on runtime/heartbeat/rotate/unregister requests; inject
  `X-Enrollment-Secret` on status/exchange; no auth header on request. [P]
- Map HTTP status/transport failures to `E_*` errors with retryability. [V]
- Implement bounded retries/backoff for idempotent/safe calls; rely on the
  outbox + v1 update for result delivery retries. [V]/[P]
- Capture/propagate request correlation (`X-Request-Id`) and never log headers
  or bodies containing secrets. [P]
- Share one transport configuration across runtime, heartbeat and registration
  clients so proxy/TLS behavior is identical. [P]

## 5. Component architecture diagram

```mermaid
flowchart LR
  subgraph Host[Corporate host]
    RT[Worker runtime] -->|poll / update-v2 / update-v1| TC[Transport factory]
    HB[Heartbeat loop] -->|POST /heartbeat/v1| TC
    REG[Registration client] -->|request/status/exchange/rotate/unregister| TC
    DOC[doctor probes] --> TC
    TC -->|httpx AsyncClient http2=False verify=True| PX[Proxy env/config]
  end
  PX -->|CONNECT 443 HTTP/1.1| Z[Zscaler / corporate proxy]
  Z -->|TLS inspected; approved CA| TR[Traefik TLS termination]
  TR --> AP[APISIX :9080 private]
  AP -->|apikey auth; strips credential| AD[Worker Management adapter]
  AD -->|poll/update| CO[Conductor engine :8080]
  AP -->|registration routes| WM[Worker Management]
```

Current topology (Traefik → Nginx worker-edge → Conductor) is verified [V] in
`comex-infrastructure/docs/guildes/conductor-worker-connectivity.md`; target
APISIX topology is platform `[P]` (v3 §1-§2, brief §4, §36-§40).

## 6. Internal module structure

| Module | Responsibility | Status |
|---|---|---|
| `conductor/client.py` | `ConductorClient`: poll, update v2/v1, probes | [V] needs API-key auth and canonical workerid |
| `core/config.py` `ConductorConfig` | Base URL, auth, TLS, proxy, timeouts, retries, breaker | [V] schema changes needed |
| `core/resilience.py` | `CircuitBreaker`, `backoff_seconds` | [V] reuse |
| `security/tls.py` | Verified SSL context and CA bundle checks | [V] |
| `registration/client.py` (new) | Registration calls with device secret | [P] |
| `heartbeat/client.py` or `runtime/heartbeat.py` (new) | `POST /heartbeat/v1` | [P] |
| `observability/diagnostics.py` | DNS/TCP/TLS/proxy/auth probes | [V] extensions [P] |

## 7. External dependencies

- `httpx` (>=0.28,<1) async transport; `httpcore`; Python `ssl`; OS resolver. [V]
  `pyproject.toml`.
- Corporate proxy (Zscaler) allowing outbound HTTPS/1.1 on TCP 443. [V]
  connectivity guide; live corporate validation pending (acceptance matrix).
- Approved corporate CA bundle (renewed root; legacy 2014 Zscaler root fails
  strict OpenSSL verification) - never bypass verification. [V] brief §25.
- APISIX worker host `worker.hecvncomex.com` (target) / current Nginx edge. [V]/[P]
- Windows certificate store for ODBC is separate from HTTPX CA bundle. [V]
  runbook §4.

## 8. Interfaces and integration contracts

### 8.1 Routes and headers (current → target)

| Call | Current (verified) | Target |
|---|---|---|
| Poll batch | `GET {base}/tasks/poll/batch/{taskType}?workerid={username}&count=N&timeout=ms[&domain=]` with Basic auth | Same path via APISIX; header `apikey: <cw_ key>`; `apikey` header only (never query/cookie/Basic); `workerid` optional, if sent must equal canonical server-issued worker UUID (mismatch 403 `WORKER_ID_MISMATCH`; adapter ignores client value for forwarding); `count` 0..`WM_POLL_MAX_COUNT` (default 10), `timeout` 0..`WM_POLL_MAX_TIMEOUT_MS` (default 5000 ms); out of range 400 `POLL_COUNT_EXCEEDED`/`POLL_TIMEOUT_EXCEEDED`; `domain` absent or equal worker policy domain (policy null + client domain -> 403 `DOMAIN_NOT_ALLOWED`); empty result 200 `[]` |
| Poll single | `GET /api/tasks/poll/{taskType}` not used by current client | Available via APISIX, not used initially; does not accept `count`/`timeout` (400 `INVALID_INPUT`); task 200 / no task 204; same auth/policy |
| Update v2 | `POST {base}/tasks/update-v2` Basic + JSON TaskResult; returns next Task or 204 | Same path; `apikey`; TaskResult strict fields (unknown -> 400 `UNSUPPORTED_FIELD`, `externalOutputPayloadStoragePath`/`subWorkflowId` rejected); adapter checks ownership/lease/status and forwards with canonical workerId; 200 next Task or 204; 409 `STALE_ATTEMPT`/`TASK_NOT_OWNED`(403)/`TASK_ALREADY_TERMINAL`; 426 `WORKER_VERSION_UNSUPPORTED` |
| Update v1 fallback | `POST {base}/tasks` Basic | Same path; `apikey`; no claim-next; used for outbox retries and v2 fallback; identical duplicate terminal result -> 200 no-op, differing -> 409 `TASK_ALREADY_TERMINAL` |
| Ack | Not in SDK 2.1.0 / Conductor 3.34.12; not routed | Not implemented; do not call `/api/tasks/{taskId}/ack` [V] brief §20 |
| Heartbeat | None | `POST /heartbeat/v1` with `apikey`; body `{worker_version, platform, state, active_tasks, capacity, instance_id?, host_id?, service_name?}` ≤16 KiB; response `{worker_id, server_time, heartbeat_interval_seconds=30, offline_after_seconds=90, rotation_requested, min_worker_version, contract_version, upgrade_required}` |
| Registration | None | `POST /registration/v1/request` (no auth, 201), `/status` and `/exchange` (`X-Enrollment-Secret` + body `enrollment_id`), `/rotate` (202) and `/unregister` (202) with `apikey`; see W-02 |

`base_url` must end `/api` (existing validation). [V] `core/config.py:178-190`.
The worker host path is `https://worker.hecvncomex.com/api`. [V] v3 §10.
All worker routes must be HTTPS; production rejects non-HTTPS. [V] runbook §2
(config validation `host.environment: production` requires HTTPS).

### 8.2 Required changes in `conductor/client.py`

| Change | Detail |
|---|---|
| Auth type | Replace `httpx.BasicAuth(username, password)` with per-request `apikey` header resolved from W-03 (`^cw_[A-Za-z0-9_-]{43}$`); only the header is accepted; keep a `basic` compatibility mode gated by `auth_mode: basic` during migration. [V] contract authentication §5 / [P] |
| Worker identity | Send `workerid` = server-issued worker UUID from credential (or omit); include `workerId` = UUID in TaskResult payload; omit/no longer send local instance label or shared username; adapter rejects mismatch 403 `WORKER_ID_MISMATCH`. [V] worker-runtime contract §2 / [P] |
| Domain | Do not send `domain` unless it equals the server-assigned policy domain; safest target behavior is to omit it and let the adapter fill the policy domain (policy null + any client domain -> 403 `DOMAIN_NOT_ALLOWED`). Current `worker.task_domain`/`conductor.domain` become local labels only or must match policy. [V] contract §2 / [P] |
| Poll caps | Request `count = min(available slots, 10)` and `timeout` ≤5000 ms (contract cap 10; platform server env `WM_POLL_MAX_COUNT` default 10 is server-side, not worker env); adapter returns 400 `POLL_COUNT_EXCEEDED`/`POLL_TIMEOUT_EXCEEDED` out of range (does not clamp). [V] contract §3 / [P] |
| Config model | `ConductorConfig`: replace required `username`/`password_ref` with `auth_mode`, `credential_ref`, and heartbeat/registration URLs; keep old fields only for migration mode. [P] |
| Header hygiene | Set `Accept: application/json`, `Content-Type: application/json` on JSON bodies, `User-Agent: comex-worker/<version>`; send `X-Request-Id` (format `^[A-Za-z0-9._-]{8,128}$`; invalid replaced by WM with UUID); never send `Authorization` in target mode; never send `apikey` in query; never send `X-Consumer-*`, `X-Internal-Gateway-Token` or Access headers from worker code. [V] contract auth/error / [P] |
| Status handling | APISIX-native 401/403 (no WM error envelope) and WM 401 `UNAUTHENTICATED`/`INVALID_ENROLLMENT_SECRET` -> `E_AUTH`; 403 WM codes (`WORKER_NOT_ACTIVE`, `WORKER_ID_MISMATCH`, `TASK_TYPE_NOT_ALLOWED`, `DOMAIN_NOT_ALLOWED`, `TASK_NOT_OWNED`) -> `E_AUTHORIZATION`; 409 (`STALE_ATTEMPT`, `TASK_NOT_ACTIVE`, `TASK_ALREADY_TERMINAL`, `UPSTREAM_CONFLICT`) -> `E_CONFLICT`; 410 -> `E_CONFLICT`; 426 `WORKER_VERSION_UNSUPPORTED` -> `E_CONFIG`; 413 -> `E_RESOURCE_LIMIT`; 429 -> retryable honor `Retry-After` (missing -> treat as 60 s); 502 `UPSTREAM_ERROR`/503 `UPSTREAM_UNAVAILABLE`/`ASSIGNMENT_PERSIST_FAILED`/504 `UPSTREAM_TIMEOUT` retryable; 3xx rejected as config/redirect error. [V] error-contract §3-§5 / [P] |
| v2/v1 fallback / retry safety | Keep dynamic fallback on 404/405 from v2 to v1; never blind-retry POST on 5xx through the gateway (APISIX `retries: 0`). Target change (resolved): a lost/ambiguous update-v2 response (timeout/504/503 `ASSIGNMENT_PERSIST_FAILED`) must NOT be retried as v2 (next task may already be claimed/applied); persist to outbox and deliver via v1 (`claim_next=False`) where a duplicate terminal is idempotent (200 no-op) instead of resending v2. Current `update_retries` retry behavior must exclude v2 retries on ambiguous responses. [V] contract §5 / [P] |
| Probes | Replace Basic realm preflight with API-key-safe probes: unauthenticated request expecting 401 (no Basic realm assertion), authenticated `count=0` poll, heartbeat only with side-effect flag. [P] |
| Close/shutdown | `aclose()` existing; ensure heartbeat client and registration client close on shutdown. [V]/[P] |

### 8.3 TLS, CA and corporate proxy

- TLS verification is mandatory (`verify: Literal[True]`, `http2: Literal[False]`
  in config). [V] `core/config.py:154-176`. Never add `verify=False` flags or
  environment toggles. [V] threat model.
- CA trust: `conductor.ca_bundle` (PEM) preferred; `SSL_CERT_FILE` when set.
  Explicit trust (`ca_bundle`, `SSL_CERT_FILE` or `allow_cert`) replaces the
  platform trust store for HTTPX, which trusts only the approved roots; with
  none configured, HTTPX uses the platform trust store. On Windows the existing
  script imports the corporate CA into `LocalMachine\Root` for ODBC and copies
  the PEM bundle for HTTPX. [V] runbook §4, `deploy/windows/configure-corporate-ca.ps1`.
- Linux: provide the PEM bundle path in config (or `SSL_CERT_FILE`); Docker:
  mount the bundle and point `ca_bundle`/`SSL_CERT_FILE`. Installing a CA only
  in the OS/image store does not affect HTTPX when explicit trust is
  configured; ODBC still uses the OS trust store. [V] Dockerfile/runbook
  patterns; [P] Docker CA doc.
- Zscaler path requires HTTP/1.1, outbound 443 and the approved renewed root CA;
  legacy 2014 root fails strict verification. Do not disable TLS or HTTP/2
  negotiation workarounds beyond `http2=False`. [V] brief §25.
- Proxy: explicit `conductor.proxy` (http/https URL, no credentials in YAML;
  credentials via environment) and `trust_env` for `HTTP_PROXY`, `HTTPS_PROXY`,
  `NO_PROXY`. [V] `conductor/client.py`, config validators.
- **Windows WinHTTP vs environment:** Python `httpx` does not read WinHTTP
  proxy/PAC settings automatically; operators must set `HTTPS_PROXY`/
  `NO_PROXY` (or `conductor.proxy`) in the service environment. WinHTTP/PAC
  behavior applies to OS tools, not the worker. `doctor` must report which proxy
  source is effective and never print proxy credentials. [P]
- DNS with proxy: HTTP CONNECT sends the target hostname to the proxy; local
  resolution is not required. `doctor` skips direct TCP when proxied and uses
  proxy-aware checks. [V] diagnostics behavior (`tcp_conductor` skip when via
  proxy) / [P].

### 8.4 Redirects, timeouts and retries

- Redirects (`3xx`) are never followed (`follow_redirects=False`); a redirect
  (for example a proxy/SSO HTML redirect) is an error, never a silent hop that
  could leak headers. [V]
- Current timeouts: `connect_timeout_seconds` 10, `read_timeout_seconds` 30,
  write=read, pool=connect; poll read timeout = `max(read, poll_timeout_ms/1000 +
  5)`. [V] `conductor/client.py:98-140`.
- Target caps: poll `timeout` 0-5000 ms (Conductor `ExecutionService.poll`
  rejects >5000; existing config enforces <=5000); poll `count` 0-10 default
  (`WM_POLL_MAX_COUNT`); out of range is 400 (`POLL_TIMEOUT_EXCEEDED`/
  `POLL_COUNT_EXCEEDED`). [V] contract §3; brief §49, §57. APISIX worker-route
  upstream timeouts connect 5 s / read 20 s / send 10 s, retries 0; heartbeat
  route read 30 s; Cloudflare 100 s ceiling. [P] brief §57; heartbeat contract.
- Heartbeat: request timeout connect 5 s/read 10 s; interval from response
  `heartbeat_interval_seconds` (default 30 s); offline default 90 s server-side;
  retry after min(interval, 10 s) with jitter up to 2 attempts then next
  interval. [V] heartbeat contract §6-§7 / [P]
- Registration timeouts: request/status 10 s read, exchange 30 s; polls follow
  server `interval` (5 s) and expiry; no auto-retry of exchange. [P] W-02.
- Poll retries: exponential backoff + jitter (`backoff_initial_seconds` 1 →
  `backoff_max_seconds` 30; jitter 0.25) while staying `DEGRADED`; no process
  exit. [V] `runtime/worker.py:346-360`.
- Update retries: `update_retries` 3 + backoff on retryable transport/5xx; then
  persist in outbox (`pending_updates`) and retry with `claim_next=False` via v1
  only. [V] `conductor/client.py:257-338`, ADR-0003.
- Circuit breaker: `circuit_failure_threshold` 5, `circuit_reset_seconds` 15. [V]
  `core/resilience.py`, config defaults.
- `429`: honor `Retry-After` if supplied (seconds), else exponential backoff;
  cap at max backoff. Bound retries; report `E_NETWORK` retryable. [P]
- POST `/tasks` and `/tasks/update-v2` are non-idempotent at the gateway; APISIX
  retries are 0 and the client must not duplicate retries outside the outbox
  policy. [V] brief §57 / [P]

### 8.5 Findings and changes mapping

| Finding | Evidence | Action |
|---|---|---|
| Runtime uses HTTP Basic (`comx_worker` username + `password_ref`); no API-key header support | [V] `conductor/client.py:106`, brief §27, §107 | Add API-key auth; remove Basic for worker runtime routes; migration mode only |
| `workerid` sent as shared Basic username, not unique worker identity | [V] `conductor/client.py:194`; architecture.md known limit | Send server-issued `worker_id`; adapter rejects mismatch |
| Preflight asserts Basic realm `ComEx worker` | [V] `conductor/client.py:387-452` | Replace with 401-no-realm-assertion + count=0 API-key probe |
| No heartbeat POST to Worker Management | [V] architecture.md §contract validation | New heartbeat client/path |
| No registration endpoints | [V] repo code/docs | New registration client (W-02) |
| `verify=True`/`http2=False`/no redirects/proxy/CA implemented | [V] `core/config.py`, `conductor/client.py` | Preserve for all new clients |
| `worker.hecvncomex.com` currently DNS-only, no Cloudflare Access | [V] brief §16 | Keep; do not route workers through Access |
| `conductor.hecvncomex.com` Access-protected (humans) | [V] brief §16 | Worker/CLI never calls it directly; only registration request/status/exchange on worker host |

## 9. Data models and state transitions (where applicable)

N/A - transport layer has no persistent state. It reads W-03 credential
metadata and applies per-request auth; circuit breaker state is in-memory per
client instance. [P]

## 10. Configuration and environment variables

| Setting | Default | Status |
|---|---|---|
| `CONDUCTOR_SERVER_URL` (worker env, fixed; config `conductor.base_url`) | `https://worker.hecvncomex.com/api` | [V] existing field; fixed v3 endpoint, validated canonical; current code uses `CONDUCTOR_SERVER_URL` (it always did), target adds API key transport [P] |
| `conductor.auth_mode` | `api_key` | [P] |
| `conductor.credential_ref` | `credential:default` | [P] |
| `conductor.verify` | `true` (literal) | [V] |
| `conductor.http2` | `false` (literal) | [V] |
| `conductor.ca_bundle` / `SSL_CERT_FILE` | none/system | [V] |
| `conductor.client_cert` / `client_key` | none | [V] existing optional mTLS; not required for worker path |
| `conductor.proxy` | none | [V] |
| `conductor.trust_env` | `true` | [V] honors proxy env |
| `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY` | env | [V] via httpx; [P] Windows set in service env |
| `conductor.connect_timeout_seconds` | 10 | [V] |
| `conductor.read_timeout_seconds` | 30 | [V] |
| `conductor.poll_timeout_ms` | 1000 (0-5000) | [V] |
| `conductor.update_retries` | 3 | [V] |
| `conductor.backoff_initial_seconds` / `backoff_max_seconds` | 1 / 30 | [V] |
| `conductor.circuit_failure_threshold` / `circuit_reset_seconds` | 5 / 15 | [V] |
| `WORKER_HEARTBEAT_URL` (worker env, fixed; config `conductor.heartbeat_url`) | `https://worker.hecvncomex.com/heartbeat/v1` | [P] |
| `WORKER_REGISTRATION_URL` (worker env, fixed; config `registration.base_url`) | `https://worker.hecvncomex.com/registration` | [P] |
| `WORKER_MANAGEMENT_URL` (worker env, fixed; config `registration.management_url`; printed verification origin, not called by worker) | `https://conductor.hecvncomex.com/workers` | [P] |
| `conductor.domain` | none | [V] optional; target: omit unless equal to server policy domain (contract §2) |

## 11. Authentication and authorization

- Runtime/heartbeat/rotate/unregister: APISIX `key-auth` with header `apikey`,
  `hide_credentials: true`; APISIX validates key and consumer restriction, strips
  credentials, injects trusted consumer identity (`X-Consumer-Username`) upstream.
  [V] brief §7, §39, §40; [P] deployment.
- One API key/consumer per enrolled worker; each worker process sends its
  own key on poll/heartbeat/update. Route `consumer-restriction` whitelists
  equal all rendered worker consumer names (pending, active, superseded) so
  both pending activation verification and overlap use are routed. [P]
  canonical platform decision / C-16.
- Registration status/exchange: `X-Enrollment-Secret` device secret; request
  endpoint unauthenticated; rotate/unregister require current API key. [P] W-02.
- HTTP Basic is not accepted on worker runtime routes in target. [P]
- Workers never call Conductor admin APIs; only poll/update/heartbeat/
  registration routes. [V] v3 §5 / [P] gateway.
- The transport must not send `apikey`/secrets as query parameters (`workerid`,
  `count`, `timeout`, `domain` only); `apikey` is header-only and APISIX must
  reject query-key auth (platform open verification). [V] contract auth §5.1 /
  [O]

## 12. Error handling and failure scenarios

| Failure | Classification | Handling | Status |
|---|---|---|---|
| TLS handshake/verification failure (Zscaler legacy root, expired cert) | `E_TLS` (6), nonretryable config/trust issue | Stop with remediation; doctor shows chain; never bypass | [V] |
| Proxy connect failure/timeout | `E_PROXY` (7), retryable | Backoff; doctor reports proxy source | [V] |
| DNS/connect timeout/network error | `E_NETWORK` (7), retryable | Backoff, circuit breaker, DEGRADED | [V] |
| 401 invalid/revoked key (APISIX-native or WM) | `E_AUTH` (6) | Stop polling; surface re-enroll/rotation; do not hammer | [V] contract |
| 403 forbidden/mismatch/unassigned/not-active/not-owned (`WORKER_NOT_ACTIVE`, `WORKER_ID_MISMATCH`, `TASK_TYPE_NOT_ALLOWED`, `DOMAIN_NOT_ALLOWED`, `TASK_NOT_OWNED`) | `E_AUTHORIZATION` (3) | Stop or alert per contract (`WORKER_NOT_ACTIVE`/revoked -> stop); doctor identity check | [V] contract / [P] |
| 426 `WORKER_VERSION_UNSUPPORTED` | `E_CONFIG` (2), nonretryable | Stop claiming tasks; surface upgrade warning (heartbeat still 200 with `upgrade_required`) | [V] contract / implementation / tests |
| 409 `STALE_ATTEMPT`/`TASK_NOT_ACTIVE`/`TASK_ALREADY_TERMINAL`/`UPSTREAM_CONFLICT` | `E_CONFLICT` (5) | Stop the task; let Conductor retry; v2 duplicate terminal uses v1 outbox or reconcile | [V] contract / [P] |
| 429 rate limited | `E_NETWORK` retryable | Honor Retry-After (default 60 s if absent), bounded backoff | [V] contract / [P] |
| 502/503/504 gateway/Conductor/WM down; `ASSIGNMENT_PERSIST_FAILED` | `E_NETWORK` retryable | Backoff; heartbeat failures tolerated; outbox preserves results; v2 response ambiguous -> no blind retry | [V] contract / [P] |
| 3xx redirect | `E_CONFIG`/`E_NETWORK` | Error; no redirect follow | [V] |
| 404/405 on update-v2 | fallback v1 | Mark v2 unavailable, retry update v1 | [V] existing |
| 413 payload too large | `E_RESOURCE_LIMIT` | Reduce payload; artifacts instead of inline | [V] |
| Heartbeat transport failure | warning/retry next interval | Do not stop task execution; platform marks offline after 90 s | [P] |
| Lost exchange response | unknown outcome | No retry; new enrollment (W-02) | [P] |

## 13. Logging, monitoring and audit requirements

- Log request method/path (without query secrets), target host, HTTP status,
  latency, retry count, error code, diagnostic_ref, request_id; never headers,
  Basic, apikey, device secret, task payloads or response bodies. [V] logging
  redaction exists; [P] header rules.
- Send `X-Request-Id` per request (format `^[A-Za-z0-9._-]{8,128}$`; generate a
  UUID when absent), capture response header and error `request_id`; APISIX
  request-id plugin includes it in upstream/access logs; WM/Conductor logs
  correlate. [V] error-contract §2 / [P]
- Metrics: poll latency/errors, update failures/outbox depth, heartbeat success/
  age, circuit-breaker state, proxy/TLS errors. [V] existing metrics; [P] add
  heartbeat/registration. No key material. [P]
- Doctor results are audit-safe (statuses, fingerprints, chain subject/issuer
  only). [P]
- Platform audit records auth denials and gateway decisions. [P]

## 14. Performance and resource constraints

- HTTP/1.1 only; long-poll timeout up to 5 s; one outstanding poll per worker
  budget; heartbeat every 30 s; registration polling every 5 s for up to
  600 s. [V]/[P] brief §49, §57.
- Connection pool shared per client; HTTPX default limits bounded; no per-task
  client creation. [V] existing client per worker; [P] share for heartbeat.
- Backoff prevents tight loops on outages; circuit breaker fails fast after 5
  consecutive failures. [V]
- Request/response body limits enforced by gateway (registration/heartbeat/
  rotate/unregister 16 KiB; worker control poll/update 128 KiB (131072 bytes);
  management 1 MiB; automation 32 KiB) and adapter (TaskResult `outputData`
  65536 bytes, `logs` 16384 bytes); client rejects oversized local payloads
  before sending; the worker executor rejects serialized task results above
  65536 bytes before the update request. [P] brief §57 / [V] contract +
  worker code.

## 15. Security considerations

- Never disable certificate verification, never use `TrustServerCertificate`
  equivalents for HTTP, never bypass proxy inspection; approved CA bundle only.
  [V] threat model, brief §25.
- No secrets in URLs/query strings; no redirect following to avoid credential
  forwarding to unintended hosts; explicit host allowlist via config URL
  (`base_url`/registration URL) and no user-supplied URLs. [P]
- No proxy credential in YAML; environment only. Redact proxy userinfo in logs/
  doctor. [V] config validator; [P].
- Header injection/CRLF: key values come from validated store; never place
  arbitrary task input into headers. [P]
- HTTP Basic must be removed for worker runtime routes; residual Basic only in
  migration window with a clear config path and removal plan. [P]
- HTTP/1.1 and no redirect avoid some Zscaler/proxy corner cases; still assume
  TLS inspection terminates at Zscaler and protect payloads/data classes
  accordingly (threat model residual risk). [V]/[P]
- Keep `User-Agent` product/version; no secrets. [V]

## 16. Testing and acceptance criteria

Current tests: `tests/unit/test_conductor_client.py` (poll/update, retry, v2/v1
fallback, 401/403 mapping, count=0 probe), `tests/security/test_tls_proxy.py`
(self-signed rejection, trust, proxy classification), `tests/integration/
test_doctor.py`. [V]

Target tests: [P]

1. Header assertion: runtime poll/update and heartbeat carry `apikey`; no
   `Authorization` header in API-key mode; registration status/exchange carry
   `X-Enrollment-Secret`; request carries neither.
2. Key never appears in query strings, URLs, logs or exception strings.
3. 401/403/429/503/redirect/413 mapping; 429 honors Retry-After; v2→v1 fallback
   still works; outbox retries use v1.
4. TLS: untrusted certificate rejected; approved CA accepted; HTTP/2 disabled;
   `verify=False` impossible via config.
5. Proxy: explicit proxy, env proxy, NO_PROXY bypass; proxy auth from env;
   ineffective WinHTTP/PAC documented; doctor shows effective source.
6. Timeout: slow server aborts at configured bounds; poll timeout 0-5000
   validation; proxy timeout classified `E_PROXY`.
7. Request-id propagation and no response-body logging.
8. Live validation (pending corporate environment): Zscaler path with renewed
   root CA, APISIX gateway, Conductor 3.34.12 via adapter. [O]

## 17. Architecture decisions and alternatives

- Keep async HTTPX adapter (ADR-0001) rather than the synchronous official SDK
  (SDK owns loop/Basic headers); add API-key header and canonical IDs. [V]
- Machine auth via APISIX API key header, not Cloudflare Service Tokens or
  Basic (platform ADR-0002); worker implements only the client. [V] v3.
- No mTLS between worker and edge in target (existing optional client cert
  remains supported but unused); API key + TLS server verification. [P]
- Retries split: transport-level bounded retries for poll/update; durable outbox
  for result delivery; never gateway retries for non-idempotent POST. [V]/[P]
- Device secret in dedicated header `X-Enrollment-Secret` (body carries
  `enrollment_id`); pinned by contract 1.0.0. [V]

## 18. Open questions and technical blockers

1. Platform must verify on APISIX 3.21.0 that `apikey` query-string lookup is
   disabled and client `X-Consumer-*` headers are stripped/overwritten. [O]
2. Conductor 3.34.12 / adapter update ownership semantics and whether stale same-
   worker attempt updates can be distinguished (no attempt token/ack in SDK;
   adapter lease/attempt_generation is its own counter). [O] brief §50; contract
   worker-runtime §7 residual.
3. `X-Request-Id` echo/propagation into Conductor upstream (APISIX/WM correlation
   defined; Conductor engine correlation optional). [O]
4. Whether the worker should send `X-Request-Id` on heartbeat and registration
   calls (optional per contract; currently recommended for correlation). [P]/[O]
5. Windows: whether service environment reliably provides `HTTPS_PROXY`/
   `NO_PROXY` from org policy or a wrapper is needed; PAC unsupported. [O]
6. Zscaler renewed root distribution path to worker hosts and Docker image. [O]
7. Whether 401 should immediately terminate or backoff-report; revocation
   semantics for in-flight tasks. [O]
8. Proxy support for client certificates if edge later requires mTLS from
   workers through proxy. [O]
9. Removal date for Basic auth migration mode. [O]

## 19. Dependencies on other architecture documents

- [02-registration-client.md](02-registration-client.md) - registration calls
  and device-secret header.
- [03-credential-storage.md](03-credential-storage.md) - key resolution.
- [05-worker-runtime.md](05-worker-runtime.md) - heartbeat/poll loops and
  degraded handling.
- [06-task-execution.md](06-task-execution.md) - update payloads and outbox.
- Platform `ComEx-Conductor/docs/architecture/03-apisix-gateway.md`,
  `ComEx-Conductor/docs/architecture/10-runtime-authorization.md`,
  `ComEx-Conductor/docs/contracts/worker-runtime-contract.md`,
  `heartbeat-contract.md`, `authentication-contract.md`.
- Existing [../security/threat-model.md](../security/threat-model.md),
  [../operations/runbook.md](../operations/runbook.md),
  `comex-infrastructure/docs/guildes/conductor-worker-connectivity.md`.
- ADR-0001 [../adr/0001-conductor-rest-transport.md](../adr/0001-conductor-rest-transport.md),
  new ADR-0008 [../adr/0008-worker-registration-api-key-heartbeat.md](../adr/0008-worker-registration-api-key-heartbeat.md).

## 20. Component owner and implementation boundary

Owner: Worker Runtime / Network & Security. Boundary: `conductor/client.py`,
new registration/heartbeat clients, transport helpers, config fields and
diagnostics. No APISIX route/plugin code, no Conductor engine changes, no
Cloudflare configuration. [P]
