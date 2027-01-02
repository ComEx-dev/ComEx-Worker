# Operations Runbook

## 1. Prerequisites and approvals

Before production use, complete the approvals and values tracked in
[corporate-dependencies.md](corporate-dependencies.md):

- Approved Windows/Linux host and dedicated service account; corporate change
  and firewall/Zscaler policy for outbound HTTPS/1.1 to the Conductor worker
  gateway and TCP 1433 to SQL Server.
- Read-only SQL Server login and object/procedure grants. Use the DBA reference
  in [config/policies/mssql-readonly-grants.sql](../../config/policies/mssql-readonly-grants.sql).
- Worker gateway API-key credential in the OS/Docker credential store
  (`credential:default` or mounted secret) and SQL secret (DPAPI/file/systemd
  reference or the platform-provided secret). Never commit them.
- Approved corporate CA bundle for HTTPS. SQL Server TLS trust is configured in
  the OS certificate store used by ODBC Driver 18 (separate from HTTPX's bundle).
- Data-governance approval for artifact destination(s), formats, TTL and
  whether remote/S3 egress is permitted.

Do not disable TLS verification or bypass Zscaler to make a test pass. SQL
`TrustServerCertificate=yes` is permitted only through the explicit per-resource
`trust_server_certificate: true` opt-in as a temporary stopgap (ADR-0012);
remove it once the DKSH-issued certificate is served.

## 2. Configuration and secrets

Start from [config/examples/production.yaml](../../config/examples/production.yaml)
or the Windows example. Key decisions:

- `host.environment: production` requires HTTPS Conductor and rejects
  synthetic resources.
- `resources.<id>.trust_server_certificate` defaults to `false`; only an explicit
  `true` on that MSSQL resource emits `TrustServerCertificate=yes` (temporary
  stopgap, ADR-0012). `doctor` reports the effective value.
- `host.service_account` must match the service account used by systemd/SCM.
  `doctor` fails if run under a different identity.
- `host.id` can be left null; first start persists a UUID in
  `<state_dir>/host.json`. If set, it must match the persisted identity.
- Workers list task types and a policy for every resource. `allowed_templates`
  must list template IDs (or `id@version`), or the single entry `*` to allow any
  template bound to the policy's resource that passes SQL validation; template
  `policy_id` must match the worker's resource→policy binding.
- SQL policy `allowed_schemas`, `allowed_tables`, `allowed_views` and
  `allowed_functions` accept whole-entry `*` to allow any non-system schema,
  any table/view in an allowed schema, or any function outside
  `HARD_DENIED_FUNCTIONS`. System catalogs stay denied and prefix globs are
  rejected; database grants remain the final boundary.
- Host capacity: `len(workers) <= max_workers`, sum of effective worker
  concurrency `<= max_concurrent_tasks`, and sum of per-worker resource pool
  maxima `<= max_sql_connections`. Startup/scale revalidates persisted
  overrides.
- `limits.idempotency_stale_seconds >= max_task_seconds + 300` is enforced;
  adjust both together.
- Destinations list explicit `allowed_resources` and `allowed_formats`; S3
  requires `allow_egress: true` and an HTTPS endpoint outside development.
- Inline SQL results are capped at 65536 bytes serialized `outputData`
  (compact UTF-8 JSON). Policy `sql_policies.*.inline_max_bytes` defaults to
  32768 and rejects values above 61440 (4096-byte envelope/column reserve);
  legacy 1 MiB policy values fail config validation. Route larger results to
  `comex.sql.extract` or an artifact destination; results are never silently
  truncated. Live platform limits remain unverified until the adapter is
  available.

Secrets are refs only:

- `env:NAME` — service environment or Docker secret env;
- `file:/absolute/path` — mode 0600/0640 approved file; trailing newline trimmed;
- `systemd:NAME` — systemd `LoadCredential` under `$CREDENTIALS_DIRECTORY`;
- `dpapi:/absolute/path` — Windows DPAPI-protected file (current resolver is user-scope for the service account; target service-account-scoped DPAPI per W-03/ADR-0009).

Validate without network:

```bash
export COMEX_WORKER_QUERIES_DIR=/etc/comex-worker/queries
comex-worker config validate --check-files
comex-worker config show  # refs, never values
```

Update or create the saved SQL resource without editing YAML by hand:

```bash
comex-worker sql config --resource-id sales-reporting \
  --server sql.corp.example --database Reporting \
  --authentication sql --username comex_worker_ro \
  --password-ref env:COMEX_SQL_PASSWORD
comex-worker sql --enable false --resource-id sales-reporting
comex-worker sql --enable true --resource-id sales-reporting
```

`sql config` accepts secret references only (`env:`, `file:`, `systemd:`,
`dpapi:`), validates the complete file before the atomic write, and creates a
missing resource when `--server` and `--database` are supplied. These commands
change `config.yaml` only; they do not restart or signal live workers. Restart
or reload the supervisor/service if the updated SQL setting must take effect.

## 3. Conductor task registration and workflow setup

For the step-by-step server/worker registration and tracking walkthrough, see
[worker-onboarding.md](worker-onboarding.md). Task definitions and workflows
still have to be published through the admin endpoint below.

The worker does not self-register. Publish checked-in JSON through the approved
admin control identity (never through the worker gateway):

```bash
CONDUCTOR_ADMIN_URL=https://conductor.hecvncomex.com/api
for f in conductor/task-definitions/*.json; do
  curl -fsS --http1.1 -u "$ADMIN_USER:$ADMIN_PASSWORD" \
    -H 'Content-Type: application/json' --data-binary @"$f" \
    "$CONDUCTOR_ADMIN_URL/metadata/taskdefs"
done
for f in conductor/workflows/*.json; do
  curl -fsS --http1.1 -u "$ADMIN_USER:$ADMIN_PASSWORD" \
    -H 'Content-Type: application/json' --data-binary @"$f" \
    "$CONDUCTOR_ADMIN_URL/metadata/workflow"
done
```

`conductor/` metadata is validated by `scripts/validate_conductor_metadata.py`.
Do not submit workflow definitions to `worker.hecvncomex.com`; that gateway only
allows poll/update routes. Trigger the incremental/parallel/ETL/Dagster workflows
through Dagster or an approved scheduler; the worker workflow examples contain
the input contracts, not a new scheduler.

## 4. Windows

Recommended installation (elevated PowerShell; review scripts first):

```powershell
.\deploy\windows\install-deps.ps1 `
  -PythonExe 'C:\Program Files\Python312\python.exe' `
  -OdbcMsiPath 'C:\Installers\msodbcsql18.msi'
```

The script:

1. verifies 64-bit Python 3.12+, installs `msodbcsql18.msi` with EULA acceptance
   when missing, and creates the venv under `C:\Program Files\ComEx\Worker\venv`;
2. installs ComEx-Worker from a wheel (`-WheelPath`) or repository;
3. copies `config\examples\windows-production.yaml` if absent and query
   templates into the per-instance directory
   `C:\ProgramData\ComEx\Worker\instances\<instance>` (default `default`).

Each Windows instance has its own directory under
`C:\ProgramData\ComEx\Worker\instances\<instance>` (default instance `default`);
its service is `ComExWorker-<instance>` and its config pointer is
`service-config.json` in that directory. Edit
`C:\ProgramData\ComEx\Worker\instances\<instance>\comex-worker.yaml`:

- set `host.instance_id`, `host.service_account` (one dedicated non-admin
  account per instance, e.g. `CORP\svc-comex-default`), resources, SQL object
  names, policy allowlists, destinations and CA path; keep per-instance
  `state_dir`, log file, credential path and `supervisor.control_port` unique;
- place query templates under the instance `queries` directory;
- install the approved corporate/SQL issuing CA:
  ```powershell
  .\deploy\windows\configure-corporate-ca.ps1 `
    -CertificatePath 'C:\Installers\corp-root.cer' `
    -Thumbprint 'ABCD...' `
    -BundleTarget 'C:\ProgramData\ComEx\Worker\instances\default\trust\approved-ca-bundle.pem'
  ```
  Verify subject/issuer/thumbprint before import; the script imports into
  `LocalMachine\Root` after thumbprint match and copies the HTTPX bundle.
  ODBC Driver 18 uses the Windows certificate store; HTTPX uses
  `conductor.ca_bundle`/`SSL_CERT_FILE`. They are separate trust configurations:
  when explicit HTTP trust (`ca_bundle`, `SSL_CERT_FILE` or `allow_cert`) is
  configured, HTTPX loads only those approved roots and ignores the Windows store.
- proxy settings: Python/HTTPX does **not** read WinHTTP/WinINET or PAC settings
  automatically. Set `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` in the service
  account environment or explicit `conductor.proxy` (never credentials in
  YAML); WinHTTP/PAC behavior applies to OS tools, not the worker. `doctor`
  reports the effective proxy source, rejects `NO_PROXY` bypassing the
  Conductor host, and never prints proxy credentials. HTTPX supports Basic
  proxy auth from percent-encoded env URLs, not NTLM/Kerberos: confirm the
  corporate proxy path with Corporate IT if a non-transparent proxy is used.
- provide secrets through the service environment or DPAPI.file references.
  The service account needs read access to secret/DPAPI files and the state/log
  directories. Avoid machine-wide `COMEX_WORKER_PASSWORD` where a secret file or
  DPAPI reference is available.

Enrol the instance and write the DPAPI credential **as the service account** so
the blob is protected for that account/profile (the credential file lives under
`%USERPROFILE%\.comex\credentials\<instance>\credential.json.dpapi`
(non-default instance; `default` has no `<instance>` folder); credentials are
excluded from backups; recovery is re-enrollment).

Install and start the SCM service (dedicated account password is prompted and
kept only in process environment `COMEX_WINDOWS_SERVICE_PASSWORD` for the
install command):

```powershell
.\deploy\windows\install-service.ps1 -Instance default
.\deploy\windows\status-service.ps1 -Instance default
.\deploy\windows\configure-service.ps1 -Instance default   # automatic start + recovery actions
```

`install-service.ps1` runs `service preflight` (dedicated account, sibling
instance uniqueness of instance id/state dir/credential path/control port),
applies and verifies restrictive ACLs, writes the per-instance pointer and
registers the Event Log source. `service install --dry-run` prints the plan
without changing the host. A second instance uses a different `host.instance_id`,
dedicated service account, state/log/credential paths and control port; removing
one instance leaves peers healthy.

Verify under the **actual service account**, not the interactive user:

```powershell
.\deploy\windows\verify-connectivity.ps1 -Instance default -Credential (Get-Credential 'CORP\svc-comex-default')
```

This registers a temporary scheduled task under that account, runs
`comex-worker --json doctor`, prints its result and unregisters the task. If the
account cannot log on as a batch job, grant the approved logon right or run
doctor through the organization's approved service-account execution method.

Lifecycle scripts (all accept `-Instance`): `start-service.ps1`,
`stop-service.ps1`, `restart-service.ps1`, `status-service.ps1`,
`uninstall-service.ps1`, `upgrade-service.ps1`, `rollback-service.ps1`.
`service upgrade` drains/stops, backs up config and state (credentials
excluded; pass `--artifact-dir` to snapshot the installed artifact) and
restarts; use `--no-start` to replace the installed artifact/config between
stop/backup and start. `service rollback --backup-dir <path>` restores
config/state (and artifact when `--artifact-dir` was backed up) and restarts,
or leaves the service stopped with `--no-start`. With `--dry-run --no-start`,
`steps` lists only what the command would do; `manual_steps` lists follow-up
work before returning the service to operation.
The CLI runs `doctor` after an automatic restart and exits non-zero when
unhealthy. Event Log and doctor checks cover service state, account privilege,
DPAPI protect/unprotect, ACLs, CA bundle, Event Log source and sibling instance
preflight.
Set `COMEX_WORKER_PASSWORD`/`COMEX_SQL_PASSWORD` for the service environment
(machine environment via approved configuration) or switch to `file:`/`dpapi:`
refs. Reboot and sign-in as the service account must show the service automatic
start and successful `doctor`.

> Windows per-instance service packaging, DPAPI/ACL/preflight/doctor checks,
> Event Log and upgrade/rollback are implemented with automated plans/fake-SCM
> tests; real Windows SCM/service-account/DPAPI/reboot/Zscaler validation
> remains pending. Do not claim it verified from Linux tests.

## 5. Linux (systemd)

```bash
sudo INSTANCE_ID=sales-a ./deploy/linux/install.sh
sudo editor /var/lib/comex-worker/sales-a/.comex/config.yaml  # host.instance_id, state_dir, control_port
sudo editor /etc/comex-worker/sales-a.env       # proxy/CA values and SQL secret only
sudo -u comex-worker-sales-a /opt/comex-worker/venv/bin/comex-worker \
  register
sudo systemctl restart comex-worker@sales-a.service
sudo systemctl status comex-worker@sales-a.service
sudo -u comex-worker-sales-a /opt/comex-worker/venv/bin/comex-worker \
  doctor
sudo journalctl -u comex-worker@sales-a.service -o cat
```

`install.sh` creates a dedicated `comex-worker-<instance>` account/group (the
legacy `comex-worker` account for `default`), the venv, per-instance paths and
environment file template, then calls `service install`. Standard paths are:

| Item | Path |
|---|---|
| unit | `/etc/systemd/system/comex-worker@<instance>.service` |
| config | `/var/lib/comex-worker/<instance>/.comex/config.yaml` (0640 root:<group>) |
| env | `/etc/comex-worker/<instance>.env` (0600 root:<group>) |
| state | `/var/lib/comex-worker/<instance>` (0700 `<account>:<group>`) |
| credential | `/var/lib/comex-worker/<instance>/.comex/credentials/credential.json` (dir 0700, file 0600) |
| logs | journald identifier `comex-worker-<instance>`; optional `/var/log/comex-worker/<instance>/comex-worker.log` |
| control/health/metrics | `127.0.0.1:<supervisor.control_port>`, explicit and unique per host instance |

Shared `/etc/comex-worker`, `queries` and `trust` directories are root-owned
0755 with query templates 0644 so every instance service account can read
them; per-instance config/env files stay restricted to the instance group.

Set `host.instance_id` in the YAML to the same value as `INSTANCE_ID`, and give
each host-local instance a unique `state_dir` and `supervisor.control_port`.
`service install` and `doctor` scan sibling `*.yaml` files in the config
directory and fail on duplicate instance id, state dir, control port or
credential path. Multiple instances coexist as separate units; installing,
stopping or uninstalling one does not overwrite or stop a peer. To inspect a
plan before installing:

```bash
comex-worker service install --dry-run
comex-worker service start --dry-run
comex-worker service stop --dry-run
comex-worker service restart --dry-run
comex-worker service status
comex-worker service uninstall --dry-run
```

The rendered unit runs as the instance's non-admin account and includes
`StateDirectory=comex-worker/<instance>` (0700), `LogsDirectory=comex-worker/<instance>`,
journald stdout/stderr with `SyslogIdentifier=comex-worker-<instance>`,
`Restart=on-failure` with `RestartSec=5` and
`StartLimitIntervalSec`/`StartLimitBurst`, `RestartPreventExitStatus=2` for
config errors, `KillSignal=SIGTERM`/`KillMode=mixed` with
`TimeoutStopSec=shutdown_timeout_seconds+15` for graceful drain, and optional
`MemoryMax` from `supervisor.memory_max_mb`. Hardening includes
`NoNewPrivileges`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`,
`PrivateDevices`, kernel/clock/hostname/namespace restrictions,
`CapabilityBoundingSet=`, `AmbientCapabilities=`, `UMask=0077` and explicit
`ReadWritePaths` for non-default state/log/artifact roots. On failure systemd
restarts at most `StartLimitBurst` times per interval; the supervisor still
backs off worker-process restarts. Enablement makes instances recover after
reboot; `systemctl stop` drains workers before exit. Health `/health` and
`/metrics` remain on the instance's loopback `control_port` (for example
`curl -fsS http://127.0.0.1:8765/health` and `comex-worker metrics`).

