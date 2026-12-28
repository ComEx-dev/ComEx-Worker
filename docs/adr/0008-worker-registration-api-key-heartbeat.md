# ADR-0008 - Worker Registration via Device Secret, API-Key Runtime Auth and WM Heartbeat

- **Status:** Proposed (amended 2026-12-28: enrollment/credential identity is per `workers[]` slot, not per instance)
- **Date:** 2026-12-26
- **Related:** platform ADRs 0002/0004/0005/0006/0015; worker [ADR-0007](0007-authorization-and-trust.md),
  [ADR-0009](0009-worker-credential-storage-and-rotation.md); architecture v3
  §5-§6, §10; W-01..W-06.

## Context

The current ComEx-Worker runtime authenticates to the deployed Conductor worker
gateway with HTTP Basic using a shared username and `password_ref`
(`ConductorConfig.username`, `password_ref`); every local worker on a host sends
that same username as `workerid` on poll. [V] `conductor/client.py:106,194`,
architecture.md known limits. That gives no per-worker identity, no enrollment
or revocation model, and no server-side worker registry or liveness signal. [V]
architecture.md ("No worker registration, heartbeat or progress API exists")
and brief §23.

Architecture v3 mandates: machine clients authenticate with APISIX API keys only
(no Cloudflare Service Tokens for workers); enrollment is a device-secret + user
code + Cloudflare Access human approval flow; runtime includes a Worker
Management heartbeat; worker identity is derived from the authenticated consumer
and the adapter enforces task ownership; Conductor remains workflow authority
with update-v2 + v1 fallback and no ack. [V] v3 §1, §5-§6; brief §33, §39-§50.

## Alternatives considered

1. **Keep HTTP Basic with per-worker usernames**: simplest, but v3 requires
   API-key machine auth and gateway key-auth; Basic couples worker credentials
   to htpasswd/edge config and lacks gateway-native revocation/versioning. [P]
2. **Cloudflare Service Tokens for workers**: explicitly ruled out by v3; would
   add a second machine-auth system and Access dependency on the worker host. [V]
3. **Cloudflare Access login on worker host**: ruled out; worker host must stay
   free of Access challenges for machine endpoints. [V] v3 §5.
4. **mTLS client certificates for workers**: stronger but requires PKI issuance/
   rotation infrastructure not present and not chosen in v3; not selected. [P]
5. **Self-registration/claim without human approval (shared enrollment code)**:
   rejected; approval binds verified actor and policy and prevents enumeration/
   abuse. [V] v3 §5-§6.
6. **Long-lived WebSocket/SSE heartbeat**: extra protocol through proxy/Zscaler;
   short POST heartbeat simpler and proxy-friendly. [P]
7. **Adopt official SDK ack/attempt semantics**: SDK 2.1.0/Conductor 3.34.12
   have no worker registration/heartbeat/ack; cannot be assumed. [V]

## Decision

1. **Enrollment client** (`comex-worker register` / `--rotate` / `unregister`):
   `POST /registration/v1/request` (201: `enrollment_id`, `device_secret` es_...,
   `user_code`, `verification_uri`, `expires_in=600`, `interval=5`); display
   code/URL; optionally open browser; poll `POST /registration/v1/status` and
   exchange once at `ready` via `POST /registration/v1/exchange`, sending
   `X-Enrollment-Secret` header + body `{"enrollment_id": ...}` (never query
   string). Rotate: authenticated `POST /registration/v1/rotate` -> 202
   rotation enrollment (`kind=rotation`, starts `approved`, 900 s TTL) followed
   by status/exchange; unregister: authenticated `POST /registration/v1/unregister`
   -> 202 then local wipe. [V] enrollment contract 1.0.0 / [P] (W-02)
