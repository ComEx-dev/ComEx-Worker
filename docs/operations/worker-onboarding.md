# Worker Onboarding and Tracking Guide

This guide walks an operator through installing ComEx-Worker, registering a
Conductor server and worker IDs, validating the gateway connection, starting
workers, and tracking their state.

> **Ownership boundary.** Conductor is the source of truth for workflow and task
> state. ComEx-Worker does not self-register task definitions with Conductor and
> the worker gateway has no worker-registration or heartbeat API. The
> `server register`, `server switch` and `worker add` commands manage
> local configuration bookkeeping only. Publish task definitions and workflows
> through the approved Conductor admin endpoint
> (`https://conductor.hecvncomex.com/api`), never through the worker gateway.

## 1. Prerequisites

- Supported worker host (Windows Server or Linux) with Python 3.12+ and `uv`
  for repository installs, or the packaged install script for the host.
- Microsoft ODBC Driver 18 for SQL Server installed on every host that runs
  `mssql` resources.
- Approved corporate CA bundle for HTTPS Conductor access. SQL Server TLS trust
  is configured separately in the OS certificate store used by ODBC Driver 18.
- Worker gateway Basic-auth username and password provisioned by the gateway
  owner. Keep the password in the service environment or an approved secret
  reference (`env:`, `file:`, `systemd:`, `dpapi:`); never put it in YAML,
  command-line arguments, tickets or logs.
- Read-only SQL login and the Conductor task definitions/workflows published by
  the Conductor administrator.

## 2. Install and verify the CLI

From a checkout of ComEx-Worker:

```bash
uv sync --frozen --extra dev
uv run comex-worker version
```

Use `uv sync --frozen --extra dev` on a development or verification host. For a
production host, use the deployment path under `deploy/` or the Docker image so
the CLI is installed as `comex-worker` without dev dependencies, for example
`/opt/comex-worker/venv/bin/comex-worker` on Linux.

## 3. Prepare the configuration

Create the initial configuration:

```bash
# Development scaffold (synthetic resource, local storage):
uv run comex-worker init

# Production: copy the example matching the host and edit it:
mkdir -p ~/.comex
cp config/examples/production.yaml ~/.comex/config.yaml
```

`init` always writes `~/.comex/config.yaml`; there is no runtime config-path
override. New scaffolds set `supervisor.max_workers: 8`, a cap on `workers[]`,
not a minimum. The separate limits `max_concurrent_tasks` and
`max_sql_connections` both default to 32 in new scaffolds.

The generated file includes a top-level `worker_management` section with
explicit keys `base_url: https://worker.hecvncomex.com/api/worker/v1`,
`ca_bundle: null`, `allow_cert: false`, `client_cert: null`, `client_key: null`,
`proxy: null` and `trust_env: true`. Edit these TLS/proxy fields when Worker
Management needs its own CA bundle, client certificate/key, proxy or ambient
environment handling instead of inheriting the matching `conductor` settings;
production keeps the canonical endpoint and TLS verification stays mandatory.

For production, edit at least:

- `host.environment: production`, `host.state_dir`, `host.queries_dir` and
  `host.service_account` (must match the account used by the service);
- `conductor.base_url: https://worker.hecvncomex.com/api`, `auth_mode`
  (`api_key` with `credential_ref: credential:default`, or `basic` with
  `username` and `password_ref` during the migration window), `verify: true`,
  `http2: false`, and `ca_bundle` when an approved corporate bundle is required;
- `worker_management` for the Worker Management connection (managed templates and
  `wm:` managed secrets): `base_url`, `ca_bundle`, `allow_cert`, `client_cert`,
  `client_key`, `proxy`, `trust_env`. Explicit values override; omitted values fall
  back to `conductor` for TLS/proxy and to `registration.base_url` for the endpoint.
  Production enforces `https://worker.hecvncomex.com/api/worker/v1`;
- `resources`, `sql_policies`, `storage.destinations` and query templates;
- `workers[].id`, `task_types`, `concurrency`, `resources` and `policies`.
  Every worker id must match `[a-z0-9][a-z0-9._-]{1,31}` and be unique.

Provide secrets to the environment that runs the worker, for example:

```bash
export COMEX_WORKER_PASSWORD='<worker gateway password>'
export COMEX_SQL_PASSWORD='<read-only SQL password>'
```

On Windows set the same variables for the service account environment or use a
`dpapi:`/`file:` reference instead.

Validate before any network step:

```bash
uv run comex-worker config validate --check-files
uv run comex-worker config show
```

`config show` prints secret references only, never secret values.

### Configure SQL in the saved config

`sql config` creates or updates a `resources.<id>` SQL entry in
`~/.comex/config.yaml` and validates the whole file atomically before
replacing it. It accepts secret references only; raw passwords are rejected,
and neither command restarts or signals running workers. If the resource id is
missing, the command creates the `mssql` entry when `--server` and `--database`
are provided. If only one SQL resource exists, `--resource-id` is optional:

