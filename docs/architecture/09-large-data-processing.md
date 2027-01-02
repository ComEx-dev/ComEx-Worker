# W-09 — Large Data Processing

**Component:** W-09 Large Data Processing (ComEx-Worker runtime data path).
**Status:** Current code and local synthetic evidence exist; target gateway/identity changes are proposed. Evidence markers: `[V]` verified source, `[A]` assumption, `[P]` proposed, `[O]` open/needs validation. No production code or deployment was changed by this document.

## 1. Component identifier and name

**W-09 — Large Data Processing.** The worker-side pipeline that turns a bounded or large SQL Server result into an inline task response or an immutable, hash-verified artifact in an approved destination, and deletes it after its TTL.

## 2. Purpose and business objective

- Keep large corporate result sets out of Conductor and out of worker memory: stream rows in bounded batches into a staged file, then atomically commit to local storage or an approved S3-compatible destination `[V]` `docs/architecture/architecture.md` Data and artifact pipeline, `tasks/sql_engine.py`, `processing/artifacts.py`, `storage/manager.py`.
- Preserve exact SQL types, row/byte integrity and provenance so downstream approved systems can trust and locate the artifact `[V]` `processing/models.py`, `processing/artifacts.py`.
- Enforce data-egress governance: destinations explicitly allow resources and formats; S3 requires an explicit `allow_egress: true` governance decision `[V]` `core/config.py`, `storage/manager.py`.
- Make large transfers recoverable and bounded under failures (disk full, schema drift, limits, upload errors, expiry) `[V]` `tasks/sql_engine.py`, `runtime/worker.py`.

## 3. Scope and explicit non-scope

**In scope:** streaming SQL result batches; JSONL, CSV and Parquet encoders; gzip/zstd/snappy compression where supported; row/byte/time/batch limits; inline-vs-artifact selection; temporary disk prechecks; keyset pagination loops; watermark request mapping and max-value observation; artifact manifests, SHA-256, deterministic IDs; local and S3 staging/commit; destination allowlists and egress approval; TTL expiry and stale staging cleanup; transform/export of local artifacts; existing-module mapping.
**Non-scope:** SQL text approval and parsing (W-08), Conductor transport and payload encoding (W-04), credential storage (W-03), Conductor/WM contract schemas (ComEx-Conductor contracts), building a data lake or query engine, remote artifact download for transform, S3 lifecycle policy administration, data classification policy ownership, direct database writes.

## 4. Responsibilities

| Area | Responsibility | Implementation |
|---|---|---|
| Row streaming | Fetch batches with backpressure; enforce batch rows and schema stability | `connectors/mssql/connector.py`, `tasks/sql_engine.py` |
| Encoding | Typed JSONL/CSV/Parquet writes with incremental limits | `processing/artifacts.py`, `processing/models.py` |
| Pagination | Drive keyset pages and prevent non-advancing keys | `tasks/sql_engine.py` `_keyset_batches` |
| Watermark | Bind `since`/`until` to template parameters; record `max_value` | `tasks/sql_engine.py`, `plugins/runtime.py` `with_watermark_tracking` |
| Manifest | Build schema, counts, bytes, hash, timestamps, TTL, provenance | `processing/models.py`, `tasks/sql_engine.py` `write_artifact_from_batches` |
| Commit/delete | Stage, fsync/rename locally; upload to S3; delete expired objects | `storage/manager.py`, `runtime/worker.py` `_maintenance_once` |
| Governance | Destination resource/format allowlists; S3 `allow_egress`; TTL bounds | `core/config.py`, `tasks/sql_engine.py` `authorize_destination` |

## 5. Component architecture diagram

```mermaid
flowchart LR
  SQL[(SQL Server read-only)] -->|fetchmany batch_rows| C[connector.stream]
  C --> Q[bounded async queue size 2]
  Q --> E[TaskExecutor: extract / transform / export]
  E --> L[keyset paginator + watermark tracker]
  L --> W[ArtifactWriter: jsonl / csv / parquet]
  W --> S[staging .part file]
  S -->|fsync + rename| LOCAL[(local destination root)]
  S -->|upload_file + sha256 metadata| S3[(S3-compatible bucket)]
  E --> M[ArtifactManifest]
  M --> R[(SQLite registry artifacts)]
  M --> P[TaskResult outputData: manifest only]
  P --> G[APISIX / WM adapter / Conductor]
  M --> T[TTL maintenance: delete expired objects]
```