The worker API key is never placed in the unit, environment file, command line
or journald. Enroll into the per-instance store (`credential:default` resolves
to `/var/lib/comex-worker/<instance>/.comex/credentials/credential.json`), or use the
static systemd credential alternative:

```yaml
conductor:
  credential_ref: systemd:comex-api-key
```

The unit then emits `LoadCredential=comex-api-key:/etc/comex-worker/credentials/<instance>/comex-api-key`
(override with `service install --credential-source <absolute-path>`).
`LoadCredential` is read-only/static: replace the source file and restart the
unit to rotate; the default service-owned file supports atomic hot-reload
rotation without restart. `doctor` verifies service identity, state/config/
credential permissions, sibling-instance preflight and CA bundle trust.

Linux CA and proxy semantics: put `HTTPS_PROXY`/`NO_PROXY` (and
`HTTP_PROXY` if required) in the per-instance env file; explicit
`conductor.proxy` is also honored and must not contain credentials (use env for
proxy auth). `conductor.ca_bundle` or `SSL_CERT_FILE` provides the approved
corporate/Zscaler PEM bundle that replaces the OS trust store for HTTPX; ODBC
Driver 18/SQL Server TLS uses the OS trust store only (install the approved CA
with the OS tooling; do not set `TrustServerCertificate=yes` unless that
resource explicitly opts in with `trust_server_certificate: true` as a
temporary stopgap per ADR-0012). `doctor` surfaces
proxy, DNS, TCP, TLS, CA bundle, SQL network/TLS and clock-skew failures with
owner/remediation and never disables verification or prints secret values.

