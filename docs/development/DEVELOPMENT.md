# Development Guide

## Setup

```bash
uv sync --frozen --extra dev
uv run pytest -q --timeout=120
uv run ruff check src tests scripts examples
uv run ruff format --check src tests scripts examples
uv run mypy
uv run python scripts/generate_schemas.py --check
uv run python scripts/validate_conductor_metadata.py
```

Requires Python 3.12+; `uv` manages the environment. Actual SQL Server access
is not needed for tests: unit tests inject fake ODBC connections, and runtime
integration/e2e tests use the development synthetic connector and
`tests/fakes.py` in-memory Conductor gateway. `openssl` enables the real
self-signed TLS security tests (skipped when unavailable).

## Repository layout

- `src/comex_worker/`: package (see [AGENTS.md](../../AGENTS.md) module map).
- `tests/unit/`: config, policy, parsing, processing, storage, registry,
  client, connector and service unit tests.
- `tests/security/`: SQL policy/injection, redaction/secrets, TLS/proxy tests.
- `tests/integration/`: worker runtime with fake gateway, supervisor guards,
  control plane, doctor.
- `tests/e2e/`: Typer CLI tests and real supervisor + worker subprocess
  lifecycle (multiple workers, scale, crash restart, drain, shutdown).
- `tests/performance/`: bounded-memory synthetic Parquet gate.
- `config/`, `conductor/`, `deploy/`, `examples/`: deployable examples and
  generated/validated contracts.

## Common workflows

### Add/modify a task type

1. Create or extend a plugin (`comex-worker plugin init`) with a `plugin.json`
   declaring every served task type and a decorated worker using only
   `comex_worker.plugin_api`.
2. Implement deep input/output validation inside the plugin; the worker ships
   no built-in task models, handlers, poller or generated task schemas.
3. Install with `comex-worker plugin install <repo>`; install assigns the
   declared task types to the selected worker and records ownership.
4. Add/update `conductor/task-definitions/*.json` when Conductor needs
   deployment metadata, then validate metadata.
5. Add tests for plugin manifest, policy boundaries, worker assignment and
   plugin-runner dispatch.

### Change a query template or SQL policy rule

1. Update `security/sql_policy.py` / `security/templates.py`.
2. Add allowed and rejected regression cases in `tests/security/`.
3. Check policy config validation in `core/config.py`.
4. Run template/metadata/schema checks and full tests.

### Add a connector

Implement `SqlConnector` in `connectors/`, add resource config/validation and
`connectors/factory.py` wiring, use a bounded executor/queue, map all driver
errors to `ComexError`, keep probe fixed read-only. Tests use injected fake
connections. Update config schema/examples/docs.

### Debug a runtime failure

`doctor` provides safe evidence; `comex-worker logs --request-id ...` and
execution rows (`timings`, `error_code`, `diagnostic_ref`) correlate failures.
Never paste secrets, raw SQL or corporate rows into issues/logs. Use fake
server injection counters (`tests/fakes.py`) to reproduce network/auth/poll
scenarios locally.

## Testing rules

- Keep tests deterministic and offline; no corporate endpoints.
- Use `asyncio.wait_for`/`wait_until` helpers, not sleeps, for concurrency.
- Avoid new test frameworks; stdlib pytest + Typer `CliRunner` suffice.
- Security tests must assert *both* rejection and safe messages (no raw
  secrets/driver text/upstream body).
- E2E supervisor test uses real subprocesses; keep cleanup in `finally`.
- Performance gate asserts bounded RSS delta and completion, not a brittle
  throughput number.

## Manual local demo

```bash
uv run comex-worker init
export COMEX_WORKER_PASSWORD='dev-secret'
# Start a local Conductor-compatible gateway (tests/fakes.py) and point
# ~/.comex/config.yaml conductor.base_url at it, then:
uv run comex-worker supervisor run
```

In another terminal use `comex-worker host status`,
`worker list`, `logs`, `metrics`. Do not use the synthetic connector outside
development.
