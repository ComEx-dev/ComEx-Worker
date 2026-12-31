# W-01 - CLI Design

## 1. Component identifier and name

`W-01` - ComEx-Worker command-line interface (`comex-worker`).

## 2. Purpose and business objective

Provide one operator and automation surface to enroll a worker, manage its
local runtime and OS service, inspect status, and diagnose corporate network,
TLS, proxy and SQL connectivity. The CLI must work interactively on Windows,
Linux and Docker and be scriptable (stable JSON envelope and exit codes).

The target CLI surface is specified by ComEx-Conductor Architecture v3 §10:
`comex-worker register`, `start`, `stop`, `restart`, `status`, `list`,
`doctor`, `unregister`, with multiple instances per host using unique worker
IDs, service names, credentials, local state and concurrency limits. [V]
(v3 attachment §10)

## 3. Scope and explicit non-scope

In scope: command taxonomy, option/flag semantics, JSON output envelope and
exit codes, secret input handling, headless behavior, mapping of existing
commands, deprecation, and doctor command coverage. [P]

Non-scope: HTTP wire contracts (see W-02, W-04 and platform contracts),
credential file format/DPAPI details (W-03), worker scheduling (W-05/W-07),
SQL validation logic (W-08). The CLI does not deploy the worker to a remote
host and does not call Cloudflare-protected management APIs. [P]

## 4. Responsibilities

- Read the fixed configuration `~/.comex/config.yaml` and render
  output as text or JSON (`--json`). [V] `src/comex_worker/cli/app.py`
- Map errors to stable `E_*` codes and exit codes; never print secrets. [V]
  `core/errors.py`, `cli/common.py`.
- Enrollment client commands (`register`, `unregister`, `register --rotate`).
  [P]
- Lifecycle commands (`start`, `stop`, `restart`, `status`, `list`) that
  delegate to the OS service manager or the local supervisor control API.
  [P]
- Diagnostics (`doctor`) across identity, templates, ODBC, storage, DNS/proxy,
  TLS, gateway auth, SQL probe and target registration/heartbeat/credential
  checks. [V] current checks; [P] additions.
- Backwards-compatible nested commands for supervisor-managed multi-instance
  operation. [V] existing; [P] retained.

## 5. Component architecture diagram

```mermaid
flowchart LR
  U[Operator / automation] --> CLI[comex-worker CLI]
  CLI -->|enroll / unregister| REG[Registration client W-02]
  CLI -->|resolve key| CRED[Credential store W-03]
  CLI -->|HTTPS/1.1 + apikey| GW[APISIX gateway W-04]
  CLI -->|loopback HTTP + X-Comex-Token| SUP[Host supervisor]
  CLI -->|start/stop/restart/status| SVC[Windows SCM / systemd / Docker]
  CLI -->|validate / probe| CFG[Config + SQL policy]
  CLI -->|doctor| DIAG[Diagnostics]
  SUP --> W1[Worker process 1]
  SUP --> W2[Worker process 2]
```

Diagram evidence: supervisor and CLI control flow are implemented [V]
(`supervisor/control.py`, `cli/app.py`); registration/credential nodes are
target [P].

## 6. Internal module structure

| Module | Responsibility | Status |
|---|---|---|
| `cli/app.py` | Typer app, top-level and nested commands | [V] |
| `cli/common.py` | JSON envelope, error boundary, config/registry helpers | [V] |
| `cli/logs.py` | Log tailing (`logs` command) | [V] |
| `registration/client.py` (proposed) | Device-secret polling, exchange, rotate, unregister | [P] |
| `credentials/store.py` (proposed) | Atomic credential read/write per platform | [P] |
| `supervisor/control.py` | Loopback control requests | [V] |
| `supervisor/launcher.py` | Ensure supervisor running for local commands | [V] |
| `services/manager.py` | OS service install/uninstall/status | [V] |
| `observability/diagnostics.py` | Doctor checks | [V] |

