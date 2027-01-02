# W-08 - SQL Server Integration

## 1. Component identifier and name

`W-08` - Microsoft SQL Server access boundary: connection/TLS, least-privilege
credentials, SQL policy parsing, templates/procedures, streaming execution and
result delivery (`connectors/mssql/`, `security/sql_policy.py`,
`security/templates.py`, `tasks/sql_engine.py`).

## 2. Purpose and business objective

Let approved Conductor tasks read approved corporate SQL Server data without
exposing arbitrary SQL execution or unrestricted data egress. The worker is a
security boundary: only parameterized allowlisted templates, explicitly
approved procedures, or (disabled by default) restricted read-only SELECTs may
run; database grants remain the final boundary. [V] architecture.md, ADR-0002,
ADR-0007; [P] target policy alignment with v3 §10 (brief §110-§111).

## 3. Scope and explicit non-scope

In scope: approved SQL Server connections, least privilege, parameterized
queries, sqlglot policy, templates/procedures, read-only default, explicit write
authorization boundary, query timeout, keyset/chunking, SQL injection, data
classification/protection, result delivery, no arbitrary agent SQL, database
grants final boundary, ODBC Driver 18 TLS, existing-code mapping. [V]/[P]

Non-scope: SQL Server administration/DBA grants execution (DBA change control),
Conductor workflow design, agent/Dagster submission contracts (platform),
artifact storage internals (W-09), connection transport auth (W-04).

## 4. Responsibilities

- Connect only to configured `resources` with ODBC Driver 18, `encrypt=true`,
  `trust_server_certificate=false` by default (an explicit per-resource `true`
  opt-in permits `TrustServerCertificate=yes` as a temporary stopgap, ADR-0012),
  verified certificate chain otherwise, timeouts and bounded pools. [V]
  `core/config.py`, `connectors/mssql/`.
- Enforce SQL policy on every template/restricted SQL via `sqlglot` T-SQL and
  exact allowlists; bind parameters positionally, never interpolate. [V]
- Enforce effective limits (min of policy/template/request/host), streaming
  batches, keyset paging, watermark metadata, cleanup. [V]
- Authorize result destinations and formats explicitly; large results become
  artifacts; never return raw SQL/parameters/secrets. [V]
- Return bounded inline rows or artifact manifest; classify retryable/non-
  retryable DB errors; honor query timeout/cancellation. [V]
- Provide read-only health probe and DBA grant reference. [V]

## 5. Component architecture diagram

```mermaid
flowchart TB
  TASK[Task input from Conductor] --> VAL[tasks/validation.py + models]
  VAL -->|resource_id, template_id/procedure, params, destination| BIND[Worker resource→policy binding]
  BIND --> TEMPL[Template registry: YAML id@version + checksum]
  BIND --> POL[sqlglot T-SQL policy]
  TEMPL --> ENGINE[tasks/sql_engine.py]
  POL --> ENGINE
  ENGINE -->|typed params :name→? / procedure @p=?| CONN[MSSQL connector: pyodbc pool]
  CONN -->|ODBC Driver 18 TLS| SQL[(SQL Server read-only grants)]
  ENGINE -->|stream fetchmany, queue size 2| OUT{inline or artifact?}
  OUT -->|<= inline caps| JSON[Task output JSON]
  OUT -->|large / extract| MAN[Streaming writer + storage destination]
  JSON --> REPORT[Result report W-06]
  MAN --> REPORT
```

## 6. Internal module structure

| Module | Responsibility | Status |
|---|---|---|
| `connectors/mssql/connector.py` | pyodbc async interface, pool, streaming, TLS, error map, probe | [V] |
| `connectors/mssql/types.py` | Column type metadata | [V] |
| `connectors/base.py`, `factory.py` | Connector interface/factory; synthetic dev connector | [V] |
| `security/sql_policy.py` | AST policy validation | [V] |
| `security/templates.py` | Template loading/validation/rendering, keyset/watermark | [V] |
| `tasks/sql_engine.py` | Plan resolution, effective limits, streaming/inline/artifact | [V] |
| `tasks/transform.py`, `plugins/runtime.py`, `plugins/runner.py` | Transform/export services and plugin dispatch | [V] |
| `config/policies/mssql-readonly-grants.sql` | DBA reference grants (never executed by worker) | [V] |
| `core/config.py` `ResourceConfig`, `SQLPolicyConfig` | Connection/policy config and bounds | [V] |

## 7. External dependencies

