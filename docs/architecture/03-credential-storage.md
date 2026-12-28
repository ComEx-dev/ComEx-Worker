# W-03 - Credential Storage

## 1. Component identifier and name

`W-03` - Local credential store for the worker runtime API key
(`credentials/` module; replaces `conductor.username` + `password_ref` Basic
credentials for runtime routes).

## 2. Purpose and business objective

Store the server-issued API key, worker ID and credential version so the worker
can authenticate to the APISIX worker gateway without the key appearing in
config, command lines, images, logs or task output. Storage must be scoped to
the service identity, support atomic replacement on rotation, and permit a
clean migration off Basic auth (v3 §6, §10). [P]

## 3. Scope and explicit non-scope

In scope: on-host credential record and format, per-platform storage
(Windows DPAPI/service store, Linux service-owned file/systemd credential,
Docker volume/mounted secret), atomic install/replace, permissions, multi-
instance layout, migration off Basic, rotation adoption, backup and recovery,
redaction. [P]

Non-scope: enrollment protocol (W-02), platform-side credential encryption/
reconciliation (ComEx-Conductor), generic SQL/S3 secret references (existing
`SecretResolver`, ADR-0007), OS service installation (W-11/W-12/W-13), TLS/proxy (W-04).

## 4. Responsibilities

- Define the `CredentialRecord` model and file/blob representation. [P]
- Resolve credentials by worker (file path, DPAPI blob, systemd credential,
  Docker secret) and return key + metadata to the runtime in memory. [P]
- Atomic install (new enrollment) and atomic replace (rotation) with permission
  enforcement and validation. [P]
- Register resolved values with the log redactor; expose non-secret metadata
  (worker ID, version, fingerprint) to `status`, `doctor` and heartbeat. [P]
- Enforce that no code path accepts a raw key from argv, URL, config literal or
  task payload; support only explicit, documented fallbacks. [P]

## 5. Component architecture diagram

```mermaid
flowchart TB
  ENR[Registration client W-02] -->|worker_id, api_key, version, server_url| STORE[Credential store W-03]
  STORE --> VAL[Validate record + permissions]
  STORE --> WIN[Windows: DPAPI blob under service account ACL]
  STORE --> LNX[Linux: 0600 file owned by service user / systemd LoadCredential]
  STORE --> DCK[Docker: volume 0600 UID 10001 or mounted secret]
  STORE --> RED[Register secret value with GLOBAL_REDACTOR]
  RUNTIME[Worker runtime W-05] -->|resolve at startup and rotation| STORE
  CLI[CLI status/doctor] -->|metadata only| STORE
  CFG[config conductor.credential_ref] --> STORE
```

Existing generic secret resolution (`env:`, `file:`, `systemd:`, `dpapi:`) and
the `GLOBAL_REDACTOR` are implemented [V] (`security/secrets.py`,
`core/redaction.py`); the `CredentialRecord` and credential-specific atomic
store are target [P].

## 6. Internal module structure

| Module (proposed) | Responsibility |
|---|---|
| `credentials/model.py` | `CredentialRecord` (schema version, fields, validation) |
| `credentials/store.py` | Path resolution, atomic read/write, permissions, lock |
| `credentials/platforms.py` | Windows DPAPI/ACL, POSIX file/systemd, Docker volume/secret adapters |
| `credentials/rotate.py` | Two-phase adoption/revert with server overlap window |
| `credentials/migrate.py` | Basic-config detection, migration preconditions, reference rewrite |
| `cli`/`doctor` integration | Metadata-only status (`fingerprint`, `version`) |

Reuse: existing `_atomic_write` pattern in `core/identity.py` (temp file, fsync,
0600, `os.replace`) [V]; `SecretResolver` `dpapi:` currently uses
`win32crypt.CryptUnprotectData(raw, None, None, None, 0)` (user-scope DPAPI) [V]
`security/secrets.py:100-110`.

## 7. External dependencies

- Windows: DPAPI (`win32crypt.CryptProtectData`/`CryptUnprotectData`), service
  account profile, NTFS ACLs. [V] pywin32 dependency; [P] store usage.
