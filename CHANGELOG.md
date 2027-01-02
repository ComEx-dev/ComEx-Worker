# Changelog

All notable changes to ComEx-Worker are recorded here. The format follows Keep
a Changelog and the project uses semantic versioning.

## [Unreleased]

## [0.7.5] - 2027-01-02

### Fixed

- MSSQL query results no longer fail while mapping pyodbc column metadata:
  Python type codes such as `str` and `Decimal` are translated to output
  column kinds instead of being passed to `int()`.

## [0.7.4] - 2027-01-02

### Fixed

- Conductor and plugin-runner HTTPS clients (and other `build_ssl_context`
  callers) now trust only the configured approved CA bundle
  (`conductor.ca_bundle` or `SSL_CERT_FILE`) or
  the embedded renewed Zscaler root (`conductor.allow_cert`) when explicit
  trust is configured, instead of adding to the platform trust store. A legacy
  Zscaler root present only in the Windows store can no longer break HTTP TLS
  verification. Verification, hostname checks and the TLS 1.2 floor are
  unchanged; the platform store remains the default when neither is configured.

## [0.7.3] - 2027-01-02

### Added

- Whole-entry `*` wildcards in three configuration allowlists: storage destination
  `allowed_resources` (`*` matches any resource configured in `resources` without
  changing worker resource/policy binding or `allowed_formats`), SQL policy
  `allowed_templates` (`*` allows any template bound to the policy's resource and
  policy id whose SQL passes validation), and SQL policy `allowed_schemas`,
  `allowed_tables`, `allowed_views` and `allowed_functions` (`*` allows any
  non-system schema, table/view in an allowed schema, or function outside
  `HARD_DENIED_FUNCTIONS`; system catalogs stay denied). Prefix/suffix globs are
  rejected and exact entries keep their literal semantics.

## [0.7.2] - 2027-01-02

### Added

- MSSQL resources accept an explicit per-resource `trust_server_certificate: true`
  opt-in that emits `TrustServerCertificate=yes` for that connector's connection
  string only. It defaults to `false`, is never auto-enabled on TLS failure, and
  keeps `Encrypt=yes`; all other TLS verification paths are unchanged. `doctor`
  reports the effective per-resource value and TLS guidance names the DKSH-issued
  certificate as the exit path (ADR-0012).

## [0.7.1] - 2027-01-02

### Fixed

- Plugin install, update, clone and push now apply configured
  `conductor.ca_bundle`/`conductor.allow_cert` trust and proxy/`trust_env`
  settings to GitHub API calls. This fixes Windows `E_NETWORK` failures when a
  corporate TLS proxy intercepts `api.github.com` and plain `httpx` defaults do
  not trust its certificate chain.

## [0.7.0] - 2027-01-02

### Added

- `comex-worker plugin clone <REPO> [DEST]` resolves a public `CW.Plugin.*`
  GitHub repository and clones it over HTTPS into a safe destination without
  validating the manifest.
- `comex-worker plugin init <REPO> --task-type <TYPE>... [--entry-point <PATH>] [--force]`
  scaffolds a plugin project offline and validates the derived plugin id and
  entry-point path, including absolute paths, `..`, backslashes, NUL and
  trailing slashes.
- `comex-worker plugin start [PATH] [--task-type <TYPE>] [--input <KEY=VALUE>]...`
  runs one decorated task function locally with JSON-or-string inputs, optional
  interactive prompts and no worker runtime services.
- `comex-worker plugin validate [PATH]` validates a plugin project offline
  against the manifest, entry point, task schemas, dependencies, required
  environment variables and decorated-worker contract.
- `comex-worker plugin push [PATH] [--message <TEXT>]` validates the project,
  commits changes when needed, creates or reuses a public GitHub repository and
  pushes without force-pushing or rewriting history.

### Fixed

- `doctor` accepts the scaffolded `host.template_source: worker_management`
  configuration without requiring a local `queries_dir` or `sql_policies`.