## 6. Internal module structure

| Module | Path | Responsibility / verified behaviour |
|---|---|---|
| SQL plan/limits | `src/comex_worker/tasks/sql_engine.py` | Plan resolution, effective limits, streaming, keyset pages, inline collection, artifact write/commit, destination authorization |
| Streaming connector | `src/comex_worker/connectors/mssql/connector.py` | Batched `stream` with bounded thread executor, pool, timeout, cursor cancel |
| Models | `src/comex_worker/processing/models.py` | `ColumnMeta`, `ArtifactSchema`, `ArtifactManifest`, normalization, compression validation |
| Writers/readers | `src/comex_worker/processing/artifacts.py` | `ArtifactWriter`, typed conversion, byte limit wrapper, sha256, `iter_artifact_batches` |
| Storage | `src/comex_worker/storage/manager.py` | Staging paths, disk precheck, local atomic commit, S3 upload/delete, stale staging cleanup, destination check |
| Plugin task services | `src/comex_worker/plugins/runtime.py`, `src/comex_worker/plugin_api.py` | `runtime.sql.extract`, `runtime.sql.procedure`, `runtime.artifacts.transform/export` services; manifest fields; watermark tracking |
| Transform/export | `src/comex_worker/tasks/transform.py` | Streaming filter/select/rename/limit over local artifact; export to destination |
| Templates | `src/comex_worker/security/templates.py` | Template limits, keyset pagination, watermark declarations, placeholder validation |
| Registry | `src/comex_worker/registry/store.py` | `artifacts` table, expiry index, delete record |
| Maintenance | `src/comex_worker/runtime/worker.py` `_maintenance_once` | Expired artifact deletion, stale staging sweep, execution pruning |
| Config | `src/comex_worker/core/config.py` | `limits`, SQL policy/template limits, storage destinations, validation invariants |

## 7. External dependencies

- Microsoft SQL Server via `pyodbc` + ODBC Driver 18; read-only grants and TLS trust are external `[V]` `docs/operations/corporate-dependencies.md`.
- `pyarrow>=18,<24` for Parquet; `boto3>=1.35,<2` for S3; Python stdlib `json`, `csv`, `gzip`, `hashlib` for text formats `[V]` `pyproject.toml`, `processing/artifacts.py`.
- Local filesystem with free space and atomic rename semantics on the destination root; S3-compatible endpoint reachable through approved corporate egress, with credentials supplied by secret references `[V]` `storage/manager.py`, `security/secrets.py`.
- Conductor only receives a task result containing a manifest/ref; it never receives row bodies for artifact outputs `[V]` `plugins/runtime.py`, `docs/architecture/architecture.md`.

## 8. Interfaces and integration contracts

**Task inputs.** `comex.sql.extract`: `request_id`, `correlation_id`, `idempotency_key`, `resource_id`, one of `template_id`/`template_version`/`parameters` or restricted `sql`, `output_format` in `jsonl|csv|parquet` (default `parquet`), `compression`, `destination_id`, optional `expires_in_seconds`, `watermark` (`since`/`until`, template mode only), `limits.max_rows|max_bytes|timeout_seconds|batch_rows` `[V]` `tasks/models.py`. `comex.sql.procedure` may stream to a destination with `jsonl|csv|parquet`; without a destination it is inline JSON `[V]` `tasks/models.py`.

**Task outputs.** Inline SQL query/procedure results returned by the plugin runtime service include `columns`, `rows`, `row_count`, `duration_ms` under inline caps `[V]` `plugins/runtime.py`. Artifact services return the `ArtifactManifest` as `outputData`; JSON key alias is `schema` `[V]` `processing/models.py`.

**Manifest fields.** `artifact_id`, `artifact_ref` (`comex-artifact://<destination_id>/<object_key>`), `destination_id`, `format`, `compression`, `row_count`, `size_bytes`, `sha256` (lowercase hex), `schema.columns[]` with `name`, `type`, optional `nullable/precision/scale`, `extracted_at`, `processing_duration_ms`, `expires_at`, optional `resource_id`, `request_id`, `template_id`, `template_version`, `procedure`, `mode`, `watermark`, `source_artifacts`, `operation`, `transform_operations` `[V]` `processing/models.py`, `plugins/runtime.py`.