- Linux: POSIX permissions, service user (`comex-worker`), optional systemd
  `LoadCredential` (`$CREDENTIALS_DIRECTORY`). [V] existing `systemd:` scheme
  and unit rendering; [P] credential store use.
- Docker: named volume or Compose/Docker secret mount; image runs UID/GID
  `10001` with read-only root filesystem. [V] Dockerfile, runbook §6.
- File locking for concurrent CLI/runtime rotation (`flock`/`msvcrt`) - existing
  supervisor lock pattern. [V] ADR-0005.

## 8. Interfaces and integration contracts

### 8.1 Config interface (proposed)

```yaml
conductor:
  base_url: https://worker.hecvncomex.com/api
  auth_mode: api_key            # target; basic only in migration window [O]
  credential_ref: credential:default   # resolved by W-03, not a literal
  heartbeat_url: https://worker.hecvncomex.com/heartbeat/v1
registration:
  base_url: https://worker.hecvncomex.com/registration
  management_url: https://conductor.hecvncomex.com/workers
  worker_id: 3f0c...          # server-issued; written by registration
```

Those fixed URLs come from the worker env contract
(`CONDUCTOR_SERVER_URL`, `WORKER_MANAGEMENT_URL`, `WORKER_REGISTRATION_URL`,
`WORKER_HEARTBEAT_URL`) with the values shown above; worker config validates
they match the canonical endpoints. Platform `WM_WORKER_BASE_URL`/
`WM_PUBLIC_BASE_URL` are Worker Management server config used to generate the
exchange response URLs and `verification_uri` and must agree with the fixed
worker endpoints; the worker does not derive its config from them at runtime.
[P]

`credential:default` resolves to the instance's store location (profile default
for the platform). An explicit path (`file:/...`, `dpapi:/...`, `systemd:name`)
is also accepted. No literal key syntax is accepted in YAML. [P]

### 8.2 Data model (proposed)

```json
{"schema_version": 1,
 "worker_id": "<server-issued uuid>",
 "server_url": "https://worker.hecvncomex.com/api",
 "heartbeat_url": "https://worker.hecvncomex.com/heartbeat/v1",
 "registration_url": "https://worker.hecvncomex.com/registration",
 "consumer_name": "worker-<uuid>-v<N>",
 "credential_version": 2,
 "api_key": "cw_<43 base64url chars>",
 "fingerprint": "sha256:<hex>",
 "contract_version": "1.0.0",
 "installed_at": "...Z", "rotated_at": "...Z"}
```

- Raw key format is `^cw_[A-Za-z0-9_-]{43}$` (256-bit, contract auth §5.1);
  never logged or displayed; `fingerprint` is `sha256:<hex>` of the key
  (platform contract `credentials.fingerprint`). [V] auth contract §5.1 / [P]
- `previous` is present only during a rotation overlap window (default 300 s,
  server-side `WM_OVERLAP_SECONDS`, minimum grace 30 s); it exists to revert if the new key fails
  after adoption. It is removed on first successful authenticated request with
  the new key or at overlap expiry (server credential becomes `superseded`). [V]
  auth contract §5.3 / [P]
- On-disk file stores use JSON (UTF-8), mode 0600. DPAPI stores protect the same
  JSON as a blob. [P]

### 8.3 Paths and instances (proposed)

| Platform | Default path | Protection |
|---|---|---|
| POSIX (user default) | `~/.comex/credentials/<instance>/workers/<worker_id>/credential.json` | dir 0700, file 0600, owner of the running user |
| Windows (user default) | `%USERPROFILE%\.comex\credentials\<instance>\workers\<worker_id>\credential.json.dpapi` | DPAPI user-scope + ACL |
| Linux service (HOME = state dir) | `/var/lib/comex-worker/<instance>/.comex/credentials/<instance>/workers/<worker_id>/credential.json` | dir 0700, file 0600, owner `comex-worker` or `comex-worker-<instance>` |
| Linux (systemd credential) | `$CREDENTIALS_DIRECTORY/<name>` (read-only) | systemd-managed; initial/static key only |
| Docker | `/var/lib/comex-worker/credentials/workers/<worker_id>/credential.json` under the writable volume (`COMEX_WORKER_CREDENTIAL_PATH` base) | 0600 UID/GID 10001, volume owned by service |
| Docker (mounted secret) | `/run/secrets/comex-worker-credential` (read-only) | orchestrator-managed; restart to rotate |

