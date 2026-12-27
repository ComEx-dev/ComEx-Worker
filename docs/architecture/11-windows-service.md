# W-11 — Windows Service

**Component:** W-11 Windows Service (pywin32 SCM host on Windows worker hosts).
**Status:** Per-instance Windows service packaging, DPAPI credential paths, ACL verification, Event Log source registration, preflight and doctor checks are implemented and covered by local Linux tests with Windows plans/fakes; no real Windows SCM/DPAPI/reboot validation is recorded. Evidence markers: `[V]` verified source, `[A]` assumption, `[P]` proposed, `[O]` open/needs validation.

## 1. Component identifier and name

**W-11 — Windows Service.** The pywin32 service host that runs the ComEx-Worker supervisor (`supervisor run`) under a dedicated least-privilege Windows account, with SCM recovery, per-service config pointer, Event Log integration, DPAPI/file secret access and install/uninstall/upgrade/rollback procedures.

## 2. Purpose and business objective

- Run the worker unattended on corporate Windows machines as a real service rather than an interactive process or task `[V]` v3 §10.
- Survive host reboot and process crash, and drain active work cleanly on stop `[V]` `docs/architecture/architecture.md` Deployment topology, `supervisor/supervisor.py`.
- Run under a dedicated non-admin identity with secrets protected at rest and readable only by that identity/admins `[V]` `docs/security/threat-model.md`, `core/config.py` `host.service_account` `[P]` ACLs.
- Give operators deterministic install, upgrade, rollback, status and verification procedures; provide real Windows evidence (not Linux-only claims) `[P]` `[O]`.

## 3. Scope and explicit non-scope

**In scope:** pywin32 service class and SCM registration; service account selection and least privilege; config pointer; DPAPI/file/env secret access; ACL hardening; Event Log; failure recovery actions; install/uninstall/upgrade/rollback scripts; multi-instance service naming; reboot/verification tests.
**Non-scope:** Linux systemd (W-12), Docker (W-13), Zscaler/CA trust (W-14), credential lifecycle/rotation policy on WM (W-03/ComEx-Conductor), enrollment contract, SQL Server/ODBC installation internals beyond dependency check, application-level worker scheduling (W-05).

## 4. Responsibilities

| Area | Responsibility | Current implementation |
|---|---|---|
| Service runtime | Host `Supervisor.run()` under SCM; respond to stop with drain | `services/windows/service.py` `ComexWorkerService` |
| Registration | Create service, start type, display/description, recovery actions | `services/windows/scm.py` `install_service` |
| Config resolution | Fixed config for CLI; pointer file under ProgramData for the service host | `services/windows/scm.py` `resolve_service_config_path` |
| Account | Dedicated account from `host.service_account`; password only via SCM install | `scm.py`, `deploy/windows/install-service.ps1` |
| Secrets | Resolve refs; DPAPI decrypt | `security/secrets.py` `_resolve_dpapi` |
| Logging | JSON stdout/file + Windows Event Log (WARNING+) + servicemanager messages | `observability/logging.py`, `service.py` |
| Operations | Install deps/config/CA, install/configure/start/stop/restart/status/uninstall/verify | `deploy/windows/*.ps1` |

## 5. Component architecture diagram

```mermaid
flowchart LR
  Admin[Elevated operator PowerShell] -->|icacls, credit prompt, service install| SCM[Windows SCM]
  SCM --> PS[pythonservice.exe] --> CLS[ComexWorkerService SvcDoRun]
  CLS --> CFG[resolve config: service-config.json]
  CFG --> YAML[comex-worker.yaml]
  CLS --> LOG[configure_logging: file + Event Log]
  CLS --> ID[load_or_create_host_identity]
  CLS --> SUP[Supervisor run]
  SUP --> WK[worker_process subprocesses]
  SUP --> REG[(state_dir/registry.sqlite3)]
  WK -->|dpapi/file/env refs| SEC[SecretResolver]
  WK -->|HTTPS/1.1 via Zscaler| GW[APISIX/WM/Conductor]
  WK --> SQL[(SQL Server)]
  CLS -->|service start/error messages| EVT[(Windows Event Log Application)]
  SUP --> CTRL[127.0.0.1 control port]
```

## 6. Internal module structure