- Microsoft SQL Server (live path) and approved read-only login/grants. [V]
  pending corporate validation (acceptance matrix).
- Microsoft ODBC Driver 18 for SQL Server + unixODBC (Linux) / Windows ODBC
  driver manager; `pyodbc>=5.2,<6`. [V] pyproject, Dockerfile.
- OS certificate store used by ODBC Driver 18 for SQL Server TLS; separate from
  HTTPX CA bundle (`conductor.ca_bundle`). [V] runbook §4-§5.
- `sqlglot>=27,<30` for T-SQL parsing; Pydantic for typed params. [V]

## 8. Interfaces and integration contracts

### 8.1 Connections (current)

`ResourceConfig`: `type: mssql|synthetic`, `driver: "ODBC Driver 18 for SQL
Server"`, `server`, `port: 1433`, `database`, `authentication: integrated|sql`,
`username`, `password_ref`, `encrypt: true` (literal),
`trust_server_certificate: bool = false` (explicit opt-in, ADR-0012),
`connect_timeout_seconds` 10
(1-120), `query_timeout_seconds` 60 (1-3600), `pool.max_connections` 4 (1-64),
`pool.acquire_timeout_seconds` 15 (0.1-300). [V] `core/config.py:307-324`.

- Production environment requires HTTPS Conductor and rejects synthetic
  resources; secrets only as references (`env`, `file`, `systemd`, `dpapi`). [V]
  runbook §2.
- Connection pool creates lazily up to maximum; reports acquire timeout as
  `DatabaseConnectionError`; broken connections discarded. [V] architecture.md.
- SQL TLS: `encrypt=yes`, `TrustServerCertificate=no`; verification failure
  classified as TLS error. Only an explicit per-resource
  `trust_server_certificate: true` emits `TrustServerCertificate=yes`; it is
  never default-on or auto-enabled on failure, is scoped to the MSSQL
  connection string, and the DKSH-issued certificate is the exit path (ADR-0012).
  [V] threat model, runbook §1.

### 8.2 Three execution modes

1. **Registered query template (default)**: YAML template `id@version` bound to
   `resource_id` and `policy_id`; SHA-256 checksum; single read-only statement;
   typed/bounded `ParameterSpec`; literal/comment/bracket-aware scanner rewrites
   `:name` to `?` and binds positionally via pyodbc; optional keyset pagination
   (`key_column`, `after_key`, `limit_parameter`) and watermark (`since`/`until`,
   max observed stored in manifest). [V]
2. **Approved stored procedure**: exact schema/procedure allowlist and ordered
   typed `ParameterSpec`; SQL constructed only as bracketed fixed identifiers
   with bound `@param = ?`; no dynamic SQL; DBA must restrict behavior; approval
   is a trusted-configuration action. [V]
3. **Restricted read-only SQL** (disabled by default;
   `allow_restricted_sql: true`): `sqlglot` T-SQL; exactly one statement; root
   SELECT/UNION/INTERSECT/EXCEPT; fail closed on parse errors, DML/DDL/commands/
   transactions, `INTO`, `FOR XML`, `OPTION`, parameters/variables, CTEs, system
   catalogs, cross-database/catalog/linked-server references, schema-less tables,
   disallowed functions (including `OPENROWSET`, `OPENQUERY`, `OPENDATASOURCE`,
   `OPENXML`, `xp_cmdshell`, `sp_executesql`, OLE automation/file functions),
   and tables/views not exactly allowlisted (case-sensitive names; schemas must
   match). Comments parsed as comments and cannot change the AST; no parameter
   binding in this mode. [V]

Whole-entry `*` is accepted in `allowed_schemas`, `allowed_tables`,
`allowed_views` and `allowed_functions`. It means any non-system schema,
any schema-qualified table/view in an allowed schema, and any function other
than the hard-denied set (`HARD_DENIED_FUNCTIONS`); system catalogs
(`sys`, `information_schema`) stay denied. Exact entries keep their literal
case-sensitive semantics, and prefix globs such as `*x` or `dbo.*` are
rejected by config validation. [V]

Function allowlist defaults conservative: `count`, `sum`, `avg`, `min`, `max`,
`cast`, `coalesce`, `isnull`, `dateadd`, `datediff`, `getdate`, string/date/
window helpers, `iif`; unknown functions rejected unless policy adds them. [V]

### 8.3 SQL policies and limits