All per-user defaults resolve through `comex_home()` (`Path.home() / ".comex"`,
Windows `USERPROFILE` or POSIX `HOME`). `<instance>` is the local supervisor
instance identifier from config and `<worker_id>` is the credential route: the worker
name supplied to `register` when present, otherwise the `workers[].id` entry. Each
configured worker enrolls through the existing registration endpoint and stores
its own server-issued `worker_id` + API key; each worker process polls and
heartbeats as that identity. The supervisor rollup heartbeat still reads the
legacy instance-level store path (`~/.comex/credentials/credential.json`, or
`<instance>/credential.json`) when present. Existing instance credentials are
not read for worker processes; move a single-worker credential to its worker path
(preserving 0600/owner, DPAPI account on Windows) or re-enroll each worker.

### 8.4 Atomic operations

- **Install (new enrollment):** create directory (0700) if missing; create
  temp file in the same directory with mode 0600 and O_EXCL; write JSON; fsync;
  validate record (required fields, URL match, key format prefix `cw_`); rename
  over target; fsync directory. On failure remove temp; previous state (none)
  remains. Windows: protect blob with DPAPI then write temp + replace, then
  apply ACL (service account + Administrators). [P]
- **Replace (rotation):** verify new key first (count=0 poll/heartbeat); write
  temp with new key and previous-key overlap record; rename; first successful
  authenticated request or overlap expiry scrubs `previous` in a follow-up
  atomic replace. Failure before rename leaves old record intact. [P]
- **Wipe (unregister):** triggered after 202 from `/registration/v1/unregister`
  or after 401/403 `WORKER_NOT_ACTIVE` on retry (access already gone); overwrite/
  delete record, remove temp files; best-effort zeroization (not guaranteed on
  SSD/journaled filesystems). [V] enrollment contract §8 / [P]
- **Reader validation:** reject missing/extra schema, wrong owner/mode (POSIX),
  wrong `server_url`, malformed key; never fall back to a less protected file.
  [P]

### 8.5 Secret delivery fallbacks

The target worker API key is not a normal process environment variable (C-16
canonical catalog; no API-key env delivery in target). Target policy: [P]

1. Preferred: store (file/DPAPI/systemd credential/Docker secret file).
2. Docker secret file path can be configured as `credential_ref: file:/run/secrets/...`.
3. Environment delivery is not supported for the worker API key in target;
   a test-only override, if ever approved, must remain explicit and is never
   set in images, compose files, config examples or command lines. [V] C-16 /
   [P]
4. No CLI flag accepts the key.

### 8.6 Migration off Basic passwords

Current config requires `conductor.username` and `conductor.password_ref` and
the client sends HTTP Basic auth; the deployed gateway expects Basic realm
`ComEx worker`. [V] `core/config.py:154-244`, `conductor/client.py:106`.

Target sequence per worker: [P]

1. Confirm platform gateway/API-key path ready; keep current Basic worker
   running (no downtime).
2. `comex-worker register` (new API-key identity) installs the credential record
   and writes worker ID/credential reference.
3. `doctor` verifies the API-key path (`count=0` poll through APISIX) and that
   no Basic password reference is required.
4. Switch config to `auth_mode: api_key`; restart worker; verify tasks.
5. Remove `password_ref`/Basic env or DPAPI file; revoke the old worker gateway
   Basic identity; remove `COMEX_WORKER_PASSWORD` from service environment.
6. Re-enroll/replace the supervisor instance if the old Basic gateway identity
   was shared across multiple instances; each supervisor instance now gets its
   own API key and worker ID (its local `workers[]` entries share that
   instance credential).

