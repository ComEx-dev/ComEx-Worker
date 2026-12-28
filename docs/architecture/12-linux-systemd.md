# W-12 — Linux systemd

**Component:** W-12 Linux systemd (unit generation, installation and host packaging).
**Status:** Per-instance unit rendering, install/uninstall/start/stop/status, dedicated service accounts, instance preflight, permission/CA diagnostics and local tests are implemented; live install/systemctl/journald/permission/crash/drain/multi-instance validation completed on Ubuntu 22.04 systemd 249 (test instances cleaned up); reboot recovery remains pending explicit target-host reboot authorization. Evidence markers: `[V]` verified source, `[A]` assumption, `[P]` proposed, `[O]` open/needs validation.

## 1. Component identifier and name

**W-12 — Linux systemd.** The Linux service packaging for ComEx-Worker: a generated systemd unit (and proposed template unit per instance), a dedicated system user, state/credential/CA/config paths, hardening, journald logging, restart policy, Unix permissions and install/uninstall scripts.

## 2. Purpose and business objective

- Run the worker supervisor on Linux hosts under systemd as a dedicated unprivileged service with automatic restart and graceful drain `[V]` v3 §10, `docs/architecture/architecture.md` Deployment topology.
- Keep state, secrets, config and logs on standard Linux paths with least-privilege permissions and systemd sandboxing `[V]` `services/linux/systemd.py`, `deploy/linux/install.sh` `[P]` hardening.
- Support multiple instances on one host through template units and isolated state/config/ports `[P]` W-10.
- Provide deterministic unit rendering, dry-run review, install/uninstall and status JSON for operators `[V]` `docs/operations/runbook.md` §5.

## 3. Scope and explicit non-scope

**In scope:** unit rendering and installation; service user/group; config/queries/CA/env/credential/state/log paths; systemd hardening; journald; Restart policy; template units for instances; Unix permissions; install/uninstall scripts; containers-versus-host guidance.
**Non-scope:** Windows SCM (W-11), Docker image/runtime (W-13), credential lifecycle/rotation on WM (W-03), Zscaler/CA trust content (W-14), SQL Server/ODBC installation (W-08), application runtime/supervision logic (W-05).

## 4. Responsibilities

| Area | Responsibility | Current implementation |
|---|---|---|
| Unit rendering | Render hardened `comex-worker@<instance>.service` from config | `services/linux/systemd.py` `render_unit` |
| Installation | Preflight siblings, create account/dirs, write unit, reload, enable/start | `install_service`; `deploy/linux/install.sh` |
| User/paths | Per-instance service account/group, config/env/state/credential/log dirs | `install_service`; `install.sh` |
| Secrets | Per-instance W-03 file default; `LoadCredential` static alternative | `credentials/store.py`; `systemd.render_unit`; `security/secrets.py` |
| Status/lifecycle | Per-instance status/start/stop/restart/uninstall | `services/linux/systemd.py`; `service` CLI |
| Hardening | `ProtectSystem=strict`, StateDirectory/LogsDirectory, capability/namespace/clock restrictions | `render_unit` |
| Logging | journald stdout/stderr with per-instance identifier + optional rotating file | `render_unit`, `observability/logging.py` |

## 5. Component architecture diagram

```mermaid
flowchart LR
  Ops[Operator: sudo ./deploy/linux/install.sh] --> USR[system user comex-worker]
  Ops --> DIRS[/etc/comex-worker, /opt/comex-worker, /var/lib/comex-worker, /var/log/comex-worker/]
  Ops --> UNIT[/etc/systemd/system/comex-worker@.service/]
  SYS[systemd PID 1] --> UNIT
  UNIT -->|User=comex-worker, StateDirectory, LoadCredential| SUP[comex-worker supervisor run]
  SUP --> WK[worker_process subprocesses]
  SUP --> STATE[(/var/lib/comex-worker/<instance>/registry.sqlite3)]
  SUP --> CTRL[127.0.0.1:<control_port>]
  SUP -->|stdout/stderr JSON| J[(journald)]
  SUP -->|HTTPS/1.1 via Zscaler| GW[APISIX/WM/Conductor]
  WK --> SQL[(SQL Server)]
  SUP --> ART[(artifact destinations)]
```

## 6. Internal module structure

