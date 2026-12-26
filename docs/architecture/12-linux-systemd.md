# W-12 — Linux systemd

**Component:** W-12 Linux systemd (unit generation, installation and host packaging).
**Status:** Unit rendering, install/uninstall dry-run and status helpers are implemented and covered by Linux unit tests; real systemd installation on a target host is pending. Evidence markers: `[V]` verified source, `[A]` assumption, `[P]` proposed, `[O]` open/needs validation.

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
| Unit rendering | Render hardened `comex-worker.service` from config | `services/linux/systemd.py` `render_unit` |
| Installation | Write unit, daemon-reload, enable/start | `install_service`; `deploy/linux/install.sh` |
| User/paths | Dedicated system user, config/state/log/artifact dirs | `install.sh` |
| Secrets | Env/file/systemd credential refs; target `LoadCredential` | `security/secrets.py` `systemd:NAME` |
| Status | Read unit load/active/sub/unit-file state | `service_status`; `service status` CLI |
| Hardening | Sandboxing directives, resource limit | `render_unit`; target additions |
| Logging | journald stdout/stderr + optional rotating file | `render_unit`, `observability/logging.py` |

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

**Current unit (`render_unit`)**: `[Unit]` `Description=ComEx Worker Supervisor`, `Documentation=...`, `After=network-online.target`, `Wants=network-online.target`; `[Service]` `Type=simple`, `User=<host.service_account or comex-worker>`, optional `Group=<host.service_group>`, `EnvironmentFile=-<env_file>`, `WorkingDirectory=<host.state_dir>`, `ExecStart=<comex-worker> --config <config path> supervisor run`, `Restart=on-failure`, `RestartSec=5`, `TimeoutStopSec=<shutdown_timeout_seconds + 15>`, `KillSignal=SIGTERM`, `StandardOutput=journal`, `StandardError=journal`, `SyslogIdentifier=comex-worker`, `LimitNOFILE=65536`, `NoNewPrivileges=true`, `PrivateTmp=true`, `ProtectSystem=full`, `ProtectKernelTunables=true`, `ProtectControlGroups=true`, `RestrictSUIDSGID=true`, `LockPersonality=true`, optional `MemoryMax=<memory_max_mb>M`; `[Install]` `WantedBy=multi-user.target` `[V]` `services/linux/systemd.py`.
**Paths (current defaults)**: unit `/etc/systemd/system/comex-worker.service` (0644); env `/etc/comex-worker/comex-worker.env`; config `/etc/comex-worker/comex-worker.yaml` (0640 root:group); queries `/etc/comex-worker/queries`; CA `/etc/comex-worker/trust/approved-ca-bundle.pem`; venv `/opt/comex-worker/venv`; state `/var/lib/comex-worker`; artifacts `/var/lib/comex-worker/artifacts`; logs `/var/log/comex-worker/comex-worker.log` `[V]` `install.sh`, config examples.
**CLI result contract**: `service install --dry-run` returns `{platform, dry_run, unit_path, env_file, unit_content, commands, service_user}`; live install sets `installed: true`; `service uninstall --dry-run` returns plan; `service status` returns `{platform, supported, unit, installed, load_state, active, sub_state, unit_file_state}` or `supported: false` when `systemctl` is unavailable (container/non-systemd) `[V]` `systemd.py`.
**Runtime controls**: `systemctl status comex-worker`; `journalctl -u comex-worker -o cat`; stop sends SIGTERM, supervisor drains workers and exits; systemd kills after `TimeoutStopSec` `[V]` `systemd.py`, `docs/operations/runbook.md` §5.
**Credentials (target interface):** the worker API key is stored in the W-03 credential store (service-owned file default; writable for rotation) or supplied via `LoadCredential=<name>:/absolute/source` with config ref `systemd:<name>`; service reads `$CREDENTIALS_DIRECTORY/<name>`. `LoadCredential` is static/read-only and therefore requires restart to rotate; the writable W-03 file is the rotation-friendly default. Current renderer does not emit `LoadCredential=`; operators must add it manually or use file/env refs `[V]` `security/secrets.py` `[P]`.
**Instance template (proposed):** unit `comex-worker@.service`, enabled as `comex-worker@<instance>.service`; config `/etc/comex-worker/<instance>.yaml`; env `/etc/comex-worker/<instance>.env`; state `/var/lib/comex-worker/<instance>`; logs `/var/log/comex-worker/<instance>.log`; `SyslogIdentifier=comex-worker-%i`; `MemoryMax` per instance; `ExecStart` uses `--config /etc/comex-worker/%i.yaml supervisor run`; instance IDs limited to `^[a-z0-9][a-z0-9-]{1,31}$` `[P]` W-10. One systemd unit/service = one supervisor instance = one enrolled worker identity + API key; local `workers[]` entries inside the unit are task-execution entries sharing that credential; multiple independent identities require multiple units `[P]`.
**Target template unit excerpt:**
```ini
[Unit]
Description=ComEx Worker Supervisor (%i)
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Type=simple
User=comex-worker
Group=comex-worker
EnvironmentFile=-/etc/comex-worker/%i.env
WorkingDirectory=/var/lib/comex-worker/%i
StateDirectory=comex-worker/%i
StateDirectoryMode=0700
ExecStart=/opt/comex-worker/venv/bin/comex-worker --config /etc/comex-worker/%i.yaml supervisor run
LoadCredential=comex-api-key:/etc/comex-worker/credentials/%i/api-key
Restart=on-failure
RestartSec=5
RestartPreventExitStatus=2
TimeoutStopSec=45
KillSignal=SIGTERM
StandardOutput=journal
StandardError=journal
SyslogIdentifier=comex-worker-%i
NoNewPrivileges=true
PrivateTmp=true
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
UMask=0077
MemoryMax=4096M
```
StateDirectory creates `/var/lib/comex-worker/<instance>` owned by the service user with mode 0700; if a local artifact root lies outside it, add `ReadWritePaths=` for that approved path. `ProtectSystem=strict` needs `LogsDirectory=comex-worker` (or journald-only) if the configured log file is under `/var/log/comex-worker`. Validate hardening directives with `systemd-analyze security` and a real doctor/task run `[P]` `[O]`.