`SQLPolicyConfig`: `resource_id`, `allowed_schemas` (min 1), `allowed_tables`,
`allowed_views`, `allowed_templates` (literal `id`/`id@version` entries, or `*` to
allow any template whose `resource_id`/`policy_id` match the policy and whose
SQL passes validation), `allow_restricted_sql` false,
`allow_procedures` false, `allowed_procedures` (typed params),
`allowed_functions`, `max_rows` 100000, `max_bytes` 256 MiB, `timeout_seconds`
60, `max_batch_rows` 5000, `inline_max_rows` 1000, `inline_max_bytes` 32 KiB
default with a 61440-byte maximum (migrated from 1 MiB [V]); contract-1.0.0
serialized inline output cap 65536 bytes is enforced at result validation, and
larger results route to `comex.sql.extract`/artifact [V].
`core/config.py:401-418`. Effective limits are minimums of policy, template,
request and host limits. [V] architecture.md.

### 8.4 Read-only default and explicit write authorization

- No write/DDL/DML task type exists. `comex.sql.query/extract/procedure` read
  via templates/procedures; restricted SQL is strictly read-only. Writes are not
  a worker feature. [V] architecture.md; [P] target statement.
- A stored procedure may contain writes if the DBA grants write permission and
  the policy explicitly allowlists it. That is the **only** possible write path
  and requires explicit config approval (`allow_procedures: true` + exact
  procedure name/typed params) plus DBA grant and change control; the worker
  does not distinguish read-only vs writing procedures. [V] code/config; [O]
  risk.
- Target: treat write-capable procedures as a separate, explicitly approved
  class (audit/governance approval; DBA review); do not enable in baseline
  production policies. Any future write authorization must be an explicit
  policy/ADR change, never inferable from task payload. [P]
- Database read-only grants and object permissions remain the non-bypassable
  boundary even if a policy/procedure is misconfigured. [V] threat model.

### 8.5 Query timeout, batching, keyset and chunking

- `query_timeout_seconds` set on the ODBC connection/cursor; streaming fetch
  via `fetchmany(max_batch_rows)`; producer/consumer with bounded queue (size 2);
  cursor timeout and `cursor.cancel()` on cancellation where supported; stream
  closed on failure. [V] architecture.md.
- Queries exceeding `max_rows`/`max_bytes`/`timeout_seconds` fail with resource
  limit/query timeout (classified retryable or not as appropriate). [V]
- Keyset pagination and watermark templates provide incremental extraction
  without OFFSET; template declares key column, optional after_key and limit
  parameter; watermark max observed recorded in manifest. [V]
- Large outputs stream to artifact writers (JSONL/CSV/Parquet) with staged
  file, SHA-256, limits, atomic finalize; only manifest returned. [V] ADR-0004.

### 8.6 Result delivery and data protection

- Inline rows only within `inline_max_rows`/`inline_max_bytes` (policy default
  1000 / 32 KiB [V]; serialized output cap <= 65536 bytes enforced [V]);
  otherwise artifact manifest reference.
- Destinations declare `allowed_resources`, `allowed_formats`, TTL; S3 requires
  `allow_egress: true` and HTTPS outside development; local root path traversal
  protected; staging cleanup; TTL expiry. [V] ADR-0004.
- No arbitrary URLs or destinations in task input; configured destination only.
  [V] threat model.
- Data classification/export approval is governance/config responsibility, not
  replaced by worker checks; corporate data stays in corporate network unless
  `allow_egress` approved. [V] ADR-0004 / [P] target alignment.

### 8.7 No arbitrary agent SQL

- The worker has no LLM and never interprets natural-language instructions;
  `requester` metadata is untrusted audit data. [V] ADR-0007.
- Agents/Dagster submit structured task inputs to approved workflows; task
  types/templates/procedures are fixed by config and Conductor metadata. [V]
- Restricted SQL mode is off in production examples; even if enabled, only
  allowlisted read-only SELECTs and DB grants apply. [V]

### 8.8 Existing code mapping

| Concern | Code | Status |
|---|---|---|
| T-SQL policy | `security/sql_policy.py`, `tests/security/test_sql_policy.py` | [V] |
| Templates/params/keyset/watermark | `security/templates.py`, `tests/unit/test_templates.py`, `config/queries/*.yaml` | [V] |
| ODBC connector/pool/TLS/probe | `connectors/mssql/connector.py`, `tests/unit/test_mssql_connector.py` | [V] |
| Execution/inline/artifact | `tasks/sql_engine.py`, runtime tests | [V] |
| DBA grants reference | `config/policies/mssql-readonly-grants.sql`, `config/policies/README.md` | [V] |
| Doctor SQL probe | `observability/diagnostics.py` (`sql`, `sql_probe`, `tls`, `odbc_driver`) | [V] |
| Live SQL Server validation | acceptance matrix item 2/17; corporate dependencies | [O] pending |