| Module / file | Path | Behaviour |
|---|---|---|
| systemd helpers | `src/comex_worker/services/linux/systemd.py` | `UNIT_NAME = comex-worker.service`, `DEFAULT_ENV_FILE = /etc/comex-worker/comex-worker.env`, `DEFAULT_UNIT_DIR = /etc/systemd/system`; `render_unit`, `install_service`, `uninstall_service`, `service_status`, `_systemd_quote`, `default_executable` |
| Service dispatch | `src/comex_worker/services/manager.py` | Chooses systemd on Linux, SCM on Windows |
| CLI | `src/comex_worker/cli/app.py` | `service install [--dry-run] [--no-start] [--env-file] [--unit-dir]`, `service uninstall [--dry-run] [--unit-dir]`, `service status` |
| Install script | `deploy/linux/install.sh` | Root check, Python >= 3.12, creates `comex-worker` system user, dirs, config/queries/env templates, venv install, config validate, CA warning, calls `service install` |
| Uninstall script | `deploy/linux/uninstall.sh` | Disable/remove unit, `daemon-reload`; `PURGE=1` removes install/config/state/log and user |
| Example unit | `deploy/linux/comex-worker.service.example` | Illustrative only; CLI renders authoritative unit |
| Secrets | `src/comex_worker/security/secrets.py` | `file:` absolute path; `systemd:NAME` reads `$CREDENTIALS_DIRECTORY/NAME`; `env:` |
| Logging | `src/comex_worker/observability/logging.py` | JSON logs to stdout and optional rotating file; per-worker files |

## 7. External dependencies

- systemd (PID 1 on the host) and `systemctl`; root privileges for install/uninstall; `journalctl` for logs `[V]` `services/linux/systemd.py`.
- Dedicated system user/group (created by `install.sh` as `comex-worker`, shell `/usr/sbin/nologin`, system account) `[V]` `deploy/linux/install.sh`.
- Python >= 3.12 for install; venv under `/opt/comex-worker/venv`; ODBC Driver 18 + unixODBC installed by platform (not by `install.sh`); corporate CA bundle file `[V]` `install.sh`, `docs/operations/corporate-dependencies.md`.
- Filesystems supporting standard Unix ownership/modes and atomic `os.replace` within the state/destination root `[V]` `storage/manager.py`.
- No systemd in Docker containers; only outbound HTTPS/SQL and a loopback control listener are used `[V]` `supervisor/control.py`, `deploy/docker/` `[P]` W-13.

## 8. Interfaces and integration contracts

