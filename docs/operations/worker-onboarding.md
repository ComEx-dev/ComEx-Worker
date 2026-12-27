# Worker Onboarding and Tracking Guide

This guide walks an operator through installing ComEx-Worker, registering a
Conductor server and worker IDs, validating the gateway connection, starting
workers, and tracking their state.

> **Ownership boundary.** Conductor is the source of truth for workflow and task
> state. ComEx-Worker does not self-register task definitions with Conductor and
> the worker gateway has no worker-registration or heartbeat API. The
> `server register`, `server switch` and `worker register` commands manage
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
uv run comex-worker init ./local-dev

# Production: copy the example matching the host and edit it:
cp config/examples/production.yaml /etc/comex-worker/comex-worker.yaml
```

Edit at least:

- `host.environment: production`, `host.state_dir`, `host.queries_dir` and
  `host.service_account` (must match the account used by the service);
- `conductor.base_url: https://worker.hecvncomex.com/api`, `auth_mode`
  (`api_key` with `credential_ref: credential:default`, or `basic` with
  `username` and `password_ref` during the migration window), `verify: true`,
  `http2: false`, and `ca_bundle` when an approved corporate bundle is required;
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
uv run comex-worker --config ./local-dev/comex-worker.yaml config validate --check-files
uv run comex-worker --config ./local-dev/comex-worker.yaml config show
```

`config show` prints secret references only, never secret values.

## 4. Register the Conductor server

Register the worker gateway connection without changing the active server yet:

```bash
uv run comex-worker --config ./local-dev/comex-worker.yaml server register hecvn \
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
uv run comex-worker --config ./local-dev/comex-worker.yaml server switch hecvn
```

`server switch` copies the registered connection into the active `conductor:`
block and writes `active_server: hecvn`. Switching to an unregistered name fails
with `E_NOT_FOUND` (exit code 4) without changing the file.

Re-validate the configuration after switching:

```bash
uv run comex-worker --config ./local-dev/comex-worker.yaml config validate
```

## 6. Register worker IDs

For every worker id configured under `workers:` in the YAML:

```bash
uv run comex-worker --config ./local-dev/comex-worker.yaml worker register dev-worker-1
```

`worker register` records the id under the active server's `workers` list. It
requires an active registered server (otherwise exits 2) and rejects duplicate
ids (exit 5) or invalid ids (exit 2) without editing the file. Registration does
not start the worker; start it in step 8.

## 7. Validate gateway connectivity

Run diagnostics with the service environment's secrets present:

```bash
uv run comex-worker --config ./local-dev/comex-worker.yaml doctor --json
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

## 8. Start the worker

Development foreground run (local synthetic demo or a gateway you are
authorized to poll):

```bash
uv run comex-worker --config ./local-dev/comex-worker.yaml supervisor run
```

Detached local supervisor:

```bash
uv run comex-worker --config ./local-dev/comex-worker.yaml worker start
```

On a production host, start the installed service instead:

- Linux: `sudo systemctl start comex-worker`
- Windows: `.\deploy\windows\start-service.ps1`
- Docker: `docker compose -f deploy/docker/docker-compose.single-worker.yml up -d`

If the gateway is unreachable or credentials are wrong, the worker stays up in
`DEGRADED` state and retries with bounded backoff; it does not exit. Check
`doctor` and logs before scaling workers.

## 9. Track workers and task execution

### Local configuration records

```bash
uv run comex-worker --config ./local-dev/comex-worker.yaml config show
```

Inspect `active_server`, `servers.<name>.base_url`, `servers.<name>.username`,
`servers.<name>.workers` and `workers[].id` to confirm onboarding. Only secret
references appear.

### Live host and worker status

```bash
uv run comex-worker --config ./local-dev/comex-worker.yaml host status
uv run comex-worker --config ./local-dev/comex-worker.yaml host status --check
uv run comex-worker --config ./local-dev/comex-worker.yaml worker list
uv run comex-worker --config ./local-dev/comex-worker.yaml worker inspect dev-worker-1
uv run comex-worker --config ./local-dev/comex-worker.yaml host inspect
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
uv run comex-worker --config ./local-dev/comex-worker.yaml logs --lines 200
uv run comex-worker --config ./local-dev/comex-worker.yaml logs --follow --worker dev-worker-1 --level error
uv run comex-worker --config ./local-dev/comex-worker.yaml logs --request-id <request-id>
uv run comex-worker --config ./local-dev/comex-worker.yaml metrics
uv run comex-worker --config ./local-dev/comex-worker.yaml metrics --json
```

Logs are structured JSON and redacted. `logs` reads the configured rotating
files; use `journalctl -u comex-worker` or `docker logs` when logging is
stdout-only. `metrics` prints Prometheus text by default, or JSON with `--json`,
including worker counts, task rates, heartbeat age and pending updates.

### Lifecycle controls

```bash
uv run comex-worker --config ./local-dev/comex-worker.yaml worker restart dev-worker-1
uv run comex-worker --config ./local-dev/comex-worker.yaml worker drain dev-worker-1
uv run comex-worker --config ./local-dev/comex-worker.yaml worker stop dev-worker-1
uv run comex-worker --config ./local-dev/comex-worker.yaml worker scale dev-worker-1 2
```

`worker start` and `worker restart` start a detached supervisor when none is
running. `worker drain` finishes active tasks and stops the worker. `worker
scale` persists and applies a concurrency override within host capacity limits.
On service-managed hosts, prefer the OS service controls.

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
