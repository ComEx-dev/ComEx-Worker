# ComEx-Worker

CLI for the ComEx-Worker runtime 0.7.3. Requires Python 3.12+ and, for SQL Server resources, Microsoft ODBC Driver 18. Uses the Conductor OSS 3.34.12 worker gateway (`conductor-python==2.1.0` compatibility check).

## Quickstart

### 1. Install

```bash
pip install comex-worker
# or
uv tool install comex-worker
```

Verify:

```bash
comex-worker --help
comex-worker version
```

### 2. Update

```bash
pip install --upgrade comex-worker
# or
uv tool upgrade comex-worker
comex-worker version
comex-worker service upgrade --dry-run
comex-worker service upgrade
comex-worker plugin update <plugin_id>
```

### 3. Replace the `.exe` launcher with `.cmd`

Windows installs `comex-worker.cmd` in the Python Scripts directory instead of the old `comex-worker.exe`. Add that directory to `PATH` in the current session to make it runnable:

```powershell
$scripts = python -c "import sysconfig; print(sysconfig.get_path('scripts'))"
$env:Path = "$scripts;$env:Path"
comex-worker.cmd --help
& "$scripts\comex-worker.cmd" version
```

When `.cmd` files are blocked by policy, run the module directly:

```powershell
python -m comex_worker --help
```

### 4. Run `init`

```bash
comex-worker init
comex-worker config validate
comex-worker doctor --offline
```

`init` writes `~/.comex/config.yaml` and `~/.comex/.env.example`; it creates no `workers[]` and sets the Worker Management endpoint `https://worker.hecvncomex.com/api/worker/v1`. Existing files are kept unless you pass `--force`.

### 5. Register the worker

```bash
comex-worker register --name dev-worker-1
comex-worker status
```

Headless or multi-worker:

```bash
comex-worker register --name dev-worker-1 --headless
comex-worker register --worker dev-worker-1 --name dev-worker-1 --timeout 300
comex-worker status --instance <instance>
```

`init` creates no `workers[]`. When no worker is configured, `register` requests the
catalog bootstrap types `comex.sql.healthcheck` and `comex.worker.healthcheck` for enrollment, creates the worker's
`workers[]` entry with an empty `task_types` list and installs its credential;
`plugin install` then adds the plugin's declared task types to that worker.
`status` never shows the API key.

### 6. Install plugins as the first job

```bash
comex-worker plugin install cw.plugin.dataexport --worker dev-worker-1
comex-worker plugin install cw.plugin.tasks
comex-worker plugin update <plugin_id>
comex-worker plugin init owner/repo --task-type <task-type>
```

`plugin install` accepts a GitHub URL, `owner/repo`, or plugin id; omit `--worker` when exactly one worker is configured. Install adds every declared task type to the selected worker.

### 7. Start the server

```bash
comex-worker server register hecvn \
  --base-url https://worker.hecvncomex.com/api \
  --username <worker-basic-auth-username> \
  --password-ref env:COMEX_WORKER_PASSWORD
comex-worker server switch hecvn
comex-worker config validate
comex-worker supervisor run
```

`supervisor run` stays in the foreground. In another terminal, run a detached supervisor or reload a running one:

```bash
comex-worker worker start
comex-worker supervisor restart
```

### 8. Run as a service or a supervisor session

Windows:

```powershell
.\deploy\windows\install-deps.ps1 -PythonExe 'C:\Program Files\Python312\python.exe'
.\deploy\windows\install-service.ps1
.\deploy\windows\status-service.ps1
.\deploy\windows\verify-connectivity.ps1
comex-worker service preflight
comex-worker service install --dry-run
comex-worker service install
comex-worker service start
comex-worker service status
```

Linux systemd:

```bash
sudo ./deploy/linux/install.sh
sudo editor /etc/comex-worker/comex-worker.env
sudo systemctl restart comex-worker
sudo journalctl -u comex-worker -o cat
comex-worker service install --dry-run --env-file /etc/comex-worker/comex-worker.env
comex-worker service install
comex-worker service start
```

Foreground supervisor session:

```bash
comex-worker supervisor run
comex-worker supervisor restart
```

### 9. Monitor multiple workers

```bash
comex-worker host status --check
comex-worker host inspect
comex-worker worker list
comex-worker worker inspect dev-worker-1
comex-worker logs --follow --worker dev-worker-1 --level error
comex-worker metrics
```

List workers enrolled in Worker Management from the same machine. Use an approved HTTPS management address in `registration.management_url` and a human Cloudflare Access session with `worker.read`:

```powershell
$env:COMEX_WORKER_ACCESS_TOKEN = cloudflared access login --app https://conductor.hecvncomex.com
try {
    comex-worker list --registered
} finally {
    Remove-Item Env:COMEX_WORKER_ACCESS_TOKEN
}
```

Filter and page the registered list (50 per page by default; `--limit` 1-200):

```powershell
comex-worker list --registered --host <hostname> --limit 50
comex-worker list --registered --cursor <next-cursor>
comex-worker --json list --registered --limit 50
```

JSON success contains `data.items` and `data.next_cursor` (`null` on the last page). Invalid arguments return `E_VALIDATION` with exit code 2.

Assumption: the Windows launcher is now `comex-worker.cmd`; `deploy/windows/*.ps1` in this checkout still references `comex-worker.exe`.

## Use cases

### Run when `.cmd` launchers are blocked

```powershell
python -m comex_worker --help
python -m comex_worker register --name dev-worker-1
python -m comex_worker host status --check
```