**Current unit (`render_unit`)**: per-instance concrete unit `comex-worker@<instance>.service`; `[Unit]` `Description=ComEx Worker Supervisor (<instance>)`, `Documentation=...`, `After=network-online.target`, `Wants=network-online.target`, `StartLimitIntervalSec=300`, `StartLimitBurst=5`; `[Service]` `Type=simple`, `User=<host.service_account or comex-worker[-<instance>]>`, `Group=...`, `EnvironmentFile=-/etc/comex-worker/<instance>.env`, `WorkingDirectory=<host.state_dir>`, `StateDirectory=comex-worker/<instance>` (`0700`), `LogsDirectory=comex-worker/<instance>` (`0750`), `ExecStart=<comex-worker>  supervisor run`, `Restart=on-failure`, `RestartSec=5`, `RestartPreventExitStatus=2`, `TimeoutStopSec=<shutdown_timeout_seconds + 15>`, `KillSignal=SIGTERM`, `KillMode=mixed`, journald stdout/stderr, `SyslogIdentifier=comex-worker-<instance>`, `LimitNOFILE=65536`, `UMask=0077`, `NoNewPrivileges=true`, `PrivateTmp=true`, `PrivateDevices=true`, `ProtectSystem=strict`, `ProtectHome=true`, kernel/clock/hostname/namespace/realtime restrictions, `CapabilityBoundingSet=`, `AmbientCapabilities=`, `SystemCallArchitectures=native`, explicit `ReadWritePaths=` for non-default state/log/artifact roots, optional `LoadCredential=<name>:<source>`, optional `MemoryMax=<memory_max_mb>M`, `WantedBy=multi-user.target` `[V]` `services/linux/systemd.py`, `services/instances.py`.
**Paths (defaults)**: unit `/etc/systemd/system/comex-worker@<instance>.service` (0644); env `/etc/comex-worker/<instance>.env` (0600 root:group); config `/var/lib/comex-worker/<instance>/.comex/config.yaml` (0640 root:group); queries `/etc/comex-worker/queries`; CA `/etc/comex-worker/trust/approved-ca-bundle.pem` or configured `conductor.ca_bundle`; venv `/opt/comex-worker/venv`; state `/var/lib/comex-worker/<instance>` (0700 service); credentials `/var/lib/comex-worker/<instance>/.comex/credentials/credential.json` (dir 0700, file 0600 service); artifacts under state or configured local roots; logs journald `comex-worker-<instance>` plus optional `/var/log/comex-worker/<instance>/comex-worker.log` `[V]` `install.sh`, `systemd.py`.
**CLI result contract**: `service install --dry-run` returns `{platform, dry_run, instance_id, unit_name, unit_path, config_path, env_file, state_dir, credential_path, credential_source, load_credential, service_account, service_group, control_port, unit_content, commands, start_after_install}`; live install sets `installed: true`; `service uninstall --dry-run` returns plan; `service start|stop|restart [--dry-run]` return `{unit_name, action, commands}`; `service status [--instance]` returns `{platform, supported, instance_id, unit, installed, load_state, active, sub_state, unit_file_state}` or `supported: false` when `systemctl` is unavailable (container/non-systemd) `[V]` `systemd.py`.
**Instance preflight**: `host.instance_id` matches `^[a-z0-9][a-z0-9-]{1,31}$` (default `default`); `service install` and `doctor` scan sibling `*.yaml`/`*.yml` configs in the config directory and fail on duplicate instance id, `state_dir`, `control_port` or credential path `[V]` `services/instances.py`, `observability/diagnostics.py`.
**Runtime controls**: `systemctl status|start|stop|restart comex-worker@<instance>.service`; `journalctl -u comex-worker@<instance>.service -o cat`; stop sends SIGTERM, supervisor drains workers and exits; systemd escalates after `TimeoutStopSec`; enablement makes instances recover after reboot; `/health` and `/metrics` remain loopback-only on the instance's unique `control_port` `[V]` `systemd.py`, `supervisor/control.py`, `docs/operations/runbook.md` §5.
**Credentials:** the worker API key is stored in the W-03 credential store (per-instance service-owned file default; writable for atomic hot-reload rotation) or supplied via `LoadCredential=<name>:<source>` with config ref `systemd:<name>`; service reads `$CREDENTIALS_DIRECTORY/<name>`. The renderer emits `LoadCredential` for `systemd:<name>` (source defaults to `/etc/comex-worker/credentials/<instance>/<name>` and can be set with `--credential-source`). `LoadCredential` is static/read-only and requires replacing the file and restarting the unit; no API key is written to the unit, env file, command line or journald `[V]` `security/secrets.py`, `credentials/store.py`, `systemd.py`.
**Concrete per-instance unit excerpt:**
```ini
[Unit]
Description=ComEx Worker Supervisor (sales-a)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Type=simple
User=comex-worker-sales-a
Group=comex-worker-sales-a
EnvironmentFile=-/etc/comex-worker/sales-a.env
WorkingDirectory=/var/lib/comex-worker/sales-a
StateDirectory=comex-worker/sales-a
StateDirectoryMode=0700
LogsDirectory=comex-worker/sales-a
LogsDirectoryMode=0750
ExecStart=/opt/comex-worker/venv/bin/comex-worker supervisor run
LoadCredential=comex-api-key:/etc/comex-worker/credentials/sales-a/comex-api-key
Restart=on-failure
RestartSec=5
RestartPreventExitStatus=2
TimeoutStopSec=45
KillSignal=SIGTERM
KillMode=mixed
StandardOutput=journal
StandardError=journal
SyslogIdentifier=comex-worker-sales-a
UMask=0077
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
ProtectClock=true
ProtectHostname=true
RestrictSUIDSGID=true
RestrictNamespaces=true
LockPersonality=true
CapabilityBoundingSet=
AmbientCapabilities=
SystemCallArchitectures=native
MemoryMax=4096M
```
StateDirectory creates `/var/lib/comex-worker/<instance>` owned by the service user with mode 0700; LogsDirectory creates the per-instance log directory; non-default state/log/artifact roots are added as `ReadWritePaths=`. Validate hardening directives with `systemd-analyze security` and a real doctor/task run `[O]`.

## 9. Data models and state transitions