## 7. External dependencies

- Typer/Rich for command parsing and human rendering (installed). [V]
  `pyproject.toml`.
- HTTPX transport (through W-04) for registration/rotation/unregister and
  doctor probes. [P]
- Windows SCM (`pywin32`) and systemd (`systemctl`) for service commands. [V]
  `services/`.
- Local supervisor control listener on `127.0.0.1:8765` by default, with
  per-start token file (mode 0600). [V] `supervisor/control.py`,
  `supervisor/supervisor.py`.
- Docker container entrypoint runs the supervisor in foreground; CLI inside
  the container can query it. [V] `Dockerfile`, `deploy/docker/`.

## 8. Interfaces and integration contracts

### 8.1 Current command surface (verified)

Global options: `--json` (before the command). Configuration is always read
from `~/.comex/config.yaml`; there is no path option or environment override.
[V] `cli/app.py`.

Usable commands:

| Command | Purpose | Status |
|---|---|---|
| `version` | CLI/version/platform output | [V] |
| `init [--force]` | Development scaffold at `~/.comex/config.yaml` | [V] |
| `config validate [--check-files]` | Validate YAML, policies, templates | [V] |
| `config show` | Effective config, secret references only | [V] |
| `config --allow-cert true\|false` | Persist `conductor.allow_cert` without reformatting unrelated config | [V] |
| `doctor [--offline] [--skip-sql]` | Local/network/SQL diagnostics | [V] |
| `support-bundle [--offline] [--skip-sql] [-o PATH]` | Redacted JSON support bundle: config references, platform facts, doctor + network facts/timings | [V] |
| `server register NAME --base-url --username --password-ref` | Store a Conductor server entry | [V] |
| `server switch NAME` | Select active server | [V] |
| `register [--worker WORKER_ID] [--name WORKER_NAME] [--rotate] [--headless\|--no-browser] [--timeout SECONDS]` | Enroll each configured worker (or only `--worker WORKER_ID`) with its own worker ID/API key; `--rotate` uses the rotation selection flow | [V] |
| `rotate [--worker WORKER_NAME] [--timeout SECONDS]` | Rotate one installed worker with `--worker`, or select one or more installed workers interactively (Up/Down, Space, Enter) for bulk rotation | [V] |
| `unregister [--worker WORKER_NAME] [--reason TEXT]` | Revoke one installed worker with `--worker`, or select one or more interactively for bulk unregister; wipe local state after acceptance | [V] |
| `status [--instance ID]` / `list [--instance ID]` | Show local identity and credential metadata; never the API key | [V] |
| `host status` / `host inspect` | Supervisor/host state | [V] |
| `worker list/start/stop/restart/drain/scale/inspect` | Per-worker control through supervisor | [V] |
| `worker add WORKER_ID` | Add local worker-list entry to active server's config (NOT enrollment; renamed from `worker register`) | [V] |
| `update worker add [--id] [--name] [--task TASK]... [--resource RES]... [--policy RES=POLICY]... [--interactive]` (also `worker add` with these flags) | Add a validated `workers[]` entry to `config.yaml`; interactive mode prompts each WorkerConfig field | [V] |
| `supervisor run` | Foreground supervisor (service/container entry) | [V] |
| `supervisor restart` | Request a graceful reload through the running foreground supervisor's authenticated local control listener | [V] |
| `service install/uninstall/status/start/stop/restart` | OS service management (Windows and systemd Linux) | [V] |
| `service preflight/upgrade/rollback` | Windows service preflight, upgrade backup/restart, rollback | [V] |
| `logs [-n N] [-f] [--worker ID] [--level LEVEL] [--request-id ID]`, `metrics` | Log tail and Prometheus/JSON metrics | [V] |
| `sql --enable true|false [--resource-id ID]` | Enable or disable a configured SQL resource in `config.yaml`; validates the saved result and does not change live workers | [V] |
| `sql config [--resource-id ID] [--server] [--port] [--database] [--driver] [--authentication integrated|sql] [--username] [--password-ref] [--enable BOOL]` | Create or update a SQL resource in `config.yaml` with secret references only and validate the saved result; creates a missing resource and does not change live workers | [V] |
| `sql validate`, `sql probe` | SQL policy validation and read-only probe (disabled resources are not probed) | [V] |
| `task validate` | Validate a task request offline | [V] |
| `benchmark [--profile]` | Synthetic benchmark | [V] |