- The authenticated doctor poll probe and registration API-key verification use
  the enrollment bootstrap task type (`comex.sql.healthcheck`) when no worker
  task types are configured, instead of the invalid `probe` task type that
  returned HTTP 403.
- `plugin push` sets the default branch on a newly created remote even when no
  repository metadata existed.
- `plugin init` validates generated plugin ids and entry-point path conflicts
  and reports scaffold write failures as a storage error.

## [0.6.2] - 2026-12-31

### Fixed

- Enrollment exchange no longer fails with "invalid exchange response" when
  the registration server reports a same-major contract version (for example
  `1.2.0`): exchange and credential validation now accept same-major contract
  versions while still refusing incompatible majors and malformed values.
- A failed exchange no longer strands the user at a terminal error. The pending
  registration state is kept (0600 state file), credentials are installed only
  from a valid exchange response, and `comex-worker register --retry-exchange`
  explicitly revalidates and retries the exchange for the same user code with a
  three-attempt limit. Status states are `pending`, `validating`, `failed`
  and `installed`; diagnostics are preserved on final failure and secrets are
  never logged.

## [0.6.1] - 2026-12-31

### Fixed

- Clean-install enrollment no longer deadlocks before any plugin is installed:
  `register` creates the worker's `workers[]` entry with an empty `task_types`
  list and seeds the enrollment request with the catalog bootstrap types
  `comex.sql.healthcheck` and `comex.worker.healthcheck`; `plugin install`
  then attaches the plugin's declared task types to that worker.

## [0.6.0] - 2026-12-31

### Changed

- Removed all built-in task execution: the task registry, built-in handler
  dispatch, generated task JSON Schemas, hardcoded task type vocabulary and the
  worker runtime's Conductor polling/execution path are gone. The worker ships
  with zero built-in task definitions; every configured task type must be
  served by exactly one installed plugin and runs only through plugin runners.
  Worker task type lists may be empty, `task validate` resolves installed
  plugin ownership and worker assignment only, and doctor reports configured
  task types without a serving plugin.

### Fixed

- Supervisor no longer crash-loops a worker that exits with a deterministic
  config/validation code (2): it records `CRASHED`/`E_CONFIG`, stops the
  worker's desired state, and waits for an operator to fix the environment
  and start it again.
- `backoff_seconds` caps the exponent before float math, so a high restart
  count no longer raises `OverflowError` and kills the monitor/watcher loop.

### Added

- `comex-worker task validate` resolves plugin-backed task types from installed plugin
  ownership and the selected worker's enabled types, reporting `plugin_id`, task type,
  worker and `mode: plugin`, while rejecting uninstalled types, unassigned workers and
  malformed/non-object input before resolution.
- `comex-worker plugin update <plugin-id>` atomically updates an installed plugin to
  the repository's current commit, adjusts affected workers for added/removed declared
  task types while preserving unrelated types, reports old/new commit, type delta,
  affected workers and restart state, and asks a running supervisor to restart affected
  plugin runners against the new code/types.
- Plugin manifests declare a non-empty, unique `task_types` list instead of one
  `task_definition_name`; install stores the list, adds every declared type to
  the selected worker, rejects duplicate ownership across installed plugins, and
  the plugin runner and supervisor serve every declared type enabled on the
  worker.
- `comex-worker init` now emits an explicit top-level `worker_management` section
  (`base_url`, `ca_bundle`, `allow_cert`, `client_cert`, `client_key`, `proxy`,
  `trust_env`) targeting the canonical Worker Management worker API, with default
  TLS/proxy values that preserve current behavior and remain operator-editable.
- Optional top-level `worker_management` config section (`base_url`, `ca_bundle`,
  `allow_cert`, `client_cert`, `client_key`, `proxy`, `trust_env`) for managed
  templates and `wm:` managed secrets. Explicit values override; omitted values
  fall back to `registration.base_url` (endpoint) and matching `conductor`
  TLS/proxy settings. Production enforces the canonical
  `https://worker.hecvncomex.com/api/worker/v1` endpoint; TLS verification stays
  mandatory.