**Systemd unit state:** `LoadState` / `ActiveState` / `SubState` / `UnitFileState` read via `systemctl show` `[V]` `systemd.py` `service_status`.
**Process lifecycle:** `STARTING -> IDLE <-> BUSY`, `DEGRADED` on Conductor failures, `DRAINING -> STOPPING -> STOPPED` on SIGTERM/stop; worker subprocesses are supervised with restart backoff; `UNHEALTHY/CRASHED` are supervisor/status derived states `[V]` `docs/architecture/architecture.md` Lifecycle states, `runtime/worker.py`, `supervisor/status.py`.
**Installation state:** live `service install` validates sibling preflight, creates the dedicated account/group if missing, prepares state/credential/log dirs with restrictive ownership, restricts config 0640 and env 0600, writes only its `comex-worker@<instance>.service` unit, runs `daemon-reload` and enables (and starts unless `--no-start`); uninstall disables and removes only that unit; `PURGE=1` in `uninstall.sh` removes only that instance's config/env/state/log and shared dirs/user only when no peer configs remain `[V]` `systemd.py`, `install.sh`, `uninstall.sh`.
**Installed files:** `/etc/systemd/system/comex-worker@<instance>.service` (0644), `/var/lib/comex-worker/<instance>/.comex/config.yaml` (0640 root:instance-group), `/etc/comex-worker/<instance>.env` (0600 root:instance-group), shared `/etc/comex-worker`, `queries`, `trust` directories root:root 0755 with query templates 0644 root:root (all peers need read access), venv root-owned non-writable, state `/var/lib/comex-worker/<instance>` (0700 service), credential dir per worker (0700) and file (0600 service; systemd `LoadCredential` copy is read-only `0400` owned by systemd and accepted only for the `systemd` store type) `[V]` `install.sh`, `systemd.py`, live `vm-hecvn` validation.
**Credentials:** per-instance default file `/var/lib/comex-worker/<instance>/.comex/credentials/credential.json` (`HOME` is the state dir for the service); `CredentialStore.default(config)` resolves `credential:default` from `host.instance_id`; file refs read at resolve time; `systemd:<name>` credentials are read-only and provided at service start; rotating them requires replacing the source and restarting the unit; the default writable file supports atomic hot-reload per ADR-0010 `[V]` `credentials/store.py`, `security/credentials.py`, `O` live rotation evidence.

## 10. Configuration and environment variables

| Setting | Default / example | Notes |
|---|---|---|
| `host.instance_id` | `default` | Matches `^[a-z0-9][a-z0-9-]{1,31}$`; unit/config/state/log/credential naming and sibling preflight `[V]` |
| `host.service_account` | `comex-worker` or `comex-worker-<instance>` | Unit `User=`; must match created user; `install.sh`/live `service install` create the dedicated account/group unless set `[V]` |
| `host.service_group` | same as account | Optional `Group=` `[V]` |
| `host.state_dir` | `/var/lib/comex-worker/<instance>` | `WorkingDirectory` and `StateDirectory=comex-worker/<instance>`; custom paths get `ReadWritePaths=` `[V]` |
| `host.queries_dir` | `/etc/comex-worker/queries` | Read-only templates `[V]` |
| `supervisor.control_port` | 8765 | Loopback; explicit and unique per host instance, preflight-checked `[V]` W-10 |
| `supervisor.shutdown_timeout_seconds` | 30 | `TimeoutStopSec` = value + 15 `[V]` |
| `supervisor.memory_max_mb` | 4096 (example) | Rendered `MemoryMax` only when set `[V]` |
| `logging.file` | `/var/log/comex-worker/<instance>/comex-worker.log` | Rotating file; journald also receives stdout; LogsDirectory per instance `[V]` |
| `supervisor.heartbeat_interval_seconds` / stale | 5 / 20 | Local supervisor heartbeat, not WM heartbeat `[V]` |
| env file | `EnvironmentFile=-/etc/comex-worker/<instance>.env` | Per-instance non-secret env; leading `-` tolerates missing file `[V]` |
| `HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE` | optional | Proxy/CA; put in env file or systemd drop-in; no secrets in YAML `[V]` `runbook.md` §7 `[P]` |
| `CREDENTIALS_DIRECTORY` | set by systemd when using credentials | Required for `systemd:NAME` refs `[V]` |
| `COMEX_SQL_PASSWORD` | optional secret | May use env/file/systemd credential; API key is never an env value `[V]` |

**Install script knobs:** `INSTANCE_ID`, `SERVICE_USER`, `SERVICE_GROUP`, `INSTALL_DIR`, `CONFIG_DIR`, `CONFIG_FILE`, `STATE_DIR`, `LOG_DIR`, `ENV_FILE`, `ARTIFACTS_DIR`, `QUERIES_DIR`, `CONFIG_SRC`, `QUERIES_SRC`, `WHEEL_PATH`, `SKIP_START`, `PYTHON_BIN` `[V]` `install.sh`; `INSTANCE_ID`/`PURGE` in `uninstall.sh`. CLI adds `service install|uninstall|start|stop|restart|status` per config and `--credential-source` `[V]`.