The first worker release supporting contract 1.0.0 is `0.2.0` (proposed) per
platform `contracts/README.md` §6; contract 1.x does not accept Basic auth on
the worker host. During migration the binary may keep `auth_mode: basic`
support behind explicit config; documentation and examples default to API key.
Basic auth for worker runtime routes is removed at the next major release after
all workers migrate (`[O]` window). Basic remains only for the human admin path
(platform side, not worker).

## 9. Data models and state transitions (where applicable)

Local credential states: `absent` → `pending_verification` (in memory before
commit) → `active` → `active_with_overlap` (rotation) → `active` (new key,
overlap scrubbed) or `active` (old key restored on failure) → `absent` (wipe).
[P]

Server-side credential states are `pending → active → superseded/revoked`
(platform). Canonical lifecycle: activation verification by the reconciler
leaves the new credential `pending` and the enrollment `ready`; only the
exchange call makes the new credential `active` and the worker `active`. For
rotation, the exchange marks the old credential `superseded` with the overlap
window (default 300 s, minimum grace 30 s); the local record reflects only the
active key version and an optional overlap previous key. APISIX
consumer-restriction whitelists include all rendered worker consumer names
(pending, active, superseded) so activation verification can probe the pending
consumer. [V] platform contracts / canonical reconciliation / [P]

## 10. Configuration and environment variables

| Setting | Purpose | Status |
|---|---|---|
| `conductor.auth_mode` | `api_key` (target) or `basic` (migration) | [P] |
| `conductor.credential_ref` | `credential:default`, `file:/...`, `dpapi:/...`, `systemd:<name>` | [P] |
| `registration.worker_id` | Server-issued worker ID written by enrollment | [P] |
| worker API key / `worker_id` | OS credential store only; no target env fallback (test-only override if approved) | [P] |
| `CONDUCTOR_SERVER_URL` / `WORKER_MANAGEMENT_URL` / `WORKER_REGISTRATION_URL` / `WORKER_HEARTBEAT_URL` | Fixed worker endpoint env (values in §8.1); validated against canonical endpoints; not derived from platform `WM_*` env | [P] |
| `COMEX_WORKER_CREDENTIAL_PATH` (proposed) | Override for container volume path | [P] |
| `COMEX_WORKER_STATE_DIR` | State dir root (existing) | [V] |
| DPAPI additional entropy | Optional constant app entropy (not a secret) | [O] |

Secrets existing today: `env:NAME`, `file:/absolute/path` (absolute, newline
trimmed), `systemd:NAME` (validated name, `$CREDENTIALS_DIRECTORY`),
`dpapi:/absolute/path` (Windows only). [V] `security/secrets.py`.

## 11. Authentication and authorization

- Possession of the stored API key authenticates the worker to APISIX; the
  platform derives worker identity from the consumer, not from payload. [V]
  (v3 §5-§6; brief §17)
- OS authorization: only the service account (and host administrators) can read
  the credential; interactive users and other services must not. [P]
- The credential store is not an authorization store; task policy comes from
  platform worker policies and local SQL policies. [P]
- Rotation/unregister are authorized server-side by the current API key. [P]

## 12. Error handling and failure scenarios

| Scenario | Behavior |
|---|---|
| Credential missing | Runtime refuses to start polling; `doctor` reports `credential_store` fail; CLI remediation `comex-worker register`. [P] |
| Wrong permissions/owner | Refuse to load; fail closed; report path/expected mode (not key). [P] |
| Corrupt record/DPAPI decrypt fails (different account/machine) | Refuse; remediation re-enroll; never crash with raw DPAPI error. [P] |
| Disk full or permission denied on write | Temp write fails; old record intact; no partial file. [P] |
| Rotation new key fails verification | Old record unchanged; rotation request stays for retry until TTL. [P] |
| Rotation crash after rename but before scrub | Overlap record remains; next startup treats it as overlap until expiry, then scrubs. [P] |
| Server revokes key (401) | Runtime enters degraded/revoked handling (W-05); local record kept for audit/doctor but not used. [P] |
| Unregister 202 then local wipe fails | Report error; server already revoked; operator can retry `unregister`/manual wipe path. [P] |
| Basic config left in api_key mode | Config validation fails with explicit migration message. [P] |

