# Worker Security Validation

Scope: ComEx-Worker security evidence and target security validations against
ComEx-Conductor Architecture v3 §11 and brief §103-§112. Platform-side evidence
is in `ComEx-Conductor/docs/validation/security-validation.md`. This
document does not claim live corporate or production validation.

## Evidence status summary

| Area | Current state | Status |
|---|---|---|
| Worker runtime/SQL policy/redaction/TLS tests | Implemented, local tests pass on Linux (224 tests per README/acceptance matrix) | [V] |
| Basic-auth worker identity | Shared username/password; no per-worker identity | [V] conflict with v3 |
| API-key runtime auth / enrollment / rotation | Not implemented | [P] |
| WM heartbeat | Not implemented (local supervisor heartbeat only) | [P] |
| Credential storage (DPAPI/file/systemd/Docker) for API key | Generic secret refs exist; credential store not implemented | [P] |
| Worker identity unit | Canonical target: one enrolled worker identity + one API key per supervisor instance/service/container; local `workers[]` entries share it; multiple independent identities require multiple instances/services/containers | [P] |
| Live Zscaler / SQL Server / Windows SCM / systemd / APISIX+WM gateway | Pending corporate/platform environment (evidence open) | [O] |

## 1. Current verified evidence (worker side)

| Control | Test / source | Evidence | Status |
|---|---|---|---|
| SQL injection / policy bypass | `tests/security/test_sql_policy.py`; `security/sql_policy.py` | Injection, DML/DDL, cross-DB/system catalog, CTE/EXEC/OPENROWSET rejection; AST allowlists; DB grants final | [V] acceptance matrix #3 |
| Template/typed parameter binding | `tests/unit/test_templates.py` | `:name` literal-aware binding; checksum; limits | [V] |
| Secret references / redaction | `tests/unit/test_errors_redaction_secrets.py`; `security/secrets.py`; `core/redaction.py` | `env/file/systemd/dpapi` refs; known-value redaction; no literal secrets in config | [V] |
| TLS verification / proxy | `tests/security/test_tls_proxy.py` | Untrusted certificate rejected; approved CA accepted; proxy failure classification; `verify=true` enforced in config | [V] acceptance matrix #17 |
| Control-plane API exposure | `tests/integration/test_control_plane.py` | Loopback bind, token auth, constant-time compare, no CORS, trust_env=False | [V] threat model; acceptance matrix #7 |
| Preflight/auth probe | `tests/unit/test_conductor_client.py` | Unauthenticated 401 realm + count=0 authenticated probe claims no task | [V] |
| Idempotency/outbox/dedupe | `tests/unit/test_registry.py`, `tests/integration/test_runtime.py` | Completed cache, conflict, stale takeover, outbox retry without re-execution | [V] |
| Artifact governance | `tests/unit/test_storage.py`, `tests/unit/test_processing.py` | Destination allowlists, traversal/root checks, atomic commit, TTL | [V] |
| Supervisor/service isolation | `tests/e2e/test_supervisor_e2e.py`, `tests/unit/test_supervisor_service.py` | Two workers, drain, crash restart, lock, stdin control | [V] |
| Config fail-closed | `tests/unit/test_config.py` | Host limits, TLS literals, timeout bounds, secret refs, no credentials in URL | [V] |
| Threat model | `docs/security/threat-model.md` | Threats/controls/residual risks | [V] |

Note: acceptance matrix says 224 tests pass on Linux; README says kernel behavior
covered by 224 tests, supervisor subprocess lifecycle, TLS/proxy rejection and
synthetic benchmarks. Windows CI job is configured but a real Windows run is
pending. [V]

## 2. Known gaps and residual risks (current)

1. **Shared Basic identity**: all workers on a host share one gateway username;
   a leaked credential permits polling/updating for that task type and the
   gateway cannot enforce task ownership. No per-worker revocation. [V] threat
   model residual risks; architecture.md known limits.
2. **No enrollment/rotation/unregister**: credential provisioning/rotation is
   manual config/env; no server-issued worker ID; no audit trail of worker
   identity. [V]/[P].
3. **No WM heartbeat**: platform has no worker liveness/version visibility;
   revocation cannot remove gateway consumer because none exists per worker. [V].
4. **Password refs in env**: examples use `COMEX_WORKER_PASSWORD`; env visible to
   process inspection/crash dumps; file/systemd/DPAPI recommended. [V] runbook.
5. **Stored procedures can write**: approved procedure with DBA write grant can
   write data; worker does not distinguish read-only/writing procedures. [V]
   threat model residual risk; W-08 open question.
6. **No real service-manager/DPAPI evidence**: Windows pywin32 service, Event
   Log, Windows DPAPI under service account, systemd installation remain
   environment-pending. [V] acceptance matrix #8/#16.
7. **Live corporate path**: Zscaler/TLS inspection, SQL TLS, corporate CA
   bundle, live gateway auth pending. [V] core deps / acceptance matrix.
8. **Local admins can read secrets/state** on hosts; no hardware attestation;
   Python/pyodbc/ODBC native dependency CVEs need scanning. [V] threat model.
9. **No pen test/external review** recorded; tests are developer-written. [O]

## 3. Target security validations (v3 §11; brief §45-§57)

Each item must be demonstrated by a test or live validation before claiming
compliance. [P]