## 11. Authentication and authorization

- **Service identity:** dedicated non-root system user; unit `User=`; `host.service_account` checked by `doctor` against the actual identity; interactive root/user is not the trust boundary `[V]` `observability/diagnostics.py`, `docs/security/threat-model.md`.
- **Filesystem permissions:** config/state secret material readable only by service account/admins; state dir 0700; config 0640 root:group contains no secrets; env 0600; credential dir 0700/file 0600 service-owned; venv root-owned not writable by service; `doctor` verifies identity, state/config/credential permissions `[V]` `install.sh`, `systemd.py`, `diagnostics.py`.
- **systemd credentials:** `LoadCredential` files supplied by systemd are read-only to the unit; config uses `systemd:<name>`; renderer emits `LoadCredential=<name>:<source>` and `--credential-source` overrides the default source path; static rotation replaces source and restarts; the writable service-owned file is the default `[V]` `security/secrets.py`, `systemd.py`.
- **Local control:** loopback only; control token 0600; state dir restricted; no network authorization beyond token `[V]` `supervisor/control.py`.
- **Worker identity (target):** one API key issued per worker by WM enrollment; stored under `~/.comex/credentials/<instance>/workers/<worker_id>/` (service `HOME` is the state dir); rotation/revocation per worker; a service account compromise exposes that unit's workers; multiple independent identities require multiple units `[P]` W-03, W-10.
- **Least privilege units:** `NoNewPrivileges`, empty `CapabilityBoundingSet`/`AmbientCapabilities`, `ProtectSystem=strict`, `ProtectHome`, `PrivateTmp`, `PrivateDevices`, restricted namespaces/kernel/clock/hostname and `UMask=0077` `[V]` `systemd.py`; live compatibility `[O]`.

## 12. Error handling and failure scenarios

| Scenario | Behaviour | Status |
|---|---|---|
| Non-root `service install` | Raises `WorkerRuntimeError` (use `--dry-run`) | `[V]` `systemd.py` |
| `systemctl` unavailable (container) | `service status` returns `supported: false`; live install raises runtime error | `[V]` `systemd.py` `[P]` use Docker healthcheck |
| Missing env file | `EnvironmentFile=-` tolerated; missing secret refs fail config/start with `E_CONFIG` | `[V]` `systemd.py`, `secrets.py` |
| Config invalid | Process exits 2; `RestartPreventExitStatus=2` stops restart loops | `[V]` `systemd.py`, `core/errors.py` `[O]` real test |
| Supervisor crash | systemd restarts after `RestartSec=5`, bounded by `StartLimitBurst=5/300s`; worker processes also have supervisor exponential backoff. `RestartSteps`/`RestartMaxDelaySec` were removed because real systemd 249 (Ubuntu 22.04) ignores them with warnings | `[V]` `systemd.py`, `supervisor.py`; live verified 5.6 s crash recovery on systemd 249 `[V]` |
| Graceful stop | SIGTERM -> supervisor drains <= 30 s + 5 s grace -> systemd `TimeoutStopSec` 45 s -> SIGKILL | `[V]` code `[O]` real test |
| Worker crash/unhealthy | Supervisor restarts worker entry with jittered backoff; stale heartbeat marks `UNHEALTHY` | `[V]` `supervisor.py` |
| Credential rotation | Default file supports atomic hot reload per ADR-0010; static `LoadCredential`/file requires operator replace + unit restart | `[V]` `systemd.py`, `credentials/store.py` `[O]` live |
| Disk full / state write failure | Task fails with `E_RESOURCE_LIMIT`/`E_STORAGE`; registry writes may fail -> supervisor/worker errors; maintenance cleans expired artifacts | `[V]` `storage/manager.py`, `processing/artifacts.py` `[O]` SQLite disk full untested |
| Missing CA bundle | `TlsError` on HTTPS; service stays `DEGRADED`/retries; doctor `ca_bundle` fails with remediation; never disables verification | `[V]` `security/tls.py`, `diagnostics.py` |
| Unit overwritten | Per-instance units `comex-worker@<instance>.service`; duplicate instance id/state/port/credential preflight fails; uninstall leaves peers `[V]` `services/instances.py`, tests | `[V]`/`[O]` live multi-instance |
| Invalid instance name | Schema regex rejects invalid `host.instance_id`; `service status` rejects invalid instance id before unit lookup | `[V]` `core/config.py`, `systemd.py` |