- Plugin runtime API adds bounded policy-aware SQL services (query, extract,
  procedure, mutation and healthcheck), worker health facts, and artifact
  transform/export; plugin manifests can declare per-task `task_schemas` and
  SDK workers receive raw JSON task inputs.

## [0.5.0] - 2026-12-29

### Added

- Worker Management integration: `wm:<name>` secret references fetch on demand
  from `GET /api/worker/v1/secrets/{name}` with a protected last-known-good
  cache and fail-closed 403/404 handling. Opt-in `host.template_source:
  worker_management` pulls assigned query template bundles from
  `GET /api/worker/v1/templates` with ETag/304 caching, whole-bundle checksum,
  SQL-policy and local-resource validation, and atomic registry swap.

### Changed

- `comex-worker init` writes only host/conductor scaffolding: no local
  resources, SQL policies, demo template, or worker entry. Worker creation is
  via `comex-worker register`, and the local `worker add`, `update worker add`
  and retired `worker register` commands were removed.

## [0.4.10] - 2026-12-29

### Fixed

- Allow Python 3.15 again and remove the 3.12-3.14 cap from 0.4.9. Raise
  `pyarrow` upper bound from `<24` to `<28`; pyarrow 26+ ships cp315 wheels,
  so installs on Python 3.15 no longer fall back to a source build that
  needs cmake.

## [0.4.9] - 2026-12-29

### Fixed

- Cap supported Python at 3.12-3.14 (`requires-python >=3.12,<3.15`). On
  Python 3.15, `pyarrow>=18,<24` has no wheel and installers fall back to
  building from source, which fails without cmake. Enforced in install
  scripts, README and docs.

## [0.4.8] - 2026-12-28

### Added

- README Quick start now includes adding and enrolling a worker, starting the
  supervisor, and checking host and worker status.
- `comex-worker sql --enable true|false [--resource-id ID]` and
  `comex-worker sql config` create or update SQL resources in `config.yaml`
  using secret references only, validate the complete saved configuration
  atomically, and never restart live workers. SQL resources gain an optional
  `enabled` flag (default `true`); disabled resources fail closed for probes,
  diagnostics and task execution.
- `comex-worker supervisor restart` gracefully reloads configuration for a
  running foreground supervisor without changing its launcher or reviving
  explicitly stopped workers.
- `comex-worker config --allow-cert true|false` persists
  `conductor.allow_cert` (default `false`). When true and no explicit
  `conductor.ca_bundle` or `SSL_CERT_FILE` is configured, HTTPS calls trust
  the renewed 2025 Zscaler root CA embedded in the `comex_worker` package with
  certificate verification still enabled.

### Changed

- `comex-worker supervisor run` and the worker processes it spawns now render
  colored, traceable log lines when stdout is an interactive terminal, ordering
  worker, task, correlation and active OpenTelemetry trace fields first. Log
  files, non-TTY/piped output and service/journald/Docker sinks stay JSON;
  `comex-worker logs` behavior is unchanged, and redaction applies to both
  renderers.

### Fixed

- `worker stop` without a name stops the workers loaded by the running
  supervisor even if more workers have since been added to the config.
  Human-readable worker action results now display the worker table.
- `comex-worker init` now uses the default supervisor capacity limits: eight
  configured workers, 32 concurrent tasks, and 32 SQL connections.

- Commands invoked with the global `--json` flag now return a JSON validation
  error for invalid CLI arguments, without echoing submitted values.
- `worker start` and `worker restart` now tell operators to restart a running
  supervisor that has not loaded a newly added worker, instead of returning
  `E_NOT_FOUND`.
- Windows `service upgrade` and `service rollback` with `--no-start` separate
  command steps from manual follow-up work in their plans.
- CLI help no longer advertises reserved top-level `start`, `stop` and `restart`
  commands or the retired `worker register` command. Direct invocations still
  return migration guidance, and `worker register` now points to active server
  enrollment via `comex-worker register`.

