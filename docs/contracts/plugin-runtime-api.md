# Plugin runtime API agreement

This is the supported interface between an installed ComEx-Worker plugin and the
worker process that runs it. A plugin is operator-installed code; the manifest
declares `id`, `repo`, `task_types`, `entry_point`, `version`,
`dependencies` and optional `required_env` and
`task_schemas` (see `docs/plugins/plugin-lifecycle.md` in Worker Management for
the full schema). `task_schemas` maps every declared task type to its
`input_keys` and `output_keys` lists, either as a JSON object or a YAML string;
when present, the worker uses it as the SDK `TaskDef` template for
`register_task_def` and does not overwrite an existing Conductor definition.
Dependencies are declarative for author-side `uv sync`; worker install does not
install them into the worker environment.

`task_types` is a non-empty, unique list of syntactically valid task type names
owned by the plugin. Ownership is exclusive per host: installing a plugin whose
`task_types` overlap another installed plugin's declared types fails closed.

## Import and dependency policy

- A plugin may import only:
  - the documented runtime API: `comex_worker.plugin_api`;
  - Python packages already present in the worker environment (stdlib and the
    worker's installed runtime dependencies, including `conductor-python==2.1.0`).
- A plugin must not import private worker internals (`comex_worker.*` outside
  `comex_worker.plugin_api`), read worker state files, or rely on internal helper
  modules. Such imports are not a compatibility contract and will be rejected in
  review.
- No new dependency may be bundled for a plugin. A task type that needs a package
  not in the worker environment cannot be migrated until the worker runtime adds
  that package through a normal worker release.
- The entry point declares
  `@worker_task(task_definition_name=..., register_task_def=True)` for every
  declared task type; a missing decorated task function fails verification.

## Task invocation and result reporting

A plugin task is a decorated function invoked by the worker's SDK runner. Its
parameters are the task input fields; the runtime binds context for the call.
`runtime = get_runtime()` is valid only inside the invocation.

```python
from comex_worker.plugin_api import get_runtime

def my_task(request_id: str) -> dict:
    runtime = get_runtime()
    return runtime.result.report({"request_id": request_id, "ok": True})
```

`runtime.context` is a `TaskContext` with: `plugin_id`, `worker_id` (local
worker slot), `worker_instance_id` (enrolled canonical worker UUID),
`task_definition_name`, `task_id`, `workflow_id`, `idempotency_key`, and
`correlation_id` (optional). `idempotency_key` falls back to `request_id` or the
task ID when absent.

`runtime.result.report(output)` accepts a JSON-serializable object, validates
that it can be encoded with `allow_nan=False`, redacts registered secret values
and credential patterns, and returns the safe object to return from the task
function. The SDK sends that object as the Conductor task result. Plugins may
return the object directly, but `report()` is the documented safe path.

Errors: raise `PluginError(code, message, retryable=False)` for expected
failures. `message` must be safe for logs and task output and must never contain
a secret value. Runtime service failures surface as `PluginError` with the
worker error code (for example `E_AUTHORIZATION`, `E_STORAGE`, `E_NOT_FOUND`)
and a safe message. Any other exception fails the task as the SDK reports it;
the worker's structured logging redacts registered secrets and credential
patterns from stdlib and structlog records.

## Services

All services are attributes of the object returned by `get_runtime()`.

### Secrets — `runtime.secrets`

`resolve(ref: str, *, label: str = "secret") -> str`

Resolve the secret when the task runs; the manifest carries no secret values
and no secret references. `plugin.json` can only declare `required_env`:
environment variable names that must be set when the plugin is installed and
when the plugin runner starts. Every other reference lives in plugin code or
is mapped from a fixed allowlist before use; never build a reference directly
from untrusted task input.

Reference schemes:

| Reference | Resolves from |
|---|---|
| `env:NAME` | The worker process environment. |
| `file:/absolute/path` | An absolute file; UTF-8, trailing CR/LF stripped. |
| `systemd:NAME` | `$CREDENTIALS_DIRECTORY/NAME`; the variable must be set. |
| `dpapi:/absolute/path` | A Windows DPAPI machine-scope blob; Windows only. |
| `wm:NAME` | A Worker Management managed secret assigned to this worker; `NAME` matches `^[a-z][a-z0-9_-]{0,63}$`. |

`wm:` requires worker management to be enabled for the worker slot; the plugin
runner enables it. The worker fetches the secret with its worker credential,
reuses it for `host.managed_secret_cache_seconds` (default 60), and keeps a
protected last-known-good cache for temporary fetch failures. The secret must
exist and be assigned to the worker in Worker Management.

```python
runtime = get_runtime()
token = runtime.secrets.resolve("env:REPORTS_API_TOKEN", label="reports api token")
```

`resolve` is synchronous. Keep the returned value in a local variable for the
operation that needs it. The value is registered with the worker redactor, but
that is a safety net: do not log it, return it through `runtime.result.report`
or task output, put it in task input, or persist it. A missing, invalid,
unreadable, unsupported, unassigned or unavailable reference raises
`PluginError` with code `E_CONFIG` and a safe message; the secret value is
never copied into the error. `label` is the safe name included in that message.

### Templates — `runtime.sql`

There is no `runtime.templates` service. A plugin cannot list, fetch or render
a template definition directly; it passes a template id to `runtime.sql` and
the worker resolves, validates and renders the SQL.

```python
runtime = get_runtime()
result = await runtime.sql.query(
    resource_id,
    template_id="sales_daily",
    template_version=2,
    parameters={"region": "north"},
)
```

- `runtime.sql.query` returns inline rows; `runtime.sql.extract` writes the
  rendered template result to an artifact destination. Both accept
  `resource_id`, `template_id`, optional `template_version` (latest when
  omitted), `parameters`, and exactly one of `template_id` or `sql`.
- The worker resolves the template for the resource's SQL policy, checks that
  the policy lists it in `allowed_templates` (or the policy entry is `*` and the
  template's resource/policy match), validates `parameters` against
  the template's declared parameters, and renders the SQL with bound values.
  The plugin never renders SQL or reads template files. Unknown parameters,
  missing required parameters, or caller-supplied worker-managed pagination
  parameters raise `PluginError` with code `E_VALIDATION`; an unknown template
  raises `E_NOT_FOUND`; a template not allowed by the policy raises
  `E_SQL_POLICY`.
- `runtime.sql.extract` also accepts a template `watermark` (`since`/`until`)
  when the template declares watermark parameters; `runtime.sql.query` has no
  `watermark` argument.
- The plugin runtime loads templates from `host.queries_dir` (set to
  `<config directory>/queries` when omitted). `host.template_source:
  worker_management` is not wired into the plugin runtime in this revision;
  place templates in the worker's query directory.

### Worker health — `runtime.health`

`facts() -> dict` returns bounded, secret-free facts about the worker slot
running the task: `worker_id` (configured slot), `host_id` (persisted host
identity, else configured id), `version` (worker version), `status` (`BUSY`
while a plugin task is executing), `task_types` (configured task types),
`concurrency`, `resources` (configured resource ids) and `conductor_connected`
(`true`, because the task was polled from Conductor). The service exposes only
configured identity/resource/capacity values and worker version; it never
returns secrets, connection details, file paths or raw payloads.

### Connectors — `runtime.connectors`

`await open(resource_id: str) -> ConnectorHandle`

- `resource_id` must be a resource configured on the current worker slot.
- Handle methods:
  - `await probe() -> float` — read-only connectivity latency in ms.
  - `async for batch in stream(sql, params=(), batch_rows=1000, timeout_seconds=120)`
    — yields `PluginBatch(columns: list[dict], rows: list[list])`; `columns` use
    the worker schema (`name`, `type`, `nullable`, `precision`, `scale`).
  - `await execute(sql, params=(), timeout_seconds=120) -> int` — returns affected
    rows for mutation-capable connectors; raises `PluginError(SQL_EXECUTION_ERROR)`
    on the current read-only connectors.
  - `await close()` — releases the connector.
- `batch_rows` and `timeout_seconds` are bounded by worker limits
  (`limits.max_batch_rows`, `limits.max_task_seconds`); callers cannot raise them
  above worker limits.
- Error behavior: connector/authorization failures raise `PluginError`; driver
  details are not exposed.
- A raw connector handle is not policy-aware: use `runtime.sql.query` for
  read-only task queries that must pass the worker's SQL policy, template
  validation, limits and inline result rules.

### Read SQL — `runtime.sql`

`await query(resource_id, *, template_id=None, template_version=None,
parameters=None, sql=None, limits=None) -> dict`

- Runs a bounded read-only query through the worker's SQL planner: exactly one of
  `template_id` (registered template, optional numeric `template_version`) or
  `sql` (restricted read-only SQL when the worker's policy allows
  `allow_restricted_sql`) must be supplied.
- `resource_id` must be enabled and authorized for the current worker slot and
  bound to that resource's SQL policy. `parameters` is the template parameter
  object; `limits` is an optional object with the same bounded fields as the
  task contract (`max_rows`, `max_bytes`, `timeout_seconds`, `batch_rows`).
- Template access requires the template to match the worker's resource/policy
  and be listed in the policy's `allowed_templates` (or `*`); template parameters are
  validated and rendered by the worker, and worker-managed pagination parameters
  cannot be set by the caller.
- Restricted SQL is parsed and checked against the policy's allowed schemas,
  tables, views and functions. Injection, multiple statements, DML/DDL,
  cross-database/linked-server references, system catalogs and disallowed
  functions fail closed with `PluginError(E_SQL_POLICY)`.
- Effective limits are the minimum of the worker limits, SQL policy (inline
  limits), template limits and caller limits. Inline row/byte overruns fail with
  `PluginError(E_RESOURCE_LIMIT)`; query timeouts fail with
  `PluginError(E_QUERY_TIMEOUT)`.
- Returns `resource_id`, `mode` (`template` or `restricted`), `template_id`,
  `template_version`, `columns` (worker column schema dicts), `rows`
  (JSON-safe cell lists), `row_count` and inclusive query `duration_ms`. Error
  codes follow the worker vocabulary (`E_VALIDATION`, `E_AUTHORIZATION`,
  `E_NOT_FOUND`, `E_SQL_POLICY`, `E_RESOURCE_LIMIT`, `E_QUERY_TIMEOUT`,
  `E_DB_CONNECTION`, `E_SQL_EXECUTION`) or `INVALID_INPUT` for malformed
  request arguments.

`await extract(*, task_type, idempotency_key, request_id, resource_id,
destination_id, template_id=None, template_version=None, parameters=None,
sql=None, output_format="parquet", compression="none", expires_in_seconds=None,
watermark=None, limits=None) -> dict`

- Streams a bounded template or restricted-SQL result into an approved artifact
  destination through the worker's artifact writer. `task_type` and
  `idempotency_key` determine the deterministic artifact ID (`artifact_id_for`);
  use the owning task type (for example `comex.sql.extract`) and the current
  `runtime.context.idempotency_key`.
- The destination must list the queried resource in `allowed_resources` (or `*`,
  which matches any configured resource) and the requested `output_format` in
  `allowed_formats`; format/compression
  combinations are validated. `watermark` is a template watermark range
  (`since`/`until`) and the manifest watermark records its observed
  `max_value`. Limits use the non-inline policy limits and template limits.
- Returns the stored artifact manifest dict (format, compression, schema,
  counts, digest, expiry, resource/request/mode/template/procedure/watermark
  fields). Row/byte overruns, timeouts or writer/commit failures abort staging
  and leave no artifact record. Retrying with the same task type and
  idempotency key targets the same artifact ID.

`await procedure(*, task_type, idempotency_key, request_id, resource_id,
procedure, arguments=None, destination_id=None, output_format="json",
compression="none", expires_in_seconds=None, limits=None) -> dict`

- Runs a policy-approved stored procedure only: the resource policy must enable
  `allow_procedures` and list the procedure with its parameters. Argument names,
  required arguments, types and defaults are validated by the worker.
- With no `destination_id`, returns the inline result fields `resource_id`,
  `mode` (`procedure`), `template_id`, `template_version`, `procedure`,
  `columns`, `rows`, `row_count` and `duration_ms`; the plugin adds
  `request_id` and `correlation_id`. With a `destination_id`, applies the same
  destination/format/compression validation, deterministic artifact ID, limits
  and cleanup rules as `extract` and returns the manifest dict.

`await healthcheck(resource_id) -> dict`

- Runs the fixed read-only connectivity probe against an enabled resource bound
  to the current worker slot and its SQL policy. Returns `resource_id`,
  `sql_ok` (`true` when the probe succeeded) and `latency_ms` (rounded probe
  latency). Unauthorized resources and probe failures raise `PluginError`
  (`E_AUTHORIZATION`, `E_DB_CONNECTION`, `E_SQL_EXECUTION`, `E_TLS`).

`await mutate(*, operation, resource_id, table, key, values=None, limits=None) -> dict`

- `operation` is `update`, `upsert` or `delete`. `resource_id` must be enabled
  and authorized for the worker; `table` must be a `schema.name` listed in the
  policy's `allowed_tables` (or any non-system schema allowed by the policy
  when `allowed_tables` contains the whole-entry wildcard `*`). `key` is a non-empty column-to-scalar object for
  the `WHERE` (or MERGE match) predicate; `values` is the non-empty
  column-to-scalar payload required for `update`/`upsert` and forbidden for
  `delete`. Column identifiers are restricted to SQL identifiers and all values
  are bound parameters; raw SQL is never accepted.
- Permission gates fail closed before any connector is opened:
  `allow_updates` for `update`, `allow_upserts` for `upsert`, `allow_deletes`
  for `delete`; a disabled gate or disallowed table raises
  `PluginError(E_SQL_POLICY)`. `upsert` builds a parameterized T-SQL `MERGE`
  with a key match list and an insert/update branch; `key` and `values`
  columns must not overlap.
- `limits` accepts only `timeout_seconds` (bounded by the policy
  `timeout_seconds` and worker `max_task_seconds`; callers cannot raise it).
  Execution runs one statement with a bounded cursor timeout. Returns
  `resource_id`, `operation`, `table`, `affected_rows` and `duration_ms`;
  connector failures raise the worker error code (for example
  `E_SQL_EXECUTION`, `E_QUERY_TIMEOUT`, `E_DB_CONNECTION`).
- `runtime.sql` is the only policy-checked mutation path; the raw
  `runtime.connectors` handle remains read-only and cannot bypass these gates.

### Storage — `runtime.storage`

`describe(destination_id: str) -> dict` returns `id`, `type`,
`allowed_resources`, `allowed_formats`, `default_ttl_seconds`,
`max_ttl_seconds`, `max_object_bytes` (no credentials or endpoint URLs).
`allowed_resources` returns the configured entries unchanged, including `*`,
which authorizes any resource configured in `resources` without changing the
worker resource/policy binding.

`await write_bytes(destination_id, object_key, data: bytes, *, format_name="jsonl", sha256=None) -> str`

- Writes bytes through the worker storage manager (staging, commit, local/S3
  policy checks) and returns the `comex-artifact://...` reference. `object_key`
  must be a safe relative key; escaping or invalid keys raise `PluginError`.
- Errors: missing destination, storage failure, or invalid format raise
  `PluginError`; staging is aborted on failure.

### Artifacts — `runtime.artifacts`

- `await get(artifact_id: str) -> dict` returns the stored `ArtifactManifest` as
  a JSON dict (schema, format, compression, resource scope, expiry, counts,
  digest). Missing/expired/corrupt artifacts raise `PluginError` codes
  `ARTIFACT_NOT_FOUND`, `ARTIFACT_EXPIRED`, `ARTIFACT_INVALID`.
- `async for batch in read_batches(artifact_id, batch_rows=1000)` yields
  `PluginBatch` rows from a locally stored artifact; remote artifacts and missing
  scope are rejected with `ARTIFACT_NOT_LOCAL` / `ARTIFACT_SCOPE_MISSING`.
- `await write(*, task_type, idempotency_key, destination_id, format_name,
  compression="none", batches, resource_id=None, manifest_fields=None,
  ttl_seconds=None, limits=None) -> dict` writes an artifact from an async or
  sync iterable of `PluginBatch` values, authorizes the destination for the
  resource/format, applies worker artifact limits, commits storage, registers the
  manifest in worker state, and returns the manifest dict. The artifact ID is
  deterministic from `task_type` plus `idempotency_key`. Missing resource scope,
  unauthorized destination/format, invalid options, or limit violations raise
  `PluginError` and abort staging.
- `await transform(*, task_type, idempotency_key, request_id, artifact_id,
  operations, output_format=None, compression=None, destination_id=None,
  expires_in_seconds=None, limits=None) -> dict` reads a locally stored source
  artifact, applies the bounded streaming transform operations (`select`,
  `rename`, `filter`, `limit`), and writes a new artifact using the source
  artifact's resource scope, the destination/format/compression authorization
  rules, effective worker/destination limits, deterministic artifact ID and
  cleanup-on-failure. Unsupported operations, mismatched source schemas,
  expired/missing/remote/out-of-scope artifacts and limit violations fail
  closed (`INVALID_INPUT`, `ARTIFACT_NOT_FOUND`, `ARTIFACT_EXPIRED`,
  `ARTIFACT_NOT_LOCAL`, `ARTIFACT_SCOPE_MISSING`, `E_DATA_PROCESSING`,
  `E_RESOURCE_LIMIT`, `E_AUTHORIZATION`, `E_VALIDATION`). Returns the stored
  manifest dict including `mode: "transform"`, `source_artifacts` and
  `transform_operations`.
- `await export(*, task_type, idempotency_key, request_id, artifact_id,
  destination_id, output_format=None, compression=None,
  expires_in_seconds=None, limits=None) -> dict` re-encodes a locally stored
  source artifact without transforming rows and writes the result with the same
  source-scope, destination, format/compression, limit, deterministic-ID and
  cleanup rules. Its manifest records `mode: "export"`, `source_artifacts` and
  an empty `transform_operations`.
- Artifact state is worker-owned; plugins must not read or write the SQLite
  registry or storage files directly.

## Error codes and shapes

- `PluginError(code: str, message: str, retryable: bool = False)` — safe expected
  failure; `code` uses the worker error code vocabulary when a worker service
  failed, or an API code (`INVALID_INPUT`, `INVALID_LIMITS`, `INVALID_BATCH`,
  `INVALID_RESULT`, `RESOURCE_REQUIRED`, `RESOURCE_UNAUTHORIZED`,
  `ARTIFACT_NOT_FOUND`, `ARTIFACT_EXPIRED`, `ARTIFACT_INVALID`,
  `ARTIFACT_NOT_LOCAL`, `ARTIFACT_SCOPE_MISSING`, `STORAGE_FAILED`,
  `ARTIFACT_READ_FAILED`, `NO_RUNTIME_CONTEXT`).
- `PluginBatch` columns are JSON-compatible column metadata dicts; rows are lists
  of JSON-compatible cell values. Batch write requires a non-empty consistent
  schema.
- Secret handling: resolved secrets are redacted from `result.report` output and
  from worker structured logs; CLI install output reports only plugin id, repo,
  commit, task type list, entry point and worker slot.

## Reference plugin

`examples/plugins/cw.plugin.dataexport` ports `comex.data.export` and is
installed through `comex-worker plugin install cw.plugin.dataexport`. It imports
only `conductor.client.worker.worker_task` and `comex_worker.plugin_api`, runs
the export through `runtime.artifacts.export`, and returns the manifest through
`runtime.result.report`. Its dependencies are the documented
`conductor-python` and `comex-worker` packages, and it uses only the shared
manifest fields.

## Task types delivered by plugins and API gaps

The worker ships with zero built-in task definitions. All `comex.*` task types
below are plugin-delivered; installing the declaring plugin is what makes a
type runnable on a worker.

`comex.sql.query`, `comex.sql.extract`, `comex.sql.procedure`,
`comex.sql.update`, `comex.sql.upsert`, `comex.sql.delete` and
`comex.sql.healthcheck` are delivered by the `cw.plugin.tasks` plugin repository
through `runtime.sql`; each preserves its request/output contract.
`comex.data.transform` and `comex.data.export` are delivered by that repository
through `runtime.artifacts.transform` and `runtime.artifacts.export`; the
reference export plugin in `examples/plugins` uses the same export contract.
`comex.worker.healthcheck` is delivered by the same repository through
`runtime.health.facts`.

Current API gaps and follow-up scope:

- No bulk/multi-statement mutation service beyond one structured single-table
  UPDATE/MERGE/DELETE with bounded timeout.
- Artifact reads are local-only; remote/S3 artifact reads and artifact deletion
  are not exposed.
- No plugin task metrics/trace service beyond result reporting; future work may
  add bounded metric fields.
- Manifest/dependency versioning remains intentionally out of scope; plugins are
  pinned by installed commit SHA.

Follow-up ownership: a separate migration ticket per named task type, using the
services above plus any listed API gap, with the same no-private-imports and
secret-leakage tests.