### Add another worker on the same host

```bash
comex-worker register --worker dev-worker-1 --name dev-worker-2
comex-worker plugin install cw.plugin.dataexport --worker dev-worker-2
comex-worker supervisor restart
comex-worker worker list
```

### Rotate or unregister a credential

```bash
comex-worker rotate --worker dev-worker-1
comex-worker register --rotate --worker dev-worker-1
comex-worker unregister --worker dev-worker-1 --reason "replaced host"
```

### Install or update a plugin

```bash
comex-worker plugin install cw.plugin.tasks --worker dev-worker-1
comex-worker plugin update cw.plugin.tasks
comex-worker plugin init owner/repo --task-type <task-type> --entry-point hello_world.py
```

### Create or toggle a SQL resource

```bash
comex-worker sql config --resource-id sales-reporting \
  --server sql.corp.example --database Reporting \
  --authentication sql --username comex_worker_ro \
  --password-ref env:COMEX_SQL_PASSWORD
comex-worker sql --enable true --resource-id sales-reporting
comex-worker sql --enable false --resource-id sales-reporting
comex-worker sql validate --resource-id sales-reporting --sql "SELECT 1"
comex-worker sql probe --resource-id sales-reporting
```

`sql config` accepts secret references only, validates the saved config atomically, and never restarts running workers.

### Validate before rollout and validate a task request

```bash
export COMEX_WORKER_QUERIES_DIR=/etc/comex-worker/queries
comex-worker config validate --check-files
comex-worker config show
comex-worker doctor
comex-worker task validate \
  --task-type cw.plugin.sample_task \
  --input '{"request_id":"req-1"}'
```

`task validate` checks installed plugin ownership and worker assignment; it does not contact Conductor or execute the plugin input contract.

### Stop, drain, restart, or scale workers

```bash
comex-worker worker stop dev-worker-1
comex-worker worker drain dev-worker-1
comex-worker worker restart dev-worker-1
comex-worker worker scale dev-worker-1 4
comex-worker worker start dev-worker-1
comex-worker worker stop
comex-worker worker drain
comex-worker worker restart
comex-worker worker start
```

### Service upgrade, rollback, and removal

```bash
comex-worker service upgrade --dry-run
comex-worker service upgrade --backup-dir <backup-dir>
comex-worker service rollback --backup-dir <backup-dir>
comex-worker service restart --dry-run
comex-worker service stop
comex-worker service uninstall --dry-run
sudo ./deploy/linux/uninstall.sh
```

### Use the production config examples

```bash
cp config/examples/production.yaml ~/.comex/config.yaml
cp config/examples/production-multi-worker.yaml ~/.comex/config.yaml
```

Windows service config path:

```powershell
Copy-Item config\examples\windows-production.yaml C:\ProgramData\ComEx\Worker\comex-worker.yaml
```

Query templates live under `config/queries/`; the DBA reference is `config/policies/mssql-readonly-grants.sql`.

### Run with Docker

```bash
docker build -t comex-worker:local .
export COMEX_INSTANCE=sales-a
export COMEX_WORKER_IMAGE=ghcr.io/comex-dev/comex-worker@sha256:<digest>
export COMEX_WORKER_CONFIG_PATH=/etc/comex-worker/sales-a/comex-worker.yaml
export COMEX_WORKER_QUERIES_PATH=/etc/comex-worker/queries
export COMEX_WORKER_CA_BUNDLE_PATH=/etc/comex-worker/trust/ca-certificates.crt
export COMEX_SQL_PASSWORD_PATH=/run/secrets/sales-a-sql-password
docker compose -f deploy/docker/docker-compose.single-worker.yml up -d
docker compose -f deploy/docker/docker-compose.multi-worker.yml up -d
```

### Monitor multiple local workers

```bash
comex-worker host status --check
comex-worker host inspect
comex-worker worker list
comex-worker worker inspect dev-worker-1
comex-worker worker inspect dev-worker-2
comex-worker logs --lines 200
comex-worker logs --follow --worker dev-worker-1 --level error
comex-worker logs --request-id <request-id>
comex-worker metrics
comex-worker --json metrics
```

### List registered workers across hosts

```powershell
$env:COMEX_WORKER_ACCESS_TOKEN = cloudflared access login --app https://conductor.hecvncomex.com
try {
    comex-worker list --registered --limit 50
    comex-worker list --registered --host <hostname>
    comex-worker list --registered --cursor <next-cursor>
    comex-worker --json list --registered --limit 50
} finally {
    Remove-Item Env:COMEX_WORKER_ACCESS_TOKEN
}
```

### Diagnose connectivity and collect a support bundle

```bash
comex-worker doctor
comex-worker doctor --skip-sql
comex-worker doctor --offline
comex-worker support-bundle --output support-bundle.json --offline
```

### Switch the active Conductor server

```bash
comex-worker server register hecvn --base-url https://worker.hecvncomex.com/api --username <worker-basic-auth-username> --password-ref env:COMEX_WORKER_PASSWORD
comex-worker server switch hecvn
comex-worker config validate
comex-worker supervisor restart
```

### Change Conductor certificate trust or run the benchmark

```bash
comex-worker config --allow-cert true
comex-worker config --allow-cert false
comex-worker config show
comex-worker benchmark --profile all
```

See [docs/operations/worker-onboarding.md](docs/operations/worker-onboarding.md) and [docs/operations/runbook.md](docs/operations/runbook.md) for host prerequisites.