## 13. Logging, monitoring and audit requirements

- Log credential events: installed, adopted (version, fingerprint), reverted,
  wiped, read failure, permission failure - no key. [P]
- API key resolved into memory is registered with `GLOBAL_REDACTOR` so any
  accidental log/error rendering is scrubbed; header values (`apikey`,
  `Authorization`, `X-Enrollment-Secret`) are never logged. [V] redactor exists;
  [P] wire key registration.
- `doctor`/`status --json` expose `credential_version`, `fingerprint`,
  `installed_at`, `server_url`, store type and permission status only. [P]
- Platform audit records credential lifecycle (enroll/rotate/revoke); local
  logs are supplementary. [P]

## 14. Performance and resource constraints

- One small JSON record per supervisor instance (sub-kilobyte); read once at
  startup and on rotation; DPAPI unprotect cost negligible (<ms). [P]
- Atomic writes use one temp file; no unbounded growth; `previous` block exists
  only during overlap. [P]
- No network calls in the store; startup failure does not block CLI status. [P]

## 15. Security considerations

- Credential at rest is protected by DPAPI (Windows), 0600 service-owned file
  (Linux) or orchestrator secret (Docker); OS administrators can still read it
  (accepted residual risk, threat model). [V] threat-model residual risk / [P]
- Never write keys to config YAML, environment examples, shell history, logs,
  metrics, task payloads, artifacts or crash dumps; never pass as CLI argv. [P]
- No keys in container images: multi-stage/ignore files, `.dockerignore`, no
  secrets in build args; runtime mounts only. [P]
- File symlink attacks: refuse symlinked parent/target or write with O_NOFOLLOW
  where supported; temp in same directory; ownership check on read. [P]
- Backup: local credential records are excluded from default host backups
  because DPAPI user scope is non-portable and backups widen exposure; recovery
  is re-enrollment. If a backup is required, it must be encrypted and handled as
  secret material. Platform DB stores only encrypted credentials (platform
  ADR-0007); local backups never contain the platform KEK. [P]
- Old key retention only in the overlap window; scrubbed after adoption or
  expiry. Server-side overlap is bounded default 300 s. [P]
- Wipe is best effort on copy-on-write/journaled storage; revocation server-side
  is the real security boundary. [P]

## 16. Testing and acceptance criteria

Target tests (local, no corporate dependency): [P]

1. Round-trip write/read of credential record (file and fake DPAPI adapter);
   fields validated; key never printed.
2. Permissions: file 0600, dir 0700; reader rejects group/world-readable or
   wrong-owner file (POSIX); Windows ACL check simulated/unit-tested.
3. Atomic replace: simulated crash before rename leaves old record; no partial
   file; temp cleanup.
4. Rotation: new-version verify → write with previous → first successful request
   scrubs previous; failure before commit keeps old; failure after commit
   reverts within overlap; expired overlap scrubs.
5. `previous` scrubbed when overlap expires; crash recovery on next start.
6. Redaction: secret value registered; log sink and error payloads contain no
   key; `config show` shows only reference.
7. Migration: config validation rejects Basic-only config in `api_key` mode with
   actionable message; `auth_mode: basic` keeps old tests passing.
8. Unregister wipe removes record and temp files; re-enroll works.
9. Multi-instance: two instance directories isolated; duplicate worker_id/
   credential path rejected at config load.

Current tests to keep passing: `tests/unit/test_errors_redaction_secrets.py`,
`tests/unit/test_config.py`, `tests/e2e/test_cli.py`. [V]

## 17. Architecture decisions and alternatives

- Use OS-native protection (DPAPI/service-owned file/systemd credential/Docker
  secret) instead of a bundled vault or custom encryption: no new secret store
  infrastructure, matches v3 §6 and existing `dpapi:`/`systemd:` schemes. [V]/[P]
