# ADR-0010 - Worker platform defaults, orphan recovery and rotation adoption

- **Status:** Proposed (design decisions resolved 2026-12-26; implementation tracked in #7 and #11-#14)
- **Date:** 2026-12-26
- **Amended:** 2026-12-28 - default credential paths moved under the per-user `.comex` root (`comex_home()`), and credential identity is per worker slot rather than per instance; see sections 1 and 4.
- **Related:** worker ADR-0008/0009; W-02, W-03, W-05, W-10, W-13; platform ADR-0016 and the 2026-12-26 platform validation.

## Context

Platform endpoints for enrollment, exchange, heartbeat, rotation and revocation are now implemented and validated in `ComEx-Conductor` (ADR-0016). The remaining worker-side open questions in W-02/W-03/W-05/W-10/W-13 were decisions about defaults, credential adoption and operator recovery, not platform gates. This ADR fixes those defaults so #7 and #11-#14 can be implemented without waiting for external platform work.

## Decision

### 1. Credential storage defaults (W-03)

- **Record format:** UTF-8 JSON with `schema_version: 1`; strict schema (unknown fields rejected), no fallback to a less-protected record; a future/unknown `schema_version` fails closed. JSON is stored raw in service-owned files or protected as a DPAPI blob. The `previous` block is optional and present only during rotation overlap.
- **Windows:** user-scope DPAPI under the dedicated per-instance service account, matching the existing user-scope resolver. No additional entropy (`None`); no machine-scope default. Path: `%USERPROFILE%\.comex\credentials\<instance>\workers\<slot>\credential.json.dpapi`; NTFS ACL service account + Administrators. The service account must have a loaded local profile (`doctor` verifies DPAPI protect/unprotect under the service account). The blob is non-portable across accounts/hosts; credentials are excluded from backups and recovery is re-enrollment.
- **Linux default:** service-owned JSON file `$HOME/.comex/credentials/<instance>/workers/<slot>/credential.json`, directory `0700`, file `0600`, owner `comex-worker`. The systemd unit sets `HOME` to the state dir `/var/lib/comex-worker/<instance>`, so the default resolves to `/var/lib/comex-worker/<instance>/.comex/credentials/<instance>/workers/<slot>/credential.json`. Atomic replace supports in-place rotation. systemd `LoadCredential` (`systemd:<name>-<slot>`) is a supported static alternative only; rotating it requires the operator to replace the credential file and restart the unit.
- **Docker default:** a writable named credential volume mounted at `/var/lib/comex-worker/credentials` with `credential.json` mode `0600` owned by UID/GID `10001:10001`; the image pre-creates the mountpoint with that ownership, and empty named volumes inherit it. Bind mounts must be chowned `10001:10001` by the operator. A mounted read-only secret file `/run/secrets/comex-worker-credential` via `credential_ref: file:/run/secrets/...` is a supported static alternative; rotation requires replacing the secret and recreating/restarting the container.
- **Reference scheme:** `credential:default` resolves to the platform default above; explicit `file:/...`, `dpapi:/...`, `systemd:<name>` remain supported. No API key from command line, config literal, image layer or normal process environment; test-only override requires explicit approval.
- **Fingerprint:** the worker computes `sha256:<hex>` from the stored key for `status`/`doctor`; it may compare against Worker Management detail when reachable, but the worker-computed value is authoritative for local diagnostics and the raw key is never exposed.

### 2. Rotation adoption (W-02, W-03, W-05)

- **Adoption mechanism:** hot reload at the next credentialed request. The credential provider detects a changed record (schema/version/fingerprint or file stat) and swaps the in-memory key without restarting the supervisor or worker processes. This works for the default file, DPAPI and Docker volume stores and avoids service/container restart coordination. Static read-only `systemd:`/Docker secret mounts cannot hot reload; operators replace the secret and restart the service/container as documented above.
- **Two-phase install:** after verifying the new key with a safe `count=0` poll, install the new record atomically (`active` = new key/version, `previous` = old key/version, `valid_until` = overlap expiry). The old key remains valid server-side for the bounded overlap (default 300 s, minimum grace 30 s).
- **Scrub/revert:** first successful authenticated request with the new key, or overlap expiry, scrubs `previous` in a follow-up atomic replace. If the new key receives 401/403 during the overlap and `previous` is still valid, one bounded retry with `previous` is allowed; if it succeeds, rewrite the record with the previous key active and clear `previous` (revert); otherwise fail closed, surface auth failure and stop tight retry loops. Before commit, any failure keeps the old record untouched.
- **Unregister:** server acceptance (202, or 401/403 `WORKER_NOT_ACTIVE` on retry) precedes local wipe; 5xx/network keeps the local credential.
- **Auth failure loop control:** on 401/403 (`WORKER_NOT_ACTIVE`/revoked or invalid key), stop Conductor polling and WM heartbeat, mark the credential/worker `revoked`/`DEGRADED`, surface the auth failure in `status`/`doctor` and apply bounded backoff; do not tight-loop restarts. Resume only after the credential record changes (rotation/re-enroll) or an operator restart; never auto-delete the local credential on 401/403.

### 3. Orphan-worker revocation UX (W-02)

- Exchange is one-time and never retried after an ambiguous loss. On lost exchange response the CLI exits non-zero with a safe message containing only non-secret context: `enrollment_id`, worker name, hostname and UTC timestamp; no device secret or key material. The operator checks Worker Management `/workers` (by name/hostname/time, or the enrollment/audit view), revokes/deregisters the orphan worker/credential, rejects/lets expire any pending enrollment, then runs `comex-worker register` for a fresh enrollment. `409 ENROLLMENT_CONSUMED` is reported as consumed and never retried.
- On lost rotate response the CLI never retries exchange, keeps the current credential record, exits non-zero and reports the rotation outcome as unknown together with `worker_id`/enrollment metadata and the next steps: inspect the worker's credential version/rotation state in Worker Management, wait for the rotation request/enrollment to expire or have the admin revoke the orphan new credential, then start a new rotation request and rerun `register --rotate` when the old key is still valid. If the old key was revoked, the worker stops/degraded and requires admin-assisted rotation or re-enrollment. No secret recovery path exists by design.
- `status` and `doctor` display `worker_id`, credential version, fingerprint (`sha256:...`), installed/rotated timestamps and rotation state without the raw key; Worker Management remains the authoritative registry for orphan discovery and revocation.

### 4. Multi-instance defaults (W-10)

- **Schema:** `host.instance_id` matching `^[a-z0-9][a-z0-9-]{1,31}$`; optional with default `default` for legacy single-instance configs, required and non-default for a second instance. `host.id` is one explicit shared host identity across instances and must match every instance's persisted `host.json`.
- **Names/paths:** Linux `comex-worker@<instance>.service`, `/etc/comex-worker/<instance>.yaml`, `/var/lib/comex-worker/<instance>`, journald identifier `comex-worker-<instance>`; Windows `ComExWorker-<instance>`, `C:\ProgramData\ComEx\Worker\instances\<instance>\comex-worker.yaml` with per-instance state/log dirs; Docker Compose service `comex-worker-<instance>` with its own state/credential volumes. One instance = one service/container/config; each local `workers[]` entry is enrolled separately with its own server-issued `worker_id` and API key stored under `credentials/<instance>/workers/<slot>/`, and each worker process heartbeats as its own identity.
- **Windows service mechanics:** one pywin32 service per instance, parameterized by service name, config pointer and account. Each instance uses its own dedicated least-privilege local service account (`svc-comex-<instance>`) with a loaded profile and its own ACL/DPAPI scope; sharing one account across independent identities is not the default and loses credential-isolation guarantees.
- **Control ports:** `supervisor.control_port` is explicit and unique per host-local instance (default 8765); no automatic port allocation. `service install`/`doctor` preflight scans sibling instance configs for duplicate instance IDs, state dirs, credential paths and control ports; containers may each use 8765 internally (separate network namespaces).
- **Inventory:** host-local config-directory scan (`/etc/comex-worker/*.yaml`, `instances/*/comex-worker.yaml`, Compose services) is the CLI inventory source. Worker Management is the source of truth for enrolled identity, credential lifecycle and liveness; no extra host inventory file.
- **Upgrade/rollback:** operator-driven per-instance CLI workflow: drain/stop, backup state and config, replace artifact/config, run doctor, start; rollback swaps to the previous artifact/config/state snapshot and verifies doctor. No WM-triggered upgrade in v1.
- **Host capacity:** keep per-instance config invariants; documented host CPU/memory/disk/SQL-connection budget with `doctor` advisory sum; no cross-instance semaphore or enforced host-level quota in v1. Duplicate paths/ports/instance IDs are rejected at install/preflight.

### 5. Docker runtime defaults (W-13)

- **CA trust:** mount a combined approved CA bundle read-only over `/etc/ssl/certs/ca-certificates.crt` (base roots + corporate/Zscaler root); set `SSL_CERT_FILE`, `conductor.ca_bundle` and `AWS_CA_BUNDLE` to that path. ODBC uses the OS trust path; boto3/S3 uses `AWS_CA_BUNDLE`; HTTPX uses `conductor.ca_bundle`. No entrypoint write to rootfs; CA rotation replaces the host file and restarts the container. Bundles are public certificates, never private keys.
- **Read-only rootfs:** required (`read_only: true`). Writable paths are restricted to `/tmp` tmpfs, state volume, log volume and the credential volume. Implementation validates ODBC driver 18, pyarrow and Python writes; any unavoidable writable path becomes an explicit named volume, never a writable rootfs.
- **Registry/pinning:** release images are published to GHCR (`ghcr.io/comex-dev/comex-worker`) and production Compose pins the worker image by digest. Base `python`/`uv` images are pinned by digest in the Dockerfile/CI; provenance/scan checks run in the release pipeline. An approved internal registry may mirror the same digest.
- **Secrets delivery:** default is the writable credential volume from §1. The read-only mounted-secret alternative is `/run/secrets/comex-worker-credential` via `credential_ref: file:/run/secrets/...`. Remove `COMEX_WORKER_PASSWORD` and all Basic env from target Compose/config examples; never deliver the API key in Compose env.
- **Hosting/network:** target is a corporate host with the Zscaler/proxy egress path; an approved cloud host is allowed only with equivalent egress and security sign-off. No published ports and only required outbound egress. Live Docker/Zscaler evidence remains a change-window validation item, not an implementation blocker.
- **CA env normalization:** use `SSL_CERT_FILE`, config `conductor.ca_bundle` and `AWS_CA_BUNDLE`; remove `REQUESTS_CA_BUNDLE` from examples because the HTTPX runtime does not consume it.
- **Healthcheck/restart:** keep Docker `HEALTHCHECK` and Compose `restart: unless-stopped`; no autoheal/watchdog component in v1. External monitoring/operator restarts unhealthy containers; the image healthcheck remains visibility/readiness.
- **Upgrade/rollback:** operator switches the pinned image digest, drains/stops the container, backs up state/credential volumes, starts and runs doctor; rollback restores the previous digest/volumes when state schema is compatible. Never use `docker compose down -v` for rollback.
- **Logs/metrics:** Compose uses the Docker log driver with rotation limits (`max-size: 10m`, `max-file: 5` in examples); no Prometheus sidecar/stack in v1; loopback metrics remain accessible via `docker exec`, and WM heartbeat provides platform liveness.

## Consequences

- #7 and #11-#14 have no remaining unresolved design defaults; implementation can proceed against contract 1.0.0 and fakes/local hosts. Live Windows SCM/reboot, Linux systemd/reboot, Docker/Zscaler and production rollout evidence remain change-window items for #12/#13/#14/#16/#17.
- Defaults favor atomic rotation without service restart (service-owned files, DPAPI blobs, writable Docker credential volume) while keeping static read-only systemd/Docker secrets as documented alternatives.
- Credentials are non-portable and excluded from backups; operators re-enroll after host/account loss.
- Hot reload and overlap fallback add a small credential-provider cache and 401/403 retry path; tests must cover record change detection, scrub/revert and no tight auth loops.

## Validation

- Unit/integration tests for record schema/version rejection, atomic install/replace, hot reload on record change, overlap scrub/revert, orphan recovery messages and no-secret output, instance uniqueness, port/path preflight, Docker CA env mapping and read-only-rootfs layout.
- Platform evidence: DPAPI under a real service account, Linux file permissions/rotation, Docker volume UID 10001, SCM/systemd multi-instance and Zscaler path remain `[O]` change-window evidence.