**Artifact reference and key.** `artifact_id = art_ + sha256('<task_type>:<idempotency_key>')[:24]`; object key is `<scope>/<artifact_id>.<ext>` under the destination prefix; scope is `resource_id` when present else `data`; local staging is `<root>/.staging/<artifact_id>-<token>.<ext>.part`; S3 staging is `<state_dir>/tmp/artifacts/...` `[V]` `tasks/sql_engine.py` `artifact_id_for`, `storage/manager.py` `object_key`, `staging_path`. The local `.gz` extension is used for gzip JSONL/CSV; Parquet compression is a codec inside the file `[V]` `storage/manager.py` `_extension`, `processing/artifacts.py`.

**Destination contract.** `storage.destinations[]`: `id`, `type` `local|s3`, `allow_egress`, `allowed_resources[]`, `allowed_formats[]`, `default_ttl_seconds` (86400), `max_ttl_seconds` (604800), `max_object_bytes`, `root` (local), `bucket`/`prefix`/`region`/`endpoint_url`/`addressing_style` (S3), secret refs `access_key_ref`, `secret_key_ref`, optional `session_token_ref` `[V]` `core/config.py`. `allowed_resources` entries are configured resource ids or the exact value `*`, which authorizes any resource configured in `resources` (no prefix/suffix globs); it does not grant worker resource/policy binding or bypass `allowed_formats` `[V]` `core/config.py`, `tasks/sql_engine.py` `authorize_destination`. Local forbids `allow_egress: true`; S3 requires `allow_egress: true` and `bucket`; outside `development`, `endpoint_url` must be HTTPS `[V]` `core/config.py`.

**HTTP contract.** Outputs go to Conductor as ordinary task results through the target WM adapter and APISIX worker routes. Target limits: update body 131072 bytes (128 KiB), `outputData` 65536 bytes, `logs` 16384 bytes; registration/heartbeat/rotate/unregister 16 KiB; management JSON 1 MiB; automation start 32 KiB `[V]` contract / brief §25. The current deployed edge limits bodies to 128 KiB `[V]` brief `Verified existing state`. Worker SQL policy now defaults to 1000 rows / 32 KiB (max 61440 bytes) and rejects serialized `outputData` above 65536 bytes before reporting; larger results route to extract/artifact. [V] worker code / [O] live platform validation; see §18.

| Format | Compression allowed | Typed encoding |
|---|---|---|
| JSONL | none, gzip | Decimal/UUID as strings, datetime/date/time ISO, binary base64, NaN/Inf as strings, UTF-8, one object per line, compact separators |
| CSV | none, gzip | header row, Decimal/ISO strings, binary base64, null as empty only for non-string columns, minimal quoting, newline |
| Parquet | none, gzip, zstd, snappy | `decimal128(p,s)`, `timestamp('us')`, `date32`, `time64('us')`, binary, nullable columns, dictionary encoding |

## 9. Data models and state transitions

**Artifact lifecycle:** `STAGING` (`.part` file) -> `COMMITTED` (`os.replace` completed or S3 upload completed) -> `REGISTERED` (row in `artifacts` table) -> `EXPIRED` (past `expires_at`) -> `DELETED` (object removed and registry row removed). A failure before commit calls `ArtifactWriter.abort()` and `abort_staging()`; the partial file is removed `[V]` `tasks/sql_engine.py`, `storage/manager.py`.

```mermaid
stateDiagram-v2
  [*] --> STAGING
  STAGING --> COMMITTED: writer.close + commit
  STAGING --> FAILED: limit / encode / IO error -> abort
  COMMITTED --> REGISTERED: registry.register_artifact
  COMMITTED --> FAILED: registry write failure (object already exists)
  REGISTERED --> EXPIRED: expires_at passed
  EXPIRED --> DELETED: maintenance delete
  FAILED --> [*]
```

**Registry rows.** `artifacts` stores `artifact_id`, `destination_id`, `object_key`, `format`, `row_count`, `size_bytes`, `sha256`, `expires_at`, `manifest_json`, `worker_id`, `created_at`; index on `expires_at` `[V]` `registry/store.py`.

**Watermark.** A template declares `watermark: {column, since_parameter, until_parameter}`; request `watermark.since/until` are injected into parameters and cannot coincide with caller-supplied values; the worker records `max_value` from non-null observed column values in the manifest; the final manifest `watermark` contains `column`, `since`, `until`, `max_value` `[V]` `tasks/sql_engine.py`, `plugins/runtime.py`. It does not persist a watermark cursor across runs; the caller/scheduler must advance from `max_value` `[V]` `config/queries/sales_incremental_extract.yaml`.