| Module | Path | Behaviour |
|---|---|---|
| Service | `src/comex_worker/services/windows/service.py` | `ComexWorkerService(ServiceFramework)` reads the SCM service name from `args[0]` (`ComExWorker-<instance>`), resolves the per-instance config pointer, logs with `instance_id`/`service_name` context, and re-raises fatal failures so SCM recovery actions apply; `SvcStop` reports stop pending with a drain wait hint, calls `supervisor.request_shutdown`, sets stop event |
| SCM helper | `src/comex_worker/services/windows/scm.py` | Per-instance service name `ComExWorker-<instance>`, paths under `%PROGRAMDATA%\ComEx\Worker\instances\<instance>`, config pointer `service-config.json`, ACL apply/verify (`icacls`), Event Log source registration, sibling-instance preflight, install/start/stop/restart/status/uninstall/upgrade/rollback |
| Manager | `src/comex_worker/services/manager.py` | Platform dispatch to Windows SCM or Linux systemd |
| CLI | `src/comex_worker/cli/app.py` | `service install [--dry-run] [--no-start]`, `uninstall`, `start`, `stop`, `restart`, `status`, `preflight`, `upgrade [--no-start] [--backup-dir]`, `rollback --backup-dir` |
| Secrets | `src/comex_worker/security/secrets.py` | `dpapi:/absolute/path` decrypt via `win32crypt.CryptUnprotectData`; machines without Windows raise config error |
| Logging | `src/comex_worker/observability/logging.py` | `logging.event_log` attaches `NTEventLogHandler('ComEx-Worker')` at WARNING on Windows; JSON formatter |
| Config | `src/comex_worker/core/config.py` | `host.service_account`, `logging.event_log`, paths; `host.service_group` is rendered only for Linux |
| Scripts | `deploy/windows/install-deps.ps1`, `install-service.ps1`, `configure-service.ps1`, `configure-corporate-ca.ps1`, `start-service.ps1`, `stop-service.ps1`, `restart-service.ps1`, `status-service.ps1`, `uninstall-service.ps1`, `upgrade-service.ps1`, `rollback-service.ps1`, `verify-connectivity.ps1` | Install/verify/lifecycle operations with per-instance defaults; elevation checks |

## 7. External dependencies

- Windows Service Control Manager and administrative elevation for install/uninstall/recovery changes `[V]` `install-service.ps1`, `scm.py`.
- `pywin32>=308` on Windows, providing `pythonservice.exe` under the interpreter's `Scripts` directory `[V]` `pyproject.toml`, `scm.py` `_pythonservice_exe`.
- 64-bit Python 3.12+ and Microsoft ODBC Driver 18 for SQL Server (installed by `install-deps.ps1` from an approved MSI when missing); reboot may be required (MSI exit 3010) `[V]` `install-deps.ps1`.
- Dedicated AD/local service account with logon-as-service right; read access to config/CA/secret files; modify access to state/log/artifact dirs; no local admin in steady state `[V]` `docs/operations/runbook.md` §4, `docs/operations/corporate-dependencies.md` `[P]` enforced ACLs.
- DPAPI (current resolver `CryptUnprotectData` user-scope; target service-account-scoped protection under the dedicated account per ADR-0009, with user-vs-machine scope tracked in W-03 open questions) for secrets, Windows Event Log, corporate CA store `[V]` `security/secrets.py`, `docs/operations/runbook.md`.

## 8. Interfaces and integration contracts