Worker Management (`worker_management.base_url`, `ca_bundle`, `allow_cert`,
`client_cert`, `client_key`, `proxy`, `trust_env`) has the same TLS/proxy
semantics for managed-template and `wm:` managed-secret requests. Explicit values
override `conductor`; omitted values fall back to the matching `conductor`
fields, and an omitted `base_url` derives the endpoint from
`registration.base_url`. Outside development `worker_management.base_url` must
equal `https://worker.hecvncomex.com/api/worker/v1`. TLS verification cannot be
disabled; the worker credential stays `conductor.credential_ref`.

`INSTANCE_ID=sales-a ./deploy/linux/uninstall.sh` removes only that instance's
unit and keeps config/state/logs unless `PURGE=1`; with peer configs present,
shared install/config/log directories remain. Real systemd installation,
reboot, journald capture and `ProtectSystem=strict` behavior with pyodbc/ODBC 18,
DNS and proxy remain pending validation on a target Linux host. The rendered
unit passes local `systemd-analyze verify`; this is syntax validation, not live
service evidence.

Live systemd 249 validation on 2026-12-26 used two isolated instances, verified
install/start/status, doctor permissions, journald, graceful drain (359 ms),
crash restart (~5.6 s), static `LoadCredential`, multi-instance coexistence and
peer-safe uninstall; test instances were cleaned up. Reboot recovery remains
open pending explicit host reboot authorization/change window.