```bash
uv run comex-worker sql config \
  --resource-id sales-reporting \
  --server sql.corp.example --database Reporting \
  --authentication sql --username comex_worker_ro \
  --password-ref env:COMEX_SQL_PASSWORD
uv run comex-worker sql --enable true --resource-id sales-reporting
uv run comex-worker sql --enable false --resource-id sales-reporting
uv run comex-worker sql config --resource-id sales-reporting \
  --password-ref file:/etc/comex-worker/sql-password
```

The `enabled: true|false` flag is stored on the resource. Probes and doctor SQL
checks skip disabled resources immediately; a running worker rejects SQL tasks
for a disabled resource after its supervisor reloads the configuration
(`comex-worker supervisor restart` for a foreground supervisor). Enabling or
disabling alone never restarts live workers.

### Migrating configs from earlier worker versions

Older configs (including anything generated by the pre-API-key scaffold) can fail
`comex-worker register` or `config validate` with `E_CONFIG`:

- `conductor.expected_auth_realm: Extra inputs are not permitted` — this field
  was removed when the worker moved to API-key transport and `ConductorConfig`
  rejects unknown keys (`extra="forbid"`). Delete
  `conductor.expected_auth_realm` and use the current auth settings above
  (`auth_mode: api_key` with `credential_ref`, or `auth_mode: basic` with
  `username` and `password_ref` during the migration window).
- `sql_policies.<name>.inline_max_bytes: Input should be less than or equal to
  61440` — pre-migration scaffolds emitted `1048576` (1 MiB). Set every
  `sql_policies.*.inline_max_bytes` to the default `32768` (allowed range
  1024-61440); inline results above the cap are routed to extract/artifacts.

Run `config validate --check-files` after editing.

- Config path override removed: the CLI always reads `~/.comex/config.yaml`.
  Copy an existing `comex-worker.yaml` (from a directory, `/etc/comex-worker/`,
  or a service pointer) to `~/.comex/config.yaml`; there is no automatic path
  migration and old files are ignored.

## 4. Register the Conductor server

Register the worker gateway connection without changing the active server yet:

```bash
uv run comex-worker server register hecvn \
  --base-url https://worker.hecvncomex.com/api \
  --username <worker-basic-auth-username> \
  --password-ref env:COMEX_WORKER_PASSWORD
```

The command writes a `servers.hecvn` entry using the current `conductor`
settings as defaults, overrides `base_url`, `username`, `password_ref` and sets
an empty `workers` list. It never stores the password itself. Re-registering
the same server name fails with `E_CONFLICT` (exit code 5) and leaves the file
unchanged. Add `--json` for machine-readable output.

If the file already has other registered servers, they remain under `servers:`.

## 5. Activate the server

```bash
uv run comex-worker server switch hecvn
```

`server switch` copies the registered connection into the active `conductor:`
block and writes `active_server: hecvn`. Switching to an unregistered name fails
with `E_NOT_FOUND` (exit code 4) without changing the file.

Re-validate the configuration after switching:

```bash
uv run comex-worker config validate
```

## 6. Add worker IDs

There are two separate local configuration steps: define each process in
`workers[]`, then record the server's worker list. Neither step enrolls a worker
with Worker Management or starts a process.

Add a full `workers[]` entry to `config.yaml` for each worker ID using
`comex-worker worker add` (the `update worker add` spelling is also available):

```bash
uv run comex-worker worker add --id dev-worker-1 --task comex.sql.extract \
  --resource demo-sales --policy demo-sales=demo-sales --interactive
```

`--interactive` prompts for the worker fields; without it, provide the required
`--id`, `--task`, `--resource` and `--policy RESOURCE=POLICY` options. `--task`,
`--resource` and `--policy` can be repeated or comma-separated. Optional fields
include `--name`, `--task-domain`, `--concurrency`, `--poll-interval-ms` and
`--max-poll-interval-ms`. The entry is validated before the config is atomically
replaced. Ensure `supervisor.max_workers`, total concurrency and SQL connection
limits allow all entries.

Then record each configured ID under the active server's local worker list:

```bash
uv run comex-worker worker add dev-worker-1
```

This short form records only a local list entry. It requires an active
registered server and rejects duplicate or invalid IDs without editing the
file. It does not enroll with Worker Management; that happens in the next step.

### Enroll or replace workers

`comex-worker register` enrolls each configured `workers[]` entry (or one with
`--worker WORKER_ID`). In interactive mode it prompts `Your worker name:`; an
existing configured worker name or id is rejected and the prompt asks again for
a new name. The prompt and `--name` set the name reported on enrollment and the
credential route; without a name the configured worker id (`workers[].id`) is
the route, so a fresh worker name gets its own credential entry. The output
shows the enrolled worker name on its `worker:` line.

