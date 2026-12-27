# ADR-0009 - Worker Credential Storage and Rotation Adoption

- **Status:** Proposed
- **Date:** 2026-12-26
- **Related:** platform ADRs 0006/0007/0015; worker [ADR-0007](0007-authorization-and-trust.md),
  [ADR-0008](0008-worker-registration-api-key-heartbeat.md); v3 §6, §10; W-02, W-03.

## Context

The target worker authenticates with a long-lived API key (ADR-0008). v3
requires raw key material only in restricted secret storage and APISIX runtime
configuration, and worker-side storage using Windows DPAPI/credential store
scoped to the service identity, a Linux restricted service-owned credential file
or secret store, or Docker mounted secrets; keys must never be baked into images
or command-line arguments. [V] v3 §6, §10; brief §110.

The current worker has generic secret references `env:`, `file:`, `systemd:`,
`dpapi:` (`security/secrets.py`) used for Basic passwords and SQL passwords,
and a `dpapi:` scheme using `CryptUnprotectData` (user-scope) [V]. Basic
credentials are `conductor.username` + `conductor.password_ref`; the password
may be in a service environment variable (examples use
`COMEX_WORKER_PASSWORD`). [V] config examples, runbook §2. Rotation of a
worker credential does not exist today; the Basic identity is shared per host.

## Alternatives considered

1. **Keep password in environment/file per current config**: simplest but
   shared identity, no rotation/versioning, env visible to process inspection/
   crash dumps and config drift; not per v3. [V]
2. **OS keychain/vault (Windows Credential Manager, libsecret, HashiCorp,
   cloud secret manager)**: stronger central rotation, but adds dependencies/
   network calls, may not exist on Docker/offline hosts; not selected for first
   implementation. [P]
3. **Encrypt credential file with a key derived from host secret**: custom
   crypto/protection weaker than OS-native DPAPI/permissions; rejected. [P]
4. **systemd `LoadCredential` only on Linux**: read-only credentials are
   rotation-hostile without service restart; keep as supported static option but
   not sole default. [O]
5. **Store raw key in config YAML/registry**: rejected (plaintext, logs, backups,
   config diffs). [V] v3 §6
6. **Rotate by immediate delete+re-enroll**: causes downtime if new key fails;
   two-phase replacement with bounded overlap preferred. [P]

## Decision

1. **Model**: one `CredentialRecord` per enrolled worker identity, i.e. per
   supervisor instance/service/container (shared by its local `workers[]`
   task-execution entries; multiple independent identities on one host require
   separate instances/services/containers with own enrollment, state dir,
   control port, service name, credential and limits), with `schema_version`,
   server-issued `worker_id` UUID, `server_url` (ends `/api`), `heartbeat_url`,
   `registration_url`, `consumer_name` (`worker-<uuid>-v<N>`), `credential_version`,
   `api_key` (`^cw_[A-Za-z0-9_-]{43}$`), `fingerprint` (`sha256:<hex>`),
   `contract_version`, `installed_at`/`rotated_at`, and an optional `previous`
   block (version/key/fingerprint/`valid_until`) only during rotation overlap.
   No raw key in config/logs/args. [V] auth/enrollment contracts / [P]