Per-instance upgrade and rollback (operator-driven, no WM-triggered upgrade):

1. Record `comex-worker version` and stop only the target unit
   (`service stop` or `systemctl stop comex-worker@<instance>.service`) so
   workers drain; peer instances keep running.
2. Back up the instance config/env and `state_dir` (keep credentials in place
   or exclude them from ordinary backups per ADR-0010; they are non-portable
   and re-enrollment is the recovery path). Save the current wheel/venv
   artifact or image reference.
3. Install the replacement artifact with `install.sh` (it upgrades the shared
   venv without touching peer configs/units/state) or replace the configured
   artifact; run `config validate` and `doctor`, then `service start` and
   verify `service status` + journald health.
4. Rollback: stop the unit, restore the previous config/env/state snapshot and
   previous artifact, run `doctor`, start, and verify health. State schema
   downgrades are unsupported; confirm compatibility before rollback.

## 6. Docker

One container is one supervisor instance and state boundary; each `workers[]`
entry inside it enrolls separately with its own identity/API key. The image runs as UID/GID `10001:10001` on a read-only root filesystem,
drops all capabilities, enables `no-new-privileges`, uses `tini` for signal
forwarding, publishes no ports and makes only outbound connections. Docker
`HEALTHCHECK` runs `comex-worker
host status --check` and exits 5 when unhealthy; Compose uses
`restart: unless-stopped`, which restarts exited containers only. Docker does
not restart unhealthy containers; external monitoring or the operator must
alert/restart them (no autoheal/watchdog sidecar in v1).

Build locally (base images are pinned by digest in `Dockerfile`):

```bash
docker build -t comex-worker:local .
```

Production pins the GHCR image by digest, for example
`ghcr.io/comex-dev/comex-worker@sha256:<digest>`. Compose requires
`COMEX_WORKER_IMAGE`, `COMEX_INSTANCE`, `COMEX_WORKER_CONFIG_PATH`,
`COMEX_WORKER_CA_BUNDLE_PATH` and `COMEX_SQL_PASSWORD_PATH`; put those
non-secret paths/names in an env file, never secret values.

### Files and writable mounts

- `/var/lib/comex-worker/.comex/config.yaml` - config, read-only;
- `/etc/comex-worker/queries` - query templates, read-only;
- `/etc/ssl/certs/ca-certificates.crt` - combined approved CA bundle (OS roots
  plus corporate/Zscaler root), read-only, mounted over the image file;
- `/var/lib/comex-worker` - named state volume (host identity, SQLite
  registry/outbox, artifacts);