**Keyset pagination.** Template `pagination: {strategy: keyset, key_column, parameter, limit_parameter?, page_size=5000}`; the worker injects the key value and page size; it stops on a short page, at `limits.max_rows`/max bytes, or when the key fails to advance (raises `DataProcessingError`) `[V]` `security/templates.py`, `tasks/sql_engine.py` `_keyset_batches`. Pages are separate queries and do not share a snapshot; concurrent data changes can shift rows between pages `[O]`.

## 10. Configuration and environment variables

| Setting | Default | Enforced by |
|---|---|---|
| `limits.max_artifact_bytes` | 5 GiB | Effective byte cap `min(host, policy, template, request, destination.max_object_bytes)` for artifact writers |
| `limits.max_temp_bytes` | 5 GiB | Declared and validated only; no runtime enforcement found `[O]` |
| `limits.max_task_seconds` | 900 | Caps policy timeout; task timeout wrapper |
| `limits.max_batch_rows` | 5000 | Caps policy/template/request batch rows |
| `limits.min_free_disk_bytes` | 128 MiB | Staging precheck after subtracting `expected_bytes` |
| `limits.idempotency_stale_seconds` | 1800 | Must be >= `max_task_seconds + 300`; idempotency takeover |
| `limits.cleanup_interval_seconds` | 300 | Maintenance loop interval (minimum 10 s) |
| `limits.execution_retention_days` | 30 | `prune_executions` |
| Policy `max_rows` / `max_bytes` | 100000 / 256 MiB | Artifact effective limits |
| Policy `inline_max_rows` / `inline_max_bytes` | 1000 / 32 KiB default, max 61440 bytes; serialized cap 65536 bytes [V] | Inline result caps |
| Policy `timeout_seconds` / `max_batch_rows` | 60 / 5000 | Executor/stream limits |
| Destination `default_ttl_seconds` / `max_ttl_seconds` | 86400 / 604800 | `effective_ttl` clamps requested TTL to max and floor 60 s |

`host.state_dir` holds the SQLite registry and S3 staging (`<state_dir>/tmp/artifacts`) `[V]` `storage/manager.py`. Environment variables are used for path defaults and secret references (e.g. `COMEX_WORKER_ARTIFACTS_DIR`, S3 `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY` via `env:` refs) `[V]` `config/examples/production.yaml`, `core/config.py`. S3 client connect/read timeouts reuse `conductor.connect_timeout_seconds` / `read_timeout_seconds`, not S3-specific settings `[V]` `storage/manager.py` `_s3_client` `[O]`.

## 11. Authentication and authorization

- Task authorization is fail-closed: the worker's resource/policy binding, template policy match, SQL policy/template allowlist, and destination `allowed_resources`/`allowed_formats` must all allow the request; a destination `allowed_resources` entry of `*` matches any configured resource but never replaces the worker resource/policy binding `[V]` `plugins/runtime.py`, `tasks/sql_engine.py` `authorize_destination`.
- Local destinations cannot declare egress; S3 requires `allow_egress: true` (a trusted-configuration governance approval, not a task decision) and HTTPS endpoints outside development `[V]` `core/config.py`.
- No task-supplied URL, credential or filesystem path is accepted; destination IDs resolve only to configured destinations, and local paths are confined to the destination root with traversal rejection `[V]` `storage/manager.py` `_local_target`.
- S3 credentials resolve through `SecretResolver` schemes `env:`, `file:`, `systemd:`, `dpapi:`; resolved values are registered with the redactor `[V]` `security/secrets.py`.
- Target: add data-classification tags to destinations/policies and require an approved class per destination; current code has no classification field `[P]` `[O]`.
- Ownership/authorization of the worker credential itself is W-03/W-04; artifact data never uses Conductor's Basic credential `[V]` `docs/adr/0007-authorization-and-trust.md`.

## 12. Error handling and failure scenarios

