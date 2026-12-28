# Acceptance Matrix

Status meanings: **Verified locally** = covered by executed tests/tooling on
this implementation host; **Implemented, environment pending** = code/scripts
exist but require the actual corporate environment; **Pending validation** =
not yet demonstrated in the target environment.

| # | Acceptance criterion | Implementation / evidence | Status |
|---|---|---|---|
| 1 | Worker retrieves and executes an authorized Conductor task | `runtime/worker.py`, `conductor/client.py`; fake gateway runtime tests and supervisor e2e; live gateway auth pending | Implemented; live gateway pending |
| 2 | Securely connects to an approved MSSQL resource | `connectors/mssql/`, connection string checks, pool, TLS map, probe; unit tests with fake ODBC; real SQL pending | Implemented; real SQL pending |
| 3 | SQL injection and unauthorized SQL rejected | `security/sql_policy.py`, templates, `tests/security/test_sql_policy.py` (multiple injection/DML/cross-db/system-catalog cases) | Verified locally |
| 4 | Multiple workers on one host | Supervisor + `tests/e2e/test_supervisor_e2e.py` (two workers, distinct PIDs) | Verified locally |
| 5 | Multiple workers consume same Conductor task type | E2E sequentially proves worker 1 and worker 2 consume the shared task type; runtime concurrency test; live gateway pending | Verified locally; live pending |
| 6 | Host concurrency and DB connection limits enforced | Config load invariants + startup override validation + per-worker concurrency semaphore + pool limits; config/runtime/supervisor tests | Verified locally |
| 7 | Worker status/resource usage via CLI | `host status/inspect`, `worker list/inspect`; CLI and e2e tests | Verified locally |
| 8 | Windows Service and Linux systemd operation | Linux per-instance systemd unit rendering, simulated install/uninstall/start/stop, sibling preflight, permission/CA diagnostics (`tests/unit/test_linux_systemd_instances.py`, CLI/security tests); live vm-hecvn Ubuntu 22.04/systemd 249 validation: install, start/status, doctor, journald, permissions, graceful drain 359 ms, crash restart ~5.6 s, LoadCredential, two-instance coexistence/peer-safe uninstall (test instances cleaned up); Windows per-instance pywin32 service plans/fake SCM, ACL apply/verify, preflight, DPAPI/doctor checks, upgrade/rollback backup tests (`tests/unit/test_windows_service.py`, security tests); live SCM pending | Linux implemented, local + live systemctl validation done; reboot recovery and live Windows service pending |
| 9 | Docker deployment functional | Digest-pinned Dockerfile (UID 10001, read-only rootfs, ODBC 18, tini, CA env), per-instance Compose with credential/state/log volumes and file SQL secret, `tests/unit/test_docker_packaging.py`, CI non-root/read-only/credential/healthcheck/Compose checks; live Docker/Zscaler deployment pending | Implemented and validated locally/CI; live deployment pending |
| 10 | Large datasets bounded memory | Streaming writer + 100k Parquet test + 1M synthetic benchmark (RSS delta <5 MiB) | Verified locally (synthetic); real SQL pending |
| 11 | Large outputs via authorized artifact refs | Extract/transform/export runtime tests, artifact manifests, destination allowlists | Verified locally |
| 12 | Duplicate task delivery handled safely | Idempotency tests (completed cache, conflict, stale takeover), runtime duplicate test | Verified locally |
| 13 | Worker/network failures recoverable | Crash restart e2e, auth/network degradation-recovery tests, pending outbox test, drain/cancel test | Verified locally; Zscaler outage pending |
| 14 | Logs, metrics, execution durations available | structlog JSON/redaction tests, CLI logs/metrics tests, Prometheus output, timing fields in e2e/runtime tests, optional tracing | Verified locally |
| 15 | Config/task contracts machine-readable | Generated JSON Schemas (`--check`), Conductor metadata validator, CLI config/task validate tests | Verified locally |
| 16 | Security and cross-platform tests pass | 224 tests pass on Linux; Windows CI job configured; real Windows run pending | Linux verified; Windows pending |
| 17 | Corporate proxy and TLS diagnostics | `doctor` tests incl. fake gateway, real self-signed TLS reject/trust test, local fake proxy-auth 407 and redirect tests, classified DNS/TLS/timeout/HTTP failures, redacted proxy credentials and network facts/timings, fixed endpoint config validation, `support-bundle` redaction, Linux CA bundle/permission checks | Verified locally; live Zscaler pending |
| 18 | Deployment/operations documentation complete | README, AGENTS, SECURITY, ADRs, threat model, runbook, benchmarks, corporate dependencies | Documented |
| 19 | Worker API-key transport and server-issued identity | `apikey` header, canonical credential store/worker ID, key-auth preflight + count=0 doctor probe, 401/403/426/429/5xx classification, redaction; `tests/security/test_api_key_auth.py`; live APISIX/Zscaler gateway pending | Implemented; live gateway pending |

## Remaining environment-dependent validations

1. Corporate SQL Server: DNS/TCP, ODBC Driver 18, SQL TLS trust store, read-only
   login, object/procedure grants, real query latency/throughput.
2. Zscaler/proxy: outbound HTTPS/1.1 path, CA bundle contents, no TLS
   interception failures, `NO_PROXY` behavior, proxy reachability.
3. Deployed Conductor gateway: per-instance API-key credential (`apikey`), allowed routes,
   task definitions/workflows published via admin control, end-to-end
   dispatch/result.
4. Windows dedicated service account, pywin32 service install, Event Log,
   proxy/CA/SQL under that account; systemd installation on the target Linux
   host.
5. Artifact destination approval and data-egress policy; S3 bucket/credentials
   if used.
6. Real SQL Server benchmark evidence and production capacity tuning.
