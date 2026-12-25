# ADR-0003 — SQLite local registry, idempotency and pending-update outbox

- **Status:** Accepted
- **Date:** 2026-12-25
- **Context:** Conductor is the workflow/task source of truth, but workers need
  local state for host/worker inventory, execution audit/timings, duplicate
  delivery safety, artifact manifests and reporting failures during outages.
  Redis/Celery/another distributed queue would add infrastructure and create a
  competing queue.
- **Decision:** Use per-host SQLite WAL with busy timeout:
  - `workers`, `worker_controls`, `hosts` for supervisor/worker state;
  - `executions` for status, error code, retryable flag, rows/bytes, timings;
  - `idempotency` keyed by payload hash + state/token for at-least-once safety;
  - `pending_updates` outbox keyed by `(worker_id, task_id)`;
  - `artifacts` metadata with expiry/index.
  Idempotency reservation is a `BEGIN IMMEDIATE` transaction. Completed keys
  return cached output (including cached artifacts); in-progress duplicates are
  retryable conflicts; stale reservations can be taken over. Artifacts use
  deterministic IDs/keys and atomic finalization. If result reporting fails,
  the exact payload is stored; a background reporter retries via `POST /tasks`
  (`claim_next=False`) so it cannot claim work. The registry is never polled to
  dispatch tasks.
- **Consequences:** State volume is critical for crash recovery/dedupe; losing
  it can cause re-execution (mitigated by idempotency keys and Conductor
  timeout/retry policy). Stale threshold must exceed maximum task execution
  time; config validation enforces `idempotency_stale_seconds >=
  max_task_seconds + 300` (default 1800s vs max task 900s). Local state must be
  protected by OS ACLs.