2. **Runtime auth**: send `apikey: cw_<43 base64url>` header only on poll,
   update, heartbeat, rotate and unregister; remove HTTP Basic for worker runtime
   routes; the key comes from the W-03 credential store, not a normal process
   env variable; keep a migration-only `auth_mode: basic` behind explicit config
   until all workers migrate. One API key belongs to one enrolled `workers[]`
   entry (one worker slot); every local worker entry enrolls separately and
   receives its own server-issued `worker_id` and credential. Multiple workers
   under one supervisor therefore appear as separate Conductor workers, each
   with independent rotation/revocation. The supervisor process still owns one
   config/state dir/control port/service; legacy single-credential files are
   not read by worker processes. [V] auth contract §5 / [P] (W-03, W-04, W-10)
3. **Worker identity**: the server issues one `worker_id` UUID and credential
   version N per enrolled worker slot; each worker process stores and loads its
   own record (ADR-0009) and sends that server-issued UUID as `workerid` on
   poll and `workerId` in TaskResult. The adapter rejects mismatches 403
   `WORKER_ID_MISMATCH` and
   forwards canonical. Client `domain` is omitted or equal to policy domain
   (policy null + domain -> 403 `DOMAIN_NOT_ALLOWED`). Platform lifecycle:
   activation verification leaves the new credential `pending` and enrollment
   `ready`; only exchange makes the credential `active` and worker `active`
   (rotation exchange marks the old credential `superseded` with overlap;
   APISIX consumer-restriction whitelists include all rendered worker consumer
   names pending/active/superseded). [V] worker-runtime contract §2 / canonical
   reconciliation / [P] (W-04, W-06)
4. **Heartbeat**: worker sends `POST /heartbeat/v1` (API key) every server-
   advertised interval (30 s default) with `{worker_version, platform, state,
   active_tasks, capacity}` plus optional `instance_id`, `host_id`,
   `service_name` (body <=16 KiB, strict); response `{worker_id, server_time,
   heartbeat_interval_seconds, offline_after_seconds, rotation_requested,
   min_worker_version, contract_version, upgrade_required}`. Server timestamps
   `last_seen_at`, marks offline after 90 s default. Separate from local
   supervisor heartbeat (5 s / 20 s stale) and Conductor poll. [V] heartbeat
   contract / [P] (W-05)
5. **Update semantics preserved**: normal path `POST /api/tasks/update-v2`
   (claim-next), fallback `POST /api/tasks` (v1), outbox retries use v1 with
   `claim_next=False`, no ack route. Adapter validates ownership/lease/status
   and rejects unknown TaskResult fields 400 `UNSUPPORTED_FIELD`; accepts
   `supportsCancellation` as an optional field and passes it through; output
   `outputData` >65536 bytes 413 `PAYLOAD_TOO_LARGE`; update body 131072 bytes
   with `logs` <=16384 bytes; v2 duplicate terminal 409 `TASK_ALREADY_TERMINAL`,
   v1 identical duplicate 200 no-op. Adapter persists next-task assignment
   before returning; persistence failure 503 `ASSIGNMENT_PERSIST_FAILED`
   (Retry-After 1); lost v2 response is ambiguous, no blind retry — persist and
   deliver via v1 outbox. Worker inline output is limited to <=65536 bytes
   serialized (policy default migrated from 1 MiB to 32 KiB, max 61440 bytes);
   larger results route to extract/artifact. [V] worker-runtime contract §5 /
   ADR-0001/0003 / worker code / [O] live adapter validation.
6. **Version gating**: worker release `0.2.0` (proposed) is the first
   contract-1.0.0 build; platform Worker Management server env
   `WM_MIN_WORKER_VERSION` default `0.2.0` (delivered to the worker as
   `min_worker_version` in the heartbeat response; not worker env);
   below minimum
   heartbeat returns 200 with `upgrade_required=true`, runtime returns 426
   `WORKER_VERSION_UNSUPPORTED`; worker stops claiming and surfaces upgrade. [V]
   contract README §6, error-contract / [P]
7. **Revocation**: platform revokes consumer/adapter immediately; worker handles
   401/403 (`WORKER_NOT_ACTIVE`) by stopping polling/heartbeat and surfacing
   auth failure. [V] contract / [P]