Not usable (do not count as ready):

| Command | Status | Behavior |
|---|---|---|
| `start`, `stop`, `restart` (top-level) | Reserved stubs, not ready | Exit 5 `E_WORKER_RUNTIME`; point to `worker start`/`worker stop`/`worker restart`; no credential/config mutation |
| `worker register WORKER_ID` | Retired | Exit 2 `E_VALIDATION`; no config mutation; points to `worker add` |

### 8.2 Target top-level command surface (v3)

| Command | Semantics | Mapping to current | Status |
|---|---|---|---|
| `comex-worker register [--worker WORKER_ID]` | Enroll every configured `workers[]` entry (or one with `--worker`); request → display user code/URL → poll → exchange → install credential atomically under `credentials/<instance>/workers/<worker_id>/` | **Replaces** semantic conflict of `worker register` | [V] |
| `comex-worker register --rotate [--worker WORKER_ID]` | Start rotation for the selected worker's credential | New | [V] |
| `comex-worker register --retry-exchange` | Explicitly revalidate the pending enrollment and retry the exchange (bounded attempts; keeps diagnostics) | New | [V] |
| `comex-worker unregister [--worker WORKER_ID]` | Revoke the selected worker's worker credential and wipe its local file after acceptance | [V] |
| `comex-worker unregister` | Authenticated `POST /registration/v1/unregister`, then wipe local credential after server acceptance | New | [V] |
| `comex-worker start [--instance ID]` | Start supervisor/service; `--foreground` runs supervisor in foreground | Reserved stub; existing `worker start` stays for per-worker control | Reserved; not ready |
| `comex-worker stop [--instance ID]` | Graceful drain then stop supervisor/service | Reserved stub; existing `worker stop`/`worker drain` remain | Reserved; not ready |
| `comex-worker restart [--instance ID]` | Stop/drain then start | Reserved stub; existing `worker restart` remains | Reserved; not ready |
| `comex-worker status [--instance ID]` | Host/service/worker + enrollment/credential + WM heartbeat + Conductor connectivity summary | Local credential/config metadata; full summary still partial | [V] partial |
| `comex-worker list [--registered]` | List the configured local instance by default; `--registered` reads one page of Worker Management identities using human operator auth | [Registry listing guide](../../README.md#list-registered-worker-management-workers) | Implemented |
| `comex-worker doctor [--instance ID]` | Existing checks plus registration endpoint, heartbeat, API-key auth, credential store | `doctor` active; `--instance` not implemented | [V] partial |

Existing nested commands remain for compatibility and dense host operation:
`config`, `host`, `worker`, `service`, `sql`, `task`, `server`, `supervisor`,
plus `logs`, `metrics`, `benchmark`, `init`, `version`. [P]

Current implementation: `comex-worker --help` lists active commands.
`register` (browser/headless enrollment and `--rotate`), `rotate`, `unregister`,
`status` and `list` (credential metadata, never the API key) are active.
Top-level `start`, `stop` and `restart` are hidden from help but still exit 5
(`E_WORKER_RUNTIME`) with the equivalent nested command named and no state
change. `worker register` is also hidden and still fails with `E_VALIDATION`
without mutating config; it points to `worker add` for the local list and
`comex-worker register` for enrollment. [V]

### 8.3 Multi-instance disambiguation

Multiple independent worker identities per host need separate supervisor
instances/services/containers with unique worker IDs, OS service names,
credentials, local state directories, control ports and concurrency limits;
local `workers[]` entries inside one instance are task-execution entries that
each worker enrolls separately with its own credential. [V] (v3 §10) / [P] identity unit. Proposed CLI rules: [P]

- `--instance <instance_id>` selects one configured supervisor instance
  (enrolled worker identity); when the config has exactly one instance it is
  the default; when it has several, `start/stop/restart/status/doctor --instance`
  is required unless `--all` is passed. Worker entries inside the instance are
  selected by the existing nested `worker` commands.
- Each OS service instance uses name `comex-worker` (single) or
  `comex-worker-<instance_id>`; see W-11/W-12/W-13/W-05.
- `list` prints all configured instances; `--json` output includes per-instance
  rows.

### 8.4 Secret input

- No command accepts a raw API key or password as a positional/option value. [P]
- Enrollment exchange receives the API key in the HTTP response body only; the
  CLI writes it directly to the credential store (W-03) and never echoes it. [P]
- Device secret is generated by the server and held in process memory for the
  enrollment lifetime. While an enrollment is pending or its exchange is
  retryable, it is also kept in the state directory's 0600 pending-registration
  record so `register --retry-exchange` can reuse the same user code; it is
  never printed, passed as an argument, logged or stored in shell history. [P]
- Existing `server register --password-ref` accepts a secret **reference**
  (`env:`, `file:`, `systemd:`, `dpapi:`), never a literal value. [V]
- Interactive prompts, if any (for example a migration acknowledgement), use
  hidden input (`typer.prompt(..., hide_input=True)`). [P]
- No worker API-key environment variable is a target delivery path; the key is
  delivered only to the W-03 credential store (a test-only override, if ever
  approved, remains explicit). [V] C-16 / [P]

### 8.5 JSON envelope and exit codes (current, preserved)

Success: `{"ok": true, "data": <payload>}`. Failure:
`{"ok": false, "error": {"code": "E_*", "message": "...",
"retryable": false, "request_id": null, "correlation_id": null,
"worker_id": null, "timestamp": "...Z", "diagnostic_ref": "..."}}`. [V]
`cli/common.py:50-73`, `core/errors.py:74-84`. Errors go to stderr in text mode;
JSON mode prints one envelope to stdout. [V] `cli/common.py:65-73`.

| Exit | Error codes |
|---|---|
| 0 | success |
| 1 | `E_INTERNAL`, `E_SQL_EXECUTION`, `E_STORAGE`, `E_DATA_PROCESSING` |
| 2 | `E_CONFIG`, `E_VALIDATION` |
| 3 | `E_SQL_POLICY`, `E_AUTHORIZATION` |
| 4 | `E_NOT_FOUND` |
| 5 | `E_CONFLICT`, `E_WORKER_RUNTIME` |
| 6 | `E_AUTH`, `E_TLS` |
| 7 | `E_PROXY`, `E_NETWORK`, `E_DB_CONNECTION`, `E_QUERY_TIMEOUT`, `E_RESOURCE_LIMIT` |
| 8 | `E_CANCELLED` |
| 130 | keyboard interrupt |

[V] `core/errors.py:32-52`, `cli/common.py:96-98`.

Target enrollment/credential failures reuse existing codes where possible
(contract 1.0.0 error registry): expired enrollment 410 `ENROLLMENT_EXPIRED` or
cancelled/consumed 409 → `E_CONFLICT` (5); rejected 403 → `E_AUTHORIZATION`
(3); revoked/invalid API key 401 → `E_AUTH` (6); rate limited/lockout 429
`RATE_LIMITED`/`ENROLLMENT_LOCKED` → `E_NETWORK` retryable (7); version
incompatible 426 `WORKER_VERSION_UNSUPPORTED` → `E_CONFIG` (2); body/field
limits 413/400 → `E_RESOURCE_LIMIT`/`E_VALIDATION` (7/2). New codes are not
required; if added they must map into these exit numbers. [V] error contract /
[P]

### 8.6 Headless and automation behavior

- `register` without a browser (service account, SSH, CI runner) prints the
  verification URL and user code and polls status; `--headless` suppresses any
  browser launch attempt and confirms that no local browser is required. [P]
- An invalid exchange response is retryable only by explicit user action via
  `register --retry-exchange`; attempts are limited, status transitions are
  `pending`, `validating`, `failed`, `installed`, diagnostics are retained
  on final failure, and credentials are installed only from a valid exchange
  response. [P]
- Human approval happens through Cloudflare Access on a trusted device; the
  worker host never performs an Access login. [V] (v3 §5-§6) / [P]
- `--timeout` bounds the wait; the server expiry (default 600 s) is also
  enforced by the client. On expiry the CLI exits non-zero with a clear code
  and no credential is installed. [P]
- `--json` output never includes `device_secret`, `api_key` or `X-Enrollment-
  Secret`. It may include `user_code`, `verification_uri`, `worker_id`,
  `credential_version` and `fingerprint` (non-secret). [P]
- Exit code 0 only after credential install and a successful local verification
  (or after unregister server 202 and local wipe). [P]
- Background/CI enrollment beyond the enrollment window requires operator
  re-run; no long-lived pending-secret daemon in the first release. [O]

### 8.7 Proxy and CA diagnostics

Current `doctor` checks [V] (`observability/diagnostics.py`):
`service_account`, `runtime`, `templates`, `odbc_driver`, `storage[:id]`,
`proxy`, `dns_conductor`, `tcp_conductor`, `tls_conductor`, `conductor_auth`,
`sql`/`sql_probe`, `tls`; statuses `pass|fail|skip|warn`; `--offline` skips
network/SQL and `--skip-sql` skips SQL login probes. [V]

Target additions (same result schema, remediation/owner hints): [P]

| Check | What it verifies | Safe/non-mutating |
|---|---|---|
| `registration_endpoint` | DNS → TCP 443 → TLS to `worker.hecvncomex.com`; HTTP/1.1 GET to an allowed probe path or observed 404/405 `Server` without creating an enrollment | Yes; never POST `/registration/v1/request` from doctor |
| `heartbeat_endpoint` | DNS/TCP/TLS to heartbeat host; with credential, an authenticated heartbeat probe only when operator passes `--probe-heartbeat` (has side effect: updates last_seen) | Conditional |
| `credential_store` | Credential record exists, readable by current identity, permissions correct, server URL matches config; prints fingerprint/version only | Yes |
| `worker_identity` | Authenticated `GET /api/tasks/poll/batch/{taskType}?count=0&timeout=0` returns 200 and no tasks (existing probe, now through API key/APISIX) | Yes |
| `gateway_rejection` | Invalid key/absent key returns 401; confirms TLS/gateway path without using real key | Yes |
| `worker_version` | Local version against `min_worker_version` from heartbeat/registration metadata | Yes |

Doctor must never disable TLS verification and must never send the API key in
a query string. [P] Existing proxy/TLS checks remain. [V]

### 8.8 Service commands

- Existing `service install --dry-run|--no-start --env-file --unit-dir`,
  `service uninstall --dry-run`, `service status`. [V] `cli/app.py:692-756`.
- Proposed top-level `start`, `stop`, `restart`: if an installed OS service
  exists (systemd unit or Windows service, per selected instance), delegate to
  it; otherwise use supervisor control on loopback (ensure supervisor running
  with `ensure_supervisor`). `--foreground` always runs `supervisor run` in the
  current process. Docker containers use the foreground entrypoint. [P]

## 9. Data models and state transitions (where applicable)

The CLI itself is stateless apart from the config file and credential store;
the target enrollment states it displays (from platform contracts) are:
`pending → approved → provisioning → ready → consumed`; plus `rejected`,
`expired`, `failed`, `cancelled`. [V] (v3 §6; platform enrollment contract)

`register` CLI exit transitions: running → (approved) → polling → exchange →
credential installed → success; or rejected/expired/failed → non-zero exit
without credential changes. [P]

## 10. Configuration and environment variables

| Variable / option | Purpose | Status |
|---|---|---|
| fixed `~/.comex/config.yaml` | YAML config path | [V] |
| `--json` | JSON envelope | [V] |
| `COMEX_WORKER_STATE_DIR` | Example state dir | [V] example config only |
| `CONDUCTOR_SERVER_URL` (worker env, fixed; config `conductor.base_url`) | `https://worker.hecvncomex.com/api` | [V] v3 fixed endpoint / [P] |
| `WORKER_MANAGEMENT_URL` (worker env, fixed; config `registration.management_url`; human verification and operator registry listing, not used by the worker runtime) | `https://conductor.hecvncomex.com/workers` | [V] v3 fixed endpoint / [P] |
| `WORKER_REGISTRATION_URL` (worker env, fixed; config `registration.base_url`) | `https://worker.hecvncomex.com/registration` | [V] v3 fixed endpoint / [P] |
| `WORKER_HEARTBEAT_URL` (worker env, fixed; config `conductor.heartbeat_url`) | `https://worker.hecvncomex.com/heartbeat/v1` | [V] v3 fixed endpoint / [P] |
| `WM_WORKER_BASE_URL` (Worker Management server env, NOT worker env; generates exchange `server_url`/`heartbeat_url`/`registration_url`; must agree with fixed worker endpoints) | `https://worker.hecvncomex.com` | [V] C-16 / [P] |
| `WM_PUBLIC_BASE_URL` (Worker Management server env, NOT worker env; generates `verification_uri`; must agree with `WORKER_MANAGEMENT_URL`) | `https://conductor.hecvncomex.com` (verification URI `<base>/workers/register?code=...`) | [V] C-16 / [P] |
| server-issued worker ID (credential record / config `registration.worker_id`; not a process env requirement) | Server-issued worker UUID/identity | [P] (v3); current worker IDs are local config values [V] |
| `worker_version` (reported) | SemVer; first contract-1.0.0 release `0.2.0` proposed; platform `WM_MIN_WORKER_VERSION` gate (default `0.2.0` proposed; delivered to worker as `min_worker_version` in the heartbeat response) | [V] contract / [P] |
| `HTTPS_PROXY`, `HTTP_PROXY`, `NO_PROXY` | Proxy settings honored by HTTPX (`trust_env`) | [V] |
| `SSL_CERT_FILE` | CA bundle fallback; config `conductor.ca_bundle` preferred | [V] |

Target config additions are defined in W-02/W-03/W-04 (`registration`, credential
store, `auth_mode: api_key`). [P]

Worker config uses the four fixed worker env values directly and validates they
match the canonical endpoints; it does not derive URLs from platform `WM_*`
env at runtime. Platform `WM_*` env are Worker Management server
configuration; their URL values generate the exchange response URLs and
`verification_uri` and must agree with the fixed worker endpoints (exchange
response URLs must match the fixed worker endpoints). Platform values delivered
to the worker arrive in runtime responses where applicable
(`min_worker_version`, `heartbeat_interval_seconds`,
`offline_after_seconds`, `contract_version`). Historical note: current code
uses `CONDUCTOR_SERVER_URL` (it always did); the target adds API key transport
(`apikey` header) while keeping the same fixed URL. [V]/[P]

## 11. Authentication and authorization

- CLI local commands authenticate to the supervisor with the per-start
  `X-Comex-Token` read from the mode-0600 token file; loopback only. [V]
  (`supervisor/control.py`, ADR-0005)
- Target enrollment/rotation uses the device-secret header or API-key header
  per W-02 and platform contracts; the CLI never acts as a human approver. [P]
- CLI must not store or display secrets; `config show` prints references only.
  [V]
- Exit codes distinguish authentication failure (6) from policy/authorization
  failure (3) and network failure (7). [V]

## 12. Error handling and failure scenarios

| Scenario | CLI behavior | Status |
|---|---|---|
| Invalid config / templates | `E_CONFIG` or `E_VALIDATION`, exit 2; full message | [V] |
| Doctor unhealthy | renders checks, exits 1 | [V] (`cli/app.py:363-364`) |
| Supervisor not running | `host status`/`worker` commands report unavailable state; start helpers may launch supervisor | [V] |
| Enrollment expired/rejected | non-zero exit, no credential written, clear next step | [P] |
| Exchange response lost | do not retry blindly; report unknown outcome and instruct new enrollment + orphan revoke (W-02) | [P] |
| API key rejected (401) | `E_AUTH` exit 6; doctor shows identity/credential check | [P] |
| API key revoked/worker disabled | `E_AUTH`/`E_AUTHORIZATION`; runtime stops polling (W-05) | [P] |
| Rate limited (429) | honor `Retry-After`, retry bounded; exit 7 if unresolved | [P] |
| Missing/unsupported OS service | `E_WORKER_RUNTIME` exit 5 with remediation | [V] |
| Interrupted (Ctrl-C) | exit 130; no partial credential file (atomic write) | [V]/[P] |

## 13. Logging, monitoring and audit requirements

- CLI human output goes to stdout (data/status) and stderr (errors),
  structured logs to configured log file/stdout; no secrets. [V]
- CLI must not log request/response bodies of enrollment or exchange. [P]
- Mutating operations (register, rotate, unregister, start/stop/restart,
  scale) are logged locally with actor=local operator identity, instance ID,
  action, outcome, timestamp, request_id if available; no device secret/API
  key. [P]
- Platform-side audit events are recorded by Worker Management; the CLI only
  captures its own local log line. [P]
- `comex-worker --json doctor` is machine-readable and safe to attach to tickets; it
  includes fingerprints and statuses, never keys. [P]

## 14. Performance and resource constraints

- CLI commands other than `supervisor run` and `benchmark` should complete
  within interactive bounds (seconds); `register` may wait up to the enrollment
  expiry (600 s default) while polling every ~5 s with bounded backoff. [P]
- `start`/`stop` within supervisor drain timeout (`shutdown_timeout_seconds`,
  default 30 s) plus grace. [V] `SupervisorConfig`.
- No unbounded memory: enrollment polling holds one small JSON body; no
  retries of non-idempotent exchange after ambiguous transport failure. [P]
- CLI must not spawn duplicate supervisors (singleton lock). [V] ADR-0005.

## 15. Security considerations

- No literal secrets in argv, environment examples, JSON output or logs. [P]
- Secret references only in config; `env:` is the weakest supported scheme and
  should be avoided where file/systemd/DPAPI/credential store is available. [V]
  runbook §2.
- Headless registration displays the user code and verification URL only; the
  user code is a lookup handle, not an authorization token. [V] (v3 §5)
- The CLI must not accept an approval role or bypass human approval; Cloudflare
  Access approval is browser-side. [P]
- Local state permissions: state dir 0700, files 0600 (POSIX). [V]
- Old `worker register` local list must not be presented as server enrollment
  or as authentication; operator-facing help must say so. [P]

## 16. Testing and acceptance criteria

Current: `tests/e2e/test_cli.py`, `tests/e2e/test_cli_registration.py` (server
register/switch/worker register local flow), `tests/unit/test_config.py`, CLI
error/envelope tests. [V] Existing test count: 224 tests per README/acceptance
matrix (141 `def test_` functions, parameterised cases counted separately). [V]

Target acceptance: [P]

1. `comex-worker register` against a mock registration service completes
   request → status → exchange, writes credential atomically, and prints no
   secret in text or JSON output.
2. Headless mode works without a browser; no attempt to launch one.
3. Expired, rejected and failed enrollments exit non-zero and leave credential
   state unchanged.
4. `--rotate` adopts a new key without dropping a valid old key (W-03).
5. `unregister` wipes local credential only after 202; 401/403/5xx leaves it
   intact.
6. `start/stop/restart/status/list` with `--instance` select the correct
   instance on a two-instance host; status reports supervisor + WM heartbeat
   separately.
7. `doctor` fails on missing credential, bad CA, wrong proxy, 401 key, below
   `min_worker_version`, and passes on valid setups using mocks/local TLS
   fixtures.
8. Backwards compatibility: all existing commands work with unchanged JSON
   envelope and exit codes; `worker register` emits a deprecation warning and
   no longer claims registry enrollment.

## 17. Architecture decisions and alternatives

- Top-level `register` is enrollment; `server register` stays server config;
  the former local list command is `worker add` and `worker register` is
  retired with no config mutation (issue #6). Alternative of keeping
  `worker register` semantics was rejected because it would contradict the v3
  vocabulary and confuse operators. [V]
- Single binary with nested commands instead of separate admin CLI: fewer
  packages, same auth/credential code. [P]
- Delegating lifecycle to OS service/supervisor rather than reimplementing
  daemons. [V] ADR-0005.

## 18. Open questions and technical blockers

1. Resolved in issue #6: `worker add` is the local-list command; `worker
   register` is retired with a clear error and no mutation. [V]
2. Whether `register --no-wait`/resume is needed for fully unattended CI, and
   how to protect a pending device secret if so. [O]
3. Compatibility window for `auth_mode: basic` and final removal version after
   all workers re-enroll. [O]
4. Whether `--instance` or `--worker` is the canonical flag; avoid two long
   forms. [O]
5. Windows service instance naming; resolved identity unit is one supervisor
   instance per enrolled identity (one SCM service per instance), with local
   `workers[]` entries each with its own worker credential; multiple
   independent identities require multiple services. [P]
6. `doctor` heartbeat probe side effects and whether a dry-run/no-op heartbeat
   exists in the platform contract. [O]
7. Vendor/CLI version reporting format for `min_worker_version`: resolved
   SemVer `MAJOR.MINOR.PATCH`, default `0.2.0` proposed. [V] contract / [P]

## 19. Dependencies on other architecture documents

- W-00 master [architecture.md](architecture.md) - current architecture.
- [02-registration-client.md](02-registration-client.md) - enrollment/rotate/
  unregister protocol and UX.
- [03-credential-storage.md](03-credential-storage.md) - credential store and
  atomic install.
- [04-http-transport.md](04-http-transport.md) - API-key headers, proxies, CA.
- [05-worker-runtime.md](05-worker-runtime.md) - instance lifecycle and
  heartbeat.
- [07-concurrency-resource-control.md](07-concurrency-resource-control.md)
- [08-sql-server-integration.md](08-sql-server-integration.md)
- [../contracts/README.md](../contracts/README.md) and
  [../contracts/consumer-compatibility.md](../contracts/consumer-compatibility.md)
  - authoritative endpoint/contract mapping.
- Platform: `ComEx-Conductor/docs/contracts/README.md`,
  `ComEx-Conductor/docs/contracts/endpoint-catalog.md`.
- Existing [../operations/runbook.md](../operations/runbook.md),
  [../security/threat-model.md](../security/threat-model.md).

## 20. Component owner and implementation boundary

Owner: Worker Runtime / Cross-platform Packaging (CLI). Implementation boundary:
`src/comex_worker/cli/`, plus new registration and credential modules used by
the CLI. Contracts and platform endpoints are owned by ComEx-Conductor; the CLI
must not invent fields or error formats outside the pinned contract. Changes
that alter the export surface are proposed in W-01 and reflected in
`../contracts/README.md` and ADRs before code. [P]
