# ADR-0001 — Async Conductor REST transport over HTTPX

- **Status:** Accepted
- **Date:** 2026-12-25
- **Context:** Deployed Conductor OSS image is `3.34.12`; the gateway only
  exposes poll/update routes with Basic auth. `conductor-python==2.1.0` is the
  official SDK but is synchronous, owns its worker loop, and injects Basic auth
  via the private `task_client.api_client.default_headers` attribute. The
  runtime needs asyncio concurrency, deterministic drain/cancel behavior,
  bounded update retries/outbox isolation, `count=0` safe auth probes, and
  explicit HTTP/1.1/proxy/TLS control.
- **Decision:** Use an async HTTPX adapter with the exact Conductor 3.34.12
  routes validated from source:
  - `GET /tasks/poll/batch/{tasktype}` (workerid, count, timeout, domain)
  - `POST /tasks/update-v2`
  - `POST /tasks` fallback (also used for `claim_next=False` outbox retries)
  Poll timeout is validated to Conductor's 5000 ms ceiling. A credential-free
  401 Basic realm preflight and an authenticated `count=0` poll verify gateway
  TLS/HTTP1.1/auth without claiming work. HTTP/2 is forced off; certificate
  verification is always on with an optional corporate CA bundle + OS store.
  `conductor-python==2.1.0` remains a pinned dev dependency for payload
  compatibility tests.
- **Consequences:** We own the small payload/retry/circuit-breaker code and must
  re-validate on Conductor upgrades. We gain direct control over cancellation,
  retries, outbox semantics, proxy/TLS behavior and safe diagnostics. The SDK's
  sync worker loop is not used. Fallback v1 updates require the gateway to allow
  `POST /api/tasks` (deployed gateway does).
