# ComEx-Worker

Secure, outbound-only distributed execution runtime between **Conductor OSS 3.34.12**
and restricted corporate resources. The first production connector is **Microsoft SQL
Server** through ODBC Driver 18. A development-only synthetic connector supports
local tests and benchmarks.

ComEx-Worker is a long-running host supervisor plus isolated worker processes. Workers
poll Conductor over HTTPS/1.1, validate every task against a configured SQL policy,
stream data through bounded PyArrow/Parquet or CSV/JSONL writers, upload artifacts to
approved destinations, and return only a manifest to Conductor. Conductor remains the
source of truth for workflow state; the local SQLite registry is an execution,
idempotency and metrics store, never a task queue.

> **Evidence status.** Kernel behavior is locally implemented and covered by 224
> automated tests, a real supervisor/worker subprocess lifecycle test, TLS/proxy
> rejection tests, and synthetic benchmarks. Live corporate SQL Server, Zscaler,
> Conductor gateway credentials, Windows SCM and systemd host installation remain
> environment-dependent and are tracked in
> [docs/architecture/acceptance-matrix.md](docs/architecture/acceptance-matrix.md).

## What is implemented

| Area | Implementation |
|---|---|
| Conductor transport | Async HTTPX/1.1 client with Basic auth, configurable CA bundle/proxy, `count=0` auth probe, v2 update with v1 fallback, bounded retries, circuit breaker, exponential poll backoff |
| Host supervisor | Multiple worker subprocesses per host, persistent host ID, OS-level single-instance lock, crash restart with jittered exponential backoff, graceful drain, stale-heartbeat detection, local authenticated control listener |
| Worker runtime | Bounded concurrency, multiple task types per worker, graceful signals/stdin control, heartbeat metrics, durable outbox for failed result reporting, idempotent replay |
| SQL security | Registered query templates (default), approved stored procedures, optional restricted read-only SQL; T-SQL AST parsing with `sqlglot`; table/view/schema/function allowlists; single-statement enforcement; fail-closed on unsupported constructs; typed/bounded parameters; database-level read-only grants remain the final boundary |
| Large data | Streaming `fetchmany`, bounded batch sizes, keyset pagination, watermark parameters, row/byte/time limits, disk pre-checks, temporary staging cleanup, SHA-256 manifests, gzip/zstd/snappy compression, JSONL/CSV/Parquet |
| Artifact governance | Per-destination allowed resources/formats, explicit egress approval, local atomic rename and S3-approved upload, TTL expiry cleanup; large results never go into Conductor task output |
| Transformation | Streaming filter/select/rename/limit operations on local artifacts with typed filters, followed by export/re-encode |
| Observability | JSON logs with redaction and rotation, colored traceable terminal view for interactive runs, per-worker log files, journald/Docker stdout capture, Windows Event Log handler, Prometheus text metrics, latency quantiles from execution timings, optional OpenTelemetry OTLP/HTTP spans |
| CLI | `comex-worker` includes `init`, `doctor`, `version`, `config validate/show/--allow-cert`, `host status/inspect`, `worker list/start/stop/restart/drain/scale/inspect/add`, `server register/switch`, `service install/uninstall/status/start/stop/restart` (Windows/systemd Linux) and Windows-only `service preflight/upgrade/rollback`, `logs`, `metrics`, `sql --enable true|false`, `sql config`, `sql validate/probe`, `task validate`, `benchmark`, and `supervisor run/restart` (run or gracefully reload the host supervisor). Top-level `register` enrolls configured workers (and supports `--rotate`); `rotate` and `unregister` support interactive multi-select without `--worker`; `status` shows credential metadata and `list` shows local or registered workers. Top-level `start`/`stop`/`restart` are reserved and not usable. |
| Deployment | Windows PowerShell install/service scripts + pywin32 service, Linux systemd unit generation/install scripts, production Dockerfile with ODBC Driver 18, single- and multi-worker Compose examples |
| CI/CD | Linux and Windows test jobs, Ruff, mypy, schema/metadata drift checks, pip-audit, gitleaks, Docker build, Trivy scan, release artifacts and GHCR image workflow |

## Architecture at a glance

