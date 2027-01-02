# AGENTS.md — ComEx-Worker

This repository is a production-oriented distributed worker runtime. Read this
file before changing code. If a task needs a deeper design rationale, read the
ADRs under `docs/adr/` and the threat model under `docs/security/`.

## Agent skills

### Issue tracker

GitHub Issues for `ComEx-dev/ComEx-Worker`, managed with the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role triage vocabulary: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Layout: single-context — one `GLOSSARY.md` at the repo root, architecture decisions in `docs/adr/`. See `docs/agents/domain.md`.

## Architecture overview

```text
Conductor 3.34.12 (policy/queue/source of truth for workflow state)
        ^  HTTPS/1.1 Basic auth, outbound only
        |
Worker process(es) [lifecycle, heartbeat, maintenance; no task polling]
  plugin runners [one SDK runner per assigned plugin and worker]
    poll -> validate plugin input -> SQL policy/plan -> SQL Server (ODBC 18)
         -> stream bounded batches -> staged artifact -> approved storage
         -> report result (v2 / v1 fallback)
        |
Host supervisor [lock, subprocess lifecycle, restart backoff, drain, control]
  loopback control API + SQLite registry/idempotency/outbox/artifacts
```

Main invariants:

1. **Conductor owns workflow/task state.** The local SQLite registry is a
   metadata/idempotency/metrics store, never a queue and never a second workflow
   engine.
2. **No inbound corporate connectivity.** Workers only make outbound HTTPS/1.1
   (plus ODBC to SQL Server and approved storage). Do not introduce gRPC,
   WebSockets, a public listener or a VPN requirement.
3. **Authorization is config + database grants.** `requester` and all task
   input fields are untrusted data. Do not trust permissions in payloads.
4. **Fail closed.** Unsupported SQL, missing config, unresolved secrets,
   untrusted TLS, policy violations and invalid inputs must raise `ComexError`
   subclasses with safe messages. Never silently bypass a control.
5. **No raw large data in Conductor.** Large results go to artifacts; task
   output is a bounded manifest. Inline query limits are policy-controlled.
6. **Bounded resources.** No unbounded reads into memory; respect concurrency,
   batch, row, byte, timeout, temp disk and connection limits.
7. **At-least-once safety.** Idempotency keys, deterministic artifact IDs,
   atomic rename/finalization and the pending-update outbox protect duplicate
   delivery and report failures.

Key modules:

| Need to change... | File(s) |
|---|---|
| Config schema/validation | `src/comex_worker/core/config.py` |
| Error taxonomy/exit codes | `src/comex_worker/core/errors.py` |
| Redaction/secrets/TLS | `src/comex_worker/core/redaction.py`, `security/secrets.py`, `security/tls.py` |
| SQL parser policy | `src/comex_worker/security/sql_policy.py` |
| Query template format/rendering | `src/comex_worker/security/templates.py` |
| Shared task request models | `src/comex_worker/tasks/models.py` |
| SQL planning/execution | `src/comex_worker/tasks/sql_engine.py` |
| Plugin API/runtime | `src/comex_worker/plugin_api.py`, `plugins/runtime.py` |
| Plugin install/runner | `src/comex_worker/plugins/install.py`, `plugins/runner.py` |
| Connector API/MSSQL | `src/comex_worker/connectors/` |
| Streaming writers/readers | `src/comex_worker/processing/artifacts.py` |
| Local/S3 storage | `src/comex_worker/storage/manager.py` |
| Worker runtime | `src/comex_worker/runtime/worker.py` |
| Supervisor | `src/comex_worker/supervisor/supervisor.py` |
| Conductor transport | `src/comex_worker/conductor/client.py` |
| CLI | `src/comex_worker/cli/app.py` |
| Diagnostics/doctor | `src/comex_worker/observability/diagnostics.py` |
| Metrics/tracing/logging | `src/comex_worker/observability/` |
| Windows/Linux services | `src/comex_worker/services/` |

## Repository conventions

- Python 3.12+, `src/` layout, `uv` lockfile. Use `from __future__ import annotations`.
- Type-annotate all production functions; `mypy` must pass with `disallow_untyped_defs`.
- Ruff (line length 100, selected security/async rules) must pass; run `ruff format`.
- Use Pydantic v2 models for config, shared service request models and
  manifests; use `ConfigDict(extra="forbid")` for untrusted config and shared
  service input. Each plugin owns validation of its task input.
- Raise `ComexError` subclasses with safe messages. Do not embed raw driver
  output, SQL text, connection strings, payloads or secrets in exceptions/logs.
- Use `structlog` context fields; never add raw payload/SQL/secret values.
- The CLI must run both as `comex-worker` and `python -m comex_worker`;
  install docs must cover hosts that block console-script `.exe` launchers.