## 9. Data models and state transitions (where applicable)

Execution states are in W-06. Resource/policy binding is static per worker.
Template identity is `id@version` with checksum; artifact manifest carries
schema, row count, size, SHA-256, watermark, source artifacts. [V]

## 10. Configuration and environment variables

See 8.1/8.3 and W-07. Secrets: `resources.<id>.password_ref` (SQL login;
`env:COMEX_SQL_PASSWORD` in examples) or integrated auth; DBA reference grants
in `config/policies/mssql-readonly-grants.sql`; `COMEX_WORKER_QUERIES_DIR`
template directory. [V] `config/examples/production.yaml`, runbook §2.

Target changes to transport auth (API key) do not change SQL config; only
additions: optional data-classification tags/audit correlation if required by
platform policy. [P]/[O]

## 11. Authentication and authorization

- SQL authentication: integrated (`authentication: integrated`) or SQL login
  (`username` + `password_ref`); least-privilege read-only login. [V]
- Worker local authorization: resource→policy binding, template/procedure
  allowlists, destination policy; task input cannot grant permissions. [V]
- Database grants final. [V]
- Platform layer authorizes which worker may poll which task type; adapter
  validates task ownership; neither replaces SQL policy/DB grants. [P]

## 12. Error handling and failure scenarios

| Scenario | Behavior | Status |
|---|---|---|
| Connection/TLS failure | `E_DB_CONNECTION`/`E_TLS`; retryable per taxonomy; never bypass TLS | [V] |
| Deadlock/lock conflict | Retryable execution error; Conductor retry policy | [V] |
| Query timeout | `E_QUERY_TIMEOUT` retryable; cancel cursor/close stream | [V] |
| Policy rejection | `E_SQL_POLICY` nonretryable; no SQL executed | [V] |
| Invalid/unknown params | `E_VALIDATION`/`E_SQL_POLICY`; no execution | [V] |
| Row/byte limit | Artifact cap/resource limit error; partial cleaned | [V] |
| Pool exhausted | Acquire timeout `DatabaseConnectionError` retryable | [V] |
| Stored procedure error | Classified DB execution error; DBA-granted behavior | [V] |
| Disk full | `E_RESOURCE_LIMIT`, staging cleanup | [V] |
| Password/key rotation | SQL password update via secret ref; no SQL write path | [V]/[P] |

## 13. Logging, monitoring and audit requirements

- Logs: task/execution IDs, resource ID, policy/template ID, status, row/byte
  counts, error code, diagnostic_ref; never SQL text, parameters, rows or
  credentials. [V]
- Metrics: rows/bytes, execution latency stages (DB connect/pool, execute,
  fetch, write), errors, retries; no SQL text. [V]
- Audit: local execution rows; platform audit/assignments; DBA reference grants.
  [V]

## 14. Performance and resource constraints

- Streaming/bounded memory; row/byte/time limits; batch rows 5000; queue size 2;
  pool per worker/resource (default 4). [V]
- Synthetic benchmark only (not SQL Server): 1M Parquet zstd ~5.1 s, RSS delta
  ~4.2 MiB; real SQL Server latency/throughput and capacity tuning pending. [V]/[O]
- Host SQL connection total budget enforced at config load (W-07); no central
  cross-process semaphore beyond allocation. [V]

## 15. Security considerations

- SQL injection: AST policy + parameter binding; identifiers built only from
  allowlists; no string interpolation of values; DB grants final. [V]
- No arbitrary agent SQL; templates/procedures default; restricted SQL off. [V]
- TLS verification mandatory for SQL (ODBC Driver 18 encrypt/verify); never
  `TrustServerCertificate=yes` except through the explicit per-resource
  `trust_server_certificate: true` opt-in (off by default, never auto-enabled,
  ADR-0012); OS store separate from HTTPX CA. [V]
- Least privilege: read-only login/grants; deny system catalogs, cross-db,
  linked servers; DBA script is reference only. [V]
- Data classification: export approval, destination allowlists, no S3 egress
  unless approved; local file 0640, state 0700/0600. [V]
- Stored-procedure write risk documented; approval is change control. [V]
- No secrets/SQL/rows in logs/errors; redaction. [V]

## 16. Testing and acceptance criteria

