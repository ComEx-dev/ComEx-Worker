# ADR-0005 — Process supervisor, loopback control and OS services

- **Status:** Accepted
- **Date:** 2026-12-25
- **Context:** One worker process per host is insufficient for multiple task
  types/concurrency without a single failure domain. Conductor has no
  host-worker registration/heartbeat API. Default workers must be outbound-only.
- **Decision:** A host supervisor process:
  - acquires an OS-level singleton lock and owns persistent host identity;
  - spawns one Python worker process per configured worker with stdin control
    (`STOP`/`DRAIN`), unique PID/worker ID, bounded concurrency override;
  - monitors exits and restarts crashes with jittered exponential backoff;
  - detects stale worker heartbeats and marks `UNHEALTHY`; `CRASHED` on
    unexpected exit; worker self-reports `IDLE/BUSY/DEGRADED/DRAINING/STOPPING/STOPPED`;
  - exposes a loopback-only HTTP control listener with a per-start random
    token; `/health` and `/metrics` remain unauthenticated for local
    healthchecks/Prometheus; restart/stop/drain/scale go through the supervisor;
  - drains active tasks on shutdown and force-cancels only after grace timeout;
  - accepts an authenticated restart request when launched with `supervisor run`:
    validates the updated configuration before draining, then starts a fresh
    supervisor in the same process with the same host identity and preserved
    worker desired states. Windows SCM services use their service restart control;
  - streams logs through inherited stdout to Docker/journald plus per-worker
    rotating files and optional Windows Event Log.
  Windows uses a pywin32 SCM service; Linux uses generated systemd units.
  Service install scripts are explicit, privilege-checked and dry-run capable.
- **Consequences:** Extra process per worker but real isolation and independent
  lifecycle. Loopback control token/state need OS permission protection.
  Scaling restarts the affected worker. No WebSocket/gRPC/inbound port is
  introduced. Windows/systemd actual host installation remains environment
  validation.