**SCM registration:** per-instance service name `ComExWorker-<instance>`, display name `ComEx Worker Supervisor (<instance>)`, description `ComEx secure outbound worker supervisor`, executable `<python_prefix>\Scripts\pythonservice.exe`, Python class `comex_worker.services.windows.service.ComexWorkerService` (pywin32 stores `PythonClass` per SCM service key and passes the service name as `args[0]`), start type automatic (`SERVICE_AUTO_START`), account = `host.service_account` (dedicated non-admin account required by preflight; LocalSystem/SYSTEM/Administrators rejected), password = `COMEX_WINDOWS_SERVICE_PASSWORD` in the install process environment `[V]` `scm.py`. Recovery actions: restart after 5 s, 15 s, 60 s, then no action; reset period 86400 s (`SERVICE_CONFIG_FAILURE_ACTIONS`) `[V]` `scm.py` `_configure_recovery`.
**Config pointer:** `%PROGRAMDATA%\ComEx\Worker\instances\<instance>\service-config.json` written atomically by `service install` with `{ "instance_id": "<instance>", "config_path": "<absolute path>" }`; the CLI reads the fixed `~/.comex/config.yaml`; missing/invalid/mismatched pointer fails service start with `WorkerRuntimeError` `[V]` `scm.py` `resolve_service_config_path`, `write_service_config_pointer`.
**CLI/service status:** `sc.exe query <name>` and `sc.exe qc <name>` parsed for state/start type/account; JSON result fields `platform`, `instance_id`, `service_name`, `config_pointer`, `installed`, `state`, `start_type`, `service_account`, `detail` `[V]` `scm.py` `service_status`; `service install --dry-run` prints a plan without changing SCM `[V]`.
**ACLs:** config/state/credential/log/queries/trust paths receive inheritance-removed ACLs (Administrators/SYSTEM full, service account read/execute on queries/trust/pointer, modify where runtime/enrollment needs it) via `icacls`; install verifies ACLs and `doctor` fails closed on missing managed paths, inherited entries on managed directories and over-broad/unexpected entries `[V]` `scm.py` `apply_acls`, `verify_acls`.
**Control plane:** no network inbound listener; only loopback control `127.0.0.1:<supervisor.control_port>` with `X-Comex-Token` from `state_dir/control.token` (0600), same as other platforms `[V]` `supervisor/control.py`.
**Event Log:** Application log, source `ComEx-Worker`, WARNING+ JSON records when `logging.event_log: true`; start info and fatal service errors via `servicemanager.LogMsg`/`LogErrorMsg` `[V]` `observability/logging.py`, `service.py`. Event source registration and event IDs are not verified `[O]`.
**Scripts contract (current):**

| Script | Inputs | Effect / verification |
|---|---|---|
| `install-deps.ps1` | `-InstallRoot` (`C:\Program Files\ComEx\Worker`), `-ConfigDir` (`C:\ProgramData\ComEx\Worker`), `-Instance` (default `default`), `-PythonExe`, `-OdbcMsiPath`, `-WheelPath` | Verifies Python 3.12 x64, installs ODBC 18 MSI if missing, creates venv, installs wheel/repo, creates per-instance directories and copies example config/query templates into `instances\<instance>`; no ACL/DPAPI step (service install does) `[V]` |
| `install-service.ps1` | `-ConfigPath` (`C:\ProgramData\ComEx\Worker\comex-worker.yaml`), `-InstallRoot`, optional `-Credential` | Validates config, reads `service_account` from YAML, prompts credential if needed, sets `COMEX_WINDOWS_SERVICE_PASSWORD`, invokes `service install`, restores env, prints status; must be elevated `[V]` |
| `configure-service.ps1` | `-ServiceName` (default `ComExWorker`) | Sets automatic startup and `sc.exe failure reset= 86400 actions= restart/5000/restart/15000/restart/60000` `[V]` |
| `configure-corporate-ca.ps1` | `-CertificatePath`, `-Thumbprint`, `-BundleTarget` | Verifies thumbprint, imports into `LocalMachine\Root`, copies PEM bundle; does not set `conductor.ca_bundle` `[V]` |
| `start-service.ps1` / `stop-service.ps1` / `restart-service.ps1` | `-ServiceName`, timeout 60 s | Start/stop/restart with `WaitForStatus` `[V]` |
| `status-service.ps1` | `-ServiceName`, `-ConfigPath`, `-InstallRoot` | Prints `Get-Service` and `service status` JSON; exits 3 if not installed `[V]` |
| `verify-connectivity.ps1` | `-ConfigPath`, `-InstallRoot`, `-Credential`, `-OutputFile` | Runs `doctor` as the service credential via a temporary scheduled task (`RunLevel Limited`), or locally; returns 1 if unhealthy `[V]` |
| `uninstall-service.ps1` | `-Instance`, config path | Stops and removes service registration and pointer; does not remove config/state `[V]` `scm.py` |
| `upgrade-service.ps1` | `-Instance`, config path, optional `-BackupDir`, `-NoStart` | Runs `service upgrade` (drain/stop, backup config/state, restart or leave stopped) `[V]` `scm.py` |
| `rollback-service.ps1` | `-Instance`, config path, `-BackupDir`, optional `-NoStart` | Runs `service rollback` (stop, restore config/state, restart or leave stopped) `[V]` `scm.py` |