## 9. Data models and state transitions

**Systemd unit state:** `LoadState` / `ActiveState` / `SubState` / `UnitFileState` read via `systemctl show` `[V]` `systemd.py` `service_status`.
**Process lifecycle:** `STARTING -> IDLE <-> BUSY`, `DEGRADED` on Conductor failures, `DRAINING -> STOPPING -> STOPPED` on SIGTERM/stop; worker subprocesses are supervised with restart backoff; `UNHEALTHY/CRASHED` are supervisor/status derived states `[V]` `docs/architecture/architecture.md` Lifecycle states, `runtime/worker.py`, `supervisor/status.py`.
**Installation state:** install creates user/dirs/config/env/venv and writes unit; uninstall removes unit; `PURGE=1` removes paths/user; config/state/logs are retained otherwise `[V]` `install.sh`, `uninstall.sh`.
**Installed files:** `/etc/systemd/system/comex-worker.service` (0644), `/etc/comex-worker/comex-worker.yaml` (0640 root:group), `/etc/comex-worker/comex-worker.env` (0640 root:group current), queries/trust (0640), venv root-owned non-writable, state/log owned by service `[V]` `install.sh` `[P]` 0600/0700 tightening.
**Credentials:** file refs read at resolve time; systemd credentials are provided at service start; rotating a credential requires restart; no in-process reload `[V]` `security/secrets.py` `[O]`.

## 10. Configuration and environment variables

| Setting | Default / example | Notes |
|---|---|---|
| `host.service_account` | `comex-worker` (Linux example) | Unit `User=`; must match created user; install.sh always creates `SERVICE_USER` default `comex-worker` `[V]` |
| `host.service_group` | `comex-worker` | Optional `Group=` `[V]` |
| `host.state_dir` | `/var/lib/comex-worker` | `WorkingDirectory`; target `StateDirectory=comex-worker/%i` `[V]`/`[P]` |
| `host.queries_dir` | `/etc/comex-worker/queries` | Read-only templates `[V]` |
| `supervisor.control_port` | 8765 | Loopback; unique per host instance `[V]`/`[P]` W-10 |
| `supervisor.shutdown_timeout_seconds` | 30 | `TimeoutStopSec` = value + 15 `[V]` |
| `supervisor.memory_max_mb` | 4096 (example) | Rendered `MemoryMax` only when set `[V]` |
| `logging.file` | `/var/log/comex-worker/comex-worker.log` | Rotating file; journald also receives stdout `[V]` |
| `supervisor.heartbeat_interval_seconds` / stale | 5 / 20 | Local supervisor heartbeat, not WM heartbeat `[V]` |
| env file | `EnvironmentFile=-/etc/comex-worker/comex-worker.env` | Leading `-` means missing file is tolerated `[V]` |
| `HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE` | optional | Proxy/CA; put in env file or systemd drop-in; no secrets in YAML `[V]` `runbook.md` §7 `[P]` |
| `CREDENTIALS_DIRECTORY` | set by systemd when using credentials | Required for `systemd:NAME` refs `[V]` |
| `COMEX_WORKER_PASSWORD`, `COMEX_SQL_PASSWORD` | current secrets | Env file current; target API key should use `LoadCredential` `[V]`/`[P]` |

