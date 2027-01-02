# W-14 — Zscaler Compatibility

**Component:** W-14 Zscaler Compatibility (corporate inspected egress path for all worker HTTPS).
**Status:** The existing Conductor worker path through corporate Zscaler is verified with a legacy Basic-auth worker; ComEx-Worker implements HTTP/1.1, verified TLS, proxy env and CA-bundle handling, classified preflight/doctor diagnostics with redacted network facts/timings and `support-bundle`, and has local/fake tests; live ComEx-Worker through Zscaler and the target API-key path are not yet verified. Evidence markers: `[V]` verified source, `[A]` assumption, `[P]` proposed, `[O]` open/needs validation.

## 1. Component identifier and name

**W-14 — Zscaler Compatibility.** The worker-side network and trust configuration that lets Windows, Linux and Docker workers reach the Conductor worker gateway, Worker Management endpoints and approved S3 storage over corporate Zscaler inspection using HTTPS/1.1, outbound TCP 443, approved proxy settings and a valid corporate CA trust chain — without ever disabling TLS verification.

## 2. Purpose and business objective

- Keep corporate egress under Zscaler inspection; no VPN, WARP, SSH tunnel or TLS bypass `[V]` `comex-infrastructure/docs/guildes/conductor-worker-connectivity.md`, v3 §10.
- Make the HTTPS/1.1-only path work reliably through Zscaler and corporate proxies for polling, result updates, enrollment, heartbeat and storage `[V]` `docs/adr/0001-conductor-rest-transport.md`, brief §25.
- Diagnose and recover trust/proxy/DNS failures consistently on Windows, Linux and Docker; reject untrusted TLS strictly `[V]` `docs/operations/runbook.md` §7.
- Replace legacy-stale Zscaler root anchors with the managed renewed root and never use a manually generated CA `[V]` connectivity guide troubleshooting section.

## 3. Scope and explicit non-scope