Current: `tests/security/test_sql_policy.py` (injection/DML/cross-db/system
catalog cases), `tests/unit/test_templates.py`, `tests/unit/test_mssql_connector.py`
(fake ODBC; `trust_server_certificate` on/off/default),
`tests/security/test_sql_tls_optin.py` (scoped opt-in and fixed HTTP TLS
literals), `tests/unit/test_processing.py`, `tests/integration/test_doctor.py`
(SQL probe mocking), acceptance matrix items 2, 3, 10, 12, 17. [V]

Target: [P]/[O]

1. Live SQL Server validation on approved host: DNS/TCP 1433, ODBC Driver 18,
   TLS chain, read-only login, object/procedure grants, query latency/throughput.
   [O]
2. Confirm no write path via standard task types; approved procedure write
   behavior and governance approval documented/tested.
3. Verify restricted SQL rejection matrix against any new `sqlglot` version.
4. Data classification/destination tests (TTL, allow_egress, traversal).
5. SQL connection pool/timeout behavior under concurrency with real SQL Server.

## 17. Architecture decisions and alternatives

- Fail-closed T-SQL policy with `sqlglot` (ADR-0002) rather than regex or
  execute-only DB accounts; templates default. [V]
- Database grants as final boundary; worker policy is defense in depth. [V]
- Stored procedures explicitly allowlisted with typed params, no dynamic SQL. [V]
- Streaming with PyArrow/Parquet and stdlib JSONL/CSV (ADR-0006); Polars not
  required. [V]
- No write task types; writes only via approved procedure + DBA grant. [V]/[P]
- `encrypt` fixed literal; `trust_server_certificate` defaults `false` with an
  explicit per-resource opt-in for the MSSQL connector only (ADR-0012). [V]

## 18. Open questions and technical blockers

1. Write-capable stored procedure governance: should the worker expose a
   separate explicit write-approval flag/class; who approves; audit? [O]
2. Live SQL Server availability/owner for validation and real benchmarks. [O]
3. SQL Server TLS chain and CA distribution to worker hosts; ODBC store
   behavior on Windows/Linux; certificate rotation. [O]
4. Approved read-only login/grant set and procedure list; periodic review. [O]
5. Data classification/export approval workflow for artifacts and `allow_egress`.
   [O]
6. `sqlglot` version upgrade policy and regression matrix. [O]
7. Keyset pagination uniqueness/ordering requirement and watermark semantics
   for templates; template format stability. [O]
8. Whether platform task catalog should mirror template/procedure names
   (avoid drift between Conductor metadata and worker policies). [O]
9. Inline output cap (resolved target): SQL policy default `inline_max_bytes`
   1 MiB vs adapter TaskResult `outputData` max 65536 bytes (413). Worker
   migrated the default to 32 KiB, caps policy values at 61440 bytes (4096-byte
   envelope/column reserve), enforces serialized `outputData` <= 65536 bytes
   with `E_RESOURCE_LIMIT`, and routes larger results to
   `comex.sql.extract`/artifact. [V] worker code + contract / [O] live adapter
   validation.

## 19. Dependencies on other architecture documents

- W-00 [architecture.md](architecture.md) - SQL policy/connector implementation.
- [06-task-execution.md](06-task-execution.md) - execution/limits/result reporting.
- [07-concurrency-resource-control.md](07-concurrency-resource-control.md) - pools/limits.
- [09-large-data-processing.md](09-large-data-processing.md).
- [05-worker-runtime.md](05-worker-runtime.md) - credential/secret resolution
  for SQL passwords (W-03 covers worker API key only).
- Existing ADR-0002 [../adr/0002-sql-policy-and-parsing.md](../adr/0002-sql-policy-and-parsing.md),
  ADR-0004 [../adr/0004-artifact-storage-and-governance.md](../adr/0004-artifact-storage-and-governance.md),
  ADR-0006, ADR-0007; threat model; runbook; [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md).
- Platform `ComEx-Conductor/docs/architecture/14-security-threat-model.md`
  and `ComEx-Conductor/docs/architecture/17-dagster-agent-integration.md`.

## 20. Component owner and implementation boundary

Owner: SQL Server Integration Agent (worker side), with DBA/data-governance
approval for connections/grants/destinations. Boundary: `connectors/mssql/`,
`security/sql_policy.py`, `security/templates.py`, `tasks/sql_engine.py`,
`config/policies/`, SQL-related tests. No database grants, no Conductor task
definitions, no agent prompt handling. [P]