| Condition | Classification / behaviour | Evidence |
|---|---|---|
| Row cap exceeded | `E_RESOURCE_LIMIT`, retryable false; writer aborts and staging removed | `processing/artifacts.py`, `sql_engine.py` |
| Byte cap exceeded (text) | `E_RESOURCE_LIMIT` during write/close; staging removed | `_BoundedWriter`, `close` |
| Query timeout | `E_QUERY_TIMEOUT`, retryable true (`timed_batches`), reported to Conductor | `sql_engine.py`, `core/errors.py` |
| ENOSPC/disk full | `E_RESOURCE_LIMIT` ('Temporary disk space exhausted') on write; precheck `E_STORAGE` | `processing/artifacts.py` write_rows, `storage/manager.py` |
| Schema changes between batches/pages | `E_DATA_PROCESSING`; abort; no partial artifact | `sql_engine.py`, `artifacts.py` |
| S3 upload/delete failure | `E_STORAGE` (retryable default true in taxonomy); staging deleted in `finally`; task result failure | `storage/manager.py` |
| Registry write failure after commit | exception bubbles; object remains but no registry row (orphan) `[O]` | `write_artifact_from_batches` |
| Expired artifact delete failure | maintenance logs warning and continues; row retained for next cycle | `runtime/worker.py` `_maintenance_once` |
| Missing/corrupt artifact on read | `E_STORAGE` or `E_DATA_PROCESSING`; schema mismatch rejected | `iter_artifact_batches` |
| S3 local read | `E_STORAGE`: only local artifacts can be read by transform/export | `storage/manager.py` `local_path_for_read` |

Retryability is reported in the task error; Conductor remains the retry authority; a failed artifact task is not re-executed inside the worker `[V]` `docs/architecture/architecture.md` Error handling and retries, `runtime/worker.py`.

## 13. Logging, monitoring and audit requirements

- Logs must contain task type, worker ID, task/workflow IDs, request/correlation IDs, counts, bytes, durations, destination ID and safe error code; never row values, SQL text, parameters, credentials or full artifact paths containing sensitive names `[V]` `core/redaction.py`, `observability/logging.py`, `docs/security/threat-model.md`.
- Stage timings are recorded on execution rows and exported as `comex_worker_stage_duration_seconds` when sample minimums are met; `rows`/`bytes` counters and `comex_worker_rows_processed_total` / `comex_worker_bytes_processed_total` are exported `[V]` `observability/metrics.py`, `runtime/worker.py`.
- Local audit: `executions` and `artifacts` rows in `state_dir/registry.sqlite3`; execution retention 30 days by default; artifact expiry by TTL `[V]` `registry/store.py`, `runtime/worker.py`.
- Target: emit audit-friendly events for artifact commit/delete (worker ID, destination, artifact ID, row/byte counts, SHA-256) and export via existing log pipeline; no central audit sink exists for worker local events `[P]` `[O]`.
- Alerts to consider: artifact failures by destination, disk free below `min_free_disk_bytes`, expired-artifact delete failures, staging cleanup failures, `comex_worker_pending_updates` growth `[P]`.

## 14. Performance and resource constraints

- Memory is bounded by batch size and writer design: connector batches are written incrementally; results are never materialized as a full list for artifact output `[V]` `sql_engine.py`, `processing/artifacts.py`.
- Local synthetic evidence (Linux, Python 3.12, 8 vCPU, 15.8 GiB; synthetic connector, not SQL Server): 100k Parquet zstd took 512 ms at 195,280 rows/s with +8.4 MiB RSS delta; 1M Parquet zstd took 5,099 ms at 196,120 rows/s with +4.17 MiB RSS delta; 1M JSONL gzip took 10,622 ms at 94,145 rows/s with +1.88 MiB RSS delta `[V]` `docs/operations/benchmarks.md`.
- Real SQL Server fetch, ODBC buffering, Zscaler inspection and S3 upload are not benchmarked and may dominate `[O]` `docs/operations/benchmarks.md`, `docs/operations/corporate-dependencies.md`.
- Disk sizing: at least `max_artifact_bytes` plus `min_free_disk_bytes` free under the local destination root or state temp path; `max_temp_bytes` is currently not enforced `[V]` `core/config.py` `[O]`.
- Batch limits: `limits.max_batch_rows` and policy `max_batch_rows` cap connector fetch; effective batch is min(host, policy, template, request, max_rows) `[V]` `sql_engine.py` `effective_limits`.
- Concurrency: artifact staging and hashing run in worker threads (`asyncio.to_thread`) and SQL fetch uses a bounded connector executor; each active task consumes a concurrency slot `[V]` `sql_engine.py`, `connectors/mssql/connector.py`.

