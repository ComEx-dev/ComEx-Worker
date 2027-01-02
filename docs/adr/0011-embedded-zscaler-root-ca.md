# ADR-0011 - Embedded renewed Zscaler root CA for opt-in CLI HTTPS trust

- **Status:** Accepted
 - **Date:** 2026-12-28 (revised 2027-01-02)
 - **Related:** W-14 (`docs/architecture/14-zscaler-compatibility.md`), GitHub issues #36 and #73, ADR-0010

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

On Windows, `ssl.create_default_context()` loads `LocalMachine\Root`. That
store can contain a legacy Zscaler root whose non-critical Basic Constraints
OpenSSL rejects, or roots the operator did not approve. Adding an approved
bundle on top of that store therefore does not isolate HTTP trust and can
break otherwise valid Conductor TLS verification (issue #73).

## Decision

- Vendor the renewed 2025 Zscaler root CA once as package data
  `src/comex_worker/security/zscaler_root_ca.pem` (verified SHA-256, critical
  `CA:TRUE`).
- Add `conductor.allow_cert: bool = False` and
  `comex-worker config --allow-cert true|false` to persist it without
  reformatting unrelated YAML.
 - Explicit `conductor.ca_bundle` and `SSL_CERT_FILE` remain preferred. When
   either is configured, or when `allow_cert` is true and neither is set,
   `build_ssl_context` starts from a bare `ssl.SSLContext(PROTOCOL_TLS_CLIENT)`
   and loads only the approved roots: the configured bundle, or the embedded
   PEM (via `importlib.resources` and `load_verify_locations(cadata=...)`).
   The platform trust store is not loaded, so the approved bundle replaces the
   OS store for HTTP trust rather than adding to it.
 - Only when no bundle is configured and `allow_cert` is false does
   `build_ssl_context` use `ssl.create_default_context()` (platform trust
   store), preserving the previous default.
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
 - Explicit operator bundles replace platform-store trust for HTTP trust and
   override the embedded root; the OS store remains used for ODBC and when no
   explicit HTTP trust is configured.
 - Security tests assert explicit bundles and `allow_cert` trust only their
   approved roots, platform-store roots are ignored, missing bundles fail
   closed, and verification/hostname checks and the TLS 1.2 floor stay
   enforced.