**Install script knobs:** `SERVICE_USER`, `INSTALL_DIR`, `CONFIG_DIR`, `STATE_DIR`, `LOG_DIR`, `ENV_FILE`, `CONFIG_SRC`, `QUERIES_SRC`, `WHEEL_PATH`, `SKIP_START`, `PYTHON_BIN` `[V]` `install.sh`; `PURGE` in `uninstall.sh`. Target adds per-instance/credential options `[P]`.

## 11. Authentication and authorization

- **Service identity:** dedicated non-root system user; unit `User=`; `host.service_account` checked by `doctor` against the actual identity; interactive root/user is not the trust boundary `[V]` `observability/diagnostics.py`, `docs/security/threat-model.md`.
- **Filesystem permissions:** config/state secret material readable only by service account/admins; state dir 0700 target; config 0640 root:group contains no secrets; env/credentials 0600/0640; venv root-owned not writable by service `[V]` `install.sh` `[P]` tightens.
- **systemd credentials:** `LoadCredential` files supplied by systemd are read-only to the unit; config uses `systemd:<name>`; prefer this over environment for the target API key and SQL password `[P]`; `security/secrets.py` `[V]` support exists, renderer support missing `[O]`.
- **Local control:** loopback only; control token 0600; state dir restricted; no network authorization beyond token `[V]` `supervisor/control.py`.
- **Worker identity (target):** one API key issued per supervisor instance (systemd unit) by WM enrollment, shared by its local `workers[]` entries; stored per service credential; rotation/revocation per instance; a service account compromise exposes that instance only; multiple independent identities require multiple units `[P]` W-03, W-10.
- **Least privilege units:** `NoNewPrivileges`, dropped capabilities, restricted namespaces/tmp and read-only system `[V]` current partial `[P]` target strict hardening.

## 12. Error handling and failure scenarios

| Scenario | Behaviour | Status |
|---|---|---|
| Non-root `service install` | Raises `WorkerRuntimeError` (use `--dry-run`) | `[V]` `systemd.py` |
| `systemctl` unavailable (container) | `service status` returns `supported: false`; live install raises runtime error | `[V]` `systemd.py` `[P]` use Docker healthcheck |
| Missing env file | `EnvironmentFile=-` tolerated; missing secret refs fail config/start with `E_CONFIG` | `[V]` `systemd.py`, `secrets.py` |
| Config invalid | Process exits 2; `Restart=on-failure` retries; default start limit eventually fails | `[V]` `core/errors.py`; target `RestartPreventExitStatus=2` `[P]`/`[O]` |
| Supervisor crash | systemd restarts after 5 s; workers stopped by supervisor/OS; loops until start limit | `[V]` `systemd.py`, `supervisor.py` `[O]` real test |
| Graceful stop | SIGTERM -> supervisor drains <= 30 s + 5 s grace -> systemd `TimeoutStopSec` 45 s -> SIGKILL | `[V]` code `[O]` real test |
| Worker crash/unhealthy | Supervisor restarts worker entry with jittered backoff; stale heartbeat marks `UNHEALTHY` | `[V]` `supervisor.py` |
| Password/credential rotation | Restart service after updating credential file/env; old credential fails closed until restart | `[V]` `runbook.md` §10; target atomic credential swap `[P]` |
| Disk full / state write failure | Task fails with `E_RESOURCE_LIMIT`/`E_STORAGE`; registry writes may fail -> supervisor/worker errors; maintenance cleans expired artifacts | `[V]` `storage/manager.py`, `processing/artifacts.py` `[O]` SQLite disk full untested |
| Missing CA bundle | `TlsError` on HTTPS; service stays `DEGRADED`/retries; doctor fails with remediation; never disables verification | `[V]` `security/tls.py`, `conductor/client.py` |
| Unit overwritten | `service install` always writes `comex-worker.service`; a second instance overwrites the first | `[V]` `systemd.py` `[O]` W-10 |
| Invalid instance name | Template unit specifier could be abused; target regex validation required before unit write | `[P]` `[O]` |

