# ADR-0012 - Explicit opt-in TrustServerCertificate bypass for MSSQL

- **Status:** Accepted
- **Date:** 2027-01-02
- **Related:** W-08 (`docs/architecture/08-sql-server-integration.md`), GitHub issue #69, ADR-0007

## Context

The current corporate SQL Server presents a self-signed certificate with
`CN=SSL_Self_Signed_Fallback` until a DKSH-issued certificate is installed.
ODBC Driver 18 rejects it when certificate validation is enforced. The worker
had fixed `ResourceConfig.trust_server_certificate: Literal[False] = False` and
always emitted `TrustServerCertificate=no`, so it could not connect even though
the reference `init_db.py` script connects with `Encrypt=yes;
TrustServerCertificate=yes;` against the same server.

The DKSH-issued SQL Server certificate remains an external dependency tracked
in `docs/operations/corporate-dependencies.md`; this decision only unblocks SQL
connectivity until that certificate exists.

## Decision

- Widen `ResourceConfig.trust_server_certificate` to `bool = False`. Only an
  explicit `trust_server_certificate: true` on that resource makes
  `build_connection_string` emit `TrustServerCertificate=yes`; omitted or
  `false` keeps `TrustServerCertificate=no`.
- `encrypt` remains forced `true` (`Encrypt=yes`). The flag is never
  auto-enabled on a TLS failure, never default-on, and synthetic resources
  cannot set it.
- The bypass is scoped to the MSSQL connector connection string for the opted-in
  resource. Conductor and Worker Management HTTP TLS, `security/tls.py`, S3 and
  other connectors are unchanged; there is no global, CLI or environment toggle.
- `doctor` reports the effective per-resource SQL `TrustServerCertificate` value.
  TLS failure guidance mentions the explicit opt-in without recommending it and
  names the DKSH-issued certificate as the exit path.

## Alternatives rejected

- Auto-enabling the bypass after a TLS failure: silently weakens the control.
- A global, CLI or environment toggle: broadens the bypass beyond the affected
  resource and hides it from reviewed configuration.
- Disabling `Encrypt` or HTTP/Conductor verification: out of scope and a
  security regression.
- Making the bypass the default: violates fail-closed configuration.

## Consequences

- An opted-in MSSQL connection skips SQL Server certificate validation and is
  temporarily exposed to MITM on that leg until the DKSH-issued certificate is
  installed and the opt-in is removed.
- Configuration examples keep `trust_server_certificate: false`; existing
  deployments are unchanged unless an operator explicitly opts in.
- Unit and security regression tests prove the bypass is off by default and
  scoped to the MSSQL connection string; schema checks enforce the boolean
  declaration.
