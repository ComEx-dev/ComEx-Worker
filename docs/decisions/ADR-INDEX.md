# ComEx-Worker Architecture Decision Records (Index)

This index lists worker-side ADRs in `docs/adr/` and maps them to the
platform-side ADRs in the sibling `ComEx-Conductor` repository. ADR numbers are
independent per repository; do not assume `ComEx-Worker ADR-0008` equals
`ComEx-Conductor ADR-0008`.

Statuses: **Accepted** = implemented in the worker repo; **Proposed** = design
record for the v3/API-key target, not yet implemented; changes to existing
ADRs require a new/updated ADR and compatibility note.

## Worker ADRs (existing, accepted)

| ADR | Title | Status | Date | Notes |
|---|---|---|---|---|
| [0001](../adr/0001-conductor-rest-transport.md) | Async Conductor REST transport over HTTPX | Accepted | 2026-12-25 | Exact Conductor 3.34.12 routes, HTTP/1.1 forced, verify on, proxy/CA, v2/v1 fallback. Target adds API-key header/canonical identity (ADR-0008). |
| [0002](../adr/0002-sql-policy-and-parsing.md) | Fail-closed T-SQL policy with `sqlglot` | Accepted | 2026-12-25 | Templates default; procedures exact allowlist; restricted SQL off. |
| [0003](../adr/0003-local-registry-idempotency-outbox.md) | SQLite local registry, idempotency and pending-update outbox | Accepted | 2026-12-25 | At-least-once safety; outbox retries via v1; never dispatch from registry. |
| [0004](../adr/0004-artifact-storage-and-governance.md) | Artifact storage, atomic finalization and data-egress governance | Accepted | 2026-12-25 | Manifest-only results; destination allowlists; S3 egress approval. |
| [0005](../adr/0005-supervision-and-services.md) | Process supervisor, loopback control and OS services | Accepted | 2026-12-25 | Supervisor + isolated workers, lock, control token, OS services. |
| [0006](../adr/0006-pyarrow-streaming.md) | PyArrow streaming for artifacts; Polars not required yet | Accepted | 2026-12-25 | Streaming writers, explicit schema mapping. |
| [0007](../adr/0007-authorization-and-trust.md) | Authorization boundaries for tasks and agents | Accepted | 2026-12-25 | Shared gateway identity limit; requester untrusted; DB grants final. Target per-worker API-key identity supersedes the shared-identity premise (see ADR-0008/0009). |

## Worker ADRs (new, proposed for the target)

| ADR | Title | Status | Notes |
|---|---|---|---|
| [0008](../adr/0008-worker-registration-api-key-heartbeat.md) | Worker registration via device secret, API-key runtime auth, and WM heartbeat | Proposed | Replaces Basic auth/shared username; one enrolled identity + API key per supervisor instance/service/container (local `workers[]` entries share it); enrollment client, credential reference, canonical worker ID, heartbeat; fixed worker endpoint config (`CONDUCTOR_SERVER_URL`, `WORKER_MANAGEMENT_URL`, `WORKER_REGISTRATION_URL`, `WORKER_HEARTBEAT_URL`) validated against canonical endpoints, platform `WM_*` base env server-side only; update-v2/v1 semantics preserved, no ack; optional `supportsCancellation` accepted. |
| [0009](../adr/0009-worker-credential-storage-and-rotation.md) | Per-platform worker credential storage and rotation adoption | Proposed | DPAPI/service-owned file/systemd credential/Docker volume or secret; atomic install/replace; two-phase rotation with bounded overlap (300 s default, min grace 30 s); exchange activates new credential and marks old superseded; migration off Basic. |
| [0010](../adr/0010-worker-platform-defaults-and-lifecycle-decisions.md) | Worker platform defaults, orphan recovery and rotation adoption decisions | Proposed | Resolves W-02/W-03/W-05/W-10/W-13 open defaults: Windows user-scope DPAPI, Linux service-owned file, Docker writable credential volume UID 10001, static read-only alternatives, hot-reload adoption with overlap fallback, orphan revocation UX, instance/service/port/account defaults, Docker CA/registry/healthcheck defaults. |