## 13. Logging, monitoring and audit requirements

- `StandardOutput=journal`, `StandardError=journal`; JSON records from structlog go to journald with `SyslogIdentifier=comex-worker-<instance>`; `journalctl -u comex-worker@<instance>.service -o cat` reads them; API keys/secret values are never logged `[V]` `systemd.py`, `observability/logging.py`, `runbook.md` §5.
- Optional rotating file via `logging.file` (default max 10 MB x 5 backups; examples 20 MB x 10) with mode 0600; per-worker files `comex-worker-<worker>.log`; `comex-worker logs` reads file only and errors if no file configured, directing to journalctl `[V]` `logging.py`, `cli/app.py`.
- journald retention/rate limiting is host policy; no unit-level rate-limit tuning; central shipping via journald forwarder/syslog or file collector is a deployment choice `[V]` `runbook.md` §9 `[O]` approved collector.
- Metrics: loopback `/metrics` on instance control port; `comex-worker metrics` for the config; no host-wide aggregation `[V]` `supervisor/control.py`; target WM heartbeat `[P]`.
- Audit: local `executions`/`idempotency`/outbox; JSON log events with IDs; no append-only local audit log; host journald may be rotated; central WM audit does not cover host-local install events `[V]`/`[P]`.
- `doctor` should be run as the instance service user; evidence includes `service_account`, `instance_preflight`, `state_permissions`, `config_permissions`, `credential_permissions`, `ca_bundle` and proxy/DNS/TLS/clock checks `[V]` `runbook.md` §5, `diagnostics.py`.

## 14. Performance and resource constraints

- `LimitNOFILE=65536`, optional `MemoryMax` from `supervisor.memory_max_mb`; no CPU quota in unit; `TimeoutStopSec` tied to drain timeout `[V]` `systemd.py`.
- Supervisor max workers/concurrency/SQL connections validated per instance (`max_workers` default 8, `max_concurrent_tasks` 32, `max_sql_connections` 32) `[V]` `core/config.py`.
- Artifact/data limits per W-09; staging and registry on local disk; size state/log/artifact volumes for TTL and retention `[V]` `docs/architecture/architecture.md` `[P]` host sizing.
- Journald writes add minimal overhead; rotating file bounded; worker log files multiply by active worker entries `[V]` `logging.py`.
- Hardening directives (`ProtectSystem=strict`, `SystemCallFilter`, `RestrictAddressFamilies`) can affect ODBC/Python/native libraries; validate performance and compatibility with real `pyodbc`/ODBC 18 before enabling all `[P]` `[O]`.

## 15. Security considerations

- **Least privilege:** run as dedicated non-login system user; no root; capabilities dropped; `NoNewPrivileges`; target stricter sandbox (`ProtectSystem=strict`, `ProtectHome`, `PrivateDevices`, `RestrictNamespaces`, `RestrictRealtime`, `SystemCallArchitectures=native`, empty capability sets, `UMask=0077`, `ReadWritePaths` only for state/artifacts/log) `[V]` current partial `[P]` target.
- **Paths/perms:** config/queries/CA root-owned readable by group; state 0700 service; env/credentials 0600 or credential directory; venv not writable by service; unit 0644 root `[V]` `install.sh` `[P]` tighten.
- **Secrets:** prefer systemd credentials or 0600 files over env; env visible to root and same-user processes; redaction still applies; never put secrets in unit `ExecStart` or config dump `[V]` `security/secrets.py`, `cli/app.py` `[P]` `LoadCredential`.
- **Network:** outbound HTTPS/SQL only; no inbound ports; loopback control token; systemd `RestrictAddressFamilies` target must still permit AF_INET/AF_INET6/AF_UNIX used by DNS/ODBC/control `[V]` `supervisor/control.py` `[P]` `[O]`.
- **Integrity:** unit, venv and config root-owned; wheel/image source pinned and verified; config changes via change control; service account cannot modify executable/unit `[P]`.
- **Blast radius:** service account can read its own state/outbox/logs and SQL/API credentials; root can read everything; compromise limited to instance; host hardening/EDR remains `[V]` `docs/security/threat-model.md` `[P]` W-10 isolation.
- **Containers:** do not run systemd inside the worker container; no unit install in container; use W-13 read-only rootfs/secrets/healthcheck; `service status` reports no systemd `[V]` `systemd.py` `[P]` W-13.