- `/var/lib/comex-worker/credentials` - named credential volume holding
  `credential.json` (mode `0600`, UID/GID `10001:10001`); the image pre-creates
  the mountpoint with that ownership so empty named volumes inherit it; bind
  mounts must be chowned to `10001:10001` by the operator;
- `/var/log/comex-worker` - named log volume for the optional rotating file
  handler;
- `/tmp` - tmpfs (`256m` single-worker, `512m` multi-worker), with
  `noexec,nosuid,nodev`.

No other rootfs path is writable. `SSL_CERT_FILE` and `AWS_CA_BUNDLE` point at
`/etc/ssl/certs/ca-certificates.crt`; the config example sets
`conductor.ca_bundle` to the same path. ODBC Driver 18 uses the OS trust path,
which the combined bundle replaces; boto3/S3 uses `AWS_CA_BUNDLE`; HTTPX uses
`conductor.ca_bundle`. CA rotation replaces the host bundle and restarts the
container. TLS verification is never disabled and `REQUESTS_CA_BUNDLE` is not
used by this runtime.

### Credentials

Default: the writable credential volume. `conductor.credential_ref:
credential:default` resolves to
`/var/lib/comex-worker/credentials/credential.json` (set by the image via
`COMEX_WORKER_CREDENTIAL_PATH`). The API key is never in the image layer,
Compose environment, logs or process arguments. The SQL secret is a Compose
secret mounted at `/run/secrets/comex-sql-password` and referenced by
`password_ref: file:/run/secrets/comex-sql-password` through
`COMEX_SQL_PASSWORD_REF`; no Basic auth or SQL password environment variables
are used by the target examples.

Static alternative for a read-only mounted worker credential: mount the record
at `/run/secrets/comex-worker-credential` (mode `0600`, owned `10001:10001`)
and set `conductor.credential_ref:
file:/run/secrets/comex-worker-credential`. Replace the secret and recreate the
container to rotate; hot reload needs the writable credential volume.

### One or more instances on one host

One instance = one Compose project/container = one config/state/volume boundary;
every `workers[]` entry has its own identity/API key. Give each instance a unique `COMEX_INSTANCE` (matching config
`host.instance_id`), config, SQL secret and CA bundle; each Compose project
creates its own container name and state/log/credential volumes. Never share a
state volume between instances. Containers may each use loopback control port
8765 internally because each has its own network namespace; no host port is
published.

```bash
export COMEX_INSTANCE=sales-a
export COMEX_WORKER_IMAGE=ghcr.io/comex-dev/comex-worker@sha256:<digest>
export COMEX_WORKER_CONFIG_PATH=/etc/comex-worker/sales-a/comex-worker.yaml
export COMEX_WORKER_QUERIES_PATH=/etc/comex-worker/queries
export COMEX_WORKER_CA_BUNDLE_PATH=/etc/comex-worker/trust/ca-certificates.crt
export COMEX_SQL_PASSWORD_PATH=/run/secrets/sales-a-sql-password
docker compose -f deploy/docker/docker-compose.single-worker.yml up -d
```

Run a second independent identity with a distinct `COMEX_INSTANCE` (for
example `sales-b`) and its own config/SQL secret paths. Use
`deploy/docker/docker-compose.multi-worker.yml` when one identity needs several
local `workers[]` task-execution entries in one container; they share that
container's single credential. Proxy settings (`HTTP_PROXY`/`HTTPS_PROXY`/
`NO_PROXY`) pass through Compose; proxy credentials belong only in those env
vars, never in YAML. Containers need outbound TCP 443 to the worker
gateway/S3 and TCP 1433 to SQL Server only.

### Logs, health and diagnostics

Compose uses the `json-file` driver with `max-size: 10m` and `max-file: 5`.
Container stdout is non-TTY, so logs are structured JSON with in-process
redaction. Inside the container:

```bash
docker compose -f deploy/docker/docker-compose.single-worker.yml logs
docker inspect --format '{{json .State.Health}}' comex-worker-sales-a
docker exec comex-worker-sales-a comex-worker --json doctor
docker exec comex-worker-sales-a comex-worker host status
docker exec comex-worker-sales-a comex-worker metrics
```

Metrics stay on the loopback control endpoint inside the container (no
Prometheus sidecar/stack in v1); the Worker Management heartbeat provides
platform liveness.

### Upgrade and rollback

1. Pin the new image digest in `COMEX_WORKER_IMAGE`, stop the instance with
   `docker compose stop` (never `docker compose down -v`), and keep the
   previous digest.
2. Back up the state and credential volumes plus config, SQL secret and CA
   bundle.
3. Start the new digest, run `comex-worker --json doctor`, and confirm
   `host status` and task execution. Roll back by restoring the previous digest
   and volume snapshot when the state schema is compatible.
4. Never delete state or credential volumes to fix an upgrade; removing them
   loses idempotency/outbox/host identity and credentials.

Docker build and read-only-rootfs smoke checks run in CI. Live Docker
Desktop/WSL/Zscaler/corporate-host validation (TLS through Zscaler, ODBC CA
trust, S3 trust, volume sizing, live drain/upgrade) remains a change-window
item, recorded open in `docs/architecture/13-docker-runtime.md`. On Dokploy,
use persistent named volumes, read-only config/secret/CA mounts and internal
networking only (no public worker port).

## 7. Proxy, CA and TLS troubleshooting

Order of checks:

1. `comex-worker --json doctor` (or `comex-worker support-bundle --output
   bundle.json`) shows each check's status, evidence, owner, cause/remediation
   and redacted `network` facts with per-stage timings. The bundle contains
   config references, platform facts and doctor output only; never credentials,
   tokens, raw logs, registry/outbox rows, SQL text/parameters or artifact data.