## 13. Logging, monitoring and audit requirements

- `StandardOutput=journal`, `StandardError=journal`; JSON records from structlog go to journald with `SyslogIdentifier=comex-worker` (target `comex-worker-%i`); `journalctl -u comex-worker -o cat` reads them `[V]` `systemd.py`, `observability/logging.py`, `runbook.md` §5.
- Optional rotating file via `logging.file` (default max 10 MB x 5 backups; examples 20 MB x 10) with mode 0600; per-worker files `comex-worker-<worker>.log`; `comex-worker logs` reads file only and errors if no file configured, directing to journalctl `[V]` `logging.py`, `cli/app.py`.
- journald retention/rate limiting is host policy; no unit-level rate-limit tuning; central shipping via journald forwarder/syslog or file collector is a deployment choice `[V]` `runbook.md` §9 `[O]` approved collector.
- Metrics: loopback `/metrics` on instance control port; `comex-worker metrics` for the config; no host-wide aggregation `[V]` `supervisor/control.py`; target WM heartbeat `[P]`.
- Audit: local `executions`/`idempotency`/outbox; JSON log events with IDs; no append-only local audit log; host journald may be rotated; central WM audit does not cover host-local install events `[V]`/`[P]`.
- `doctor` should be run as the service user (`sudo -u comex-worker ... doctor --json`); evidence includes `service_account` check `[V]` `runbook.md` §5, `diagnostics.py`.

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

**Existing evidence:** unit rendering contains hardening and no secrets; install/uninstall dry-run plans; unsupported platform tests; CLI tests for service commands; acceptance matrix says Linux unit rendering/dry-run/status tests exist but actual systemd installation is pending `[V]` `tests/unit/test_supervisor_service.py`, `docs/architecture/acceptance-matrix.md` row 8, `runbook.md` §5.
**Gaps:** real `systemctl enable --now` installation on a target Linux host; dedicated user and ACL/permission check; `LoadCredential` delivery and `systemd:` secret resolution; service stop/drain timeout; crash restart; reboot; template instance units; `journalctl` evidence; `ProtectSystem=strict`/syscall filter compatibility; upgrade/rollback `[O]`.
**Target acceptance criteria:** (1) install creates user/dirs/unit with expected modes and service starts under `comex-worker`; (2) `doctor --json` under the service user passes connectivity/auth; (3) stop drains and exits within `TimeoutStopSec`; (4) kill/restart recovers with backoff; (5) reboot brings the service up; (6) two instance units run with separate state/ports; (7) secrets are delivered by credentials/files with 0600 permissions and never in unit/env logs; (8) `ProtectSystem=strict` passes a real extraction and S3/ODBC path; (9) uninstall default retains state/config while `PURGE=1` removes only documented paths `[P]`.

## 17. Architecture decisions and alternatives

- ADR-0005 chooses generated systemd units, dedicated user, hardening and journald `[V]` `docs/adr/0005-supervision-and-services.md`.
- Rendered unit via CLI over hand-written static unit: config-aware paths/user/limits and dry-run review; static example is illustrative only `[V]` `systemd.py`, `comex-worker.service.example`.
- Target template unit `comex-worker@.service` over generated per-instance units: less duplication and correct systemd instance semantics; generated unit remains for single default `[P]`.
- `StateDirectory` over manual dir creation: systemd-owned state, correct ownership and `ProtectSystem=strict`; current `install.sh` manual dirs remain for compatibility `[P]` `[O]`.
- `Restart=on-failure` with `RestartSec=5`; target adds `RestartPreventExitStatus=2`/start-limit awareness so config errors fail visibly instead of restart-looping `[P]` `[O]`.
- systemd credentials over env: restricts secret exposure; requires source files and CLI/renderer support; env/file fallback remains for development `[P]` `[O]`.
- Alternatives rejected: supervisor without process manager (no restart/reboot), Docker for Linux hosts (different ops model), run as root (violates least privilege), systemd service with `DynamicUser` (harder persistent credentials/state and SQL/service identity) `[P]`.