- Package installs must work on every supported Python: dependency bounds must
  resolve to prebuilt wheels (no source builds needing system build tools).
- No new infrastructure components unless an ADR demonstrates the need.
- No comments explaining confusing code; rename/clarify instead. Comments may
  explain *why* a security/resource boundary exists.

## Development commands

```bash
uv sync --frozen --extra dev
uv run ruff check src tests scripts examples
uv run ruff format --check src tests scripts examples
uv run mypy
uv run python scripts/generate_schemas.py --check
uv run python scripts/validate_conductor_metadata.py
uv run pytest -q --timeout=120
uv run comex-worker --help
uv run comex-worker benchmark --profile all
```

Generate the configuration schema after editing config models:
`uv run python scripts/generate_schemas.py`.

The test suite must remain offline-friendly. Use `tests/fakes.py` fake
Conductor, synthetic connector, fake ODBC objects, and local ephemeral servers.
Never run destructive tests against production systems.

## Testing requirements

- Any behavior change: unit/integration test. Any security boundary change:
  `tests/security/` regression test.
- SQL policy changes: add allowed and rejected cases (injection, DML/DDL,
  cross-database, system catalog, functions, multiple statements).
- Artifact changes: round-trip all formats, null/Decimal/datetime/binary, row
  and byte limits, cleanup on failure.
- Runtime changes: duplicate delivery, retryable vs terminal errors, drain
  timeout/cancellation, pending update delivery, degraded/recovery.
- Supervisor changes: lock, startup/shutdown, crash restart, scale limits.
  `tests/e2e/test_supervisor_e2e.py` is the local process lifecycle gate.
- CLI changes: test JSON envelope, human output where material, exit codes,
  and secret redaction.
- Performance changes: run `parquet-100k` test and record 1m benchmark evidence
  if behavior/material memory changes.

## Security boundaries

- **Transport**: HTTPS/1.1 only for Conductor; TLS verification always on.
  `verify: true`, `http2: false` are enforced by types/validators. `ca_bundle`
  (or `SSL_CERT_FILE`) replaces the platform trust store for HTTPX when
  configured; `allow_cert` trusts only the embedded renewed root when no bundle
  is set. Without explicit trust, HTTPX uses the platform trust store; ODBC
  uses the OS trust store separately. Never set `TrustServerCertificate=yes`
  in HTTP/Conductor TLS. SQL `TrustServerCertificate=yes` is permitted only
  through the explicit per-resource `trust_server_certificate: true` opt-in
  (off by default, never auto-enabled, scoped to the MSSQL connector; ADR-0012).
- **Secrets**: only `env:`, `file:`, `systemd:`, `dpapi:` references in config.
  Resolve at runtime; never log values. `file:` paths must be absolute. Prefer
  DPAPI or file ACLs for Windows service secrets; systemd credentials/file for
  Linux; mounted file/credential volume for Docker (never API-key/SQL env).
- **Task input**: plugins own deep validation of their task input and reject
  unknown fields. `task validate` checks JSON-object shape and installed
  plugin ownership/worker assignment; shared services validate typed inputs
  with Pydantic before use. `requester`, `correlation_id` and templates are
  untrusted labels/identifiers. Do not use them for authorization.
- **SQL**: templates are registered/versioned and policy-checked; procedures
  must be explicitly named in the policy; restricted SQL only when
  `allow_restricted_sql: true`; database grants are the final boundary.
- **Artifacts**: destination allowlists (`allowed_resources`,
  `allowed_formats`, `allow_egress`) are mandatory. Local staging stays inside
  the configured root; object keys are validated against traversal. Never
  upload to an unapproved destination because a task asks for it.
- **Local state**: state dir mode `0700` (POSIX), registry/token files `0600`;
  control listener binds `127.0.0.1` and requires a per-start token except
  `/health` and Prometheus `/metrics`. Keep OS ACLs restrictive on Windows.
- **Logs**: structured JSON, redaction processor, no raw task payloads/SQL
  params/credentials. Diagnostic references point to safe logs.

## Task registration conventions

Task types are delivered by installed plugins; the worker has no built-in task
registry, executor, poller or generated task schemas. To add a task type:

1. Create or extend a plugin declaring the task type in `plugin.json`
   (`comex-worker plugin init <repo> --task-type <name>`).
2. Implement the decorated worker using only `comex_worker.plugin_api` and the
   documented plugin runtime services (connectors, SQL policy, artifacts,
   storage, secrets, redaction, result reporting).
3. Install the plugin with `comex-worker plugin install <repo>`; install assigns
   its declared types to the selected worker and registers task definitions.
