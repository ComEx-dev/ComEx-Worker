# ADR-0011 - Embedded renewed Zscaler root CA for opt-in CLI HTTPS trust

- **Status:** Accepted
- **Date:** 2026-12-28
- **Related:** W-14 (`docs/architecture/14-zscaler-compatibility.md`), GitHub issue #36, ADR-0010

## Context

Corporate egress is TLS-inspected by Zscaler. The legacy 2014 Zscaler root CA
has non-critical Basic Constraints and fails OpenSSL strict verification;
Zscaler renewed the root in 2025 with critical `CA:TRUE` (SHA-256
`B5:CA:18:B6:68:D1:D8:5B:51:E9:64:EE:06:40:7B:0D:88:E4:8D:F6:DA:AB:D5:9E:93:F5:B7:4C:29:22:99:97`).
The CLI makes its own HTTPS calls (registration, rotation, unregister,
doctor, inventory) and may run on a machine without an approved CA bundle;
issue #36 requires trust without a runtime dependency on
`C:\ComEx\trust\approved-ca-bundle.pem` or another system CA path.

AGENTS.md normally forbids committing corporate certificates. This ADR records
the narrow exception: the embedded file is a public trust anchor (not a secret
or private key) required by issue #36, and it is disabled by default.

## Decision

- Vendor the renewed 2025 Zscaler root CA once as package data
  `src/comex_worker/security/zscaler_root_ca.pem` (verified SHA-256, critical
  `CA:TRUE`).
- Add `conductor.allow_cert: bool = False` and
  `comex-worker config --allow-cert true|false` to persist it without
  reformatting unrelated YAML.
- Explicit `conductor.ca_bundle` and `SSL_CERT_FILE` remain preferred. Only
  when neither is set and `allow_cert` is true does `build_ssl_context` load
  the embedded PEM (via `importlib.resources` and
  `load_verify_locations(cadata=...)`), additively to the platform store.
- Certificate verification (`CERT_REQUIRED`, hostname check, TLS >= 1.2,
  `http2=false`) is never disabled. No new dependency, no runtime system
  path, no runtime download.
- Doctor reports the CA trust source as the embedded root when enabled.

## Alternatives rejected

- Runtime dependency on a host bundle path: ticket forbids it and it breaks
  machines without the file.
- Disabling verification or removing strict X.509 checks: security violation.
- Downloading the root at runtime: new network dependency and trust
  bootstrapping problem.
- Rewriting `conductor.ca_bundle`: explicit operator configuration remains
  authoritative.

## Consequences

- The package ships one public CA certificate; updates follow releases.
- Explicit operator bundles continue to override the embedded root; default
  behavior is unchanged.
- Security tests assert the embedded root is trusted only when
  `allow_cert=True` and explicit bundle/environment resolution wins.
