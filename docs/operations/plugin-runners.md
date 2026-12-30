# Plugin runners

Installed `CW.Plugin.*` plugins run as SDK-backed worker processes supervised by
the host supervisor. This document defines the process model, the SDK
configuration, and the install-time registration verification.

## Layout and record

- Installed files: `<host.state_dir>/plugins/<plugin_id>/` (`plugin.json`, entry point, README).
- Installed record: `<host.state_dir>/plugins/installed.json` with `plugin_id`, `repo`,
  `commit`, `task_types`, and `entry_point` per plugin.
- `comex-worker plugin install <repo-or-plugin-id> [--worker <id>]` writes both atomically.
- `comex-worker plugin update <plugin-id>` fetches the installed repository's current
  commit, re-runs the same manifest/decorated-task/ownership verification as install,
  and atomically replaces files, record and worker assignments.

## Process model

- One plugin runner process per assigned `(worker slot, plugin)` pair. A plugin is
  assigned to a worker slot when at least one of its `task_types` is in that worker's
  `task_types` and an installed record exists. Install adds every declared task type
  to the selected worker's configured `task_types`. Update adds newly declared types to
  workers that were assigned any old declared type and removes old types no longer
  declared, preserving unrelated configured types.
- The supervisor spawns plugin runners when the worker starts (initial start,
  `worker start`, scale/restart), restarts crashed plugin runners with the same
  backoff policy as workers, and forwards `DRAIN`/`STOP` to plugin runners.
  Shutdown stops every plugin runner; none are left unmanaged. The supervisor
  runs task work only through plugin runners; a worker with no configured task
  types runs no task poller and has no plugin runner spawned.
- `python -m comex_worker.plugins.runner <config> --worker-id <slot> --plugin-id <id>
  [--stdin-control] [--log-file <path>]` is the runner entry point. It supports
  `STOP`/`DRAIN`/`TERMINATE`/`QUIT` on stdin when `--stdin-control` is set, and
  SIGINT/SIGTERM.
- The worker runtime has no built-in task poller or executor: all Conductor task
  polling and completion runs through plugin runners. The configured
  `task_types` list reports plugin types for enrollment/approval and status, and
  every configured type must be served by exactly one installed plugin.
- Install starts a temporary runner to perform registration, verifies every enabled
  task definition through the worker-scoped read-back route, then stops that verification
  runner before returning. The host supervisor starts the long-running runner after
  the install (it reloads the worker configuration for plugin assignments).
- After a successful update the CLI asks a running supervisor to restart the affected
  plugin runners through `POST /plugins/<plugin-id>/restart`. The supervisor reloads the
  worker configuration, stops old plugin runners for the plugin, and starts them again
  against the new code/types. If no supervisor is reachable the update succeeds and the
  CLI reports the restart as required/pending.
- `comex-worker task validate` resolves a plugin-backed task type from installed plugin
  records and the selected worker's enabled `task_types`. Success reports `plugin_id`,
  `task_type`, `worker_id` and `mode: plugin`; types with no installed plugin owner are
  rejected with a clear error, types not enabled on the worker fail authorization, and
  malformed JSON or a non-object request is rejected before plugin resolution.
  Validation and dispatch are plugin-only: a type without an installed plugin
  owner is rejected, and worker configuration validation rejects configured
  types that no installed plugin serves (or that more than one plugin declares).

The plugin-facing runtime API for connectors, secrets, storage, artifact state and
result reporting is specified in [plugin runtime API](../contracts/plugin-runtime-api.md).
The reference `comex.data.export` plugin lives in `examples/plugins/cw.plugin.dataexport`.

## SDK configuration

- The runner imports the installed entry point and executes the decorated workers for
  every declared task type enabled on the worker inside SDK `TaskRunner`s.
- `worker_id` is the enrolled credential's canonical worker UUID. Every SDK request
  (metadata registration/read-back and polling/update) uses a shared HTTPX client
  carrying the gateway `apikey` header; no token or Basic auth flow is used.
- Transport mirrors `conductor` config: TLS verification with `ca_bundle`/
  `allow_cert`/client certs, `proxy`, `trust_env`, and timeouts. HTTP/2 and redirects
  are disabled.
- `thread_count` is capped at 10 so the SDK batch poll `count` never exceeds Worker
  Management's 10-task cap.
- Registration creates/updates the definition through the worker-scoped
  `POST/PUT /api/metadata/taskdefs` route. The CLI never POSTs task definitions itself
  and no static task-definition list is maintained.
- Plugin runners require `conductor.auth_mode: api_key` and an enrolled worker
  credential; install fails clearly otherwise.

## Install/update verification and rollback

1. Fetch/validate the plugin and stage files (no worker state changes yet). Update
   resolves the repository from the installed record and checks ownership conflicts
   against every other installed plugin.
2. Move files, record, and config into place with backups of the previous state.
3. Start the temporary runner and poll `GET /api/metadata/taskdefs/<name>` until the
   definition reads back with the matching `name`.
4. On any startup/registration/read-back failure, stop the runner, restore the previous
   plugin directory, record, and config, and exit non-zero.
5. On success, stop the temporary runner, delete the backup, and report id/repo/commit/
   task type list without credentials. Update reports old/new commit, added/removed task
   types, affected workers and the runner restart state.