**In scope:** HTTPS/1.1 client policy; outbound 443; proxy env and explicit `conductor.proxy`; proxy auth constraints; corporate CA bundle for HTTPX and OS trust stores for ODBC; Windows certificate store import; renewed-vs-legacy Zscaler root; DNS; connect/read timeouts; TLS failure classification; doctor preflight; network recovery; OS-specific trust instructions.
**Non-scope:** corporate Zscaler policy/firewall administration (Corporate IT), Traefik/APISIX/Cloudflare edge configuration (ComEx-Conductor C-02/C-03), TLS certificate issuance for `worker.hecvncomex.com` (Let's Encrypt at Traefik), SQL Server certificate issuance (DBA), worker identity/enrollment (W-03/W-04), Docker image CA baking decisions (W-13).

## 4. Responsibilities

| Area | Responsibility | Evidence |
|---|---|---|
 | TLS client | Mandatory verification, TLS>=1.2, hostname check, optional client cert, approved CA bundle replaces OS store for HTTP trust when configured | `security/tls.py` `[V]` |
| HTTP policy | HTTP/1.1 only, no redirects, Basic (current) / API key (target), timeouts, proxy support | `conductor/client.py`, `core/config.py` `[V]` |
| Proxy | Honour `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` via HTTPX; explicit `conductor.proxy`; no credentials in YAML; classify proxy errors | `conductor/client.py` `[V]` |
| CA trust | Bundle path or `SSL_CERT_FILE`; Windows `LocalMachine\Root` import script; separate ODBC trust | `security/tls.py`, `deploy/windows/configure-corporate-ca.ps1` `[V]` |
| Diagnostics | DNS/TCP proxy and host, TLS/HTTP1.1 preflight, authenticated count=0 probe, classified failure cause/remediation, redacted network facts/timings, support bundle, SQL path/TLS probe | `observability/diagnostics.py`, `cli/app.py` `[V]` |
| Recovery | Backoff, circuit breaker, outbox, no TLS downgrade; never exit on network outage | `conductor/client.py`, `runtime/worker.py` `[V]` |
| Target identity | API key `apikey` header, 401/403 semantics, enrollment/heartbeat through same path | `[P]` contracts |

## 5. Component architecture diagram

```mermaid
flowchart LR
  subgraph Corp[Corporate network / worker host]
    W[ComEx-Worker HTTPX TLS>=1.2 HTTP/1.1] --> P[Zscaler proxy / TLS inspection]
    W -->|TCP 1433 direct, Encrypt=yes, OS trust| SQL[(SQL Server)]
  end
  P -->|outbound 443 CONNECT/HTTPS| CF[Cloudflare DNS-only record worker.hecvncomex.com]
  CF --> T[Traefik TLS termination Let's Encrypt]
  T -->|HTTP internal| A[APISIX standalone :9080 target]
  A --> M[Worker Management :8000]
  A --> C[Conductor engine :8080]
  M -->|adapter| C
  W -->|HTTPS 443 via Zscaler| S3[(Approved S3 endpoint)]
```

Current edge is Traefik -> Nginx worker-edge (Basic, exact poll/update routes); target is Traefik -> APISIX key-auth routes (poll/update plus registration and heartbeat). The Zscaler path and requirement are unchanged `[V]` connectivity guide; `[P]` target.

## 6. Internal module structure

| Module | Path | Behaviour |
|---|---|---|
 | TLS context | `src/comex_worker/security/tls.py` | TLS>=1.2, `check_hostname=True`, `CERT_REQUIRED`; explicit `conductor.ca_bundle`/`SSL_CERT_FILE` or embedded root (`allow_cert`) trusts only those roots via `SSLContext(PROTOCOL_TLS_CLIENT)`; `create_default_context` platform store only when neither is configured; optional client cert/key pair; errors `TlsError` |
| Config | `src/comex_worker/core/config.py` | `verify: Literal[True]`, `http2: Literal[False]`, `ca_bundle`, `proxy` (no userinfo), `trust_env`, timeouts, retries, circuit breaker, domain, `auth_mode`; `expected_auth_realm` removed |
| Transport | `src/comex_worker/conductor/client.py` | HTTPX async client `http2=False`, `follow_redirects=False`, `verify=<ssl context>`, `trust_env`, optional `proxy`; maps `httpx.ProxyError`->`E_PROXY`, TLS errors->`E_TLS`, connect/timeout->`E_NETWORK`; 401/403/404/405/429/5xx handling; `preflight_unauthenticated`, `probe_authenticated` |
| Diagnostics | `src/comex_worker/observability/diagnostics.py` | `proxy`, `proxy_bypass`, `dns_conductor`, `tcp_conductor`, `tls_conductor`, `conductor_auth`, `fixed_endpoints`, `sql_network:*`, `sql_connectivity:*`, `sql_tls:*`, classified failure categories, owner/remediation/evidence fields, redacted `network` facts + timings; `comex-worker support-bundle` |
| Windows CA script | `deploy/windows/configure-corporate-ca.ps1` | Verifies thumbprint, imports to `LocalMachine\Root`, copies PEM bundle |
| Compose | `deploy/docker/docker-compose.*.yml` | Mounts CA bundle, passes proxy and CA env vars |
| Docs | `docs/operations/runbook.md` §7, `docs/operations/corporate-dependencies.md`, `comex-infrastructure/docs/guildes/conductor-worker-connectivity.md` | Procedures and troubleshooting history |

## 7. External dependencies

- Corporate Zscaler proxy/TLS inspection and PAC/proxy configuration (Corporate IT/Security) `[V]` `docs/operations/corporate-dependencies.md`.
- DNS resolution of `worker.hecvncomex.com` (DNS-only, public) and any explicit proxy host through corporate DNS; `worker.hecvncomex.com` terminates at Traefik/Let's Encrypt (target APISIX behind it) `[V]` brief §17, connectivity guide.
- Approved Zscaler root anchor (renewed 2025 root with critical Basic Constraints) from the managed corporate trust source; bundle delivery per OS `[V]` connectivity guide.
- SQL Server TLS trust: approved issuing CA in the OS certificate store used by ODBC Driver 18, separate from the HTTPX bundle `[V]` `runbook.md` §7, `docs/operations/corporate-dependencies.md`.
- Optional approved S3-compatible storage endpoint through Zscaler; boto3 trust/proxy handling is separate from HTTPX and currently not explicitly configured beyond env `[V]` `storage/manager.py` `[O]`.
- Windows certificate store/DPAPI, Linux `update-ca-certificates`, Docker `ca-certificates`/mounted bundles `[V]` `configure-corporate-ca.ps1`, `install.sh`, `Dockerfile`.

## 8. Interfaces and integration contracts

**Fixed worker endpoints (target, worker env config contract):** `CONDUCTOR_SERVER_URL=https://worker.hecvncomex.com/api`, `WORKER_MANAGEMENT_URL=https://conductor.hecvncomex.com/workers`, `WORKER_REGISTRATION_URL=https://worker.hecvncomex.com/registration`, `WORKER_HEARTBEAT_URL=https://worker.hecvncomex.com/heartbeat/v1`. Worker config uses these directly and validates they match the canonical endpoints `[V]` v3 §10. Platform Worker Management server env `WM_WORKER_BASE_URL=https://worker.hecvncomex.com` and `WM_PUBLIC_BASE_URL=https://conductor.hecvncomex.com` generate the exchange response URLs and `verification_uri` (`/workers/register?code=...`); they are NOT worker env vars, worker does not derive config from them at runtime, and they must agree with the fixed worker endpoints (exchange response URLs must match them) `[V]` C-16 / [P]. Human management host uses Cloudflare Access; worker host has no Access challenge and is DNS-only `[V]` brief §20.
**Current worker routes (Nginx):** exact `GET /api/tasks/poll/batch/comex_sql_probe` (legacy deployed task definition `comex_sql_probe`, historical only; current worker task types are dotted `comex.sql.*`/`comex.data.*`/`comex.worker.healthcheck`), `POST /api/tasks/update-v2`, `POST /api/tasks`; all other paths 404; wrong methods 405; Basic auth realm `ComEx worker`; `Authorization` stripped before proxy; 128 KiB body `[V]` brief, connectivity guide.
**Target worker routes (APISIX):** exact `GET /api/tasks/poll/batch/{taskType}`, `GET /api/tasks/poll/{taskType}`, `POST /api/tasks/update-v2`, `POST /api/tasks`, `POST /heartbeat/v1`, `POST /registration/v1/*` (request public; status/exchange `X-Enrollment-Secret`; rotate/unregister `apikey`); no ack route; everything else 404 `[P]` brief §62 / `[V]` contract.
**Machine auth:** current Basic `Authorization: Basic ...` header with `conductor.username`/`password_ref`; target `apikey: cw_...` header via APISIX key-auth, no key in query, no Cloudflare Service Token `[V]` brief §27, §40 `[P]`; APISIX `key-auth` `hide_credentials: true` strips the key before upstream; `X-Consumer-Username` identifies the consumer to WM `[V]` brief §39.
**Status-code mapping (current client):** 200/204 success; 401 -> `E_AUTH`; 403 -> `E_AUTHORIZATION`; 404/405 -> route/config error (`E_CONFIG`); 429/5xx -> retryable `E_NETWORK` and circuit failure for poll; 400/422 update -> `E_VALIDATION`; 413 update -> `E_RESOURCE_LIMIT` `[V]` `conductor/client.py`. **Target semantics (contract 1.0.0):** 401 for missing/invalid/revoked key (APISIX key-auth and/or WM adapter), 403 for consumer restriction/revoked worker or forbidden task type/route, 410 for expired enrollment, 409 conflict, 426 for worker version below `WM_MIN_WORKER_VERSION` (platform server env, 0.2.0 proposed), 503 when WM/DB unavailable; exact gateway vs WM bodies per error contract `[V]` contract / `[P]` client / `[O]` live.
**TLS contract:** `verify: true` enforced by literal type; `http2: false`; `follow_redirects=False`; HTTPS required outside development (`conductor.base_url` and S3 `endpoint_url` must be HTTPS) `[V]` `core/config.py`, `conductor/client.py`.
**Proxy contract:** optional `conductor.proxy` (http/https URL, no embedded credentials); environment `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY` honoured when `trust_env: true`; proxy auth credentials must come from environment, not YAML; diagnostics checks proxy DNS/TCP when configured and skips direct host checks when routed via proxy `[V]` `core/config.py`, `conductor/client.py`, `diagnostics.py`.
**Timeout contract:** `connect_timeout_seconds` default 10; `read_timeout_seconds` default 30 (must exceed `poll_timeout_ms` by >=1 s); `poll_timeout_ms` 0..5000 (Conductor ceiling); poll request read timeout is `max(read_timeout, poll_timeout_ms/1000+5)`; update retries=3; circuit threshold=5, reset=15 s; target APISIX worker upstream connect 5 s/read 20 s/send 10 s, retries 0; Cloudflare 100 s ceiling `[V]` `core/config.py`, `conductor/client.py`, brief §25.
 **CA contract:** `conductor.ca_bundle` path (or `SSL_CERT_FILE` when unset) replaces the platform trust store for HTTPX and must contain the approved chain; the platform store is used only when no bundle is configured and `allow_cert` is false. Missing/invalid bundle fails closed with `TlsError`; Windows script requires thumbprint match before `LocalMachine\Root` import; ODBC uses OS store and is verified by `doctor` `sql_tls:*` `[V]` `security/tls.py`, `configure-corporate-ca.ps1`, `diagnostics.py`.

## 9. Data models and state transitions

**Connectivity state (derived, not persisted as a separate durable state):** worker runtime status moves `STARTING -> IDLE/BUSY`; poll/transport failure sets `DEGRADED` and resets `conductor_connected=false`; successful poll returns to `IDLE/BUSY`; circuit opens after threshold failures and fails fast for `reset_seconds`; update failures retry and then queue an outbox payload `[V]` `runtime/worker.py`, `core/resilience.py`.
**Preflight states:** unauthenticated probe expects HTTP/1.1 + 401 without a Basic realm in `api_key` mode (a Basic challenge is rejected as `basic_auth_challenge`); authenticated probe uses poll with `count=0&timeout=0` and expects success without claiming tasks `[V]` `conductor/client.py`, `diagnostics.py`. Basic migration mode remains for the migration window only `[P]`. Failure categories are DNS, connect/read timeout, proxy auth, proxy, TLS trust, legacy Zscaler root, HTTP 401/403/429/5xx/426, redirect and HTTP/1.1 mismatch, each with safe operator remediation `[V]` (local/fake tests); live gateway remains `[O]`.
 **CA trust state:** legacy Zscaler root (2014) rejected by OpenSSL strict verification; a legacy root present only in the Windows store is excluded from HTTPX once an explicit approved bundle (or `allow_cert`) is configured; renewed root (2025) accepted and embedded for opt-in `conductor.allow_cert` CLI/runtime HTTPS calls when no explicit bundle is configured, trusting only that embedded root (ADR-0011); `configure-corporate-ca.ps1` imports and copies; service restart/reload required for new bundle `[V]` connectivity guide.
**Proxy precedence:** explicit `conductor.proxy` overrides env for Conductor client; otherwise HTTPX `trust_env` selects env proxies with `NO_PROXY` bypass; diagnostics derives its proxy check via urllib `getproxies`/`proxy_bypass` for the Conductor host `[V]` `conductor/client.py`, `diagnostics.py`.

## 10. Configuration and environment variables

| Setting / env | Default / example | Notes |
|---|---|---|
| `conductor.base_url` | `https://worker.hecvncomex.com/api` | Must end `/api`, HTTPS outside development, no credentials/query/fragment `[V]` |
| `CONDUCTOR_SERVER_URL` / `WORKER_MANAGEMENT_URL` / `WORKER_REGISTRATION_URL` / `WORKER_HEARTBEAT_URL` (worker env, fixed) | `https://worker.hecvncomex.com/api` / `https://conductor.hecvncomex.com/workers` / `https://worker.hecvncomex.com/registration` / `https://worker.hecvncomex.com/heartbeat/v1` | Fixed worker configuration; worker config validates canonical values; current code uses `CONDUCTOR_SERVER_URL` (always did), target adds API key transport `[P]` |
| `conductor.username` | `win-sql-01` current | Basic-auth user and poll `workerid`; target removed/derived from credential `[V]`/`[P]` |
| `conductor.password_ref` | `env:COMEX_WORKER_PASSWORD` current | Secret ref; target API key credential ref `[V]`/`[P]` |
| `conductor.expected_auth_realm` | removed | Legacy Basic-auth setting; removed from `ConductorConfig` in the API-key transport change and rejected by `extra="forbid"`; drop it from older configs. Doctor uses 401-no-realm + count=0 API-key probe `[V]`/`[P]` |
 | `conductor.ca_bundle` | `/etc/comex-worker/trust/approved-ca-bundle.pem` (Linux), `C:/ProgramData/ComEx/Worker/trust/approved-ca-bundle.pem` (Windows) | PEM file; replaces the platform trust store for HTTPX when set `[V]` |
| `SSL_CERT_FILE` | optional | Fallback when `ca_bundle` unset; HTTPX uses it via resolver `[V]` |
 | `conductor.allow_cert` | `false` | When true and neither `ca_bundle` nor `SSL_CERT_FILE` is set, trusts only the renewed 2025 Zscaler root CA embedded in the package (platform store not loaded); set with `comex-worker config --allow-cert true\|false` `[V]` |
| `REQUESTS_CA_BUNDLE` | optional in compose | Not read by runtime TLS resolver; legacy/SDK env; do not rely on it `[V]` `security/tls.py` |
| `conductor.verify` | `true` (literal) | Cannot be false `[V]` |
| `conductor.http2` | `false` (literal) | Always HTTP/1.1 `[V]` |
| `conductor.proxy` | null | Explicit http/https proxy; no credentials in YAML `[V]` |
| `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY` | optional | Env proxy; percent-encode creds for authenticated proxy; `NO_PROXY` must not bypass required Zscaler path `[V]`/`[P]` |
| `conductor.trust_env` | true | Allows env proxy lookup `[V]` |
| `conductor.connect_timeout_seconds` | 10 | 0.5..300 `[V]` |
| `conductor.read_timeout_seconds` | 30 | Must exceed poll timeout by >=1 s `[V]` |
| `conductor.poll_timeout_ms` | 1000 | 0..5000 `[V]` |
| `conductor.domain` / worker `task_domain` | optional | Domain query parameter; not a security boundary `[V]` brief §50 |
| target `apikey` credential | from credential store | Header on worker routes; never query/log `[P]` W-03 |

**Windows paths/env:** CA bundle default `C:/ProgramData/ComEx/Worker/trust/approved-ca-bundle.pem` or legacy `C:\ComEx\trust\approved-ca-bundle.pem` per guide; `SSL_CERT_FILE` set to bundle; system proxy vs env (`WinHTTP`/WinINET) is separate from Python env; verify service-account environment `[V]` connectivity guide, `runbook.md` §7 `[O]`.

## 11. Authentication and authorization

- **Channel auth:** current Basic over TLS verifies worker gateway credential only; target APISIX key-auth + WM consumer→worker mapping plus task-type/policy/ownership checks in the adapter; gateway key auth alone is not authorization of task type/ownership `[V]` brief §27, §50 `[P]` ADR-0004.
- **TLS is authentication of the server:** certificate verification and hostname validation are mandatory; no `verify=False`, no removal of `VERIFY_X509_STRICT`, no Zscaler bypass `[V]` connectivity guide, `security/tls.py`. The only SQL exception is the explicit per-resource `trust_server_certificate: true` opt-in for the MSSQL connector (off by default, never auto-enabled; ADR-0012).
- **Proxy auth:** credentials only in proxy env URL; config forbids embedded credentials; HTTPX supports proxy-Basic-style auth; NTLM/Kerberos proxy authentication is not supported by HTTPX and requires corporate proxy/PAC solution `[V]` `core/config.py` `[O]`.
- **No Cloudflare Access on worker host:** machine routes use API keys only (no Cloudflare Service Tokens); Cloudflare Access remains human-only on `conductor.hecvncomex.com` `[V]` brief §33, §62 `[P]`.
- **Keys:** never in query strings, URLs, logs or error bodies; `apikey` header stripped by APISIX; WM adapter receives `X-Consumer-Username` `[P]` brief §39-40.
- **CA authority:** trust anchors come from managed corporate trust source/Zscaler; importing a CA to `LocalMachine\Root` requires admin and thumbprint verification; ODBC/SQL trust is separate and verified by doctor `[V]` `configure-corporate-ca.ps1`.

## 12. Error handling and failure scenarios

| Symptom / condition | Meaning | Worker behaviour / remediation |
|---|---|---|
| `CERTIFICATE_VERIFY_FAILED: Basic Constraints of CA cert not marked critical` (`X509_V_ERR_CA_BCONS_NOT_CRITICAL`, OpenSSL 89) | Legacy 2014 Zscaler root in bundle; OpenSSL 3 strict rejection (Python 3.13+ enables strict by default; guide pins py 3.12) | Replace legacy root with renewed 2025 root from managed source; keep other certs; restart worker; never disable verification `[V]` connectivity guide |
| Certificate hostname/chain error with valid public chain | Corporate inspection CA missing from bundle/OS store | Add approved Zscaler root/issuing CA to bundle; verify with `openssl s_client -verify_return_error`; Windows service trust separate `[V]` |
| `E_TLS` on Conductor | Verification failed (bundle, hostname, system clock) | Nonretryable classification; worker poll loop backs off/logs; fix trust; never verify false `[V]` `security/tls.py`, `conductor/client.py` |
| `E_PROXY` | Proxy connection/DNS/auth failure | Retryable with backoff; diagnostics proxy check; fix proxy env/PAC/credentials `[V]` |
| `E_NETWORK` | DNS/TCP/timeout/TLS transport failure | Backoff+jitter; circuit on 429/5xx; worker stays running/DEGRADED `[V]` |
| HTTP/2 negotiated/`ALPN` failure | Legacy path required HTTP/2; Zscaler inspection broke it | `http2=False` forced; no gRPC; verify HTTP/1.1 preflight `[V]` ADR-0001, connectivity guide |
| 401 on poll/update | Invalid/revoked Basic credential (current) or missing/invalid API key (target) | Current: `E_AUTH`, DEGRADED; target: rotate/re-enroll; do not loop forever; alert operator `[V]`/`[P]` |
| 403 | Current: gateway forbidden; target: consumer-restriction/revoked/forbidden task type/owner | `E_AUTHORIZATION`; operator checks WM worker/consumer policy or task ownership; no auto-recovery `[V]`/`[P]` |
| 404/405 | Route missing/wrong method (worker-edge vs target route) | `E_CONFIG`; check gateway route and task type; no retry hammer `[V]` `conductor/client.py` |
| 429/5xx | Rate limit/conductor/upstream unavailable | Retryable; poll records breaker failure; update retries then outbox; backoff `[V]` |
| Connect/read timeout | Zscaler/proxy slow or path broken | `E_NETWORK` or `E_PROXY`; backoff; ensure read timeout > poll timeout + gateway timeout `[V]` |
| DNS failure | Corporate DNS/proxy can't resolve worker host/proxy/SQL | `E_NETWORK`; diagnostics DNS check with corporate-it owner; `NO_PROXY` not a workaround for policy `[V]` |
| SQL TLS/auth failure | SQL cert not trusted in OS store or login wrong | Separate from HTTP trust; doctor `sql_tls`/`sql_connectivity`; install CA in OS store; explicit per-resource `trust_server_certificate: true` is a temporary stopgap only (not recommended; ADR-0012); install the DKSH-issued certificate and remove the opt-in `[V]` `docs/operations/corporate-dependencies.md` |
| Zscaler outage | Intermittent TLS/network failures across hosts | Worker remains alive/DEGRADED; outbox retains results; reconcile after recovery; no bypass `[A]` `[P]` `[O]` |

## 13. Logging, monitoring and audit requirements

- Log transport failures with error code, retryable flag, status code (if any), diagnostic_ref, backoff and worker/task IDs; never log authorization headers, `apikey`, proxy credentials, CA private material or full URLs with query secrets `[V]` `core/redaction.py`, `conductor/client.py` `[P]` request headers.
- Log TLS classification as `E_TLS` and proxy as `E_PROXY`; no silent fallback to insecure mode `[V]` `conductor/client.py`.
- Doctor emits per-check status/cause/remediation/owner (`corporate-it` for DNS/proxy/TLS/SQL network/TLS; `platform` for credentials/config) with `diagnostic_ref`; run `comex-worker --json doctor` for support `[V]` `diagnostics.py`, `runbook.md` §7.
- Metrics for poll errors/backoff, DEGRADED state, circuit state and outbox pending; target WM heartbeat/offline alerts; current monitoring has no Prometheus collector (Beszel container health only) `[V]` brief §26 `[P]` W-15.
- Central edge logs: Traefik/APISIX access logs include request ID/consumer/URI/status/time, never headers/bodies; compare server-side logs with worker `diagnostic_ref`/`X-Request-Id` for support `[P]` brief §53.
- Audit: TLS trust changes (CA import, bundle swap, proxy/env changes) are host change-control actions and should be recorded in change tickets; no worker audit event for network config `[P]` `[O]`.

## 14. Performance and resource constraints

- HTTP/1.1 only avoids HTTP/2 ALPN negotiation failures through inspection; no multiplexing benefit; keep-alive via HTTPX connection pool `[V]` ADR-0001 `[A]`.
- Timeouts: connect 10 s, read 30 s, poll timeout <= 5000 ms; gateway target upstream connect 5 s/read 20 s/send 10 s, retries 0; Cloudflare 100 s; ensure worker read timeout exceeds poll+gateway budget `[V]` brief §25 `[P]` config validation of cross-layer budget `[O]`.
- Zscaler inspection adds latency; long-poll uses `poll_timeout_ms` and server returns immediately when no work; empty-poll backoff grows from `poll_interval_ms` (1 s) to `max_poll_interval_ms` (30 s example) with jitter `[V]` `runtime/worker.py`.
- Update retries (up to 3) and outbox replay can add load after outage; use backoff/jitter; avoid manual authenticated polls while work is queued `[V]` `comex-infrastructure/docs/guildes/conductor-worker-connectivity.md`, `conductor/client.py`.
- No inbound ports; outbound connections only; DNS/TCP costs minimal; Zscaler proxy capacity/rate limits are external `[A]`.
- Poll API `count` bounded by available slots and policy max; large result bodies use artifacts, not HTTPS payloads (W-09) `[V]` `runtime/worker.py` `[P]`.

## 15. Security considerations

- **Never disable HTTP TLS verification:** config literal `verify=True`, code builds verified context; do not remove `VERIFY_X509_STRICT`, do not use `verify=False` or Zscaler bypass `[V]` `core/config.py`, `security/tls.py`, connectivity guide. SQL `TrustServerCertificate=yes` requires the explicit per-resource opt-in (ADR-0012), never default-on.
- **Trust anchor integrity:** use only CA material from managed corporate source; verify SHA-256/thumbprint and Basic Constraints before importing; do not generate a replacement Zscaler CA; back up bundle before swap `[V]` connectivity guide.
- **Windows cert store:** `LocalMachine\Root` import affects all users on the host; requires admin and thumbprint check; use service-account validation; ODBC uses OS store, not the HTTPX bundle `[V]` `configure-corporate-ca.ps1`, `runbook.md` §7.
- **Proxy credentials:** use env only, percent-encoded; do not put in YAML, URLs logged, process args or docs; prefer short-lived/rotated credentials; HTTPX proxy auth support limited (no NTLM/Kerberos) `[V]` `core/config.py` `[O]`.
- **Inspection visibility:** Zscaler TLS inspection terminates/decrypts worker HTTPS; credentials and task payloads pass through the inspection service; this is accepted corporate residual risk; do not treat inspection as end-to-end secrecy `[V]` `docs/security/threat-model.md`.
- **Machine identity:** target API key over inspected TLS; stolen key can impersonate worker until revoked; revocation/WM fail-closed; no hardware attestation `[V]` ADR-0006 `[P]`.
- **No WARP/VPN/SSH tunnel/no inbound port:** simpler firewall surface; all worker traffic is outbound 443 (plus SQL 1433 direct) `[V]` v3 §10, connectivity guide.
- **DNS:** `worker.hecvncomex.com` stays DNS-only (no Cloudflare proxy) so machine routes are not behind Access; do not put Access on worker host `[V]` brief §20.
- **Certificates/time:** valid system clock required for chain/expiry; NTP/skew is host responsibility; service-account environment CA trust may differ from interactive user `[V]`/`[O]` W-16.

## 16. Testing and acceptance criteria

**Verified in existing deployment:** corporate Windows worker polling via Zscaler with HTTP/1.1, approved CA bundle, Basic auth; 2026-12-23 swap to renewed Zscaler root yielded `Verify return code: 0 (ok)`, HTTP/1.1 401 realm `ComEx worker` preflight, authenticated polls and three `comex_sql_check` workflows COMPLETED (historical workflow/task names; not target catalog names) `[V]` `comex-infrastructure/docs/guildes/conductor-worker-connectivity.md`.
**Verified locally for ComEx-Worker:** TLS trust context rejects untrusted cert and accepts configured bundle; TLS context requires existing bundle and paired client cert/key; proxy connection/auth failure (local 407 fake) classified without leaking secret; redirect is not followed and classified; DNS/connect-timeout/TLS/HTTP status classifications; diagnostics tests with fake gateway incl. redacted proxy credentials and network timings; HTTP/1.1/preflight and count=0 probe tests; fixed endpoint validation; support-bundle redaction; config rejects non-HTTPS/non-canonical endpoints, `verify=False`, `http2=True` and proxy credentials outside development `[V]` `tests/security/test_tls_proxy.py`, `tests/unit/test_conductor_client.py`, `tests/unit/test_config.py`, `tests/integration/test_doctor.py`, `tests/integration/test_support_bundle.py`, acceptance matrix row 17 (live Zscaler pending).
**Pending validation:** ComEx-Worker live through Zscaler; target APISIX key-auth path and error semantics; target doctor preflight/auth probe without Basic realm; Windows service-account CA trust; Docker container CA/ODBC/S3 trust; Python 3.13 strict verification; proxy authentication if a non-transparent proxy is used; Zscaler outage recovery; S3 egress path. None are verified `[O]`.
**Target acceptance criteria:** (1) worker enrolls and completes task round-trip through Zscaler with verified TLS and API key; (2) wrong/missing/revoked key rejected at gateway/WM with expected 401/403; (3) legacy Zscaler root rejected/absent and renewed root trusted; (4) `comex-worker --json doctor` under the service identity shows all network/TLS/auth checks pass or gives owner/remediation; (5) no TLS-disabled or bypass configuration accepted by validation; (6) network outage leaves worker DEGRADED and recovers automatically with outbox; (7) Docker and Windows/Linux trust paths each validated; (8) no secrets in logs `[P]`.

## 17. Architecture decisions and alternatives

- ADR-0001 chooses async HTTPX with HTTP/1.1 forced, no redirects, verified TLS and explicit proxy/timeout control; SDK sync worker loop rejected `[V]` `docs/adr/0001-conductor-rest-transport.md`.
- v3 fixed URL/HTTPS/1.1 outbound-only through approved Zscaler; no gRPC/WebSocket/VPN/WARP/SSH tunnel `[V]` v3 §10, connectivity guide.
- TLS terminates at Traefik; target APISIX internal HTTP; worker path remains HTTPS/1.1 at edge `[V]` brief §36 `[P]`.
 - Corporate trust for HTTPX via an approved PEM bundle (or embedded renewed root) that replaces the OS store, plus Windows LocalMachine import for ODBC; alternative pinning Zscaler leaf is brittle/rejected; alternative verify=False rejected `[V]` connectivity guide `[P]`.
- **Target decision:** worker runtime uses only API keys (`apikey` header) over the same Zscaler path; Basic removed for runtime; no Cloudflare Service Tokens; doctor preflight/error mapping updated to APISIX/WM contract `[P]` ADR-0002/0015.
- Alternatives rejected: bypass Zscaler for workers (policy violation), HTTP/2-only/gRPC (failed inspected corporate path), disabling verification/strict checks (security violation), manually generating a Zscaler CA (invalid) `[V]` connectivity guide.

## 18. Open questions and technical blockers

1. **Target preflight semantics:** resolved and implemented locally: APISIX key-auth 401 has no Basic realm; doctor expects unauthenticated HTTP/1.1 401 without realm assertion, rejects a Basic challenge in API-key mode, and uses authenticated count=0 poll as the API-key probe; `expected_auth_realm` is legacy/removed and no longer accepted in config. Live gateway validation open `[V]` contract / `[V]` doctor code + local fakes / `[O]` live.
2. **Proxy auth type:** does Zscaler require explicit proxy Basic, NTLM/Kerberos, PAC or transparent inspection? HTTPX does not support NTLM/Kerberos; confirm actual corporate path and update docs/env for basic-only or network-level auth `[O]`.
3. **Python 3.13 strict X.509:** `requires-python >=3.12` and classifier 3.13; legacy root fails strict verification. Pin runtime 3.12 and/or require renewed root; test 3.13 `[V]`/`[O]`.
4. **Docker/S3 trust:** decide how ODBC and boto3 obtain corporate CA in containers; `AWS_CA_BUNDLE`/system store not wired; S3 proxy path unvalidated `[O]` W-13.
5. **Target status/error contract:** 401/403/410/409/426/503 semantics and when APISIX vs WM returns them are defined in contract 1.0.0 error contract (APISIX-native rejections have no WM envelope); live verification remains open `[V]` contract / `[O]` live.
6. **CA distribution/rotation:** owner and procedure for renewed Zscaler root (and future rotations) on Windows/Linux/Docker; bundle expiry monitoring; change approval `[O]`.
7. **Windows system vs env proxy:** WinHTTP/WinINET/PAC settings do not automatically configure Python/HTTPX env proxy; service account environment must set `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` or explicit `conductor.proxy`; documented in runbook §4/§7 and checked by doctor, still pending validation under the real service account `[V]` doc/code / `[O]` live.
8. **Time sync/clock skew:** add doctor check for local clock/skew and cert validity window `[O]` W-16.
9. **Zscaler outage evidence:** no real Zscaler outage/recovery test for ComEx-Worker; define outage drill and expected logs/metrics `[O]`.
10. **Remote S3/large data:** S3 transfer through Zscaler may have different throughput/limits; benchmark and consider destination-specific timeouts `[O]` W-09.

## 19. Dependencies on other architecture documents

- Transport: [04-http-transport.md](04-http-transport.md), [03-credential-storage.md](03-credential-storage.md), [02-registration-client.md](02-registration-client.md).
- Runtime/error/logging: [05-worker-runtime.md](05-worker-runtime.md), [16-error-recovery.md](16-error-recovery.md), [15-logging-telemetry.md](15-logging-telemetry.md).
- Data/storage: [09-large-data-processing.md](09-large-data-processing.md); platforms: [11-windows-service.md](11-windows-service.md), [12-linux-systemd.md](12-linux-systemd.md), [13-docker-runtime.md](13-docker-runtime.md), [10-multi-instance-management.md](10-multi-instance-management.md).
- Evidence/procedures: [../operations/runbook.md](../operations/runbook.md) §7, [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md), [../security/threat-model.md](../security/threat-model.md), [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md) row 17, [../adr/0001-conductor-rest-transport.md](../adr/0001-conductor-rest-transport.md), [../adr/0007-authorization-and-trust.md](../adr/0007-authorization-and-trust.md).
- Existing corporate guide (sibling repo): `comex-infrastructure/docs/guildes/conductor-worker-connectivity.md` (Zscaler troubleshooting, renewed-root swap, onboarding); `comex-infrastructure/docs/guildes/conductor-deployment.md`.
- Platform contracts: `ComEx-Conductor/docs/contracts/authentication-contract.md`, `ComEx-Conductor/docs/contracts/error-contract.md`, `ComEx-Conductor/docs/contracts/enrollment-contract.md`, `ComEx-Conductor/docs/contracts/heartbeat-contract.md`.

## 20. Component owner and implementation boundary

**Owner:** Worker Runtime Agent (transport/TLS/diagnostics) with Corporate IT/Network for Zscaler, DNS, proxy and CA trust. **Implementation boundary:** ComEx-Worker owns TLS context, HTTP client, proxy/timeout handling, doctor and worker CA docs/scripts. ComEx-Conductor owns gateway/WM routes, auth/error contracts and edge TLS; infrastructure owns Traefik/Cloudflare/DNS; Corporate IT owns Zscaler policy, CA distribution and proxy authentication. This document is design/verification guidance only; no network, policy or certificate changes were performed.
