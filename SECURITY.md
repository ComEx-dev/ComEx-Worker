# Security

## Reporting

Report suspected vulnerabilities to the ComEx-dev security owners through the
private repository security advisory channel or the internal security contact.
Do not open public issues, attach production credentials, raw corporate rows or
full connection strings. Include the affected version, a sanitized reproduction
and the diagnostic reference from logs where possible.

## Security guarantees and non-guarantees

Guaranteed by design and covered by tests:

- TLS certificate verification is never disabled by configuration. `verify` and
  `http2` are constrained to `true`/`false`; untrusted certificates fail closed.
- Secrets are resolved through explicit references (`env:`, `file:`, `systemd:`,
  `dpapi:`) and are never written to configuration dumps, task results, logs or
  artifacts. Structured logs pass through redaction for known values and
  credential patterns.
- SQL templates and restricted SQL are parsed as T-SQL with `sqlglot`. Multiple
  statements, DML/DDL, `SELECT INTO`, cross-database/linked-server references,
  CTEs, system catalogs, variables/placeholders (restricted mode), disallowed
  functions and unauthorized tables/views fail closed.
- Query parameters are typed and bound by the ODBC driver; template values are
  never interpolated into SQL text.
- Large datasets stream to artifacts through bounded writers; Conductor receives
  only a manifest with SHA-256, schema and expiry.
- Duplicate deliveries are handled through idempotency keys and atomic artifact
  keys; report failures are persisted to a local outbox instead of re-executing.
- Control plane binds loopback only and requires a per-start random token.

Not guaranteed:

- Database credentials are not intrinsically read-only. Read-only grants and
  approved object permissions in SQL Server are the final security boundary.
- An approved stored procedure can perform writes if the DBA grants them.
  Procedure approval is an explicit trusted-configuration decision.
- Restricted SQL mode is intentionally limited; CTEs and some T-SQL constructs
  are rejected rather than interpreted.
- Local state, artifact roots and secret files depend on OS filesystem
  permissions/ACLs. The default POSIX modes are restrictive; Windows ACL
  hardening must be applied by the deployment operator.
- The local loopback control token protects the CLI API from other local users
  only to the extent the state directory is protected by OS permissions.
- This repository does not establish corporate network/IT approval, Zscaler
  policy, certificate issuance, SQL permissions or data-egress approval.

See [threat model](docs/security/threat-model.md), [SQL policy](docs/architecture/architecture.md#sql-security-boundary),
and [corporate dependencies](docs/operations/corporate-dependencies.md).