## [0.4.7] - 2026-12-28

### Fixed

- `comex-worker register` now appends a new `workers[]` entry to `config.yaml`
  when the enrolled route id is not configured, using the enrolled name and
  cloned task/resource/policy fields. When the route id already matches a
  configured worker, only that worker's name is updated; existing workers and
  all other config keys are preserved. Atomic validation keeps
  `supervisor.max_workers` / `max_sql_connections` capacity checks enforced.
- `host status`, `doctor` and metrics now fall back to the latest configured
  worker heartbeat state (`state/workers/<id>/heartbeat.json`) when no
  top-level heartbeat state exists.

## [0.4.6] - 2026-12-28

### Added

- `comex-worker rotate` runs credential rotation directly; `register --rotate`
  remains available and uses the same selection flow.
- `comex-worker rotate` and `comex-worker unregister` now present installed
  workers in an interactive checklist when `--worker` is omitted. Arrow keys
  move, Space toggles a worker, and Enter confirms one or several workers for
  bulk rotation or unregister.

### Fixed

- Registration output prints the enrolled worker name instead of the
  configured worker id on the `worker:` line.
- Rotation and unregister resolve installed credential routes by worker name,
  including routes created by `register --name` or the interactive name prompt.

## [0.4.5] - 2026-12-28

### Fixed

- `comex-worker register` now routes credentials by the worker name supplied at
  the prompt or with `--name` (falling back to `workers[].id` when no name is
  supplied), so registering a fresh worker name no longer conflicts with an
  existing credential for the configured worker id. `E_CONFLICT` fires only
  when that specific route already has a credential.

## [0.4.4] - 2026-12-28

### Changed

- `comex-worker register` now prompts `Your worker name:` without showing the
  configured worker id or default name. Entering an existing configured worker
  name or id prints `already exists; enter a new name` and prompts again; `--name`
  also rejects an existing configured worker name or id.

## [0.4.3] - 2026-12-28

### Changed

- Removed the `worker slot` wording from the CLI, registration output, tests and
  docs. `comex-worker register` now prompts `Worker name for configured worker
  <worker id>`, reports the configured worker as `worker` instead of `slot`, and
  the existing-credential `E_CONFLICT` names the worker and uses the
  `--worker WORKER_ID` placeholder. The fail-closed guard and recovery commands
  are unchanged.

## [0.4.2] - 2026-12-28

### Fixed

- Applied pinned Ruff formatting to the doctor and unregister endpoint tests.
- Make the doctor integration test for an unreachable gateway independent of
  operating-system connection refusal timing.
- Isolate the default state-directory test from the Windows runner's user profile.
- `comex-worker register` now identifies the unapproved task type when the
  post-exchange probe returns `403 TASK_TYPE_NOT_ALLOWED`. It explains how to
  align local task types with approval, revoke the server-side worker, and
  enroll again without installing the new credential or changing config.

### Changed

- `comex-worker register` labels the interactive prompt with the selected slot
  and asks for the enrollment display name; an existing slot credential reports
  `E_CONFLICT` naming the worker slot and its recovery paths (`unregister`
  then re-register, `register --rotate`, or `--worker`) without overwriting the
  credential. The runbook and onboarding guide document replacing/renaming a
  worker slot and adding a second worker slot.

## [0.4.1] - 2026-12-28

### Added

- `comex-worker register --name WORKER_NAME` sets the worker name reported on
  enrollment. If omitted in interactive mode, `register` prompts for the name
  before opening the browser; `--headless` skips the prompt and browser and
  uses the configured slot name.
- Conductor Worker Management records the self-reported worker name separately
  from the display name and instance hostname.

### Changed

- Enrollment requests now use the configured worker slot name
  (`workers[].name`), falling back to the slot id, instead of the host name.
- `comex-worker init` derives the default worker slot id and name from the
  current OS user instead of hardcoding `dev-worker-1`; existing per-slot
  credential directories keep their existing layout.