- Store one record per configured worker: each worker is an independently
  enrolled Conductor worker identity with its own server-issued worker ID,
  API key and revocation; multiple workers on one instance therefore map to
  multiple Conductor workers. The supervisor aggregate heartbeat path remains
  for the legacy instance-level credential. [V] (v3 §10) / [P]
- Two-phase rotation with short local overlap; alternative of deleting old key
  immediately was rejected because a post-commit failure would strand the worker.
  [P]
- File store default on Linux rather than systemd credentials because runtime
  rotation cannot atomically update a read-only credential directory without
  service restart; systemd credential remains supported for static bootstrap.
  [O]
- Keep Basic auth only in migration mode; runtime target is API key only (v3
  machine clients use APISIX API keys). [V] (v3 §1/§5) / [P]

## 18. Open questions and technical blockers

1. Resolved by ADR-0010: Windows uses user-scope DPAPI under the dedicated
   per-instance service account; the account must have a loaded local profile
   (`doctor` verifies protect/unprotect). Machine-scope is not the default. [V]
2. Resolved by ADR-0010: no additional DPAPI entropy (`None`); records are
   non-portable across accounts/hosts, excluded from backups and recovered by
   re-enrollment. [V]
3. Resolved by ADR-0010: Linux default is the service-owned `0600` file under
   `/var/lib/comex-worker/<instance>/credentials/`, supporting atomic rotation
   without restart. systemd `LoadCredential` is a static alternative whose
   rotation requires operator file replacement + unit restart. [V]
4. Resolved by ADR-0010: Docker default is a writable named credential volume
   at `/var/lib/comex-worker/credentials` mode `0600` UID/GID `10001:10001`
   (image pre-creates the mountpoint; bind mounts must be chowned). A mounted
   read-only secret file is the documented static alternative. [V]
5. Resolved: environment delivery for the worker API key is not a target
   mechanism (C-16); only the credential store/mounted secret file is used,
   with a test-only override only if explicitly approved. [V] C-16 / [P]
6. Fingerprint is `sha256:<hex>` per auth contract §5.1; confirm whether
   platform exposes it in worker API for comparison (currently assumed worker
   computes its own for status/doctor). [V] contract / [O]
7. Resolved by ADR-0010: UTF-8 JSON `schema_version: 1` with strict fields;
   unknown/future schema versions fail closed; `previous` exists only during
   rotation overlap. [V]
8. Resolved by ADR-0010: adoption is hot reload at the next credentialed
   request via a credential-provider change check; no supervisor/worker restart
   for default stores. Static read-only mounts require operator replacement +
   restart. [V]

## 19. Dependencies on other architecture documents

- [02-registration-client.md](02-registration-client.md) - produces the record
  and drives rotation/unregister.
- [04-http-transport.md](04-http-transport.md) - resolves/uses the key and
  header injection.
- [05-worker-runtime.md](05-worker-runtime.md) - runtime load and hot/restart
  adoption.
- [01-cli-design.md](01-cli-design.md) - no-secret CLI and status/doctor.
- Platform: `ComEx-Conductor/docs/architecture/07-worker-registration-enrollment.md`,
  `ComEx-Conductor/docs/architecture/08-credential-lifecycle.md`,
  `ComEx-Conductor/docs/architecture/16-configuration-secrets.md`.
- Existing [../security/threat-model.md](../security/threat-model.md),
  [../operations/runbook.md](../operations/runbook.md) (secrets section),
  ADR-0007 [../adr/0007-authorization-and-trust.md](../adr/0007-authorization-and-trust.md),
  new ADR-0009 [../adr/0009-worker-credential-storage-and-rotation.md](../adr/0009-worker-credential-storage-and-rotation.md).

## 20. Component owner and implementation boundary

Owner: Worker Runtime / Cross-platform Packaging. Boundary: new
`src/comex_worker/credentials/`, `SecretResolver` extension, CLI/config wiring.
No platform-side credential encryption, no changes to APISIX consumers. Local
format changes require ADR-0009 update and migration note. [P]