8. **Fixed worker endpoint config**: worker config uses the fixed v3 worker env
   values directly and validates they match the canonical endpoints:
   `CONDUCTOR_SERVER_URL=https://worker.hecvncomex.com/api`,
   `WORKER_MANAGEMENT_URL=https://conductor.hecvncomex.com/workers`,
   `WORKER_REGISTRATION_URL=https://worker.hecvncomex.com/registration`,
   `WORKER_HEARTBEAT_URL=https://worker.hecvncomex.com/heartbeat/v1`. Platform
   Worker Management env `WM_WORKER_BASE_URL`/`WM_PUBLIC_BASE_URL` are server
   configuration that generate the exchange response URLs and
   `verification_uri`; they are not worker env vars, the worker does not derive
   its config from them at runtime, and exchange response URLs must match the
   fixed worker endpoints. Current code uses `CONDUCTOR_SERVER_URL` (it always
   did); target adds API key transport. [V] v3 §10 / [P]

## Consequences

Positive:
- One credential and identity per enrolled worker slot; independent revocation
  and rotation per worker; no shared gateway username. [P]
- Server-visible worker registry, health, version and platform-side audit. [P]
- Machine auth aligned with v3/APISIX key-auth; no Cloudflare Access/service
  token on worker host. [V]
- Protocol stays HTTPS/1.1 short requests through Zscaler/proxy; no new
  long-lived connection protocol. [P]

Negative / costs:
- Enrollment is now a required operator step before first run; CI/headless
  flows need human approval within 600 s. [P]
- Two more HTTP clients/paths (registration, heartbeat) and new config;
  contract pinning/validation required. [P]
- Worker must understand 401/403/revocation/rotation request and min version;
  supervisor restart loop must not hammer auth failures. [P]
- Basic migration dual-path temporarily increases test/config surface; remove
  in a later major. [P]
- Existing docs/README/runbook claiming shared Basic identity become outdated
  for target and must be updated with rollout; current implementation remains
  documented as-is with explicit `[V]` current markers. [V]

## Security

- API key generated by platform with ≥256-bit entropy, stored encrypted
  platform-side, delivered once at exchange with `Cache-Control: no-store`;
  never in logs/URLs/task output. [V] v3 §6 / [P]
- Device secret 256-bit returned once, stored only as hash server-side; client
  keeps it in memory; user code is a lookup handle not auth. [V] brief §10, §42
- Worker identity is a credential, not hardware attestation; a stolen key can
  impersonate the worker until revoked (accepted residual risk). [V] v3 §12
- Adapter ownership/stale checks reduce cross-worker task tampering; Conductor
  engine alone lacks task-ownership enforcement, so adapter is required. [V]
  brief §50 / [P]
- No secrets in query strings (APISIX key-auth query lookup must be reviewed/
  disabled at gateway); TLS verification mandatory. [P] / [O]
- Revocation cannot undo in-flight SQL; documented. [V] brief §22

## Resource impact

- Heartbeat adds one small HTTPS POST every 30 s per worker; registration
  polling 5 s during enrollment windows (≤600 s). Negligible CPU/memory. [P]
- No new container/infrastructure on worker host; no inbound port. [V]
- Platform adds Worker Management/APISIX (separate repo); worker local state
  adds one small credential record and optional heartbeat status fields. [P]

## Validation

- Unit/contract tests: header injection, no Basic in target mode, response-loss
  recovery, polling/backoff, 401/403/409/410/429/503 mapping, heartbeat body/
  response handling, min-version refusal, revocation reaction, no secret logs. [P]
- E2E (mocked platform): register → exchange → credential → poll → heartbeat →
  rotate → unregister; multi-instance isolation. [P]
- Live validation (pending): APISIX key-auth gateway, Worker Management
  enrollment/approval/exchange/rotation/revocation, heartbeat offline timing,
  update ownership via adapter, Zscaler/corporate CA path. [O]
- Platform contract 1.0.0 (auth/enrollment/heartbeat/worker-runtime/error)
  already defines headers, endpoints, fields and error codes; keep ADR-0015
  consistent and re-validate on any contract revision. [V]
