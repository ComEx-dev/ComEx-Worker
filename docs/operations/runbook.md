# Operations Runbook

## 1. Prerequisites and approvals

Before production use, complete the approvals and values tracked in
[corporate-dependencies.md](corporate-dependencies.md):

- Approved Windows/Linux host and dedicated service account; corporate change
  and firewall/Zscaler policy for outbound HTTPS/1.1 to the Conductor worker
  gateway and TCP 1433 to SQL Server.
- Read-only SQL Server login and object/procedure grants. Use the DBA reference
  in [config/policies/mssql-readonly-grants.sql](../../config/policies/mssql-readonly-grants.sql).
- Worker gateway Basic-auth credential (`COMEX_WORKER_PASSWORD`) and SQL secret
  (`COMEX_SQL_PASSWORD` or DPAPI/file/systemd credential). Never commit them.
- Approved corporate CA bundle for HTTPS. SQL Server TLS trust is configured in
  the OS certificate store used by ODBC Driver 18 (separate from HTTPX's bundle).
- Data-governance approval for artifact destination(s), formats, TTL and
  whether remote/S3 egress is permitted.

Do not disable TLS verification, use `TrustServerCertificate=yes`, or bypass
Zscaler to make a test pass.

## 2. Configuration and secrets

Start from [config/examples/production.yaml](../../config/examples/production.yaml)
or the Windows example. Key decisions:

- `host.environment: production` requires HTTPS Conductor and rejects
  synthetic resources.
- `host.service_account` must match the service account used by systemd/SCM.
  `doctor` fails if run under a different identity.
- `host.id` can be left null; first start persists a UUID in
  `<state_dir>/host.json`. If set, it must match the persisted identity.
- Workers list task types and a policy for every resource. `allowed_templates`
  must explicitly list template IDs (or `id@version`); template `policy_id`
  must match the worker's resource→policy binding.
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
- `dpapi:/absolute/path` — Windows DPAPI machine-scope protected file.

Validate without network:

```bash
export COMEX_WORKER_QUERIES_DIR=/etc/comex-worker/queries
comex-worker --config /etc/comex-worker/comex-worker.yaml config validate --check-files
comex-worker --config /etc/comex-worker/comex-worker.yaml config show  # refs, never values
```

## 3. Conductor task registration and workflow setup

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
  `conductor.ca_bundle`/`SSL_CERT_FILE`. They are separate trust configurations.
- provide secrets through the service environment or DPAPI.file references.
  The service account needs read access to secret/DPAPI files and the state/log
  directories. Avoid machine-wide `COMEX_WORKER_PASSWORD` where a secret file or
  DPAPI reference is available.

Enrol the instance and write the DPAPI credential **as the service account** so
the blob is protected for that account/profile (the credential file lives under
`...\instances\<instance>\credentials\credential.json.dpapi`; credentials are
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
`comex-worker doctor --json`, prints its result and unregisters the task. If the
account cannot log on as a batch job, grant the approved logon right or run
doctor through the organization's approved service-account execution method.

Lifecycle scripts (all accept `-Instance`): `start-service.ps1`,
`stop-service.ps1`, `restart-service.ps1`, `status-service.ps1`,
`uninstall-service.ps1`, `upgrade-service.ps1`, `rollback-service.ps1`.
`service upgrade` drains/stops, backs up config and state (credentials
excluded; pass `--artifact-dir` to snapshot the installed artifact) and
restarts; use `--no-start` to replace the installed artifact/config between
stop/backup and start. `service rollback --backup-dir <path>` restores
config/state (and artifact when `--artifact-dir` was backed up) and restarts.
The CLI runs `doctor` after restart and exits non-zero when unhealthy; Event
Log and doctor checks cover service state,
account privilege, DPAPI protect/unprotect, ACLs, CA bundle, Event Log source
and sibling instance preflight.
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
sudo ./deploy/linux/install.sh
sudo editor /etc/comex-worker/comex-worker.env   # secrets and proxy values
sudo systemctl restart comex-worker
sudo systemctl status comex-worker
sudo -u comex-worker /opt/comex-worker/venv/bin/comex-worker \
  --config /etc/comex-worker/comex-worker.yaml doctor
sudo journalctl -u comex-worker -o cat
```

`install.sh` creates the `comex-worker` system user, venv, config/queries,
environment file template and calls `service install`. To inspect before
installing:

```bash
comex-worker --config config/examples/production.yaml service install --dry-run
```

The rendered unit uses `User=comex-worker`, `EnvironmentFile=-...`,
`Restart=on-failure`, journald stdout, `TimeoutStopSec=shutdown+15`,
`NoNewPrivileges`, `ProtectSystem=full`, `PrivateTmp`, `RestrictSUIDSGID`, and
optional `MemoryMax` from `supervisor.memory_max_mb`.
`uninstall.sh` removes the unit but keeps config/state/logs unless `PURGE=1`.
Prefer systemd `LoadCredential` + `systemd:name` refs for secrets where
possible; restricted file refs or environment are also supported.

Real systemd installation is pending target-host validation.

## 6. Docker

Single worker per container:

```bash
docker compose -f deploy/docker/docker-compose.single-worker.yml \
  --env-file .env up -d --build
```

Supervisor-managed multi-worker (uses the multi-worker example; mount your
approved config):

```bash
docker compose -f deploy/docker/docker-compose.multi-worker.yml \
  --env-file .env up -d --build
```

Mount:

- `/etc/comex-worker/comex-worker.yaml` (read-only);
- `/etc/comex-worker/queries` (read-only);
- approved CA bundle `/etc/comex-worker/trust/approved-ca-bundle.pem`;
- `/var/lib/comex-worker` and `/var/log/comex-worker` volumes for state/logs.

Set `COMEX_WORKER_PASSWORD`, `COMEX_SQL_PASSWORD`, proxy variables
(`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY`) and `HTTPS_PROXY` via approved secret
environment. The image runs as UID/GID `10001`, read-only root filesystem,
all capabilities dropped, `no-new-privileges`, with ODBC Driver 18 + tini.
Use single-worker containers when independent isolation/scaling per worker or
per-container limits are needed; use multi-worker for density and shared local
state. State volumes should be persistent and host-restricted. Healthchecks
run `host status --check`.

Docker build is covered by CI; actual Dokploy deployment and proxy path
validation remain environment tasks. On Dokploy, configure the service with a
persistent volume for `/var/lib/comex-worker`, read-only configs/secrets, and
loopback/internal network only (no public worker port).

## 7. Proxy, CA and TLS troubleshooting

Order of checks:

1. `comex-worker doctor --json` shows each check's status, evidence and owner.
2. Proxy: `HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` are honored by HTTPX; explicit
   `conductor.proxy` disables env-proxy guesswork and requires no embedded
   credentials (use env for authenticated proxy). Never put proxy credentials
   in YAML.
3. HTTPS trust: `conductor.ca_bundle` (or `SSL_CERT_FILE`) must contain the
   approved chain. `TLS`/`E_TLS` failures are nonretryable and never disabled.
   `preflight_unauthenticated` expects HTTP/1.1 `401` + `Basic realm="ComEx worker"`.
4. SQL TLS trust: install approved CA into OS store used by ODBC Driver 18
   (Windows `LocalMachine\Root`; Linux system CA store). HTTPX CA bundle does
   not configure ODBC.
5. Network: DNS/TCP checks use direct paths for SQL; Conductor check follows
   configured proxy. `NO_PROXY` must not accidentally bypass required proxy.
6. Auth: `conductor_auth` sends authenticated `count=0` poll, so failure does not
   depend on claiming a task. Verify gateway htpasswd user matches
   `conductor.username` and password ref resolves.

`SSL_CERT_FILE` and `REQUESTS_CA_BUNDLE` are not interchangeable for this
runtime: HTTPX uses the built verified SSL context (OS store +
`conductor.ca_bundle`/`SSL_CERT_FILE`); the SDK is not used at runtime.

Record the `diagnostic_ref` from failures and correlate with sanitized logs.

## 8. Daily operations

```bash
comex-worker --config /etc/comex-worker/comex-worker.yaml host status
comex-worker --config /etc/comex-worker/comex-worker.yaml host inspect
comex-worker --config /etc/comex-worker/comex-worker.yaml worker list
comex-worker --config /etc/comex-worker/comex-worker.yaml worker inspect win-sql-01
comex-worker --config /etc/comex-worker/comex-worker.yaml logs --lines 200
comex-worker --config /etc/comex-worker/comex-worker.yaml metrics
comex-worker --config /etc/comex-worker/comex-worker.yaml sql probe --resource-id sales-reporting
```

Worker lifecycle via supervisor:

```bash
comex-worker --config ... worker start [name]
comex-worker --config ... worker stop [name]
comex-worker --config ... worker restart [name]
comex-worker --config ... worker drain [name]
comex-worker --config ... worker scale win-sql-01 2
```

`worker start`/`restart` start a detached supervisor if none is running (only
if control is enabled and token/state are accessible); service-managed hosts
should use `systemctl`/`Start-Service`. `worker stop` and `drain` preserve
desired-state overrides. `scale` persists the concurrency override and restarts
the worker; capacity is checked against `max_concurrent_tasks`. Restore by
scaling back or editing config (for persistent overrides, scale).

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
- Logs are JSON on stdout/file; `comex-worker logs` merges configured main and
  per-worker rotating files (`comex-worker*.log*`). Central shipping is a
  platform logging-driver/collector decision; no hidden worker network log
  sink is enabled.
- Windows Event Log handler is enabled when `logging.event_log: true` and on
  Windows; Linux/Docker use journald/stdout.
- Optional tracing: set `tracing.enabled: true`, `endpoint` to approved
  OTLP/HTTP traces URL, `service_name`, `sample_ratio`. Ensure collector
  approval/credentials are provided by environment; do not add unapproved
  exporters.

## 10. Credential rotation, backup and recovery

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

## 11. Change and release

- Code release: run full CI, build wheel/container, validate schemas/metadata,
  update changelog/ADRs; pin container by digest for deployment.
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
- Linux: `uninstall.sh` (set `PURGE=1` only with approval).
- Docker: `docker compose -f ... down`; remove named volumes only when data
  retention/approval allows.