## [0.4.0] - 2026-12-28

### Changed

- **Breaking:** worker identity and credential storage are now per `workers[]`
  slot. Each slot enrolls, polls, rotates, unregisters and heartbeats as its own
  Conductor worker; instance-scoped credentials are no longer read. See the
  upgrade notes for migration.

### Added

- `comex-worker update worker add` (and `comex-worker worker add` with flags or
  `--interactive`) adds a validated `workers[]` entry to `~/.comex/config.yaml`
  following `WorkerConfig`: `--id`, `--name`, `--task`, `--task-domain`,
  `--concurrency`, `--poll-interval-ms`, `--max-poll-interval-ms`,
  `--resource`, `--policy RESOURCE=POLICY`, `--interactive`. The legacy
  `worker add WORKER_ID` server-list behavior is unchanged.
- Per-slot enrollment: each configured `workers[]` entry enrolls through the
  existing registration endpoint as its own Conductor worker. `register`
  enrolls every slot (or one with `--worker`), `unregister` and
  `register --rotate` accept `--worker`, and slot credentials live at
  `~/.comex/credentials/<instance_id>/workers/<slot_id>/credential.json`
  (`.dpapi` on Windows). Each slot process loads its own worker ID + API key
  and polls/heartbeats as that identity; the supervisor rollup heartbeat path
  is unchanged.

### Upgrade notes

- Existing instance-scoped credentials are not read for slot workers. Re-enroll
  each slot, or for a single-slot config move the old credential file to the
  slot path preserving owner and 0600 permissions (DPAPI blobs must stay under
  the same Windows account). One legacy instance worker cannot represent
  multiple slots: enroll each slot and revoke the old worker.

## [0.3.1] - 2026-12-28

### Upgrade notes

- The default credential store (`conductor.credential_ref: credential:default`)
  now resolves under the per-user `.comex` root:
  `~/.comex/credentials/credential.json` on POSIX and
  `%USERPROFILE%\.comex\credentials\credential.json.dpapi` on Windows; a
  non-default `host.instance_id` uses `credentials/<instance>/` below that root.
  Existing credential files at the old platform paths are not read
  automatically: stop the worker, move the file to the new path keeping its
  mode/owner (0600), or re-enroll with `comex-worker unregister` then
  `comex-worker register`. A DPAPI blob must stay under the same Windows user
  account. Docker keeps the `COMEX_WORKER_CREDENTIAL_PATH` override.
- `host.state_dir` now defaults to `~/.comex/state` when omitted; existing
  configs with explicit paths keep using them.

### Changed

- Added `comex_home()` (`<home>/.comex`) as the single resolved per-user root
  for config, credentials, state, queries, artifacts and logs; the CLI default
  credential path, config path, `init` scaffold and default state dir all use
  it.

## [0.3.0] - 2026-12-28

### Upgrade notes

- The CLI no longer accepts a config path: the global config-path option,
  `COMEX_WORKER_CONFIG`, and the `init` directory argument are removed. The
  CLI always reads `~/.comex/config.yaml`. Existing `comex-worker.yaml` files
  at old paths are not read or migrated; copy them to `~/.comex/config.yaml`
  before upgrading.
- Scaffolded configs now point `conductor.base_url` at the canonical worker
  gateway `https://worker.hecvncomex.com/api` (local development URLs are no
  longer generated; edit the config if you need a local gateway).

### Changed

- `comex-worker init` now writes `~/.comex/config.yaml` plus
  `~/.comex/queries/`, `state/`, `artifacts/`, `logs/` and `.env.example`
  with no arguments; `--force` still overwrites the scaffold.
- Supervisor/worker child processes, services, Docker, deploy scripts and
  tests use the fixed config path.

## [0.2.0] - 2026-12-26

### Upgrade notes

- Configs from pre-API-key worker versions must remove
  `conductor.expected_auth_realm` (removed field; `ConductorConfig` forbids
  unknown keys) and set `sql_policies.*.inline_max_bytes` to 32768 or at most
  61440 (pre-migration scaffolds emitted 1 MiB). See
  `docs/operations/worker-onboarding.md`, section 3.