Additional worker ADRs may be needed if open questions resolve into decisions
(for example CLI deprecation/rename, heartbeat failure policy, or write-
procedure governance) - add a new ADR rather than editing accepted ones. [P]

## Platform ADRs consumed by worker documents (reference only)

These live in `ComEx-Conductor/docs/decisions/ADR-INDEX.md` and are recorded
there; worker docs link them where relevant. [P expected files] / [V] brief §85.

| Platform ADR (proposed status) | Topic | Worker relevance |
|---|---|---|
| ADR-0001 | APISIX file-driven standalone behind existing Traefik | Worker reaches gateway via Traefik/APISIX HTTPS/1.1; no worker change beyond base URL/auth. |
| ADR-0002 | Machine clients authenticate with APISIX API keys; no Cloudflare Service Tokens | Direct basis for W-04/W-03/ADR-0008. |
| ADR-0003 | Worker Management single service in ComEx-Conductor | Owns enrollment/approval/registry/heartbeat endpoints consumed by worker. |
| ADR-0004 | Runtime authorization adapter required; APISIX key-auth alone insufficient | Worker identity/ownership/poll caps/task-type policy; W-04/W-06. |
| ADR-0005 | Enrollment via device secret + user code + Cloudflare Access approval | W-02 client flow. |
| ADR-0006 | Worker identity is issued credential, no hardware attestation | Accepted residual risk; W-02/W-03/W-04/W-05. |
| ADR-0007 | Encrypted DB credential + restricted rendered APISIX config; versioned consumers | Server side of key delivery; local store in W-03/ADR-0009. |
| ADR-0008 | Single-writer reconciler with advisory lock, atomic rename, activation verification | Activation verification leaves the new credential `pending` and enrollment `ready`; only exchange makes the credential/worker `active` (rotation marks old `superseded` with overlap). APISIX consumer whitelists include pending/active/superseded rendered names. |
| ADR-0009 | Conductor remains workflow authority; network-private integration; adapter enforces task ownership | W-06 ownership/claim-next/no ack. |
| ADR-0010 | Repository boundaries create ComEx-Conductor; `comex-worker-cli` superseded | Freeze legacy worker CLI approval; W-01 compatibility. |
| ADR-0011 | Cloudflare Access JWT + RBAC in WM; preserve native admin Access+Basic via APISIX | Worker runtime never calls management/Access; the operator CLI uses Access for the explicit read-only registry listing. |
| ADR-0012 | Dagster automation separate APISIX consumer API key on internal ops network; public conductor-api deferred | Worker does not use automation consumer/ops host. |
| ADR-0013 | TLS terminates at Traefik; APISIX internal HTTP; no published ports | Worker HTTPS/TLS verification still at Traefik edge; HTTP/1.1. |
| ADR-0014 | Separate management database/role on existing PostgreSQL; backups/retention | Platform DB only; worker local SQLite unchanged. |
| ADR-0015 | Worker transport moves to API key + WM enrollment/heartbeat; use update-v2+v1 fallback, no ack | Direct platform counterpart of worker ADR-0008; cross-check when both land. |

## Decision triggers for worker ADRs

- Changing auth mode/removing Basic migration support.
- Changing credential file format, DPAPI scope, or rotation overlap behavior.
- Changing heartbeat interval/failure reaction or min-version enforcement.
- Adding write-capable procedures, new task types, or artifact read paths.
- Changing Conductor integration routes or adopting an SDK ack/attempt token.

## Related documents

- [../architecture/architecture.md](../architecture/architecture.md) (W-00)
- [../contracts/README.md](../contracts/README.md)
- [../validation/compatibility-validation.md](../validation/compatibility-validation.md)
- Platform ADR index: `ComEx-Conductor/docs/decisions/ADR-INDEX.md`
