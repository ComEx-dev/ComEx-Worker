# Changelog

All notable changes to ComEx-Worker are recorded here. The format follows Keep
a Changelog and the project uses semantic versioning.

## [0.1.0] - 2026-12-25

### Added

- Conductor OSS 3.34.12 async REST adapter with HTTPS/1.1 Basic auth, proxy/CA
  support, poll backoff, update v2 with v1 fallback, circuit breaker, and safe
  `count=0` authentication probe.
- Host supervisor with multiple isolated worker subprocesses, persistent host
  identity, OS-level single-instance lock, crash restart with jittered
  exponential backoff, graceful drain, stale detection, loopback authenticated
  control plane and SQLite worker registry.
- Worker execution lifecycle with bounded concurrency, multiple task types per
  worker, idempotency keys, atomic artifact finalization, durable pending
  result outbox, retry classification, structured execution timings and
  graceful cancellation.
- Secure SQL Server connector via ODBC Driver 18/pyodbc, bounded connection
  pools, parameterized templates, approved stored procedures, restricted
  read-only SQL parser, typed parameters, table/view/schema/function
  allowlists, timeouts, row/byte limits and audit metadata.
- Streaming extraction to JSONL, CSV and Parquet with gzip/zstd/snappy
  compression, SHA-256 manifests, local/S3 staging and expiry cleanup.
- Streaming typed transform (`filter`, `select`, `rename`, `limit`) and export
  tasks over local artifacts.
- Typer CLI with configuration validation, diagnostics/doctor, host/worker
  lifecycle, service management, logs, Prometheus metrics, SQL/task
  validation, probes and local benchmarks.
- Windows pywin32 service integration, PowerShell deployment scripts, Linux
  systemd integration and scripts, production Dockerfile and Compose examples.
- Generated JSON Schemas for configuration and all seven task input/output
  contracts; Conductor task/workflow metadata validation.
- GitHub Actions CI (Linux/Windows tests, lint, mypy, Docker smoke), security
  workflow (pip-audit, gitleaks, Trivy) and release workflow (GitHub release
  artifacts, GHCR image).

### Verified locally

- 224 automated tests, including runtime integration tests, supervisor
  subprocess lifecycle test (multi-worker, scale, crash restart, drain),
  SQL policy/injection regressions, artifact round-trips, real self-signed TLS
  rejection/acceptance, proxy failure classification, and diagnostics.
- Synthetic benchmark evidence for 1,000 to 1,000,000 rows with bounded RSS.

### Pending environment validation

- Live corporate SQL Server connectivity, permissions and certificate trust.
- Live Zscaler/proxy path and deployed Conductor worker gateway credentials.
- Windows SCM installation under the actual dedicated service account.
- Linux systemd installation on the target host.
- Real SQL Server throughput benchmarks.