## 18. Open questions and technical blockers

1. **Real host validation:** no executed systemd install/reboot/drain evidence; must run on an approved Linux host (evidence matrix row 8) `[O]`.
2. **Resolved by ADR-0010 (credential delivery):** default is the writable service-owned W-03 file `/var/lib/comex-worker/<instance>/credentials/credential.json` (`0700` dir/`0600` file owner `comex-worker`) supporting atomic hot-reload rotation without restart. systemd `LoadCredential` (`systemd:<name>`) is a static alternative only; its rotation requires operator file replacement + `systemctl restart`. [V]
3. **Hardening compatibility:** confirm `ProtectSystem=strict`, syscall/address-family filters with pyodbc/ODBC 18, DNS, proxy and Python; determine required `ReadWritePaths` for custom artifact roots `[O]`.
4. **Resolved by ADR-0010 (layout):** per-instance state is `/var/lib/comex-worker/<instance>`; legacy single-instance installs map to instance `default` and migrate/back up before switching. [V]
5. **Restart policy:** exact exit codes to prevent restart (`2`, auth/TLS vs transient network) and start-limit values; verify no restart loop on credential failure `[O]`.
6. **Service user mismatch:** `install.sh` creates `comex-worker` but unit `User=` comes from `host.service_account`; install should validate or create the configured user `[V]`/`[O]`.
7. **Log file vs journald:** target default journald-only vs file handler; `comex-worker logs` only reads files; central collector choice `[O]`.
8. **Resolved by ADR-0010 (instance install):** extend `install.sh`/`service install` to `comex-worker@<instance>.service` with `/etc/comex-worker/<instance>.yaml` and per-instance paths/credential; avoid overwriting existing units. [V] W-10 implementation task.
9. **Upgrade/rollback:** versioned venv swap or in-place pip upgrade with backup and state schema compatibility `[O]`.
10. **Permissions tightening:** document exact `chmod/chown` baseline and verify with `stat`/`namei`; ensure token/outbox/artifacts protected `[O]`.

## 19. Dependencies on other architecture documents

- Host supervision/runtime: [architecture.md](architecture.md) (W-00), [05-worker-runtime.md](05-worker-runtime.md), [07-concurrency-resource-control.md](07-concurrency-resource-control.md), [11-windows-service.md](11-windows-service.md), [13-docker-runtime.md](13-docker-runtime.md).
- Multi-instance/template units: [10-multi-instance-management.md](10-multi-instance-management.md).
- Credentials/transport/connectivity: [03-credential-storage.md](03-credential-storage.md), [04-http-transport.md](04-http-transport.md), [14-zscaler-compatibility.md](14-zscaler-compatibility.md).
- Logging/errors/data: [15-logging-telemetry.md](15-logging-telemetry.md), [16-error-recovery.md](16-error-recovery.md), [09-large-data-processing.md](09-large-data-processing.md).
- Ops/security/acceptance: [../operations/runbook.md](../operations/runbook.md), [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md), [../security/threat-model.md](../security/threat-model.md), [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md), [../adr/0005-supervision-and-services.md](../adr/0005-supervision-and-services.md).
- Platform contracts (sibling repo): `ComEx-Conductor/docs/contracts/enrollment-contract.md`, `ComEx-Conductor/docs/contracts/heartbeat-contract.md`, `ComEx-Conductor/docs/architecture/08-credential-lifecycle.md`.

## 20. Component owner and implementation boundary

**Owner:** Cross-platform Packaging Agent (Linux systemd) with Worker Runtime Agent for supervisor behaviour; Linux platform team owns host OS, systemd version, package availability and service-account policy. **Implementation boundary:** ComEx-Worker owns `services/linux/systemd.py`, `deploy/linux/*`, Linux config examples and tests. ComEx-Conductor owns worker identity/credential contracts. Infrastructure/platform owns host installation, CA store, firewall/Zscaler policy and OS permissions outside the service dirs. This document is design and procedure only; no host changes were performed.