`comex-worker rotate` and `comex-worker unregister` accept `--worker
WORKER_NAME` (a worker name/route or configured worker id). When `--worker` is
omitted, the CLI lists installed workers: use Up/Down to move, Space to select
one or more workers, and Enter to confirm. `comex-worker register --rotate`
uses the same selection.

- Replace or rename an existing configured worker: run
  `comex-worker unregister --worker WORKER_NAME`, then
  `comex-worker register --worker WORKER_ID --name NEW_NAME`. `register` refuses
  with `E_CONFLICT` while that worker still has an installed credential; to keep
  the identity and rotate the key instead, use
  `comex-worker rotate --worker WORKER_NAME` (or
  `comex-worker register --rotate --worker WORKER_NAME`).
- Add a second worker: add a new `workers[]` entry with a unique `id` (for
  example with `comex-worker update worker add`), then run
  `comex-worker register --worker NEW_WORKER_ID`.

## 7. Validate gateway connectivity

Run diagnostics with the service environment's secrets present:

```bash
uv run comex-worker --json doctor
```

`doctor` checks, in order:

1. identity/service account, runtime, templates and ODBC driver;
2. storage destination readability;
3. Conductor DNS, TCP and TLS, then an unauthenticated HTTP/1.1 request that
   must return `401` with `Basic realm="ComEx worker"`;
4. an authenticated `count=0` poll (validates credentials without claiming a
   task);
5. SQL network, login, read-only probe and TLS unless `--skip-sql` is passed.

Useful variants: `doctor --skip-sql` to verify the Conductor path without SQL
credentials, and `doctor --offline` for fully local configuration checks.
`doctor` exits 1 if any check fails and prints a remediation for each failure.
Never disable TLS verification or HTTP/2 checks to make a check pass.

Expected healthy Conductor checks on the deployed gateway:

- `dns_conductor`, `tcp_conductor` and `tls_conductor` pass;
- `tls_conductor` detail shows `HTTP/1.1` and status `401` with realm
  `ComEx worker`;
- `conductor_auth` passes with `Authenticated count=0 poll accepted`.

If `tls_conductor` reports `got HTTP/HTTP/1.1 404` (or `conductor_auth` reports
`HTTP 404`), the deployed gateway/proxy is not routing
`GET /api/tasks/poll/batch/{taskType}`. Verify the route directly:

```bash
curl -i \
  "https://worker.hecvncomex.com/api/tasks/poll/batch/comex.worker.healthcheck?count=0&timeout=0"
```

The worker gateway must answer `GET /api/tasks/poll/batch/...`,
`POST /api/tasks/update-v2` and `POST /api/tasks` with `401` and
`WWW-Authenticate: Basic realm="ComEx worker"` before authentication. Escalate
a `404` on the poll route to the gateway operator; changing worker code or
configuration cannot fix a missing route.

## 8. Install and start the worker

