# Outstanding Corporate IT / Environment Dependencies

These items cannot be completed from this implementation host. They are
explicitly **pending validation**, not verified claims.

| Dependency | Owner | Required action / validation | Status |
|---|---|---|---|
| SQL Server network path | Corporate IT/Network | DNS and TCP 1433 from the approved worker host; no public VPS-to-SQL path | Pending |
| SQL read-only login and grants | DBA | Create least-privilege read-only login; grant only approved tables/views/procedures; deny writes/system catalogs | Pending |
| SQL Server certificate trust | Corporate PKI/DBA | Issue/identify the DKSH-issued SQL Server certificate; install issuing CA into OS trust store used by ODBC Driver 18; verify with `doctor`; then remove any temporary per-resource `trust_server_certificate: true` opt-in (ADR-0012); never default the bypass on | Pending |
| ODBC Driver 18 installation | Windows/Linux platform | Install Microsoft ODBC Driver 18 x64 and unixODBC (Linux); verify driver version and TLS to SQL | Pending |
| Zscaler/proxy egress policy | Corporate IT/Security | Allow outbound HTTPS/1.1 from worker host to approved Conductor worker gateway and approved storage endpoint; provide PAC/`NO_PROXY` guidance; no TLS bypass; validate proxy/TLS via doctor | Pending |
| Corporate CA bundle for HTTPS | Corporate PKI | Supply approved PEM bundle for `conductor.ca_bundle`/`SSL_CERT_FILE`; validate chain with `doctor` preflight | Pending |
| Gateway worker credentials | Conductor/network owner | Provision htpasswd Basic-auth identity for the worker; store as env/file/DPAPI/systemd credential; validate authenticated count=0 probe | Pending |
| Conductor task defs/workflows | Conductor admin | Publish checked-in definitions/workflows via admin control API; confirm allowed worker-gateway routes and task timeouts/retries | Pending |
| Windows host + service account | Windows platform/AD | Approved dedicated least-privilege account with logon-as-service/batch rights; validated service installation; Event Log, proxy/CA/SQL tested under that account | Pending |
| Linux host + systemd | Linux platform | Validate install script, dedicated account, unit hardening, journald, graceful restart/drain | Pending |
| Docker/Dokploy deployment | Platform/DevOps | Build from approved digest, mount config/queries/CA/state, resource limits, no public worker port, healthcheck; validate through Zscaler | Pending |
| Artifact destination governance | Data governance/Security | Approve local/S3 destination, data classes, TTL, encryption, permissions; explicit `allow_egress` only if approved; approve S3 credentials/endpoint | Pending |
| Real SQL performance benchmark | Data platform/DBA | Run approved read-only benchmark profiles on a non-production approved DB; capture latency/throughput/memory; tune pool/host limits | Pending |
| Windows service/SCM claims | Windows platform | Verify pywin32 `pythonservice.exe`, service account secrets (DPAPI/file/env), restart recovery, event log; note untested here | Pending |
| Log/metrics/tracing collectors | Observability | Approve Prometheus scrape location (loopback/sidecar), log shipping, OTLP collector/endpoint and credentials if tracing enabled | Pending |

## Assumptions recorded

- The deployed Conductor is `3.34.12` and the worker gateway allows only the
  validated poll/update routes with Basic auth. Re-validate on upgrade.
- Production workers use outbound HTTPS/1.1 only; no inbound ports, VPN,
  WebSocket or gRPC.
- SQL Server supports ODBC Driver 18 and TLS with a verifiable certificate
  chain.
- Corporate data remains inside the corporate network unless governance
  explicitly approves a destination via `allow_egress: true`.
- The worker host has reliable time sync for TLS/expiry and sufficient disk for
  approved extraction limits.