2. Fixed endpoints: production requires the exact canonical URLs
   (`https://worker.hecvncomex.com/api`, `.../heartbeat/v1`,
   `.../registration`, `https://conductor.hecvncomex.com/workers`), HTTPS/1.1
   only, outbound TCP 443 and redirects disabled. `verify: false`,
   `http2: true`, config proxy credentials and Zscaler bypasses are rejected.
3. Proxy: `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` are honored by HTTPX; explicit
   `conductor.proxy` overrides env for Conductor and must not embed credentials
   (use percent-encoded env for Basic proxy auth). `doctor` distinguishes DNS,
   connect timeout, read timeout, proxy auth (HTTP 407), proxy reachability and
   `NO_PROXY` bypass; HTTPX does not support NTLM/Kerberos proxy auth or
   automatically read Windows WinHTTP/WinINET/PAC settings. The service account
   environment must carry the proxy variables (or explicit `conductor.proxy`).
   On Docker, Compose passes `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` (default
   `127.0.0.1,localhost`); on Linux set them in the per-instance env file.
4. HTTPS trust: `conductor.ca_bundle` (or `SSL_CERT_FILE`) replaces the OS
   trust store for HTTPX and must contain the approved chain; with neither
   configured and `allow_cert` false, HTTPX uses the platform trust store.
   When explicit trust is configured (bundle, `SSL_CERT_FILE` or `allow_cert`),
   roots present only in the Windows store are ignored by HTTPX. On Windows
   the CA script
   verifies the thumbprint, imports to `LocalMachine\Root` and copies the PEM
   bundle for HTTPX; ODBC uses the Windows certificate store, not the HTTPX
   bundle. On Linux install the approved CA in the OS trust store for ODBC
   Driver 18 and configure `conductor.ca_bundle`/`SSL_CERT_FILE` for HTTPX.
   In Docker the combined bundle is mounted read-only over
   `/etc/ssl/certs/ca-certificates.crt` with `SSL_CERT_FILE` and
   `AWS_CA_BUNDLE` (boto3/S3); ODBC uses that OS trust path. Restart/reload the
   service after a CA change. Never generate a replacement Zscaler CA, set
   `verify=False`, or bypass Zscaler/VPN. SQL `TrustServerCertificate=yes` is
   permitted only through the explicit per-resource `trust_server_certificate:
   true` opt-in as a temporary stopgap (ADR-0012).
   Where no bundle is configured, `comex-worker config --allow-cert true`
   persists `conductor.allow_cert: true` and trusts only the embedded renewed
   Zscaler root CA, not the platform store (verification stays enabled);
   explicit `conductor.ca_bundle`/`SSL_CERT_FILE` remain preferred.
5. Zscaler root: use the renewed managed root (critical Basic Constraints).
   The legacy 2014 root fails strict OpenSSL verification with
   `CERTIFICATE_VERIFY_FAILED: Basic Constraints of CA cert not marked critical`
   (`X509_V_ERR_CA_BCONS_NOT_CRITICAL`); `doctor` classifies this as
   `legacy_zscaler_root` and instructs replacing the root from the managed
   source. Do not remove strict checks or disable verification.
6. Preflight and auth: unauthenticated `tls_conductor` expects HTTP/1.1
   without an HTTP/2 ALPN fallback, then gateway `401` without a Basic realm
   for API-key auth; a Basic-auth challenge is classified as
   `basic_auth_challenge`, never success. `conductor_auth` sends an
   authenticated `count=0&timeout=0` poll so failure never claims a task.
   Failures are classified as DNS, connect/read timeout, proxy auth, proxy,
   TLS trust, legacy Zscaler root, HTTP 401/403/429/5xx/426, redirect or
   HTTP/1.1 mismatch, with owner and remediation.
7. SQL TLS trust is separate from HTTP trust (OS store used by ODBC Driver 18;
   Windows `LocalMachine\Root`, Linux system store, Docker combined bundle).
8. Clock: `doctor` compares gateway `Date` against local UTC and warns above
   60s skew; enable NTP on worker hosts.

`SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` are not interchangeable for this
runtime: HTTPX uses the built verified SSL context (OS store +
`conductor.ca_bundle`/`SSL_CERT_FILE`); the SDK is not used at runtime.

Record the `diagnostic_ref` from failures and correlate with sanitized logs
and gateway `X-Request-Id` values. For support, attach JSON from `support-bundle`
or `comex-worker --json doctor`. Never attach credential files, env files,
registry/outbox databases, SQL parameters/rows or artifact data.

## 8. Daily operations

```bash
comex-worker host status
comex-worker host inspect
comex-worker worker list
comex-worker worker inspect win-sql-01
comex-worker logs --lines 200
comex-worker metrics
comex-worker sql probe --resource-id sales-reporting
```

Worker lifecycle via supervisor:

```bash
comex-worker worker start [name]
comex-worker worker stop [name]
comex-worker worker restart [name]
comex-worker worker drain [name]
comex-worker worker scale win-sql-01 2
```

`worker start`/`restart` start a detached supervisor if none is running (only
if control is enabled and token/state are accessible); service-managed hosts
should use `systemctl`/`Start-Service`. `worker stop` without a name stops all
workers loaded by the running supervisor, not entries added to disk since
startup. It does not stop or launch the supervisor. Workers stopped with
`worker stop` or `worker drain` stay stopped after a supervisor restart until
explicitly started. `scale` persists the concurrency override and restarts the
worker; capacity is checked against `max_concurrent_tasks`.