## 15. Security considerations

- **SQL/data policy:** SQL text and parameters are only from approved templates, allowlisted procedures, or disabled-by-default restricted SQL; task `requester` and prompt text are never authorization inputs `[V]` `docs/adr/0007-authorization-and-trust.md`, `security/sql_policy.py`.
- **Egress:** only configured destinations; no arbitrary path/URL; S3 requires governance `allow_egress`; local root cannot escape via `..` or absolute keys; object keys validated `[V]` `storage/manager.py`.
- **At rest:** local artifacts are 0640 (POSIX), directories 0750; Windows relies on ACLs; staging in S3 is under state temp (0700) before upload; S3 upload sets content type and sha256 metadata but no server-side encryption option is set by the worker `[V]` `storage/manager.py` `[O]` (use bucket policy/SSE-KMS; proposed explicit SSE option).
- **Classification:** the pipeline does not classify data; approval of destination, resource, format, TTL and egress is a governance/change-control responsibility `[V]` `docs/adr/0004-artifact-storage-and-governance.md` `[O]`; proposed destinations carry a class and TTL policy per class `[P]`.
- **Secrets:** S3 keys are secret refs, never YAML values; redaction covers known values and common credential patterns; config `show` prints references only `[V]` `security/secrets.py`, `core/redaction.py`, `cli/app.py`.
- **Logging/data:** no row data or SQL text in logs; inline rows are intentional task output and must respect the gateway body limit `[V]` `docs/security/threat-model.md`; see §18 open issue.
- **Staging exposure:** staged files contain plaintext corporate data until committed/deleted; protect state_dir and destination roots; stale staging is swept after 3600 s `[V]` `storage/manager.py` `cleanup_stale_staging`, `runtime/worker.py`.

## 16. Testing and acceptance criteria

**Verified locally:** artifact roundtrip preserves types across formats/compressions; empty artifacts preserve schema; row/byte limit failures abort and clean staging; Parquet byte limit checked at close; Decimal precision and unsupported compression rejected; column normalization; reader rejects corrupt/mismatched artifacts; local stage/commit/read; path traversal and invalid artifact ID rejected; staging cleanup; S3 commit uses client and removes staging; 100k Parquet streams with bounded RSS `[V]` `tests/unit/test_processing.py`, `tests/unit/test_storage.py`, `tests/performance/test_benchmark.py`, `docs/architecture/acceptance-matrix.md` rows 10-11.
**Implemented, environment pending:** real SQL Server streaming and timeout behavior; live S3-compatible endpoint upload/download; real Zscaler/S3 egress; keyset pagination runtime path (no runtime test found, only template validation) `[O]`; projected disk precheck; `max_temp_bytes` enforcement; orphan cleanup after registry failure.
**Target acceptance criteria (proposed):** (1) a 1M-row real SQL extraction produces a manifest with correct SHA-256 and can be read back; (2) inline output cannot exceed the configured gateway body budget; (3) destination/resource/format mismatch is rejected with `E_AUTHORIZATION`; (4) no row values appear in logs; (5) expired artifacts are deleted from local and S3 and disappear from `artifacts`; (6) temp disk low causes fail-closed before writing; (7) keyset paging with duplicates/ties is deterministic given the template contract `[P]`.

## 17. Architecture decisions and alternatives

