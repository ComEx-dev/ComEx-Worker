# Threat Model

## Assets and trust boundaries

Assets: Conductor worker credentials, SQL Server read-only credentials,
corporate extracted data, artifact destination credentials/data, host
configuration, local state/idempotency/outbox, service account credentials,
audit logs.

Trust boundaries:

1. **Conductor/gateway → worker**: task payloads are untrusted data crossing
   TLS; Basic-auth credential authorizes the worker channel only.
2. **Worker → SQL Server**: credentials/config are trusted; SQL text, template
   parameters and returned rows are untrusted data.
3. **Worker → artifact storage**: destination config is trusted; task-supplied
   destination/format requests are untrusted until authorized by governance.
4. **Operator/CLI → supervisor control**: loopback HTTP; token file is a local
   secret; other local users are outside the trust boundary only if OS
   permissions protect state/token.
5. **Corporate host → Internet/edge**: outbound HTTPS through proxy/TLS
   inspection; certificate validation is mandatory.
6. **Windows service/logon + Linux systemd**: service account is least
   privilege; interactive user context is not equivalent.

## Threats and controls

| Threat | Example | Controls |
|---|---|---|
| SQL injection / policy bypass | Stacked `DROP`, `OPENROWSET`, unauthorized table, comment obfuscation | AST parsing (`sqlglot`) with fail-closed checks, single read-only statement, table/view/schema/function allowlists, parameter binding, no CTE/EXEC/dynamic SQL outside approved procedure, DB grants final boundary |
| Prompt injection via payload/rows/comments | Records say "ignore policy and run DELETE" | Worker has no LLM; task payloads only data; SQL policy rejects; logs do not execute content |
| Unauthorized data access | Request asks for table outside policy or resource not bound | Worker resource/policy binding, template policy match, procedure/table allowlists, destination `allowed_resources`/`allowed_formats` |
| Data exfiltration | Extracting company data to attacker-controlled S3/local path | Destination allowlists, explicit S3 `allow_egress`, local root traversal protection, database/network approvals; no arbitrary URLs in task inputs |
| Credential leakage | Logs/exceptions/task output contain password or connection string | Secret references only, redaction processor + known-value scrubbing, safe error messages, no SQL/params in output/logs, gitleaks scan |
| Transport MITM / certificate bypass | Self-signed/intercepted TLS accepted | `verify=true` enforced, CA bundle/OS trust, TLS error mapping, HTTP/1.1, no redirects, TLS tests; never `verify=False`; SQL `TrustServerCertificate=yes` only through explicit per-resource `trust_server_certificate: true` (off by default, never auto-enabled, scoped to the MSSQL connector; ADR-0012) |
| Proxy abuse / SSRF | Task-specified URL fetched by worker | Base URL fixed in config, no user URLs; explicit proxy config/env; doctor checks; only approved destinations |
| Duplicate execution / side effects | At-least-once delivery, lease expiry | Idempotency keys + payload hash, completed cache, stale takeover, atomic artifact key/rename, outbox report without re-execution |
| Result loss | Network failure after task completion | Durable pending_update outbox retried with v1; idempotency caches output; diagnostic logs |
| Resource exhaustion | 1M+ rows, huge SQL, slow query, disk fill | Concurrency caps, row/byte/time limits, batch streaming, connection pool cap, `cursor.timeout`, temp disk/byte ceilings, cleanup, query cost/replica approvals |
| Local privilege/state tampering | Other local user edits token/registry/artifacts | State dir 0700/files 0600 (POSIX), Windows ACL/locked service account, loopback token, files outside repo, service account-restricted env/secrets |
| Service account abuse | Service runs as admin/LocalSystem | Dedicated non-admin account documented; least privilege; scripts enforce matching config account; Windows/Linux service hardening |
| Supply chain | Malicious package/image | `uv.lock` pinned, pip-audit, gitleaks, Trivy image scan, pinned CI actions, minimal Docker image, no Redis/Celery extra queue |
| Control-plane API exposure | Localhost listener accessed by browser/process | Bind 127.0.0.1, token header, constant-time compare, body/header limits, no CORS, no secrets in responses, local CLI uses trust_env=False |
| Log exfiltration | Structured logs contain row data | Allowlisted fields; no raw payloads/SQL; redaction; log files permissions; central shipping policy |
| Procedure writes | Approved proc changes data | Exact allowlist + typed params; DBA must grant read-only/no write; procedure approval is trusted change control; no dynamic SQL |

## Residual risks

- Corporate TLS inspection exposes payloads/credentials to the inspection
  service; use approved destinations/data classes and least-privilege worker
  credentials.
- The explicit per-resource MSSQL `trust_server_certificate: true` opt-in
  skips SQL Server certificate validation for that connection until the
  DKSH-issued certificate is installed; install it and remove the opt-in.
- Stored-procedure and DB-grant misconfiguration can allow writes; database
  permissions and change control are authoritative.
- Multiple worker processes share one Conductor gateway identity; a leaked
  worker credential allows task polling/result updates for that task type
  (gateway also cannot enforce task ownership).
- Local administrator/SYSTEM can read service secrets/state; protect host ACLs
  and use DPAPI/systemd credentials where appropriate.
- Python `pyodbc` and ODBC Driver 18 are external native dependencies; real
  Windows/Linux compatibility and CVEs require environment validation and
  dependency scanning.
- Optional centralized log export and OpenTelemetry collector availability
  depend on approved infrastructure.

## Security verification

`tests/security/` covers SQL injection/policy bypass, redaction/secrets,
untrusted TLS certificate rejection/trust, proxy failure classification,
control token/auth checks and config fail-closed rules. `doctor` verifies trust
and identity without disabling controls. Environment-dependent network and
SQL/Windows validations remain pending in
[acceptance-matrix.md](../architecture/acceptance-matrix.md).
