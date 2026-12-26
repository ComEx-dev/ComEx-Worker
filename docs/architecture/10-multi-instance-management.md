# W-10 — Multi-Instance Management

**Component:** W-10 Multi-Instance Management (ComEx-Worker host packaging and operations).
**Status:** Single-instance service/CLI, supervisor-managed multi-worker support, Linux per-instance systemd units/accounts/paths/preflight, and Docker per-instance Compose support exist; Windows multi-instance service mechanics and live host validation remain pending. Evidence markers: `[V]` verified source, `[A]` assumption, `[P]` proposed, `[O]` open/needs validation.

## 1. Component identifier and name

**W-10 — Multi-Instance Management.** The conventions and tooling that let one Windows, Linux or Docker host run several independent worker instances, each with its own enrolled worker identity/credential, configuration, state directory, service registration, control port and concurrency budget, while sharing common host metadata. Multiple local `workers[]` entries inside one instance are task-execution entries under that single instance identity and share its credential; they are not separate enrolled workers. `[P]`

## 2. Purpose and business objective

- Run multiple enrolled workers on one corporate host without a second machine and without sharing identities `[V]` v3 §10 (fixed URLs and multi-instance requirement).
- Isolate failures, upgrades and credentials per instance so one bad instance, credential rotation or config error does not stop the others `[P]`.
- Give operators one inventory and predictable service/port/log/state naming for Windows, Linux and Docker `[P]`.
- Keep host-level capacity bounded: total concurrency, SQL connections, disk and memory must fit the host `[V]` `core/config.py` `validate_configuration`, `supervisor.max_*` `[P]`.

## 3. Scope and explicit non-scope