### Added

- `comex-worker list --registered` queries the Worker Management registry with
  a human Cloudflare Access token and `worker.read` permission. It supports an
  exact hostname filter and bounded cursor pagination in table or JSON output.
  Plain `comex-worker list` still shows the configured local instance.
- Linux per-instance systemd packaging per ADR-0010: `comex-worker@<instance>.service`
  units with dedicated per-instance service accounts/groups, per-instance
  config/env/state/credential/log paths, `StateDirectory`/`LogsDirectory`,
  journald identifier `comex-worker-<instance>`, strict hardening, drain-aware
  stop and bounded restart, sibling instance preflight for duplicate instance
  id/state/control port/credential path, `service install|uninstall|start|stop|
  restart|status` commands, static `LoadCredential` support, restrictive
  permission and CA bundle doctor checks, and updated Linux install/uninstall
  scripts and operations runbook. Live systemd 249 validation (two isolated
  instances) covered install/start/status, doctor, journald, permissions,
  graceful drain (359 ms), crash restart (~5.6 s), static `LoadCredential` and
  peer-safe uninstall; fixed systemd 249 `RestartSteps`/`RestartMaxDelaySec`
  incompatibility, systemd read-only `0400` credential files, and shared
  config/query directory ownership across instances. Reboot recovery remains
  open pending explicit reboot authorization.
- Docker runtime packaging per ADR-0010: digest-pinned base images, read-only
  rootfs with tmpfs/state/log/credential volumes, combined corporate CA mount
  with `SSL_CERT_FILE`/`AWS_CA_BUNDLE`/`conductor.ca_bundle`, per-instance
  Compose projects with distinct container/volume names, file-delivered SQL
  secret, credential volume/hot-reload default with mounted-secret alternative,
  log rotation and digest-pinned image requirement; removed Basic/SQL password
  env and published ports from target examples. Added Docker packaging contract
  tests and CI non-root/read-only/credential/healthcheck/Compose smoke checks.
- Windows per-instance service packaging: `ComExWorker-<instance>` SCM names,
  per-instance `%PROGRAMDATA%\ComEx\Worker\instances\<instance>` config/pointer/
  state/log/credential paths, dedicated non-admin service account preflight,
  DPAPI credential paths, restrictive ACL apply/verify, Event Log source
  registration, `service start|stop|restart|preflight|upgrade|rollback`, and
  Windows doctor checks for service state, account privilege, DPAPI roundtrip,
  ACLs, CA bundle, Event Log source and sibling instance uniqueness/isolation;
  upgrade/rollback snapshot config/state (optional artifact directory) with a
  post-restart doctor gate.
- Worker enrollment client (`comex-worker register [--headless|--no-browser]
  [--timeout]`): request/status/exchange against contract 1.0.0, response URL
  and metadata validation, poll interval/backoff/expiry/lockout handling,
  one-time exchange recovery guidance, atomic OS-protected credential install
  (`conductor.credential_ref`, Linux 0600 file/0700 dir, Windows DPAPI), and
  `registration.worker_id` config update. `comex-worker unregister` revokes
  server-side and wipes local state only after 202 or already-gone 401/403
  responses. Top-level `status`/`list` expose worker identity and credential
  metadata without the key.
- Instance heartbeat loop in the supervisor: one API-key-authenticated
  heartbeat per enrolled instance to `conductor.heartbeat_url` with strict
  contract payload/response validation, aggregate active tasks/capacity across
  local `workers[]` entries, drain/stopped transitions, bounded exponential
  backoff for network/5xx/429, stop on 401/403, and `rotation_requested`,
  `min_worker_version`, `upgrade_required`, contract-version and clock-skew
  hints surfaced in status/doctor/logs without exposing secrets.

### Changed