To load newly added `workers[]` entries under a running `supervisor run`
process (including a detached or scheduled launch):

```bash
comex-worker supervisor restart
comex-worker host status --check
```

The restart request is accepted before the workers finish draining. The
supervisor reloads `config.yaml` under the same launcher and starts workers
whose desired state is running, including new entries. Run the status check
once it is back; the control listener is briefly unavailable during the
restart. Retrying `worker start` after the reload can start a loaded worker
that was explicitly stopped. Restarting only an individual worker does not
reload the supervisor configuration.

For an OS service, use `comex-worker service restart`; for a container, use
its container manager. Restart through the launcher once after upgrading an
older running supervisor, or when changing its identity, state directory or
control listener settings.

Put the global `--json` before the command for machine-readable output (for
example, `comex-worker --json doctor`). Invalid command-line arguments in this
mode use the JSON error envelope with `E_VALIDATION` and exit code 2. Run the
command with `--help` for usage.

Exit codes: 0 success; 1 internal/query/SQL execution/storage/data-processing
failure; 2 validation/config; 3 SQL policy/authorization; 4 not found;
5 conflict/runtime/unhealthy; 6 auth/TLS; 7 network/proxy/DB connection/timeout/
resource; 8 cancelled. `host status --check` returns 5 if unhealthy. Doctor
returns 1 for any failed check.

## 9. Metrics, alerts and logs

- Scrape supervisor loopback `/metrics` (inside the host/container or via an
  approved local Prometheus sidecar). Do not expose the control port publicly.
- Suggested alerts: `comex_worker_healthy_workers == 0` (5m),
  `comex_worker_worker_active_tasks` near capacity,
  `comex_worker_heartbeat_age_seconds > heartbeat_stale_seconds`,
  `comex_worker_pending_updates > 0` for 15m,
  `comex_worker_task_failure_rate` / `retry_rate` spikes,
  stage `p95`/`p99` approaching task timeout, pool utilization near max, CPU/
  memory near limits, and local disk free below `min_free_disk_bytes`.
- Quantiles are omitted until sample minimums are met (p50≥2, p95≥20, p99≥100
  in the last hour); do not invent percentiles from tiny samples.
- Log files and non-TTY/piped stdout (journald/Docker included) are JSON; an
  interactive `supervisor run` terminal (including inherited worker output) gets
  a colored human-readable view with worker, task, correlation and active trace
  fields (`NO_COLOR=1` or `TERM=dumb` disables ANSI colors). Redaction applies to
  both renderers. `comex-worker logs` still reads the configured JSON files and
  renders its existing human or `--json` view; it merges main and per-worker
  rotating files (`comex-worker*.log*`). Central shipping is a platform
  logging-driver/collector decision; no hidden worker network log sink is enabled.
- Windows Event Log handler is enabled when `logging.event_log: true` and on
  Windows; Linux/Docker use journald/stdout.
- Optional tracing: set `tracing.enabled: true`, `endpoint` to approved
  OTLP/HTTP traces URL, `service_name`, `sample_ratio`. Ensure collector
  approval/credentials are provided by environment; do not add unapproved
  exporters.

## 10. Credential rotation, backup and recovery

#### Enrollment verification after narrower approval

`comex-worker register` exchanges the enrollment once, then verifies the new
key with a count-zero poll for the first task type of the first configured
worker. If approval omitted that task type, the gateway returns
`403 TASK_TYPE_NOT_ALLOWED`. The CLI exits with `E_AUTHORIZATION` (3) without
installing the credential or changing the config. The exchange already consumed
the enrollment, so do not reuse it.

1. Align `workers[].task_types` with the approved policy, or arrange approval
   for the task types this instance needs.
2. Ask an administrator to revoke the server-side worker in Worker Management
   using the worker ID from the error. Local `unregister` cannot revoke it
   because the new key was not installed.
3. Run `comex-worker register` for a fresh enrollment.

#### API-key rotation and unregister