## 16. Testing and acceptance criteria

**Existing evidence:** per-instance unit rendering (`StateDirectory`, `LogsDirectory`, `SyslogIdentifier`, `LoadCredential`, hardening, no secrets), `systemd-analyze verify` accepted the rendered unit locally (systemd 262), live-path simulated install/uninstall coexistence with peer survival, unique instance/path/port/credential preflight, start/stop/restart/status plans, per-instance credential path, permission/CA diagnostics, existing supervisor graceful drain/restart-backoff/health/metrics tests `[V]` `tests/unit/test_linux_systemd_instances.py`, `tests/unit/test_supervisor_service.py`, `tests/integration/test_doctor.py`, acceptance matrix row 8.
**Live validation 2026-12-26 (vm-hecvn, Ubuntu 22.04, systemd 249, isolated `val13`/`val14` instances, then cleaned up):** install via `deploy/linux/install.sh` created dedicated accounts, units, configs/env/state/credential dirs; `systemctl start/status` active/running; `/health` and `/metrics` served on per-instance loopback ports 18913/18914; `doctor --offline` healthy with `service_account`, `instance_preflight`, `state_permissions`, `config_permissions`/`credential_permissions` pass and no API-key material in JSON; `namei` showed state/credentials 0700 and credential 0600; journald `-t comex-worker-val13` captured 93 lines and `cw_` key count 0; graceful stop drained workers in 359 ms with `supervisor.stopping`/`worker.drain_requested`/`worker.stopped`/`supervisor.stopped` and exit 0; SIGKILL main recovered in 5596 ms with `NRestarts=1`; two instances coexisted and uninstalling val14 (`PURGE=1`) left val13 active/healthy; static `LoadCredential` worked after fixing the `0400` systemd credential mode; `systemd-analyze security` overall exposure 3.5 OK. Live findings fixed: systemd 249 ignores `RestartSteps`/`RestartMaxDelaySec` (removed), systemd delivers `LoadCredential` files as 0400 (store accepts read-only systemd mode), shared config/query dirs were chowned to one instance group (now root 0755/0644).
**Gaps (live-dependent, open):** real reboot recovery on a target host (explicit reboot authorization required; vm-hecvn only tested with services active and not rebooted); `ProtectSystem=strict`/syscall compatibility with pyodbc/ODBC 18, DNS and corporate proxy under real SQL traffic; upgrade/rollback live rehearsal; load under real task traffic `[O]`.
**Target acceptance criteria:** (1) install creates user/dirs/unit with expected modes and service starts under `comex-worker`; (2) `comex-worker --json doctor` under the service user passes connectivity/auth; (3) stop drains and exits within `TimeoutStopSec`; (4) kill/restart recovers with backoff; (5) reboot brings the service up; (6) two instance units run with separate state/ports; (7) secrets are delivered by credentials/files with 0600 permissions and never in unit/env logs; (8) `ProtectSystem=strict` passes a real extraction and S3/ODBC path; (9) uninstall default retains state/config while `PURGE=1` removes only documented paths `[P]`.

## 17. Architecture decisions and alternatives

- ADR-0005 chooses generated systemd units, dedicated user, hardening and journald `[V]` `docs/adr/0005-supervision-and-services.md`.
- Rendered unit via CLI over hand-written static unit: config-aware paths/user/limits and dry-run review; static example is illustrative only `[V]` `systemd.py`, `comex-worker.service.example`.
- Generated concrete per-instance units `comex-worker@<instance>.service` over a single template: each instance has its own account, state/config/port/credential and concurrency limits; install never overwrites a peer `[V]`.
- `StateDirectory`/`LogsDirectory` for systemd-owned state/log dirs and `ProtectSystem=strict`; `install.sh`/live install also prepare restrictive dirs for dev/custom paths and `ReadWritePaths=` covers non-default roots `[V]` `[O]` live.
- `Restart=on-failure` with `RestartSec=5`, `StartLimitBurst=5/300s` and `RestartPreventExitStatus=2` so config errors fail visibly instead of restart-looping; compatible with systemd 249+ `[V]` live.
- systemd credentials over env: renderer supports `LoadCredential` for `systemd:<name>`; the writable service-owned W-03 file remains the rotation-friendly default; no API key in env/unit/args `[V]` `[O]` live resolution.
- Alternatives rejected: supervisor without process manager (no restart/reboot), Docker for Linux hosts (different ops model), run as root (violates least privilege), systemd service with `DynamicUser` (harder persistent credentials/state and SQL/service identity) `[P]`.