**Target multi-instance names (implemented, live validation pending):** service `ComExWorker-<instance>`, display `ComEx Worker Supervisor (<instance>)`, config pointer `%PROGRAMDATA%\ComEx\Worker\instances\<instance>\service-config.json`, config `...\instances\<instance>\comex-worker.yaml`, state `...\instances\<instance>\state`; `install-service.ps1`/`scm.py` accept the instance and write per-instance pointers; preflight rejects duplicate instance ids, state dirs, credential paths and control ports across sibling instance configs; no second service overwrites the first `[V]` `[O]` (W-10). One enrolled worker identity + one API key belongs to one Windows service/supervisor instance; local `workers[]` entries inside that service are task-execution entries sharing its credential; multiple independent identities require multiple services `[V]`.

## 9. Data models and state transitions

**SCM states:** standard Windows service states (`START_PENDING`, `RUNNING`, `STOP_PENDING`, `STOPPED`, etc.) through `win32serviceutil.ServiceFramework`; `SvcStop` reports `SERVICE_STOP_PENDING`, signals the asyncio supervisor shutdown, then returns; `SvcDoRun` blocks on `asyncio.run(runner())` until supervisor exits `[V]` `service.py`.
**Worker runtime states inside the service:** supervisor lifecycle `STARTING -> RUNNING -> STOPPING -> STOPPED`; per-worker `STARTING/IDLE/BUSY/DEGRADED/DRAINING/STOPPING/STOPPED` plus supervisor-derived `UNHEALTHY/CRASHED` `[V]` `supervisor/supervisor.py`, `supervisor/status.py`, `core/constants.py`.
**Config pointer state:** per-instance pointer written via temp file + `os.replace` before SCM registration; removed on uninstall `[V]` `scm.py`.
**State files:** `state_dir/host.json` (host identity), `state_dir/registry.sqlite3` (+ WAL), `state_dir/supervisor.lock`, `state_dir/control.token` (0600 on POSIX), `state_dir/tmp/artifacts`, artifacts under destination roots `[V]` `core/identity.py`, `registry/store.py`, `supervisor/lock.py`, `supervisor/control.py`, `storage/manager.py`.
**Credential state:** current `conductor.password_ref`/`resource.password_ref` references resolve at runtime; `dpapi:/absolute/path` uses `CryptUnprotectData` user-scope for the running account (current [V]). The worker API-key credential is protected for the dedicated per-instance service account (user-scope DPAPI per ADR-0010) at `%USERPROFILE%\.comex\credentials\<instance>\credential.json.dpapi` (the service account's `USERPROFILE`; `default` has no `<instance>` folder); enrollment (`comex-worker register`) creates it under the service account and `doctor` verifies a DPAPI protect/unprotect roundtrip `[V]` `credentials/store.py`, `cli/app.py`, `observability/diagnostics.py`, `[O]` live. Credentials are excluded from backups; recovery is re-enrollment `[V]` `scm.py`.

## 10. Configuration and environment variables

| Setting | Value / default | Notes |
|---|---|---|
| `host.state_dir` | Windows example `C:/ProgramData/ComEx/Worker/state` | Must be writable by service account; contains sensitive registry/outbox `[V]` |
| `host.queries_dir` | `C:/ProgramData/ComEx/Worker/queries` | Read-only templates `[V]` |
| `host.service_account` | e.g. `CORP\svc-comex-worker` | Used for SCM registration and doctor identity check `[V]` |
| `host.service_group` | not used on Windows | Rendered only in systemd `[V]` `services/linux/systemd.py` |
| `logging.event_log` | `true` in Windows example | Enables Event Log handler on Windows `[V]` |
| `logging.file` | `C:/ProgramData/ComEx/Worker/logs/comex-worker.log` | Rotating file; WARNING+ also Event Log `[V]` |
| `supervisor.memory_max_mb` | 4096 in example | Enforced only in systemd `MemoryMax`; not enforced on Windows `[V]` `[O]` |
| `USERPROFILE` | user profile root | Fixed CLI config path is `%USERPROFILE%\.comex\config.yaml` `[V]` |
| `COMEX_WINDOWS_SERVICE_PASSWORD` | transient | Service-account password for `service install`; read by `scm.py`, set/cleared by `install-service.ps1`; never store in files `[V]` |
| `COMEX_WORKER_PASSWORD`, `COMEX_SQL_PASSWORD` | current Basic/SQL secrets | Env refs; target API key credential store replaces worker password `[V]`/`[P]` |
| `HTTPS_PROXY`, `NO_PROXY`, `SSL_CERT_FILE` | optional/shared | Proxy/CA settings; never secrets in YAML `[V]` `runbook.md` §7 `[P]` service env |

**Target configuration:** per-instance `host.instance_id`; API key + worker ID stored outside YAML via DPAPI/file credential ref (W-03); Windows service account identity matches device/credential store; Event Log source installed; ACLs applied. No secret in YAML, command line, Event Log, or world-readable files `[P]`.

## 11. Authentication and authorization

- **Host account least privilege:** dedicated non-admin account; logon-as-service right; no interactive login; permissions limited to its config/state/log/artifact paths and secret files `[V]` `runbook.md` §4, `verify-connectivity.ps1` `[P]` ACL script. `verify-connectivity.ps1 -Credential` uses a temporary scheduled task under that account (requires elevation to register it) to run `doctor` as the real identity `[V]`.
- **Config/service identity binding:** `host.service_account` is checked by `doctor` against the running identity (`service_account`), and `install-service.ps1` requires the supplied credential's user name to equal the YAML value `[V]` `observability/diagnostics.py`, `install-service.ps1`.
- **Secret protection:** target worker credential uses a service-account-scoped DPAPI blob under `%USERPROFILE%\.comex\credentials\` protected by ACL to service account + administrators (current `dpapi:` resolver is user-scope `CryptUnprotectData`; user-vs-machine scope remains open in W-03); file refs require file ACLs; env refs visible to the service process and administrators; never bake secrets into YAML `[V]` `docs/operations/runbook.md` §2, `security/secrets.py` `[P]` ACLs.
- **Local control:** loopback only; token mode 0600 (Windows ACL must restrict); constant-time compare; no CORS `[V]` `supervisor/control.py` `[O]` Windows ACL on token file.
- **Worker identity (target):** one enrolled worker identity + one API key per Windows service/supervisor instance, shared by its local `workers[]` entries; issued by WM enrollment; the Windows service is a trust boundary for the key; rotation/revocation per instance; multiple independent identities require multiple services; enterprise admin/SYSTEM can read protected secrets (accepted residual risk) `[P]` W-03, ADR-0006.
- **Install privilege:** SCM/service install/uninstall and CA import require local admin; steady-state service does not `[V]` scripts, `configure-corporate-ca.ps1`.

## 12. Error handling and failure scenarios

| Scenario | Current behaviour | Status / gap |
|---|---|---|
| Install without admin | Scripts throw 'Run this script from an elevated PowerShell session' | `[V]` |
| `pythonservice.exe` missing | `service install` fails with `WorkerRuntimeError` (except on dry-run) | `[V]` `scm.py` |
| Missing service password env | Install fails with explicit `COMEX_WINDOWS_SERVICE_PASSWORD` message when account is set | `[V]` `scm.py` |
| Missing/invalid config pointer | Service start fails with `WorkerRuntimeError`; logged via `servicemanager.LogErrorMsg` | `[V]` `scm.py`, `service.py` `[O]` service reports error correctly to SCM |
| Fatal `ComexError` or unexpected exception in `SvcDoRun` | Caught, logged to Event Log/servicemanager, run returns; SCM sees stop | `[V]` `service.py`; may not trigger recovery actions because exit code not set to error `[O]` |
| Worker process crash | Supervisor restarts with jittered backoff 1 s..60 s; attempts reset after 60 s stable | `[V]` `supervisor/supervisor.py` |
| Supervisor exit after SCM failure | SCM recovery restarts at 5/15/60 s, reset 24 h | `[V]` `_configure_recovery` `[O]` real Windows validation |
| Service stop | `SvcStop` requests shutdown; supervisor drains workers (30 s default + 5 s grace), then terminates; stop script waits 60 s | `[V]` `service.py`, `supervisor.py` |
| Reboot | Service is automatic start; no explicit network dependency; worker poll retries until network is ready | `[V]` registration, `[O]` reboot validation pending |
| Event Log handler unavailable | Warning `windows_event_log_unavailable`; service continues with stdout/file | `[V]` `logging.py` |
| DPAPI decrypt failure / non-Windows use | `ConfigError` (DPAPI secrets only on Windows; decryption failed) -> service start failure | `[V]` `secrets.py` |
| ACL misconfiguration | Install applies and verifies restrictive ACLs on config/state/credential/log/queries/trust paths; doctor fails closed on missing/inherited/unexpected entries | `[V]` `scm.py` `apply_acls`, `verify_acls`; live `icacls` review `[O]` |
| Upgrade failure | `service upgrade` stops, backs up config/state (credentials excluded; optional artifact snapshot with `--artifact-dir`), restarts and runs doctor; `--no-start` leaves stopped for artifact/config replacement; `service rollback --backup-dir` restores config/state/optional artifact and restarts with doctor gate | `[V]` local backup/restore tests; live SCM/artifact validation `[O]` |
| Two instances on one host | Per-instance service names, pointers, state/credential/log paths and preflight uniqueness checks; removing one leaves peers healthy | `[V]` `scm.py`; live two-service validation `[O]` |

## 13. Logging, monitoring and audit requirements

- JSON logs to stdout and configured rotating file; when `logging.event_log: true` and on Windows, WARNING+ records to Event Log source `ComEx-Worker` via `NTEventLogHandler`; service start/error messages via `servicemanager` `[V]` `logging.py`, `service.py`.
- Redaction processor applies to all handlers including Event Log `[V]` `logging.py` `_shared_processors`; no secrets/SQL rows/SQL text in messages (safe error mapping in connectors) `[V]` `connectors/mssql/connector.py` `map_db_error`.
- Per-worker rotating files are named from the configured log file and worker ID (`comex-worker-<worker>.log`); supervisor logs to the main file `[V]` `observability/logging.py` `worker_log_file`.
- Event Log source registration, event IDs, retention policy and visibility are Windows-managed and not validated `[O]`; Event Log is readable by local users in typical configurations, so never log secrets/rows.
- Metrics: loopback `/metrics` and `comex-worker metrics`; `host status --check` is usable by external health monitors; no Windows Performance Counters are emitted `[V]`, `[P]` optional.
- Audit: local `executions`/`idempotency`/`pending_updates` in registry; log events include task/worker/workflow IDs; central WM audit does not cover host-local service events `[V]` `registry/store.py`, `runtime/worker.py` `[P]` collect via SIEM.
- Support evidence: `doctor --json` (run under service account via `verify-connectivity.ps1`), `status-service.ps1`, log file, Event Log export; no automatic support bundle `[P]`.

## 14. Performance and resource constraints

- Service host adds one supervisor process and one Python process per worker entry; concurrency and SQL pools bounded by config (`max_workers`, `max_concurrent_tasks`, `max_sql_connections`) `[V]` `core/config.py`.
- No memory/CPU quota for Windows processes: `supervisor.memory_max_mb` is not applied on Windows `[V]` `services/linux/systemd.py`; use host capacity and OS monitoring `[O]`.
- Worker process restarts are jittered exponential (initial 1 s default, max 60 s) and reset after 60 s stable; repeated failures respect SCM recovery actions `[V]` `supervisor/supervisor.py`, `scm.py`.
- Event Log writes are WARNING+ only to limit overhead and log size `[V]` `logging.py`; rotating file bounded by `logging.rotation_mb`/`backup_count` `[V]` `core/config.py`.
- Reboot/startup time is dominated by Python/ODBC import; healthcheck/doctor run under the service account; startup has no Windows service dependency on network `[A]` `[O]`.
- Verify actual service account, ODBC/SQL and Zscaler performance on Windows before production tuning; Linux synthetic benchmarks do not transfer directly `[V]` `docs/operations/benchmarks.md` `[O]`.

## 15. Security considerations

- **Least privilege:** non-admin dedicated account; logon-as-service only; no SYSTEM in production; verify under the real account; remove/rotate the account on offboarding `[V]` `runbook.md` §4 `[O]` tests.
- **ACLs (implemented, live review pending):** per-instance config/state/credential/log/queries/trust paths have inheritance removed; SYSTEM/Administrators full control; the service account gets read/execute on queries/trust/pointer and modify on state/logs/credentials plus the config file/directory (needed for atomic `registration.worker_id` updates during enrollment); `C:\Program Files\ComEx\Worker` read/execute only for service; DPAPI blob service account + Administrators `[V]` `scm.py` `apply_acls`, `verify_acls` `[O]` live `icacls`/`Get-Acl` review.
- **Secrets:** prefer service-account-scoped `dpapi:` or ACL-protected `file:` over machine environment; no secrets in YAML, scripts, command lines, Event Log, dump; redaction is best-effort; DPAPI protection scoped to the service account protects against other users but not local admins/SYSTEM `[V]` `docs/security/threat-model.md`, `security/secrets.py`.
- **Event Log:** JSON may include task IDs, worker IDs, error codes; never SQL text/rows/secrets; Event Log ACLs should restrict readers where possible `[P]`.
- **Service integrity:** venv under Program Files should not be writable by the service account; pin wheel/version and verify before upgrade; no interactive desktop; no service debugger access `[P]`.
- **Attacker model:** local admin/SYSTEM and SCM control can stop or replace the service; service account compromise exposes its API key/SQL credential; treat as accepted host trust boundary and use host hardening, least-privilege SQL grants and WM revocation `[V]` `docs/security/threat-model.md` `[P]` initial devices.
- **CA/proxy:** never disable TLS verification; import approved CA with thumbprint check; service account trust may differ from interactive user; run doctor under service account `[V]` `configure-corporate-ca.ps1`, `verify-connectivity.ps1`, `comex-infrastructure/docs/guildes/conductor-worker-connectivity.md`.

## 16. Testing and acceptance criteria

**Existing evidence:** pywin32 service class/scm code exists; per-instance install/start/stop/restart/status/uninstall/upgrade/rollback plans and fake SCM command handling, ACL apply/verify, sibling preflight, DPAPI path/roundtrip checks, Windows doctor checks and Event Log redaction are covered by `tests/unit/test_windows_service.py`; acceptance matrix says Windows service/SCM is implemented, real OS services pending; Windows CI job is configured but a real Windows run is pending `[V]` `tests/unit/test_windows_service.py`, `tests/unit/test_supervisor_service.py`, `docs/architecture/acceptance-matrix.md` rows 8, 16; `README.md` status note.
**Required Windows validation (not yet recorded):** install on a fresh Windows host with dedicated AD account; start under SCM; pointer resolution and fixed CLI config path; Event Log source/records; DPAPI protect/decrypt under the service identity; ACL review (`icacls`); SCM recovery after kill/crash and config failure; graceful stop/drain within timeout; reboot test (automatic start, network not ready, doctor after reboot); two service instances/names; upgrade and rollback; uninstall keeps/removes expected files `[O]`.
**Target acceptance criteria:** (1) service runs as non-admin account with no interactive logon; (2) crash and config failure trigger recovery or fail visibly (correct exit code/state); (3) after reboot the service is RUNNING and `doctor` passes under the service account; (4) Event Log contains WARNING+ without secrets/rows; (5) DPAPI/file secrets readable only by service/admin; (6) two instance services coexist; (7) upgrade rollback restores previous working version and state; (8) stop drains active task and does not kill it before grace `[P]`.

## 17. Architecture decisions and alternatives

- ADR-0005 chooses a pywin32 SCM service running the supervisor, per-start control token and worker subprocesses `[V]` `docs/adr/0005-supervision-and-services.md`.
- Dedicated service account over LocalSystem/interactive user: security boundary; install warns when account is empty and defaults to LocalSystem `[V]` `scm.py`, `docs/operations/runbook.md`.
- pythonservice.exe + ServiceFramework over NSSM/Task Scheduler/WinSW: fewer third-party dependencies; install logic explicit; requires pywin32 and manual SCM handling `[V]` `scm.py`; alternatives remain possible for packaging if pywin32 multi-instance/exit-code problems block `[P]`.
- DPAPI over env/file: service-account-scoped protection with ACL; env remains fallback for service environment; DPAPI needs an operator protect step (missing) `[V]` `security/secrets.py` `[P]`.
- Event Log handler at WARNING+ over all levels: avoids Event Log noise; full JSON stays in rotating files/stdout `[V]` `logging.py`.
- **Target decision [P]:** parameterize service name/config pointer by instance and set a non-zero service exit code when `SvcDoRun` fails so SCM recovery actions apply; add ACL hardening and DPAPI protect script in install, and per-instance upgrade/rollback scripts with backup/doctor gate `[O]`.

## 18. Open questions and technical blockers

1. **Real Windows validation:** no verified Windows SCM, service account, DPAPI, Event Log or reboot test exists; this is the main blocker for production claims `[O]` (acceptance matrix rows 8/16).
2. **Fatal-exit/SCM recovery semantics:** `SvcDoRun` now re-raises fatal failures so pywin32 reports a non-zero service error; real `sc failure` recovery validation remains `[O]`.
3. **pywin32 multiple services:** per-service registry `PythonClass` plus `args[0]` service name is implemented, so services can share `pythonservice.exe` and the class; live multi-service validation remains `[O]`.
4. **Resolved by ADR-0010 (DPAPI):** user-scope DPAPI under the dedicated per-instance service account with no additional entropy; the worker store/`register` creates the protected blob atomically, ACL is service account + Administrators, records are excluded from backups and recovered by re-enrollment; still verify protect/unprotect under the real service account on Windows `[O]` validation.
5. **ACL baseline:** `icacls`-based directory/file ACL application and verification exists; live `icacls`/`Get-Acl` review and Program Files integrity remain `[O]`.
6. **Event Log source:** `service install` registers the `ComEx-Worker` source when `logging.event_log` is enabled and `doctor` checks registration; live Event Log record/elevation validation remains `[O]`.
7. **Upgrade/rollback:** `service upgrade`/`service rollback` backup/restore config and state (credentials excluded) and restart; artifact/config replacement remains operator-driven; live SCM and doctor-gate validation remains `[O]`.
8. **Resolved by ADR-0010 (account model):** one dedicated least-privilege local service account per independent instance (e.g. `svc-comex-<instance>`) with loaded profile; password/logon-right provisioning and Task Scheduler dependency remain implementation checks `[O]`.
9. **Memory limits:** implement a Windows job object / resource limit or document host-level only; current `memory_max_mb` is ignored on Windows `[O]`.
10. **`runbook.md` references:** Windows example paths use forward slashes in YAML (`C:/...`) while scripts use backslashes; normalise docs and verify Python path handling `[V]`/`[O]`.

## 19. Dependencies on other architecture documents

- Host supervision/runtime: [architecture.md](architecture.md) (W-00), [05-worker-runtime.md](05-worker-runtime.md), [07-concurrency-resource-control.md](07-concurrency-resource-control.md), [12-linux-systemd.md](12-linux-systemd.md), [13-docker-runtime.md](13-docker-runtime.md).
- Credentials/transport: [03-credential-storage.md](03-credential-storage.md), [04-http-transport.md](04-http-transport.md), [14-zscaler-compatibility.md](14-zscaler-compatibility.md).
- Multi-instance: [10-multi-instance-management.md](10-multi-instance-management.md).
- Errors/logging/data: [16-error-recovery.md](16-error-recovery.md), [15-logging-telemetry.md](15-logging-telemetry.md), [09-large-data-processing.md](09-large-data-processing.md).
- Ops/security/acceptance: [../operations/runbook.md](../operations/runbook.md), [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md), [../security/threat-model.md](../security/threat-model.md), [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md), [../adr/0005-supervision-and-services.md](../adr/0005-supervision-and-services.md).
- Platform contracts (sibling repo): `ComEx-Conductor/docs/contracts/enrollment-contract.md`, `ComEx-Conductor/docs/contracts/heartbeat-contract.md`, `ComEx-Conductor/docs/architecture/08-credential-lifecycle.md`; existing connectivity guide `comex-infrastructure/docs/guildes/conductor-worker-connectivity.md`.

## 20. Component owner and implementation boundary

**Owner:** Cross-platform Packaging Agent (Windows services) with Worker Runtime Agent for supervisor behaviour; Windows platform/AD team owns the service account, logon rights and host policy. **Implementation boundary:** ComEx-Worker owns `services/windows/*`, Windows scripts, Windows config examples and their tests/docs. ComEx-Conductor owns worker identity/credential lifecycle and heartbeat contracts. Infrastructure/IT owns Windows image, AD account, CA trust, firewall/Zscaler policy and antivirus/EDR exclusions. This document proposes changes only; no service install or host change was performed.