```mermaid
flowchart LR
  subgraph Corporate["Approved corporate network"]
    S[("Microsoft SQL Server<br/>read-only login")]
    W1["Worker process 1"]
    W2["Worker process 2"]
    SUP["Host supervisor<br/>lock + SQLite registry + control listener"]
    ST[("Local/S3 approved artifacts")]
    SUP -->|spawn/monitor/restart| W1
    SUP -->|spawn/monitor/restart| W2
    W1 -->|ODBC 18 / TLS| S
    W2 -->|ODBC 18 / TLS| S
    W1 -->|staged artifact| ST
    W2 -->|staged artifact| ST
  end
  subgraph Edge["Approved edge"]
    Z["Zscaler / corporate proxy"]
    GW["Worker gateway<br/>HTTPS/1.1 + Basic auth"]
    C["Conductor OSS 3.34.12"]
  end
  W1 -->|outbound HTTPS/1.1| Z
  W2 -->|outbound HTTPS/1.1| Z
  Z --> GW --> C
  ADMIN["Operator / Dagster / agents"] -->|control API with approved identity| C
```

- **No inbound connectivity** is required for workers: no public port, VPN, WebSocket or gRPC. The supervisor's management listener binds `127.0.0.1` only for the local CLI.
- **One worker process per configured worker ID**; several workers and task types can share a host, and several workers can consume the same task type.
- **Two authorization layers**: the worker's configured resource→SQL-policy binding plus database permissions. Task payload fields such as `requester` are audit labels and never grant permissions.
- **At-least-once delivery safety**: deterministic idempotency keys, atomic artifact staging/finalization, a persisted result outbox, and bounded Conductor retries.

See [architecture](docs/architecture/architecture.md), [threat model](docs/security/threat-model.md), and the [ADRs](docs/adr/).

## Quick start

Prerequisites: Python 3.12+ and (for SQL Server) Microsoft ODBC Driver 18.
Source development additionally requires `uv`.

Install the CLI from PyPI with pip or uv:

```bash
pip install comex-worker
# or
uv tool install comex-worker
```

If the machine blocks executables under user-writable paths (corporate
AppLocker/WDAC), run the same CLI through the environment's Python:

```bash
python -m comex_worker --help
```

Create a local development scaffold, then validate its configuration:

```bash
comex-worker --help
comex-worker init
comex-worker config validate
```

Validate a task request without executing it (this checks the request contract,
not a live Conductor task):

```bash
comex-worker task validate \
  --task-type comex.sql.extract \
  --input '{"request_id":"req-1","idempotency_key":"idem-1","resource_id":"demo-sales","template_id":"demo_sales_extract","destination_id":"local-artifacts","output_format":"parquet","compression":"zstd"}'
```

`init` writes a worker-free configuration to `~/.comex/config.yaml` with
Worker Management templates enabled. The generated `conductor.base_url` is
`https://worker.hecvncomex.com/api`. It also emits an explicit top-level
`worker_management` section (`base_url: https://worker.hecvncomex.com/api/worker/v1`,
`ca_bundle: null`, `allow_cert: false`, `client_cert: null`, `client_key: null`,
`proxy: null`, `trust_env: true`) that can be edited for Worker Management
TLS/proxy settings without changing Conductor's connection settings. For local
onboarding, enroll a worker,
start the supervisor, and check its status:

```bash
comex-worker register --name dev-worker-1
comex-worker supervisor run
```

In another terminal, check host and worker readiness:

```bash
comex-worker host status --check
comex-worker worker list
```

Use the [onboarding guide](docs/operations/worker-onboarding.md) for required
worker fields, production service installation, and gateway setup. Do not
assume `task validate` contacts Conductor: it validates only the request shape.

Useful development commands:

```bash
uv sync --extra dev
uv run pytest -q --timeout=120
uv run ruff check src tests scripts examples
uv run mypy
uv run python scripts/generate_schemas.py --check
uv run python scripts/validate_conductor_metadata.py
uv run comex-worker benchmark --profile all
```

## List registered Worker Management workers

`comex-worker list` shows the configured local instance. Add `--registered` to
query the Worker Management registry from the same machine, without enrolling
that machine or using its worker API key. You need a human Cloudflare Access
session for the management application and the Worker Management `worker.read`
permission. Use a worker configuration that points to the approved HTTPS
management address (`registration.management_url`).

For example, with `cloudflared` installed, sign in and capture the short-lived
application token in the current PowerShell session without printing it:

```powershell
$env:COMEX_WORKER_ACCESS_TOKEN = cloudflared access login --app https://conductor.hecvncomex.com
try {
    comex-worker list --registered
} finally {
    Remove-Item Env:COMEX_WORKER_ACCESS_TOKEN
}
```

Run additional list commands inside the same session before clearing the token.
Do not put it in a config file or on the command line. Use `--host <hostname>`
to restrict the listing to the exact registered hostname. With no host filter,
the listing includes all hostnames and lifecycle states visible to your account.
Each command returns one page (50 workers by default; `--limit` accepts 1–200).
Use `--cursor <next-cursor>` with the same filters to read the next page. Keep
paging until there is no next cursor. For scripts, put `--json` before `list`:

```powershell
comex-worker --json list --registered --limit 50
```

The JSON success envelope contains `data.items` and `data.next_cursor` (`null`
on the last page). Invalid command-line arguments return a JSON error envelope
with `error.code` set to `E_VALIDATION` and exit code 2. The message does not
include submitted argument values; use `comex-worker list --help` for usage.
A login failure needs a fresh Access token; a permission failure needs
`worker.read` from a Worker Management administrator.

## Production configuration

Step-by-step server/worker registration, connection validation and tracking are in
[docs/operations/worker-onboarding.md](docs/operations/worker-onboarding.md).

Start from:

- [config/examples/production.yaml](config/examples/production.yaml) — Linux single-worker example against the deployed worker gateway.
- [config/examples/production-multi-worker.yaml](config/examples/production-multi-worker.yaml) — two worker processes sharing one host.
- [config/examples/windows-production.yaml](config/examples/windows-production.yaml) — Windows paths, Event Log and service account.
- [config/queries/](config/queries/) — versioned query templates.
- [config/policies/mssql-readonly-grants.sql](config/policies/mssql-readonly-grants.sql) — DBA reference; never executed by the worker.

Secrets are always references (`env:`, `file:`, `systemd:`, `dpapi:`) resolved by
`SecretResolver`; they are never placed in YAML, task payloads, logs or artifacts.
`config show` prints references only. See [configuration conventions](AGENTS.md#configuration-conventions).

The Worker Management connection (managed templates and `wm:` managed secrets) has
its own optional top-level `worker_management` section: `base_url`, `ca_bundle`,
`allow_cert`, `client_cert`, `client_key`, `proxy` and `trust_env`. Explicit values
take precedence. An omitted `base_url` derives `https://<host>/api/worker/v1` from
`registration.base_url`; omitted TLS/proxy values fall back to the matching
`conductor` fields, so existing configs without the section behave unchanged.
Production enforces the canonical `https://worker.hecvncomex.com/api/worker/v1`;
development may target a local endpoint. TLS verification is always on, and the
worker credential remains `conductor.credential_ref`.

Validate before rollout:

```bash
export COMEX_WORKER_QUERIES_DIR=/etc/comex-worker/queries
comex-worker config validate --check-files
comex-worker doctor
```

Operators can create or update a SQL resource in the saved `config.yaml` and
validate the result without restarting live workers:

```bash
comex-worker sql config --resource-id sales-reporting \
  --server sql.corp.example --database Reporting \
  --authentication sql --username comex_worker_ro \
  --password-ref env:COMEX_SQL_PASSWORD
comex-worker sql --enable true --resource-id sales-reporting
comex-worker sql --enable false --resource-id sales-reporting
```

`sql config` creates a missing SQL resource, accepts secret references only,
and validates the whole configuration atomically; `sql --enable` toggles the
resource's `enabled` flag. Neither command changes running workers.

`doctor` distinguishes:

- local identity/service-account, templates, ODBC driver and storage checks;
- DNS, proxy reachability, direct TCP and TLS chain verification for Conductor;
- unauthenticated HTTP/1.1 `401` gateway challenge;
- authenticated `count=0` poll (validates credentials without claiming a task);
- SQL Server TCP reachability, TLS certificate verification, login and fixed read-only `SELECT CAST(1 AS int)` probe.

It never disables certificate verification. HTTPX CA trust and ODBC Driver 18 TLS
trust are separate stores; [runbook](docs/operations/runbook.md) covers both.

## Conductor integration facts validated against 3.34.12

Inspected source tag `conductor-oss/conductor@v3.34.12` and pinned
`conductor-python==2.1.0`:

| Fact | Implication |
|---|---|
| Worker gateway allows `GET /api/tasks/poll/batch/{taskType}`, `POST /api/tasks/update-v2`, `POST /api/tasks` | Client uses exactly these routes |
| `ExecutionService.poll` rejects poll timeout >5000 ms | Config enforces `poll_timeout_ms <= 5000` |
| Postgres `QueueDAO.pollMessages` returns immediately for `count <= 0` | `count=0` auth probe validates credentials and claims nothing; [diagnostics](src/comex_worker/observability/diagnostics.py) relies on this |
| `update-v2` returns the next polled task only when the updated task is terminal, otherwise `204` | Worker processes returned next tasks in the same execution slot |
| `TaskResult.java` requires non-empty `workflowInstanceId`, `taskId`, status and output JSON shape | Pydantic payload validated against inspected fields; dev contract test checks SDK compatibility |
| SDK 2.1.0 is synchronous and injects Basic auth via private `default_headers` | Runtime uses async HTTPX adapter; SDK stays pinned as a dev compatibility check. See [ADR-0001](docs/adr/0001-conductor-rest-transport.md) |
| No worker registration/heartbeat/progress API on the gateway | Host identity, registry, heartbeats and control are implemented locally in ComEx-Worker |

The built-in worker does **not** register task definitions on startup. Installed
plugin runners register and run their own decorated task definition through the
worker-scoped metadata route; see [Plugin runners](docs/operations/plugin-runners.md)
and the [plugin runtime API](docs/contracts/plugin-runtime-api.md).
For built-in tasks, publish [conductor/task-definitions](conductor/task-definitions/)
through an approved admin identity and add [conductor/workflows](conductor/workflows/)
the same way.

## Example task contracts

Task-type identifiers are accepted dynamically by worker configuration
(`^[a-z][a-z0-9_.]{0,63}$`); Worker Management validates enrollment, approval
and delegation against the live Conductor task-definition catalog. Scaffold and
enrollment emit only explicitly configured or installed task types. Old built-in
names remain syntactically valid but are no longer built in: add a plugin that
provides the name or rely on the retained template definitions
(`comex.sql.healthcheck`, `comex.sql.query`, `comex.worker.healthcheck`);
enrollment fails with `UNKNOWN_TASK_TYPE` when the definition is absent.

| Task | Output |
|---|---|
| `comex.sql.query` | Small bounded JSON rows (`<= inline_max_rows/bytes`, default policy 1000 / 32 KiB, serialized `outputData` <= 65536 bytes; larger results use extract/artifact) |
| `comex.sql.extract` | Artifact manifest only (artifact ID, ref, schema, row count, size, SHA-256, expiry) |
| `comex.sql.procedure` | Inline JSON or artifact manifest for an approved stored procedure |
| `comex.sql.healthcheck` | Fixed read-only connectivity result |
| `comex.data.transform` | New artifact manifest after typed filter/select/rename/limit operations |
| `comex.data.export` | New artifact manifest in the requested destination/format |
| `comex.worker.healthcheck` | Worker identity, status, task types, resources and Conductor readiness |

Task request/response JSON Schemas are generated under
[src/comex_worker/schemas/](src/comex_worker/schemas/). The full task input and output
contracts are defined in [src/comex_worker/tasks/models.py](src/comex_worker/tasks/models.py).
Conductor definitions and workflows are validated for schema drift in CI.

## Deployment

### Windows

```powershell
# Elevated PowerShell; review scripts before running in production.
.\deploy\windows\install-deps.ps1 -PythonExe 'C:\Program Files\Python312\python.exe'
# Edit C:\ProgramData\ComEx\Worker\comex-worker.yaml, env file and approved CA.
.\deploy\windows\install-service.ps1
.\deploy\windows\status-service.ps1
.\deploy\windows\verify-connectivity.ps1
```

Scripts install a dedicated-account pywin32 service, configure recovery, start/stop,
install the corporate CA into `LocalMachine\Root` after thumbprint confirmation, and
can run doctor under the actual service account via a temporary scheduled task.
Detailed steps and pending Windows validation items are in the [runbook](docs/operations/runbook.md).

### Linux (systemd)

```bash
sudo ./deploy/linux/install.sh            # installs venv, config, queries, unit and service user
sudo editor /etc/comex-worker/comex-worker.env
sudo systemctl restart comex-worker
sudo journalctl -u comex-worker -o cat
```

Or render and install the unit with `comex-worker service install --dry-run` first.
`uninstall.sh` preserves config/state unless `PURGE=1`.

### Docker

```bash
docker build -t comex-worker:local .
export COMEX_INSTANCE=sales-a
export COMEX_WORKER_IMAGE=ghcr.io/comex-dev/comex-worker@sha256:<digest>
export COMEX_WORKER_CONFIG_PATH=/etc/comex-worker/sales-a/comex-worker.yaml
export COMEX_WORKER_QUERIES_PATH=/etc/comex-worker/queries
export COMEX_WORKER_CA_BUNDLE_PATH=/etc/comex-worker/trust/ca-certificates.crt
export COMEX_SQL_PASSWORD_PATH=/run/secrets/sales-a-sql-password
docker compose -f deploy/docker/docker-compose.single-worker.yml up -d
```

One container is one supervisor instance with its own config/state/volumes;
each `workers[]` entry enrolls separately with its own identity/API key. Run
another Compose project with a distinct `COMEX_INSTANCE` for a separate state
boundary. Use the multi-worker Compose example when several local `workers[]`
entries run in one container. The image contains Microsoft ODBC Driver 18, runs as UID/GID
`10001` on a read-only root filesystem with all capabilities dropped and no
published ports, mounts the combined CA bundle over
`/etc/ssl/certs/ca-certificates.crt`, stores credentials in a writable volume
(or a mounted read-only secret), and keeps SQL secrets out of Compose env.

See [Docker notes](docs/operations/runbook.md).

## Local benchmark evidence

Run on the implementation host (`Python 3.12.14`, 8 logical CPUs, 15.8 GiB RAM,
local NVMe) with the **synthetic development connector**, not SQL Server:

| Profile | Rows | Wall time | Rows/s | Peak RSS delta | Artifact bytes |
|---|---:|---:|---:|---:|---:|
| `small-query` | 1,000 | 11.2 ms | 91,415 | +0.78 MiB | 53,784 (inline JSON) |
| `concurrent-queries` (4) | 4,000 | 36.8 ms | 109,066 | +1.02 MiB | 215,136 (inline JSON) |
| `extract-100k` JSONL/gzip | 100,000 | 1,050 ms | 95,229 | +3.50 MiB | 1,105,749 |
| `extract-1m` JSONL/gzip | 1,000,000 | 10,622 ms | 94,145 | +1.88 MiB | 10,997,509 |
| `parquet-100k` zstd | 100,000 | 512 ms | 195,280 | +8.40 MiB | 1,224,072 |
| `parquet-1m` zstd | 1,000,000 | 5,099 ms | 196,120 | +4.17 MiB | 12,541,621 |

Raw results: [benchmark-results-latest.json](docs/operations/benchmark-results-latest.json).
Memory stays nearly flat from 100k to 1M rows, confirming bounded batch streaming.
These numbers are **not** claims about SQL Server throughput; real database/network
benchmarks remain pending approved corporate access. Method and caveats are in
[docs/operations/benchmarks.md](docs/operations/benchmarks.md).

## Security and operational limits

- Retrieved data is never returned inline when large; only an approved artifact
  reference and manifest go to Conductor.
- Restricted SQL mode is off by default in production examples; templates and
  approved procedures are preferred. Even restricted mode requires database read-only
  grants as the final boundary.
- `Requester`/`requester` metadata is untrusted and never used for authorization.
- Stored procedures are approved by exact name and typed parameters; DBA must grant
  only approved read-only procedures. A malicious approved procedure with write
  permission would still execute; policy approval is part of the TCB.
- `comex.data.transform` and `comex.data.export` read artifacts from local storage
  only; global S3 read/download is not part of the initial release.
- Multiple worker processes on one host share the configured Conductor gateway
  identity (Basic-auth username). Unique worker identity is tracked in the local
  registry/logs. Use separate host configs if independent gateway identities are
  required.
- Startup-time capacity checks enforce host concurrency/SQL pool totals; runtime
  `worker scale` enforces the concurrency cap. Connection pools are per worker/resource.
- Windows service, live Zscaler, live SQL Server and deployed gateway validation
  are **pending actual corporate-environment testing**. See
  [corporate dependencies](docs/operations/corporate-dependencies.md).

Security reporting and guarantees: [SECURITY.md](SECURITY.md). Build/test rules:
[CONTRIBUTING.md](CONTRIBUTING.md). Agent instructions: [AGENTS.md](AGENTS.md).

## Repository map

```text
src/comex_worker/
  cli/            Typer CLI, output helpers, log reading
  core/           config, errors, parameters, identity, scaffold, backoff/circuit breaker
  runtime/        worker runtime and worker_process entry point
  supervisor/     supervisor, control plane, status views, launcher, instance lock
  registry/       SQLite registry/idempotency/outbox
  conductor/      async Conductor REST adapter and payload models
  connectors/     base, synthetic (dev), mssql/
  security/       SQL policy parser, templates, secrets, TLS
  processing/     streaming artifact writers/readers and schema models
  storage/        local/S3 staging, commit, cleanup
  observability/  logging, metrics, diagnostics, tracing
  services/       Windows SCM/pywin32 integration, Linux systemd helpers
  tasks/          task models, SQL engine, transform, executor, validation
  schemas/        generated JSON Schemas
config/           production examples, query templates, policy references
conductor/        task definitions and workflow examples
deploy/           Windows scripts, Linux scripts/unit example, Docker
examples/         Python, curl, PowerShell, Dagster, agent integration
docs/             architecture, ADRs, security, operations, development
scripts/          schema/metadata validation and benchmark entry points
tests/            unit, security, integration, performance, e2e
```

## License

Internal ComEx-dev software. See [LICENSE](LICENSE).