## 18. Open questions and technical blockers

1. **Real host validation:** install/systemctl/journald/permissions/drain/crash-restart/multi-instance evidence executed on vm-hecvn (systemd 249); reboot recovery remains open pending explicit reboot authorization/change window `[V]`/`[O]`.
2. **Resolved by ADR-0010 (credential delivery):** default is the writable service-owned W-03 file `/var/lib/comex-worker/<instance>/.comex/credentials/credential.json` (`0700` dir/`0600` file owner `comex-worker`) supporting atomic hot-reload rotation without restart. systemd `LoadCredential` (`systemd:<name>`) is a static alternative only; its rotation requires operator file replacement + `systemctl restart`. [V]
3. **Hardening compatibility:** confirm `ProtectSystem=strict`, syscall/address-family filters with pyodbc/ODBC 18, DNS, proxy and Python; determine required `ReadWritePaths` for custom artifact roots `[O]`.
4. **Resolved by ADR-0010 (layout):** per-instance state is `/var/lib/comex-worker/<instance>`; legacy single-instance installs map to instance `default` and migrate/back up before switching. [V]
5. **Restart policy:** `RestartPreventExitStatus=2` and start limits are rendered; live verification of auth/TLS failure handling and no restart loop on credential failure remains `[O]`.
6. **Service user mismatch:** `install.sh`/live `service install` create the configured per-instance account/group and reject root; verify account creation and permissions on the target host `[V]`/`[O]`.
7. **Log file vs journald:** target default journald-only vs file handler; `comex-worker logs` only reads files; central collector choice `[O]`.
8. **Resolved by ADR-0010 (instance install):** `install.sh`/`service install` now use `comex-worker@<instance>.service`, `/etc/comex-worker/<instance>.yaml`, per-instance env/state/credential/log paths, sibling preflight and start/stop/restart/status/uninstall that leave peers healthy `[V]`; live multi-instance systemd validation remains `[O]`.
9. **Upgrade/rollback:** operator-driven per-instance workflow documented in runbook §5 (drain/stop, back up config/state and artifact, replace/install, doctor, start; rollback restores previous artifact/config/state and verifies doctor); venv swap/pip upgrade with state-schema compatibility `[V]` documented `[O]` live validation.
10. **Permissions tightening:** baseline documented (config 0640, env/credential file 0600, state/credential dir 0700, unit 0644) and `doctor` verifies state/config/credential permissions; live `stat`/`namei` and token/outbox/artifact checks under the service account remain `[O]`.

## 19. Dependencies on other architecture documents

- Host supervision/runtime: [architecture.md](architecture.md) (W-00), [05-worker-runtime.md](05-worker-runtime.md), [07-concurrency-resource-control.md](07-concurrency-resource-control.md), [11-windows-service.md](11-windows-service.md), [13-docker-runtime.md](13-docker-runtime.md).
- Multi-instance/template units: [10-multi-instance-management.md](10-multi-instance-management.md).
- Credentials/transport/connectivity: [03-credential-storage.md](03-credential-storage.md), [04-http-transport.md](04-http-transport.md), [14-zscaler-compatibility.md](14-zscaler-compatibility.md).
- Logging/errors/data: [15-logging-telemetry.md](15-logging-telemetry.md), [16-error-recovery.md](16-error-recovery.md), [09-large-data-processing.md](09-large-data-processing.md).
- Ops/security/acceptance: [../operations/runbook.md](../operations/runbook.md), [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md), [../security/threat-model.md](../security/threat-model.md), [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md), [../adr/0005-supervision-and-services.md](../adr/0005-supervision-and-services.md).
- Platform contracts (sibling repo): `ComEx-Conductor/docs/contracts/enrollment-contract.md`, `ComEx-Conductor/docs/contracts/heartbeat-contract.md`, `ComEx-Conductor/docs/architecture/08-credential-lifecycle.md`.

## 20. Component owner and implementation boundary

**Owner:** Cross-platform Packaging Agent (Linux systemd) with Worker Runtime Agent for supervisor behaviour; Linux platform team owns host OS, systemd version, package availability and service-account policy. **Implementation boundary:** ComEx-Worker owns `services/linux/systemd.py`, `deploy/linux/*`, Linux config examples and tests. ComEx-Conductor owns worker identity/credential contracts. Infrastructure/platform owns host installation, CA store, firewall/Zscaler policy and OS permissions outside the service dirs. This document is design and procedure only; no host changes were performed.