For production, follow the platform-specific installation procedure in the
[operations runbook](runbook.md#4-windows) (Windows),
[Linux section](runbook.md#5-linux-systemd), or
[Docker section](runbook.md#6-docker). Review
`comex-worker service install --dry-run` before installing a Windows/systemd
service; the runbook describes required host-level changes. Install and configure the service after the
worker entries and credentials are ready, then start it using the platform's
service controls below. On Linux, the deployment script installs the service;
on Windows, use the documented PowerShell installer.

For local development only, start a foreground supervisor (synthetic demo or
a gateway you are authorized to poll):

```bash
uv run comex-worker supervisor run
```

Detached local supervisor:

```bash
uv run comex-worker worker start
```

On a production host, start the installed service instead:

- Linux: `sudo systemctl start comex-worker`
- Windows: `.\deploy\windows\start-service.ps1`
- Docker: `docker compose -f deploy/docker/docker-compose.single-worker.yml up -d`

If the gateway is unreachable or credentials are wrong, the worker stays up in
`DEGRADED` state and retries with bounded backoff; it does not exit. Check
`doctor` and logs before scaling workers.

## 9. Check a task request and track execution

`task validate` checks the input contract locally; it does not submit or execute
a task. For example, use the quick-start request from the README, or validate a
request file with `--file`:

```bash
uv run comex-worker task validate --task-type comex.sql.extract \
  --input '{"request_id":"req-1","idempotency_key":"idem-1","resource_id":"demo-sales","template_id":"demo_sales_extract","destination_id":"local-artifacts","output_format":"parquet","compression":"zstd"}'
```

To check live connectivity and configuration, run
`uv run comex-worker --json doctor`; to check supervisor/worker health after
startup, run `uv run comex-worker host status --check`. `doctor` returns
non-zero when a check fails, while `host status --check` exits 5 when unhealthy.

### Local configuration records

```bash
uv run comex-worker config show
```

Inspect `active_server`, `servers.<name>.base_url`, `servers.<name>.username`,
`servers.<name>.workers` and `workers[].id` to confirm onboarding. Only secret
references appear.

### Live host and worker status

```bash
uv run comex-worker host status
uv run comex-worker host status --check
uv run comex-worker worker list
uv run comex-worker worker inspect dev-worker-1
uv run comex-worker host inspect
```

- `host status` reports supervisor running state, capacity, each worker's
  status, readiness, PID, heartbeat age, active/configured concurrency, CPU and
  memory, Conductor connectivity, error/restart counts and `pending_updates`.
  `host status --check` exits 5 when unhealthy.
- `worker list` lists configured workers and readiness; `--json` suits scripts.
- `worker inspect <id>` shows one worker's pool statistics and recent
  executions (`execution_id`, `status`, `task_type`, rows, duration, error code).
- `host inspect` adds system resources, metrics snapshot, recent executions and
  redacted configuration.

### Logs and metrics

```bash
uv run comex-worker logs --lines 200
uv run comex-worker logs --follow --worker dev-worker-1 --level error
uv run comex-worker logs --request-id <request-id>
uv run comex-worker metrics
uv run comex-worker --json metrics
```

Log files and non-TTY/piped output are structured JSON and redacted; an
interactive `supervisor run` terminal shows a colored, traceable human-readable
view (`NO_COLOR=1` or `TERM=dumb` disables colors). `logs` reads the configured
rotating files; use `journalctl -u comex-worker` or `docker logs` when logging
is stdout-only. `metrics` prints Prometheus text by default, or JSON with `--json`,
including worker counts, task rates, heartbeat age and pending updates.

### Lifecycle controls

```bash
uv run comex-worker supervisor restart
uv run comex-worker worker restart dev-worker-1
uv run comex-worker worker drain dev-worker-1
uv run comex-worker worker stop dev-worker-1
uv run comex-worker worker scale dev-worker-1 2
```

`worker start` and `worker restart` start a detached supervisor when none is
running. `worker stop` and `worker drain` leave the worker stopped across
supervisor restarts. `worker scale` persists and applies a concurrency override
within host capacity limits. `supervisor restart` requests a graceful reload of
`config.yaml`, including newly added workers. [Check readiness after the
restart](runbook.md#8-daily-operations) before retrying worker commands. On
service-managed hosts, prefer the OS service controls.

### Workflow and task state

Task progress and workflow outcomes live in Conductor, not in the worker's local
registry. Use the approved Conductor admin UI/API
(`https://conductor.hecvncomex.com/api`) with an admin identity to track
workflow and task state. Locally, `host status` shows `pending_updates` (results
waiting in the outbox for Conductor), and `worker inspect` shows recent local
executions and idempotency outcomes.

A healthy onboarded worker shows: `host status` healthy, every configured
worker `ready: true` with `conductor_connected: true`, heartbeat age below
`supervisor.heartbeat_stale_seconds`, and `pending_updates: 0`.

## 10. Troubleshooting checklist

| Symptom | Check | Action |
|---|---|---|
| `tls_conductor` got `404` instead of `401` | `GET /api/tasks/poll/batch/{taskType}` through the gateway | Gateway/proxy is missing the poll route; escalate to the gateway owner. `POST /api/tasks` and `/api/tasks/update-v2` returning `401` only proves update routes exist. |
| `tls_conductor` TLS failure | CA bundle / system trust, TLS verification stayed enabled, HTTP/1.1 | Install the approved issuing chain; never disable verification. |
| `tls_conductor` category `basic_auth_challenge` | Gateway returned a Basic-auth challenge while `conductor.auth_mode` is `api_key` | Fix the gateway route to use APISIX key-auth, or set `auth_mode: basic` with `username` and `password_ref` during the migration window. |
| `conductor_auth` failed | Username and password secret present in the service environment | Verify the gateway htpasswd identity and `password_ref`; never print the password. |
| `dns_conductor`/`tcp_conductor` failed | Host DNS and outbound HTTPS/1.1 policy | Allow egress to `worker.hecvncomex.com:443`; do not bypass the approved proxy. |
| SQL check failed | ODBC Driver 18, OS trust store, read-only login, grants | Fix driver/trust/login/grants; `TrustServerCertificate` stays disabled. |
| Worker shows `DEGRADED` | `logs`, `worker inspect`, `host status` | Confirm gateway routes/credentials; worker retries automatically. |
| `host status --check` exits 5 | Supervisor not running or worker not ready | Start the supervisor/service, inspect logs and fix config. |
| Service-account check fails | `doctor` running under a different account | Run `doctor` under the configured service account. |