| # | Target criterion | Worker-side validation | Status |
|---|---|---|---|
| S1 | Enrollment expires, rejects replay, enforces human approval, rate limits attempts, never leaks secrets in logs/browser URLs | Mock registration tests: request 201, status/exchange require `X-Enrollment-Secret` + body `enrollment_id`, expiry local+410 `ENROLLMENT_EXPIRED`, replay 409 `ENROLLMENT_CONSUMED`, lockout 429 `ENROLLMENT_LOCKED`, no secret in output/logs/URLs; platform tests for approval/RBAC/rate limit | [V] contract / [P] |
| S2 | No/invalid/revoked/wrong-policy key rejected; revocation fails closed | Worker tests for 401/403 (`WORKER_NOT_ACTIVE`) reaction and no polling; APISIX key-auth header-only enforcement; adapter DB fail-closed test; heartbeat 403/401 stops runtime | [V] contract / [P] |
| S3 | Worker cannot poll unassigned task types, spoof worker identity, update another worker's task, or access admin APIs | Adapter tests (platform) + worker client tests asserting canonical workerid/workerId, no domain spoof, no admin route calls, handling `TASK_TYPE_NOT_ALLOWED`/`WORKER_ID_MISMATCH`/`TASK_NOT_OWNED`/`STALE_ATTEMPT`, no `/api/tasks/{id}/ack` call | [V] contract / [P] |
| S4 | Concurrent registrations/rotation do not lose consumers; invalid config rolls back; restart reconciles; revocation fail-closed | Platform reconciler tests + worker rotation tests (old key kept on failure, adopt on success) | [P] |
| S5 | Worker secrets never in logs, CLI output, config, images, args, URLs, task payloads/artifacts | Redaction tests; captured-output scans for `apikey`/`X-Enrollment-Secret`/`es_`/`cw_`; Docker image scan; config/CLI tests | [P] |
| S6 | Corporate credential storage scoped to service identity | POSIX permission tests; Windows DPAPI/ACL test under service account; Docker volume UID test | [P]/[O] |
| S7 | Windows/Linux/Docker enroll and poll through approved Zscaler path with verified TLS | Live corporate validation: renewed root CA, HTTP/1.1, proxy env, registration/heartbeat/poll; `doctor` evidence | [O] |
| S8 | Multiple workers on one host remain independent | Two independent supervisor instances/services/containers have separate credentials/IDs/state/ports and revoking one does not affect the other; local `workers[]` entries inside one instance are task-execution entries sharing that instance credential | [P] |
| S9 | Structured logs correlate request/worker/task/workflow without secrets or SQL data | Log field tests/log inspection; request-id propagation; no SQL/rows/secrets assertions | [P] |
| S10 | Backup/restore and emergency deny/recovery documented and tested | Runbook + credential backup exclusion; re-enrollment test; platform restore/reconcile test | [P]/[O] |
| S11 | SQL/data protections (no arbitrary agent SQL, least privilege, TLS, bounded results) | Existing SQL tests + live DB grants/TLS validation; restricted mode off; write-procedure approval review | [V] local / [O] live |
| S12 | Plaintext secrets never stored locally in backups/state | Credential backup exclusion test; SQLite registry contains no keys assertion; redaction | [P] |

Resolved target requirements tracked against contract 1.0.0 (still to implement/
validate): TaskResult `supportsCancellation` is optional and accepted/passed
through by the adapter; worker enforces inline output <=65536 bytes serialized
and migrated the 1 MiB default/cap; poll `count` clamped <=10; ambiguous
update-v2 responses are not blindly retried as v2 (v1 outbox); worker
`workerid`/`workerId` equals the server-issued `worker_id` per instance;
`domain` omitted or equal to server policy; Docker containers report platform
`docker` explicitly. [V] canonical decisions / [P] implementation.

## 4. Validation hooks in worker code/tests (target)

- `tests/security/` additions: API-key header/no-Basic; secret non-leak scan;
  credential file permissions/ACL simulation; header injection/redirect refusal. [P]
- `tests/unit/` additions: credential record atomicity, rotation adopt/revert/
  overlap scrub, config migration rejection, heartbeat/registration state machine.
  [P]
- `tests/integration/` additions: mock registration + heartbeat + poll/update
  through a fake adapter; revocation 401 stops polling; multi-instance. [P]
- Contract/negative tests as listed in `../contracts/consumer-compatibility.md`
  §6. [P]
- `doctor` security checks: service account, TLS chain, proxy source, credential
  permissions, API-key probe, no key in output. [P]

## 5. Environment dependencies / owner

See [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md)
for SQL, Zscaler/CA, Windows/Linux/Docker hosts, artifact governance and
collectors. Live security acceptance cannot be claimed until those are run
under the actual service accounts and paths. [V]/[O]

## 6. References

- [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md)
- [../security/threat-model.md](../security/threat-model.md)
- [../architecture/02-registration-client.md](../architecture/02-registration-client.md),
  [03-credential-storage.md](../architecture/03-credential-storage.md),
  [04-http-transport.md](../architecture/04-http-transport.md),
  [05-worker-runtime.md](../architecture/05-worker-runtime.md)
- [../adr/0008-worker-registration-api-key-heartbeat.md](../adr/0008-worker-registration-api-key-heartbeat.md),
  [../adr/0009-worker-credential-storage-and-rotation.md](../adr/0009-worker-credential-storage-and-rotation.md)
- Platform: `ComEx-Conductor/docs/validation/security-validation.md`