- Strengthened `register` endpoint integration tests for bounded enrollment
  retries, native gateway authentication failures, and verification before
  installing credentials. A `count=0` response containing a task is rejected.
- Worker transport now authenticates runtime poll/update with the per-instance
  APISIX `apikey` header and server-issued worker identity; Basic auth remains
  only behind explicit `conductor.auth_mode: basic` migration mode. Added
  credential-record loading (`conductor.credential_ref`), `registration`
  config/worker-ID mismatch checks, key-auth preflight/doctor probes with clock
  diagnostics, `apikey`/device-secret redaction, and error classification for
  401/403/409/410/426/429/5xx.
- CLI `--help` now lists the target top-level commands (`register`,
  `unregister`, `start`, `stop`, `restart`, `status`, `list`, `doctor`).
  Enrollment/lifecycle top-level commands are reserved and exit with
  `E_WORKER_RUNTIME` without side effects; `doctor` remains active. The local
  list command is renamed to `comex-worker worker add`; `worker register` is
  retired with an `E_VALIDATION` error pointing to `worker add` (top-level
  `register` remains reserved for enrollment).
- Inline task results are capped at 65536 bytes serialized `outputData`;
  SQL policy `inline_max_bytes` now defaults to 32768 (maximum 61440,
  migrating from 1 MiB) and oversized results fail with `E_RESOURCE_LIMIT`
  directing operators to `comex.sql.extract` or artifact destinations.

## [0.1.0] - 2026-12-25

### Added

- Conductor OSS 3.34.12 async REST adapter with HTTPS/1.1 Basic auth, proxy/CA
  support, poll backoff, update v2 with v1 fallback, circuit breaker, and safe
  `count=0` authentication probe.
- Host supervisor with multiple isolated worker subprocesses, persistent host
  identity, OS-level single-instance lock, crash restart with jittered
  exponential backoff, graceful drain, stale detection, loopback authenticated
  control plane and SQLite worker registry.
- Worker execution lifecycle with bounded concurrency, multiple task types per
  worker, idempotency keys, atomic artifact finalization, durable pending
  result outbox, retry classification, structured execution timings and
  graceful cancellation.
- Secure SQL Server connector via ODBC Driver 18/pyodbc, bounded connection
  pools, parameterized templates, approved stored procedures, restricted
  read-only SQL parser, typed parameters, table/view/schema/function
  allowlists, timeouts, row/byte limits and audit metadata.
- Streaming extraction to JSONL, CSV and Parquet with gzip/zstd/snappy
  compression, SHA-256 manifests, local/S3 staging and expiry cleanup.
- Streaming typed transform (`filter`, `select`, `rename`, `limit`) and export
  tasks over local artifacts.
- Typer CLI with configuration validation, diagnostics/doctor, host/worker
  lifecycle, service management, logs, Prometheus metrics, SQL/task
  validation, probes and local benchmarks.
- Windows pywin32 service integration, PowerShell deployment scripts, Linux
  systemd integration and scripts, production Dockerfile and Compose examples.
- Generated JSON Schemas for configuration and all seven task input/output
  contracts; Conductor task/workflow metadata validation.
- GitHub Actions CI (Linux/Windows tests, lint, mypy, Docker smoke), security
  workflow (pip-audit, gitleaks, Trivy) and release workflow (GitHub release
  artifacts, GHCR image).

### Verified locally

- 224 automated tests, including runtime integration tests, supervisor
  subprocess lifecycle test (multi-worker, scale, crash restart, drain),
  SQL policy/injection regressions, artifact round-trips, real self-signed TLS
  rejection/acceptance, proxy failure classification, and diagnostics.
- Synthetic benchmark evidence for 1,000 to 1,000,000 rows with bounded RSS.

### Pending environment validation

- Live corporate SQL Server connectivity, permissions and certificate trust.
- Live Zscaler/proxy path and deployed Conductor worker gateway credentials.
- Windows SCM installation under the actual dedicated service account.
- Linux systemd installation on the target host.
- Real SQL Server throughput benchmarks.