- `comex-worker rotate` and `comex-worker unregister` operate on installed credential routes. Pass `--worker WORKER_NAME` (a worker name/route, or a configured `workers[].id`), or omit it to select installed workers with Up/Down, Space and Enter; the selection supports bulk rotation or unregister. `comex-worker register --rotate` uses the same selection flow. Without `--worker`, `comex-worker register` enrolls every configured worker.
- Each registration uses its own credential route: the worker name supplied by the prompt or `--name` when present, otherwise the configured worker id. An installed credential on that route blocks `comex-worker register` with `E_CONFLICT` before any enrollment request; a fresh worker name does not collide with another worker's credential. The prompt asks `Your worker name:` and rejects a name or id already configured in `workers[]`, prompting again for a new name. The post-enrollment output shows the enrolled worker name on its `worker:` line. To replace or rename a configured worker, run `comex-worker unregister --worker WORKER_NAME` then `comex-worker register --worker WORKER_ID --name NEW_NAME`; to keep the identity and rotate the key, use `comex-worker rotate --worker WORKER_NAME` (or `comex-worker register --rotate --worker WORKER_NAME`). To add another worker, run `comex-worker register --worker EXISTING_WORKER_ID --name NEW_NAME`; registration appends the `workers[]` entry when the enrolled route is new (existing workers and other config keys are preserved, and `supervisor.max_workers` / `max_sql_connections` capacity validation still applies).
- Admin opens a rotation request in Worker Management (`POST /workers/api/v1/workers/{worker_id}/rotate`), then the operator runs `comex-worker rotate --worker WORKER_NAME` on the enrolled host. The CLI authenticates with the current API key, polls the rotation enrollment, exchanges once, verifies the new key with a count=0 poll, and atomically replaces the credential record with the old key retained only for the bounded overlap window. Default writable stores hot-reload at the next credentialed request; static read-only systemd/Docker secret mounts require replacing the secret and restarting the service/container.
- No open rotation request (`409 NO_ACTIVE_ROTATION_REQUEST`) or expired request (`410 ROTATION_REQUEST_EXPIRED`): the current credential remains active. Start a new admin rotation request and rerun `comex-worker rotate`. `409 ROTATION_IN_PROGRESS` means an existing rotation enrollment is pending; wait for it to complete/expire rather than creating a duplicate replacement.
- Lost rotate or exchange response: the local credential is kept, exchange is never retried, and the new key cannot be recovered. Check Worker Management for the worker's credential version/rotation state, let the rotation request/enrollment expire or have an administrator revoke the orphan new credential, then open a new rotation request and rerun `comex-worker rotate` while the old key is valid. If the old key was already revoked, the worker degrades/stops and requires admin-assisted rotation or re-enrollment.
- Revoked/invalid key (`401`) or inactive worker (`403 WORKER_NOT_ACTIVE`): the worker keeps its local record for diagnostics, stops normal polling/heartbeat and surfaces `auth_failed`/`DEGRADED` in `status` and `doctor`; it does not tight-loop restarts. `status` and `doctor` show credential version, fingerprint and pending overlap state without the raw key.
- `comex-worker unregister` stops/drains the local supervisor first, sends the authenticated unregister request, and wipes the local credential only after server acceptance (`202`, or `401`/`403 WORKER_NOT_ACTIVE` on retry meaning access is already gone). On a lost response or `5xx`/network failure the local credential is kept: rerun `comex-worker unregister` (an already-revoked worker is recognized from the `401`/`403` retry) or inspect Worker Management. If local wipe fails after acceptance, the server revocation is authoritative; retry unregister or remove the credential file manually as the service account. Select multiple workers in the interactive checklist to unregister them in one command.
- Rotate gateway/SQL passwords in the approved secret store (env/file/DPAPI/
  systemd credential), then rolling restart workers (`worker restart` or
  service restart). Do not put credentials in task payloads; old workers fail
  closed and enter `DEGRADED` until restart with new env/file.
- Rotate the control token automatically on each supervisor start; it is mode
  0600 in state dir. No CLI config needed.
- Back up `state_dir/registry.sqlite3` (and WAL files only with SQLite backup
  API/consistent snapshot) if idempotency/audit/outbox recovery matters;
  artifacts live in their destination and expire by TTL.
- On host restart, supervisor starts desired-running workers; pending outbox
  payloads are retried via v1. Lost local state means idempotency cache is lost;
  duplicate extract may rewrite the same deterministic artifact key, and
  downstream workflows should dedupe by plan/request identity.
- Worker crash: supervisor restarts with backoff, increments `restart_count`;
  investigate logs/diagnostic refs and `worker inspect`. After repeated crashes
  monitor continues slower bounded retries up to `restart_max_seconds`; fix
  config/secret/dependency before manually restart.
- Conductor outage: worker shows `DEGRADED`, polls backoff with circuit breaker,
  does not exit. Report failures go to outbox; recover automatically. Do not
  scale/duplicate work while Conductor is unreachable.
- Disk full: maintenance cleans expired artifacts and stale staging; free space
  or increase approved disk; tasks fail closed with resource/storage errors.
- Network/proxy/TLS failure: fix proxy/DNS/CA/credential; no verification
  bypass. Run doctor.
- Version compatibility denial (`upgrade_required=true` or HTTP 426
  `WORKER_VERSION_UNSUPPORTED`): supported window is contract `1.0.0`, worker
  `>= 0.2.0`, no upper bound in v1. The worker stops claiming tasks, stays
  `DEGRADED`, keeps heartbeat running and retains results in the outbox; it
  does not restart-loop. Upgrade per Windows §4, Linux §5 or Docker §6, run
  `doctor`, then start and verify `host status`. Roll back only to a version
  inside the supported window with a compatible state schema; never delete
  state or credential volumes.

## 11. Change and release

- Code release: run full CI, build wheel/container, validate schemas/metadata,
  update changelog/ADRs; pin container by digest for deployment. Package,
  package `__version__`, `core/constants.py` `VERSION` and `pyproject.toml`
  must report the same version (`0.7.4` currently); `comex-worker version`
  prints the contract version and supported worker window.
- Conductor upgrade: re-validate routes, `count=0` semantics, poll timeout limit,
  `update-v2` behavior and task result fields; run compatibility tests and
  `doctor`.
- Config change: `config validate --check-files`, then restart affected
  workers; never edit `state_dir` files as a substitute for config.
- Capacity change: keep host invariants; scale down persisted overrides before
  lowering `max_concurrent_tasks`.

## 12. Uninstall

- Windows: `uninstall-service.ps1`; remove config/state only after backup and
  approval. Delete the dedicated service account/secret files through change
  control.
- Linux: `INSTANCE_ID=<instance> ./deploy/linux/uninstall.sh` removes only that
  unit; set `PURGE=1` only with approval and only for the intended instance.
- Docker: `docker compose -f ... down`; remove named volumes only when data
  retention/approval allows.