4. Keep a Conductor task definition under `conductor/task-definitions/` only as
   deployment metadata when the workflow needs one; the format is unchanged.
5. Validate metadata with `scripts/validate_conductor_metadata.py`.
6. Add tests for plugin validation, installation, policy boundaries and dispatch.

Worker configuration may leave `workers[].task_types` empty until a plugin adds
a type; every configured type must be served by exactly one installed plugin.

Do not invent Conductor registration, heartbeat or task-progress APIs. The
worker only uses validated gateway routes (`poll/batch`, `update-v2`, `/tasks`).

## Connector implementation instructions

- Implement `SqlConnector` in `connectors/base.py`:
  `stream(sql, params, batch_rows, timeout_seconds, timings)` yields
  `QueryBatch(columns, rows)` (first batch always carries columns), `probe()`
  runs a fixed read-only connectivity check, `pool_stats()` returns bounded
  metrics, `aclose()` releases resources.
- Blocking DB work must run in a bounded thread pool/executor, not the event
  loop. Stream with backpressure (bounded queue) and cancel/close on task
  cancellation. Map all driver errors through `ComexError`; never expose raw
  driver text.
- Add resource config fields/validation and `connectors/factory.py` wiring.
  Add policy syntax support if needed; otherwise reuse the SQL engine.
- Tests use injected fake connections; production MSSQL uses pyodbc/ODBC
  Driver 18 with `Encrypt=yes` and `TrustServerCertificate=no` unless the
  resource explicitly opts in with `trust_server_certificate: true` (temporary
  stopgap, ADR-0012).
- Synthetic connector is allowed only when `host.environment == development`
  and is never a production connector.

## Configuration conventions

- Config is `schema_version: 1` YAML; `${ENV:-default}` expansion is supported
  for non-secret values. Prefer absolute paths in production.
- Secrets are refs only; never interpolate secret values into YAML.
- Workers bind each resource to exactly one policy (`policies` mapping equals
  `resources`); policies own allowed schemas/tables/views/templates/procedures/
  functions and limits. Runtime enforces the worker binding and template's
  `policy_id`.
- Host-wide capacity invariants: `len(workers) <= max_workers`,
  `sum(worker.concurrency) <= max_concurrent_tasks`, and
  `sum(per-worker resource pool max_connections) <= max_sql_connections`.
- Worker `task_types` may be empty; every configured task type must be served
  by exactly one installed plugin. Production rejects synthetic resources and
  requires HTTPS Conductor.
- Storage destinations require explicit `allowed_resources`; S3 requires
  `allow_egress: true`. Local destinations cannot allow egress.
- Query templates: one YAML per file under `queries_dir`; `id@version`;
  `parameters` match all `:name` placeholders exactly; optional pagination
  parameter (`after_key`) and limit parameter must be optional with default
  null; watermark parameters must be declared and used. Templates must be
  listed in `allowed_templates` (`id` or `id@version`).
- Do not commit real credentials, corporate certificates, production
  connection strings or extracted corporate data. Root `.env.example` uses
  placeholders only.

## Deployment instructions

- **Windows**: `deploy/windows/install-deps.ps1`, configure the config/CA/env,
  `install-service.ps1` (uses dedicated account password from hidden
  credential/env only), then `verify-connectivity.ps1 -Credential` to validate
  under the actual service account. See `docs/operations/runbook.md#4-windows`.
- **Linux**: `deploy/linux/install.sh` creates the `comex-worker` service user,
  venv, directories, config/queries, env file and systemd unit.
  `uninstall.sh` keeps data unless `PURGE=1`. Prefer
  `comex-worker service install --dry-run` to review unit content.
- **Docker**: build `Dockerfile` (digest-pinned bases); one Compose project per
  enrolled identity with `COMEX_INSTANCE`, read-only config/queries/combined CA
  bundle over `/etc/ssl/certs/ca-certificates.crt`, state/log/credential
  volumes and file-delivered SQL secret; read-only rootfs, UID 10001, no
  published ports; no API-key/SQL env. Use single-worker Compose for isolation
  or multi-worker Compose for one identity with several local workers.
- Service install/uninstall changes require explicit engineering approval and
  target-host verification; never disable TLS/proxy controls to make a
  deployment pass.

## Definition of done

- Code + tests for changed behavior; full local test/lint/mypy/schema/metadata
  gates pass.
- Security controls preserved/strengthened; no secrets in git/logs/output.
- Config examples and Conductor metadata updated/validated.
- Docs/ADRs/changelog updated; environment-dependent criteria marked pending,
  not claimed as verified.
- No new infrastructure or distributed component without a documented reason.