**In scope:** multi-instance naming and paths; per-instance config/state/log/credential/control-port/service names; common `host_id`; per-instance registration, rotation and deregistration; CLI inventory and lifecycle; per-instance upgrade/rollback; failure isolation; Windows/Linux/Docker mapping.
**Non-scope:** the internal lifecycle of multiple worker entries under one instance (existing supervisor-managed multi-worker mode, W-05/W-07; they share that instance's single credential); Docker orchestration and image contents (W-13); enrollment/WM server state machine and API contracts (ComEx-Conductor); Windows service mechanics (W-11), systemd unit rendering (W-12), Zscaler connectivity (W-14).

**Terminology.** **Instance** = one supervisor process with one config, one state dir, one OS service/container, one local control port and one enrolled worker identity + API key `[P]`. **Worker entry** = one `workers[]` element inside an instance; the supervisor spawns one Python worker process per entry with its own local `worker.id`, task types and concurrency, but all entries under one supervisor are task-execution entries under the instance's single enrolled identity and share its API key `[V]` `supervisor/supervisor.py`, `core/config.py` `WorkerConfig` / `[P]` identity unit. Multiple independent identities on one host therefore require multiple instances/services/containers, each with its own enrollment, state dir, control port, service name, credential and limits.

## 4. Responsibilities

| Area | Responsibility | Current / target |
|---|---|---|
| Instance identity | Unique instance key per host; common `host_id` metadata | Target `host.instance_id` plus explicit `host.id` `[P]` |
| Config | One config file per instance with distinct state/log/control/credential paths | Current config is per file; no instance key `[V]` |
| State | Separate `state_dir` (registry, host identity, token, temp artifacts, lock) | Current one supervisor per `state_dir` via lock `[V]` |
| Service | Unique unit/service/container name per instance | Current service names hard-coded `[V]` `services/linux/systemd.py`, `services/windows/scm.py` |
| Control listener | Unique loopback port per instance | Current configurable `supervisor.control_port` default 8765, no uniqueness check `[V]` |
| Credential | Own API key + server-issued worker ID per instance; rotation/revocation independent; `workers[]` entries inside the instance share it | Current one Basic `conductor.username/password_ref` per config `[V]`; target APISIX API key + enrollment `[P]` |
| Capacity | Per-instance concurrency and connection limits; documented host total | Current per-instance checks only `[V]`; host total advisory `[O]` |
| Registration | Each instance runs its own enrollment/rotation | Current `worker register` is local config only `[V]`; target top-level `register` `[P]` |
| Inventory | List instances, versions, state, service, ports, worker IDs (no secrets) | Not implemented `[P]` |
| Upgrade/rollback | Drain, stop, replace artifact/config, doctor, roll back on failure per instance | No automated procedure `[P]` |

## 5. Component architecture diagram

```mermaid
flowchart LR
  subgraph Host[One host - shared host_id]
    I1[instance sales-a] --> C1[config sales-a.yaml]
    I1 --> S1[supervisor - lock + state dir + registry]
    I2[instance sales-b] --> C2[config sales-b.yaml]
    I2 --> S2[supervisor - lock + state dir + registry]
    S1 --> W1[worker entries + concurrency budget]
    S2 --> W2[worker entries + concurrency budget]
    S1 -. 127.0.0.1:8765 .-> L1[health / metrics]
    S2 -. 127.0.0.1:8766 .-> L2[health / metrics]
  end
  W1 -->|apikey key A + canonical worker A| G[APISIX / WM adapter]
  W2 -->|apikey key B + canonical worker B| G
  G --> C[Conductor OSS]
  W1 --> SQL[(SQL Server read-only)]
  W2 --> SQL
```

## 6. Internal module structure

| Module | Path | Relevant behaviour |
|---|---|---|
| Config | `src/comex_worker/core/config.py` | `host.id`, `host.state_dir`, `host.service_account/group`, `supervisor.control_port`, workers/capacity invariants; target `host.instance_id` |
| Host identity | `src/comex_worker/core/identity.py` | `state_dir/host.json`; configured `host.id` must match persisted; generates `host-<16 hex>` otherwise |
| Supervisor | `src/comex_worker/supervisor/supervisor.py` | Per-instance singleton lock `supervisor.lock`, child processes, control server, worker-level restarts |
| Control | `src/comex_worker/supervisor/control.py` | Loopback listener, per-start token `state_dir/control.token`, `/health`, `/metrics`, `/status`, `/workers/<id>/<action>`, `/shutdown` |
| Launcher | `src/comex_worker/supervisor/launcher.py` | `ensure_supervisor` starts a detached supervisor for the given config when no supervisor answers |
| Registry | `src/comex_worker/registry/store.py` | `state_dir/registry.sqlite3` (WAL), host/worker rows, executions, idempotency, outbox, artifacts |
| Services | `src/comex_worker/services/manager.py`, `linux/systemd.py`, `windows/scm.py`, `windows/service.py` | OS registration, status, uninstall; fixed names today |
| CLI | `src/comex_worker/cli/app.py` | Per-config commands; target instance commands |
| Secrets | `src/comex_worker/security/secrets.py` | `env:`, `file:`, `systemd:`, `dpapi:` refs; target per-instance API-key storage in W-03 |
| Observability | `src/comex_worker/observability/logging.py`, `diagnostics.py` | Log path/worker log naming, doctor identity check against `host.service_account` |

## 7. External dependencies

- OS service manager: Windows SCM (one service per instance registration), systemd (template or per-instance unit), or Docker Compose service per instance `[V]` `services/`, `deploy/docker/`; target naming `[P]`.
- Filesystem and local TCP loopback: separate state directories with restrictive permissions; unique loopback control ports on a host; containers each have their own network namespace so port 8765 can repeat inside containers `[V]` `supervisor/control.py`, `deploy/docker/*.yml` `[P]`.
- Worker Management and APISIX (target): enrollment, heartbeat, runtime adapter and API keys; one credential per instance `[P]` ComEx-Conductor contracts.
- Conductor OSS worker routes and SQL Server resources (shared or per-instance) `[V]` `docs/architecture/architecture.md`.

## 8. Interfaces and integration contracts

**Current config fields used for isolation.** `host.id`, `host.state_dir`, `host.service_account`, `host.service_group`, `supervisor.control_enabled`, `supervisor.control_port`, `supervisor.max_workers`, `supervisor.max_concurrent_tasks`, `supervisor.max_sql_connections`, `logging.file`, `conductor.username`, `conductor.password_ref`, `workers[].id` `[V]` `core/config.py`, `config/examples/*.yaml`.

**Target config additions (proposed).** `host.instance_id` matching `^[a-z0-9][a-z0-9-]{1,31}$`, used for service name, paths and logs; `host.id` set explicitly to one stable host identity shared by all instances; per-instance credential stored outside YAML (W-03); optional `credential_ref`/`worker_id` resolved from the credential store `[P]`. Target `conductor` config moves from Basic `username`/`password_ref` to API-key credential + fixed base URL (W-04; contract).

**Current vs target CLI.**

| Capability | Current `[V]` | Target `[P]` |
|---|---|---|
| Start/stop/drain one instance | `supervisor run` via service; `worker start/stop/restart/drain` targets supervisor | `service`/`instance` commands accept `--config` or `--instance` |
| Enroll | `worker register <id>` only appends to local `servers.<name>.workers` | `comex-worker register` (top-level) per config/instance; rename/deprecate `worker register` |
| Deregister | none | `comex-worker unregister` per instance |
| Rotate | manual password change | `comex-worker register --rotate` per instance |
| Inventory | `host status`, `worker list` for one config | `comex-worker instance list|status` across config dir |
| Service | `service install|uninstall|status` fixed names | per-instance install/uninstall/status |
| Upgrade/rollback | wheel/venv or image change manually | `instance upgrade|rollback` per instance with doctor gate |

**Service/unit names (proposed).** Linux `comex-worker@<instance>.service` (template) with config `/etc/comex-worker/<instance>.yaml`; Windows service `ComExWorker-<instance>` with per-instance config pointer and `COMEX_WORKER_CONFIG`; Docker service `comex-worker-<instance>` (one container each) `[P]`. The existing installers must not create a second unit/service with the same name; today `service install` always writes `comex-worker.service` / installs `ComExWorker`, so a second `service install` overwrites/collides `[V]` `services/linux/systemd.py` `UNIT_NAME`, `services/windows/scm.py` `SERVICE_NAME` `[O]`.

**Registration per instance.** Target enrollment flow is per enrolled worker identity (one per supervisor instance): `comex-worker register` uses the config's instance and returns `worker_id`, `api_key`, `server_url`, `credential_version` (contract: ComEx-Conductor enrollment contract). Each instance must use a distinct API key and worker ID; keys are never copied between instances. Local `workers[]` entries inside the instance do **not** enroll separately and share the instance's credential. Runtime polls from any entry carry the instance's key and the server-issued `worker_id`; the adapter derives the canonical worker from the authenticated consumer and maps `workerid` to that instance `[P]` ComEx-Conductor architecture §§10-13, runtime contract.

**Heartbeat metadata.** One heartbeat loop per supervisor instance; target heartbeat body carries `worker_version`, `platform`, `state`, `active_tasks`, `capacity` (instance-level aggregates across its local `workers[]` entries), and optional instance metadata only `instance_id`, `host_id`, `service_name` (strict schema; `hostname`/`entry_count` are not accepted fields); server timestamps and `server_time`/`heartbeat_interval_seconds`/`offline_after_seconds`/`rotation_requested`/`min_worker_version`/`contract_version`/`upgrade_required` in the response `[V]` heartbeat contract / `[P]` brief §17. Host identity is self-reported metadata, not proof of host. Platform enum `docker` is reported explicitly for Docker containers (not host-detected `linux`). `[V]` contract / `[P]`

## 9. Data models and state transitions

**Identity records.** `host.json`: `{host_id, hostname, os_name, created_at}` in each instance's `state_dir`; with one shared explicit `host.id`, every instance stores the same `host_id` and updates hostname independently `[V]` `core/identity.py`. `instance_id` is proposed config/inventory metadata; it is not currently persisted `[O]`.

**Instance lifecycle (proposed):** `defined` (config present) -> `installed` (service/container registered) -> `enrolled` (credential active) -> `running` -> `draining` -> `stopped`; failure paths `enrolled -> revoked` (credential), `running/stopped -> failed` (service/doctor), `installed -> removed` (uninstall). The runtime keeps its own `STARTING/IDLE/BUSY/DEGRADED/DRAINING/STOPPING/STOPPED` worker states and supervisor `UNHEALTHY/CRASHED` states `[V]` `core/constants.py`, `supervisor/status.py`.

**Inventory (proposed).** Operator-visible record per instance: `instance_id`, `host_id`, `config_path`, `state_dir`, `service_name`, `control_port`, `worker_id` (if enrolled), `version`, `platform`, `desired_state`, `last_health`. Inventory contains no API key, SQL password or SQL text; credentials remain in per-instance stores `[P]`.

## 10. Configuration and environment variables

| Platform | Config path (proposed) | State dir | Logs | Service name |
|---|---|---|---|---|
| Linux host | `/etc/comex-worker/<instance>.yaml` | `/var/lib/comex-worker/<instance>` | journald `comex-worker-<instance>` plus optional `/var/log/comex-worker/<instance>.log` | `comex-worker@<instance>.service` |
| Windows host | `C:\ProgramData\ComEx\Worker\instances\<instance>\comex-worker.yaml` | `...\instances\<instance>\state` | `...\instances\<instance>\logs\comex-worker.log` and Event Log | `ComExWorker-<instance>` |
| Docker | each container mounts `/etc/comex-worker/comex-worker.yaml` read-only | named volume per container `/var/lib/comex-worker` | Docker stdout/logs plus optional volume `/var/log/comex-worker` | compose service `comex-worker-<instance>` |

**Constraints (must hold per identity unit on a host):** one supervisor instance/service/container per enrolled worker identity; unique `instance_id`; unique `state_dir`; unique loopback `control_port` for host processes (default 8765, choose e.g. 8765+offset; containers may each use 8765 internally); unique service/unit/container name; distinct log files; one worker ID/API key per instance (shared by that instance's `workers[]` entries); separate credential store path; only one supervisor per state dir (OS lock). `host.id` must be the same explicit value for all instances and must match each persisted `host.json`; a mismatch fails closed (`refusing to fork identity`) `[V]` `core/identity.py`, `supervisor/lock.py`.

**Capacity:** each instance enforces `len(workers) <= supervisor.max_workers`, `sum(concurrency) <= supervisor.max_concurrent_tasks`, and `sum(pool maxima per worker/resource) <= supervisor.max_sql_connections` at load, scale and startup `[V]` `core/config.py`, `supervisor/status.py`. There is no cross-instance semaphore; the operator must allocate host CPU/memory/disk/SQL connections so the sum across instances fits the host and DBA limits `[V]` `docs/architecture/architecture.md` Known architectural limits `[O]` for an enforced host total.

**Environment:** instance service environment carries its own `--config` path and, on Windows, `COMEX_WORKER_CONFIG` or pointer; target API key comes from per-instance credential store (file/systemd credential/DPAPI/Docker secret mount); proxy/CA env (`HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE`) may be shared at host level; never put keys in shared host environment `[P]` (W-03, W-14).

**Example per-instance config shape (target; full example in config examples):**
```yaml
host:
  id: win-host-01
  instance_id: sales-a
  state_dir: C:/ProgramData/ComEx/Worker/instances/sales-a/state
supervisor:
  control_port: 8765
  max_concurrent_tasks: 4
workers:
  - id: sales-a-1
    task_types: [comex.sql.extract]
    resources: [sales-reporting]
    policies: {sales-reporting: sales-readonly}
    concurrency: 4
```

## 11. Authentication and authorization

- **Per-instance identity unit:** target one issued API key + canonical server-issued worker ID per supervisor instance, shared by all its local `workers[]` entries; enrollment is per instance and human-approved via Cloudflare Access; each instance key has an independent APISIX consumer `worker-<uuid>-v<N>` and independent rotation/revocation `[P]` ComEx-Conductor architecture §§6, 8-11; ADR-0002/0005/0006/0007. Multiple independent identities on one host require multiple instances/services/containers, each with its own enrollment, state dir, control port, service name, credential and limits.
- **No shared credential across instances:** current configs can each use a distinct Basic `conductor.username`/`password_ref`; the target removes Basic for worker runtime and forbids sharing one API key across instances (sharing within one instance's `workers[]` entries is by design) `[V]` `core/config.py`, `docs/adr/0007-authorization-and-trust.md` `[P]`.
- **Local authorization:** loopback control requires `X-Comex-Token` (`state_dir/control.token`, 0600, rotated each supervisor start); worker actions via loopback only; state/credential files protected by OS ACLs/service account `[V]` `supervisor/control.py`, `docs/security/threat-model.md`.
- **Registration authorization:** top-level `register` is unauthenticated at request; approval happens in the authenticated browser; rotation/unregister present the current API key `[P]` enrollment contract. `comex-worker` never sends keys in query strings or URLs `[P]`.
- **Separation:** an instance's API key cannot poll another instance's worker ID; the WM adapter enforces consumer→worker mapping and task ownership `[P]` C-10; local duplicate `worker.id` across instances is prevented by distinct configs and canonical IDs but not currently enforced by a host-wide check `[O]`.

## 12. Error handling and failure scenarios

| Scenario | Behaviour | Status |
|---|---|---|
| Two supervisors same `state_dir` | Second fails with `ConflictError` (`Another supervisor already holds this host lock`) | `[V]` `supervisor/supervisor.py` |
| Two host instances same `control_port` | Second fails to bind; startup error; current message from control server | `[V]` code; add preflight check `[P]` |
| `host.id` differs from persisted `host.json` | Config error, refuses to start | `[V]` `core/identity.py` |
| One instance crashes | Its supervisor restarts its worker entries with backoff; other instances unaffected (separate processes/state); shared host resources still shared | `[V]` supervisor code `[O]` multi-instance host validation |
| One credential revoked | Only that instance enters auth failure/DEGRADED; re-enroll or rotate that instance; other instances keep polling | `[P]` target behavior, `[O]` |
| Disk full on shared volume | All instances on that volume can fail staging/registry writes; per-destination/min-free checks only per worker | `[V]` `storage/manager.py` `[O]` host-level guard |
| Config/version mismatch | Parse/validation error exits 2; service manager restart loop; fix config | `[V]` `core/config.py`, `core/errors.py` |
| Failed upgrade of one instance | Drain/stop, replace artifact, doctor fails -> rollback previous artifact and restore config; state schema must match | `[P]`; no automation yet |
| State schema downgrade | Registry refuses different `schema_version`; rollback across schema versions unsafe | `[V]` `registry/store.py` `[O]` migration policy |

## 13. Logging, monitoring and audit requirements

- Per-instance log destination and per-instance service identifier; log records include `worker_id` and (target) `host_id`, `instance_id` context `[V]` `runtime/worker.py` binds `host_id`, `worker_id`; `[P]` add `instance_id` `[O]`.
- Metrics are served per instance on its loopback control port `/metrics`; CLI `comex-worker --config <instance> metrics` reads one instance. No aggregated host metrics exist `[V]` `supervisor/control.py`, `cli/app.py` `[P]` inventory aggregation.
- Target WM heartbeat is per instance; liveness and capacity are visible in WM registry; local supervisor health remains instance-local `[P]` heartbeat contract.
- Inventory/audit events (install, upgrade, rollback, unregister) should be recorded in the local registry or operator log without secrets; no current audit command `[P]`.
- Operator inspection: `comex-worker --config <path> host status`, `worker list`, `service status`, `logs`; target `instance list/status` `[V]` runbook §8 `[P]`.

## 14. Performance and resource constraints

- Per-instance concurrency and SQL connection pools are bounded and validated (`max_workers`, `max_concurrent_tasks`, `max_sql_connections` defaults 8/32/32) `[V]` `core/config.py`.
- Windows: `supervisor.memory_max_mb` is currently rendered only into systemd `MemoryMax`; Windows service has no equivalent worker limit `[V]` `services/linux/systemd.py`, `services/windows/scm.py` `[O]`.
- Linux: one `MemoryMax` per instance (from `memory_max_mb`) in the unit; Docker: `mem_limit`/`cpus` per container `[V]` `deploy/docker/*.yml` `[P]` per-instance systemd.
- Host total capacity is operator-allocated, not enforced centrally; recommend a documented budget: sum of instance concurrency <= host CPU-derived target, sum of pool maxima <= DBA-approved connections, sum of artifact limits/staging <= shared disk free minus reserve `[P]` `[O]`.
- Each instance has its own Python processes, SQLite registry and control listener; overhead scales per instance; prefer one instance with multiple worker entries when one enrolled identity and shared config are acceptable (the entries share that instance's credential) `[A]` and when policy allows; a second independent identity requires a second instance/service/container.
- Startup/detach: `ensure_supervisor` spawns a detached process for the given config; on multi-instance hosts always pass the intended `--config` (target `--instance`) `[V]` `supervisor/launcher.py`.

## 15. Security considerations

- **Least privilege per instance:** each service account/container UID can read only its own config, credential and state; shared directories must not allow cross-instance credential reads; Windows ACLs and Linux 0700 service dirs `[P]` `[O]` W-11/W-12.
- **Credential isolation:** API keys stored per instance; never in config YAML, shared environment, inventory, logs or CLI output; rotation swaps only that instance; revocation removes only that consumer `[P]` W-03; current Basic password refs are per config but may be shared by operators `[V]` `core/config.py`.
- **Host identity is metadata only:** `host_id`/`instance_id` are self-reported and do not authenticate the host; worker identity is the issued API key `[V]` brief §42, ADR-0006 `[P]`.
- **Local control:** loopback bind `127.0.0.1` only, token per start, 0600; no CORS; no secrets in responses `[V]` `supervisor/control.py`, `docs/security/threat-model.md`.
- **State/outbox sensitivity:** `registry.sqlite3` holds pending updates (which may contain inline task output) and execution metadata; protect as sensitive; backups encrypted/access-controlled `[V]` `docs/adr/0003-local-registry-idempotency-outbox.md` `[P]` retention/backup policy.
- **Docker:** one container per instance, no published ports, read-only rootfs, distinct state volumes, secrets mounted per container; never share state volume across instances `[V]` `deploy/docker/*.yml` `[P]` instance compose (W-13).
- **Supply chain/version:** pin wheel/image versions and verify before upgrade; `min_worker_version` enforcement by WM prevents revoked/old protocol use `[P]` contract `[O]`.

## 16. Testing and acceptance criteria

**Existing evidence:** config invariants for unique worker IDs and host capacity; instance lock prevents duplicate supervisors; supervisor e2e runs two worker processes with distinct PIDs; host status/config tests; systemd render/uninstall dry-run; Windows service plan test `[V]` `tests/unit/test_supervisor_service.py`, `tests/e2e/test_supervisor_e2e.py`, `tests/unit/test_config.py`, `docs/architecture/acceptance-matrix.md` rows 4-7, 8.
**Gaps:** two independent supervisors on one host with distinct state/config/control ports; two services/units on one host; port collision detection; inventory command; per-instance enrollment/rotation; upgrade/rollback; shared host disk exhaustion; per-instance ACL isolation. None were found verified `[O]`.
**Target acceptance criteria:** (1) installing a second instance on the same host creates distinct service/name/config/state/port without overwriting the first; (2) both instances enroll separately and appear as distinct worker IDs; (3) stopping/revoking one leaves the other ready; (4) stale lock/port error is clear; (5) `instance list` reports both without secrets; (6) upgrade of one instance does not restart the other; (7) host_id/instance_id are consistent in logs/heartbeats; (8) reboot brings up desired-running instances `[P]`.

## 17. Architecture decisions and alternatives

- ADR-0005 establishes per-host supervisor, singleton lock, per-worker subprocesses and loopback control; this doc extends the unit of isolation to separate supervisors/instances for separate identities `[V]` `docs/adr/0005-supervision-and-services.md`.
- **Decision [P]:** an instance (one supervisor, one OS service or container) is the unit of enrolled worker identity, credential, state, service name and control port isolation; local `workers[]` entries remain the unit of task types/concurrency and share the instance identity and API key. Multiple independent identities on one host require multiple instances/services/containers, each with its own enrollment, state dir, control port, service name, credential and limits. This avoids one process per task type while keeping one key per identity.
- **Alternatives:** (a) one supervisor with many worker entries sharing one credential for one identity (retained; simplified identity model, entries are not separately enrolled); (b) one container/service per worker entry for one identity (maximum isolation, more overhead; not required); (c) one instance per independent identity (required); (d) VM/separate host per identity (stronger host isolation, not required).
- **Alternative service naming:** fixed names with manual duplication (unsafe, overwrites) vs instance-parameterized/host-template units (chosen target) `[P]`.
- **Host identity sharing:** independent `host.json` in each state dir creates distinct `host-*` IDs when `host.id` is null; target requires explicit shared `host.id` for multi-instance hosts `[P]` `[O]` or a shared host identity file (more coupling).

## 18. Open questions and technical blockers

1. **Resolved by ADR-0010:** `host.instance_id` matches `^[a-z0-9][a-z0-9-]{1,31}$`, defaults to `default` for legacy single-instance configs and is required/non-default for a second instance; service/unit/container names derive from it. `host.id` stays the shared explicit host metadata. [V]
2. **Resolved by ADR-0010:** one pywin32 service per instance, parameterized by service name/config pointer/account; each instance uses a dedicated least-privilege local service account with loaded profile and own ACL/DPAPI scope. [V]
3. **Resolved by ADR-0010:** `supervisor.control_port` is explicit and unique per host-local instance (default 8765); no auto allocation; `service install`/`doctor` preflight scans sibling instance configs for duplicates. Containers may each use 8765 internally. [V]
4. **Resolved by ADR-0010:** distinct dedicated service account per independent instance (e.g. `svc-comex-<instance>`); sharing one account across identities is not the default because it weakens ACL/DPAPI isolation. [V]
5. **Resolved by ADR-0010:** CLI inventory is a host-local config-directory scan; Worker Management is the source of truth for enrolled identity/lifecycle/liveness; no extra host inventory file. [V]
6. **Resolved by ADR-0010:** operator-driven per-instance CLI upgrade/rollback (drain/stop, backup state/config, replace, doctor, start; rollback previous snapshot); no WM-triggered upgrade in v1. [V]
7. **Resolved by ADR-0010:** keep per-instance config invariants plus a documented host CPU/memory/disk/SQL budget with `doctor` advisory sum; no cross-instance semaphore or enforced host quota in v1. [V]
8. **Resolved in issue #6:** `worker register` is retired; `worker add` is the local-list command and top-level `register` is reserved for enrollment. [V]

Resolved (canonical identity unit): one enrolled worker identity + one API key per supervisor instance/service/container; local `workers[]` entries are task-execution entries sharing that instance identity/credential; independent identities on one host require separate instances. `[P]`

## 19. Dependencies on other architecture documents

- Master and runtime: [architecture.md](architecture.md) (W-00), [05-worker-runtime.md](05-worker-runtime.md), [06-task-execution.md](06-task-execution.md), [07-concurrency-resource-control.md](07-concurrency-resource-control.md).
- CLI: [01-cli-design.md](01-cli-design.md); registration: [02-registration-client.md](02-registration-client.md); credential storage: [03-credential-storage.md](03-credential-storage.md); transport: [04-http-transport.md](04-http-transport.md).
- Platform services: [11-windows-service.md](11-windows-service.md), [12-linux-systemd.md](12-linux-systemd.md), [13-docker-runtime.md](13-docker-runtime.md).
- Data/logs/errors: [09-large-data-processing.md](09-large-data-processing.md), [15-logging-telemetry.md](15-logging-telemetry.md), [16-error-recovery.md](16-error-recovery.md).
- Connectivity: [14-zscaler-compatibility.md](14-zscaler-compatibility.md); ops: [../operations/runbook.md](../operations/runbook.md); threat model: [../security/threat-model.md](../security/threat-model.md); acceptance: [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md); ADRs: [../adr/0005-supervision-and-services.md](../adr/0005-supervision-and-services.md), [../adr/0007-authorization-and-trust.md](../adr/0007-authorization-and-trust.md).
- Platform contracts (sibling repo): `ComEx-Conductor/docs/contracts/worker-runtime-contract.md`, `ComEx-Conductor/docs/contracts/heartbeat-contract.md`, `ComEx-Conductor/docs/contracts/enrollment-contract.md`, `ComEx-Conductor/docs/architecture/10-runtime-authorization.md`, `ComEx-Conductor/docs/architecture/08-credential-lifecycle.md`.
- Local contracts: [../contracts/README.md](../contracts/README.md), [../contracts/consumer-compatibility.md](../contracts/consumer-compatibility.md).

## 20. Component owner and implementation boundary

**Owner:** Worker Runtime Agent with Cross-platform Packaging Agent (ComEx-Worker); operations/platform owner for host service accounts, ports and disk. **Implementation boundary:** ComEx-Worker owns instance config/CLI/supervisor/service naming, host-local inventory and per-instance upgrade scripts. ComEx-Conductor owns worker identities, enrollment/rotation/revocation, WM registry/heartbeats and gateway consumers. `comex-infrastructure` owns host-level service accounts, policy and OS baselines and is not modified here. This document is design/contracts only; no code or deployment changes were made.