- ADR-0004 chooses streaming staging + atomic local commit / S3 upload, explicit egress governance, typed manifests and TTL cleanup `[V]` `docs/adr/0004-artifact-storage-and-governance.md`.
- ADR-0006 chooses PyArrow for Parquet and stdlib JSON/CSV for text; Polars deferred `[V]` `docs/adr/0006-pyarrow-streaming.md`.
- Keyset pagination was chosen over `OFFSET/FETCH` to avoid deep-offset cost and unstable pages; it requires a stable, non-null key and an ORDER BY in the template `[P]` `security/templates.py` `[O]` (SQL correctness remains template author's responsibility).
- Alternatives rejected: buffering full results in memory or Conductor payload; direct remote DB-to-S3 export (no such code); CSV/JSONL without streaming (unbounded memory); automatic S3 read for transform (not implemented).
- Inline cap vs artifact: defaults are 1000 rows / 32 KiB (max 61440 bytes) and serialized inline output is capped at 65536 bytes; larger results route to extract/artifact with no truncation. [V] worker code / [O] live platform validation.

## 18. Open questions and technical blockers

1. **Inline payload budget (resolved target):** `inline_max_bytes` default migrated from 1 MiB to 32 KiB with policy validation max 61440 bytes (4096-byte envelope/column reserve); the executor rejects serialized output above 65536 bytes with `E_RESOURCE_LIMIT` and routes larger results to extract/artifact. [V] worker code / [O] live adapter validation.
2. **Temp precheck:** `prepare_staging` accepts `expected_bytes` but callers pass 0; should a precheck reserve `min(limits.max_bytes, destination.max_object_bytes)` or a bounded estimate? `max_temp_bytes` is unenforced `[O]`.
3. **Snapshot consistency for keyset:** separate page queries can see concurrent changes; define whether templates must filter to a stable snapshot/watermark window and whether a row-count/checksum cross-check is required `[O]`.
4. **S3 transport:** S3 uses Python proxy env and boto3 trust (not the HTTPX CA context); confirm approved CA delivery for boto3 (`AWS_CA_BUNDLE`/system store) and proxy path under Zscaler; add S3-specific timeouts and optional SSE `[O]`.
5. **Classification enforcement:** who approves destination data class and TTL, and should the worker refuse `allow_egress` without a class marker? `[O]`
6. **Orphan artifacts:** registry failure after commit leaves an untracked object; add best-effort delete or reconciliation `[P]` `[O]`.
7. **Artifact retention:** local deletion is best-effort; S3 delete may fail; define alarm and operator cleanup; remote reads remain unsupported `[O]`.
8. **Inline/Conductor payload limits:** confirmed target values are update body 131072 bytes, `outputData` 65536 bytes, `logs` 16384 bytes `[V]` contract; live gateway/client-control validation remains open `[O]`.
9. **Keyset runtime test:** add an integration test with fake connector for paging, non-advancing keys and null keys `[P]`.

## 19. Dependencies on other architecture documents

- Master: [architecture.md](architecture.md) (W-00).
- SQL policy/templates and SQL Server: [08-sql-server-integration.md](08-sql-server-integration.md).
- Task execution/transform: [06-task-execution.md](06-task-execution.md).
- Runtime/concurrency: [05-worker-runtime.md](05-worker-runtime.md), [07-concurrency-resource-control.md](07-concurrency-resource-control.md).
- HTTP/identity boundary: [04-http-transport.md](04-http-transport.md), [03-credential-storage.md](03-credential-storage.md).
- Artifact storage implementation status: this document; operational install/CA/proxy: [12-linux-systemd.md](12-linux-systemd.md), [11-windows-service.md](11-windows-service.md), [13-docker-runtime.md](13-docker-runtime.md), [14-zscaler-compatibility.md](14-zscaler-compatibility.md).
- Error handling: [16-error-recovery.md](16-error-recovery.md); logs/metrics: [15-logging-telemetry.md](15-logging-telemetry.md).
- Contracts: [../contracts/README.md](../contracts/README.md); Conductor platform contracts (sibling repo) `ComEx-Conductor/docs/contracts/worker-runtime-contract.md`, `ComEx-Conductor/docs/architecture/10-runtime-authorization.md`.
- Existing evidence: [../operations/benchmarks.md](../operations/benchmarks.md), [../operations/runbook.md](../operations/runbook.md), [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md), [../security/threat-model.md](../security/threat-model.md), [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md).
- Decisions: [../adr/0004-artifact-storage-and-governance.md](../adr/0004-artifact-storage-and-governance.md), [../adr/0006-pyarrow-streaming.md](../adr/0006-pyarrow-streaming.md), [../adr/0007-authorization-and-trust.md](../adr/0007-authorization-and-trust.md).

## 20. Component owner and implementation boundary

**Owner:** Worker Runtime Agent (ComEx-Worker). **Implementation boundary:** ComEx-Worker owns `tasks/sql_engine.py`, `processing/`, `storage/manager.py`, template/pagination/watermark handling, registry artifact metadata and their tests/docs. ComEx-Conductor owns the WM adapter, gateway body limits and contracts; infrastructure owns storage/OS permissions, CA/proxy and backups; data governance owns destination approval, classification and TTL. This document proposes no code or deployment; changes require normal review, config/governance approval and target-environment validation.