2. **Platform storage** (default; explicit refs supported): [P]
   - Windows: DPAPI-protected blob under `C:\ProgramData\ComEx\Worker\<instance>\
     credentials\`, scoped to the dedicated service account, NTFS ACL restricted
     to service account + Administrators; existing `dpapi:` user-scope resolver
     extended with protect/unprotect for service identity.
   - Linux: `$HOME/.comex/credentials/credential.json` (non-default instance:
     `$HOME/.comex/credentials/<instance>/credential.json`; service `HOME` is
     `/var/lib/comex-worker/<instance>`),
     directory 0700, file 0600, owned by the `comex-worker` service user;
     optionally systemd `LoadCredential` (`systemd:<name>`) for initial/static
     keys.
   - Docker: writable volume at `/var/lib/comex-worker/credentials/` (0600,
     UID/GID 10001) as default; read-only mounted secret file as supported
     alternative (rotation requires restart/replacement).
3. **Atomic writes**: temp file in same directory with O_EXCL/0600, write,
   fsync, validate, rename, fsync directory (existing `_atomic_write` pattern
   from `core/identity.py` extended); Windows DPAPI protect + temp + rename +
   ACL. No partial file on failure; reader validates owner/mode/schema/URL and
   fails closed. [V] pattern / [P] store
4. **Install**: registration verifies the API key with a safe count=0 poll,
   then atomically installs the record from the exchange response (`worker_id`,
   `api_key`, `credential_version`, `server_url`, `heartbeat_url`,
   `registration_url`, `contract_version`; W-02). Platform lifecycle: activation
   verification leaves the new credential `pending` and enrollment `ready`;
   only exchange makes the new credential `active` and the worker `active`
   (rotation exchange marks the old credential `superseded` with overlap).
   APISIX consumer-restriction whitelists include all rendered worker consumer
   names (pending, active, superseded). [V] enrollment contract §5 / canonical
   reconciliation / [P]
5. **Rotation**: new key verified before install; write new record with
   `previous` overlap (default 300 s, matching platform `WM_OVERLAP_SECONDS`;
   minimum grace 30 s; rotation request TTL 900 s; server revokes old consumer
   on first observed new-key use or overlap expiry)
   — first successful authenticated request with the new key or overlap expiry
   scrubs `previous`. Failure before commit keeps old record; post-commit
   failure within overlap may revert to previous. Expired/absent rotation
   request leaves old key active. [V] auth contract §5.3, enrollment contract §7
   / [P]
6. **Migration off Basic**: config `conductor.auth_mode: api_key` +
   `credential_ref`; old `username`/`password_ref` rejected in api_key mode with
   migration message; per-worker sequence enroll → verify → switch → restart →
   remove password/env → revoke old Basic identity. Basic mode remains a
   documented migration path only. [P]
7. **Redaction/secrecy**: resolved key registered with `GLOBAL_REDACTOR`; header
   values never logged; `config show`/`status`/`doctor` expose metadata only; no
   key in images, build args, command lines, task payloads, artifacts or backups
   (local credential records excluded from default backups; recovery =
   re-enrollment). [P]

## Consequences

Positive:
- Service-identity-scoped, OS-protected key at rest; no shared Basic password.
  [V] v3 / [P]
- Atomic install/rotate prevents truncated records; rotation has rollback until
  adoption confirmed. [P]
- Multi-instance hosts keep independent credentials and lifecycle per supervisor
  instance/service/container; local `workers[]` entries within one instance
  share that instance's credential. [P]

Negative / costs:
- Platform-specific storage code and tests (DPAPI/ACL, POSIX permissions,
  systemd credentials, Docker volume UID ownership). [P]
- Rotation under read-only systemd/Docker secrets requires restart/external
  update; volume default chosen on those platforms. [O]
- Backup/restore of worker hosts cannot restore credentials cross-machine;
  operators must re-enroll. [P]
- `previous` overlap temporarily keeps an old secret on the worker (bounded).
  [P]

## Security

- At-rest protection: DPAPI user-scope for service account, 0600 service-owned
  file, Docker volume 0600, or orchestrator secret; host administrators can
  still access (accepted residual risk). [V] threat model / [P]
- No plaintext key in config, env examples, logs, metrics, crash dumps, images,
  CLI args or task output; env fallback only if explicitly approved (open). [P]
- Symlink/TOCTOU and permission checks on read; temp file same filesystem;
  O_NOFOLLOW where available. [P]
- Old key exposure bounded by overlap window; revoked keys rejected server-side
  immediately even if local file remains. [P]
- Wipe best effort; server revocation is the security boundary. [P]
- Backup exclusion avoids propagating DPAPI/secret material; recovery via
  re-enrollment. [P]

## Resource impact

- One small record per supervisor instance; startup read; negligible I/O; no new
  service/dependency (uses pywin32 on Windows, stdlib elsewhere). [P]
- Rotation writes one temp + one record; overlap metadata expires; no unbounded
  growth. [P]

## Validation

- Unit tests: record round-trip, permission/owner rejection, atomic-write crash
  points, rotation overlap/scrub/revert, redaction, config migration rejection,
  multi-instance isolation, unregister wipe. [P]
- Platform tests on real Windows service account DPAPI, Linux systemd/file
  permission, Docker volume UID 10001; Windows ACL checks. [P]/[O]
- Live validation: enrollment exchange writes record, worker starts and polls
  with stored key; `register --rotate` adopts new version and old key remains
  valid only for overlap; rollback keeps old key. [O]
- Security review: confirm no key in logs/backups/images and DPAPI scope choice
  (user vs machine) approved. [O]
