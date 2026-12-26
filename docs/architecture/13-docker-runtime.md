# W-13 — Docker Runtime

**Component:** W-13 Docker Runtime (ComEx-Worker container image, entrypoint and Compose examples).
**Status:** Dockerfile and single/multi-worker Compose examples implement
ADR-0010 defaults (digest-pinned bases, UID 10001, read-only rootfs, combined CA
mount, per-instance Compose projects and volumes, file SQL secret, credential
volume/mounted-secret alternative, log rotation, healthcheck/restart). Docker
packaging contract tests and CI read-only/credential/healthcheck/Compose smoke
checks are recorded locally; no live Docker/Zscaler/corporate deployment
evidence is recorded. Evidence markers: `[V]` verified source, `[A]` assumption,
`[P]` proposed, `[O]` open/needs validation.

## 1. Component identifier and name

**W-13 — Docker Runtime.** The containerized ComEx-Worker packaging: a non-root Python 3.12 image with ODBC Driver 18, read-only image filesystem with tmpfs/volumes, outbound-only networking, tini entrypoint, healthcheck and Compose deployment patterns.

## 2. Purpose and business objective

- Offer a portable Linux worker runtime for hosts where Docker is the approved packaging model, without host-level Python/ODBC installation `[V]` v3 §10, `Dockerfile`.
- Run with least privilege and bounded resources: non-root UID/GID 10001, read-only rootfs, dropped caps, no-new-privileges, memory/CPU limits, no published ports `[V]` `Dockerfile`, `deploy/docker/*.yml`.
- Support either isolated one-worker-per-container deployments or a supervisor-managed multi-worker container for density; the container is one supervisor instance with one enrolled identity and API key, and multiple local `workers[]` entries under that supervisor are task-execution entries sharing that credential. Multiple independent identities require separate containers, each with its own enrollment, config, state volume, credential and limits `[V]` `deploy/docker/`, `[P]` W-10.
- Keep config, CA trust, secrets, state and logs explicit mounts so upgrades and rollback preserve state `[V]` `deploy/docker/*.yml` `[P]` upgrade procedure.

## 3. Scope and explicit non-scope

**In scope:** image build contents and user; read-only rootfs and writable mounts; CA trust in container; outbound-only networking/no published ports; healthcheck; entrypoint/signal handling; Compose single/multi-worker examples; multi-instance Compose pattern; secrets delivery; image upgrades/rollback; image supply chain.
**Non-scope:** Docker daemon/host installation, registry hosting, Dokploy service configuration for the Conductor platform stack (ComEx-Conductor C-02), Windows/Linux native service managers (W-11/W-12), Zscaler policy (W-14), worker identity/enrollment (W-03/W-04), data pipeline (W-09).

## 4. Responsibilities

| Area | Responsibility | Evidence |
|---|---|---|
| Image | Python 3.12, venv, ODBC Driver 18, unixODBC, tini, ca-certificates, non-root 10001 | `Dockerfile` `[V]` |
| Runtime user | `USER 10001:10001`, group comex, dirs owned 0750 | `Dockerfile` `[V]` |
| Isolation | `read_only: true`, tmpfs `/tmp`, cap_drop ALL, no-new-privileges, user | Compose `[V]` |
| Networking | No `ports` or `expose`; outbound-only; loopback control inside container | Compose, `supervisor/control.py` `[V]` |
| Health | `comex-worker ... host status --check` every 30 s; `restart: unless-stopped` restarts exited containers only | Dockerfile, Compose `[V]` |
| Lifecycle | `tini -g --`, supervisor run, stop grace 45 s, drain | Dockerfile, Compose `[V]` |
| Config/CA | Read-only config, queries, combined CA bundle mounted over `/etc/ssl/certs/ca-certificates.crt`; env `SSL_CERT_FILE`/`AWS_CA_BUNDLE` + `conductor.ca_bundle`; ODBC OS trust path | Compose `[V]` CI/local `[V]` live ODBC `[O]` |
| State/logs | Per-project named volumes for `/var/lib/comex-worker`, `/var/log/comex-worker`; per-project credential volume | Compose `[V]` |
| Secrets | Writable credential volume (default) or read-only mounted secret; SQL secret file mount; no Basic/SQL password env | Compose, runbook `[V]` |

## 5. Component architecture diagram

```mermaid
flowchart LR
  subgraph Host[Corporate Linux/Docker host or approved runtime]
    subgraph C[Container UID 10001, read-only rootfs]
      T[tini -g --] --> S[comex-worker supervisor run]
      S --> W1[worker entries]
      S --> ST[(/var/lib/comex-worker volume)]
      S --> LG[(/var/log/comex-worker volume)]
      CFG[/etc/comex-worker config + queries + CA: ro/]
      S --> CFG
      S --> TMP[/tmp tmpfs/]
    end
  end
  W1 -->|outbound 443 HTTPS/1.1 via Zscaler| GW[APISIX/WM/Conductor]
  W1 -->|TCP 1433 TLS| SQL[(SQL Server)]
  W1 -->|optional egress to approved S3| S3[(S3-compatible)]
  SH[Operator: docker compose / image digest] --> C
```

## 6. Internal module structure

| File | Role |
|---|---|
| `Dockerfile` | Digest-pinned multi-stage build: uv builder (`uv sync --frozen --no-dev --no-editable`) and runtime image with Microsoft ODBC Driver 18, unixODBC, tini; curl/gnupg removed after driver install; creates `comex` 10001, dirs `/etc/comex-worker`, `/etc/comex-worker/queries`, `/var/lib/comex-worker`, `/var/lib/comex-worker/credentials`, `/var/log/comex-worker`, config mountpoint; CA/credential env; `HEALTHCHECK`; `ENTRYPOINT`/`CMD` `[V]` |
| `.dockerignore` | Bounded build context: excludes VCS, tests, docs, deploy/config/scripts, caches and secrets `[V]` |
| `deploy/docker/docker-compose.single-worker.yml` | One supervisor/container/identity; required instance/image/config/CA/secret paths, file SQL secret, credential/state/log volumes, read-only rootfs, tmpfs, limits, log rotation, healthcheck `[V]` |
| `deploy/docker/docker-compose.multi-worker.yml` | Same shape for one identity with multiple `workers:` entries; one container shares its credential/state `[V]` |
| `config/examples/production.yaml`, `production-multi-worker.yaml` | Configs mounted at `/etc/comex-worker/comex-worker.yaml` `[V]` |
| `src/comex_worker/services/linux/systemd.py` | Not used in Docker; `service status` reports `systemctl` unavailable `[V]` |
| `src/comex_worker/observability/logging.py` | JSON stdout to Docker log driver; optional rotating file on log volume; file mode 0600 `[V]` |
| `src/comex_worker/supervisor/control.py` | Loopback control; healthcheck uses `host status --check`; `/metrics` `[V]` |
| `src/comex_worker/security/secrets.py` | `env:`, `file:`, `systemd:` (not in container), `dpapi:` (Windows only) `[V]` |

## 7. External dependencies

- Docker Engine/Compose (or compatible orchestrator); host kernel/network for outbound egress; container registry (GHCR or approved internal registry) `[A]` `[O]` registry policy.
- Base images `python:3.12-slim-bookworm@sha256:...` and `ghcr.io/astral-sh/uv:0.12.10@sha256:...` (digest-pinned build args; refresh pins deliberately) `[V]` `Dockerfile`.
- Network at build time: Debian apt repositories and `packages.microsoft.com` for ODBC Driver 18; EULA accepted by build (`ACCEPT_EULA=Y`) `[V]` `Dockerfile` `[O]` approved build mirror.
- Corporate egress/proxy/Zscaler path to the worker hostname and SQL Server; container DNS and CA trust must match the host `[V]` W-14 `[O]` Docker Desktop/WSL/transparent proxy behavior.
- Secrets: Compose file secret for SQL password and writable credential volume (or mounted read-only credential secret); no secret values in Compose env, no Docker socket or host filesystem mounts beyond config/queries/CA/secret in the examples `[V]` `deploy/docker/*.yml`.

## 8. Interfaces and integration contracts

**Image contract:** working dir `/var/lib/comex-worker`; user `10001:10001`; config path `/etc/comex-worker/comex-worker.yaml`; queries `/etc/comex-worker/queries`; combined CA bundle `/etc/ssl/certs/ca-certificates.crt`; default credential path `/var/lib/comex-worker/credentials/credential.json` via `COMEX_WORKER_CREDENTIAL_PATH`; state `/var/lib/comex-worker`; logs `/var/log/comex-worker`; no `EXPOSE`/published port; `ENV` includes `PYTHONDONTWRITEBYTECODE=1`, `PYTHONUNBUFFERED=1`, `PATH=/opt/venv/bin:...`, `SSL_CERT_FILE`/`AWS_CA_BUNDLE`; writable only via tmpfs/volumes; `VOLUME` declarations are not used so mounts are explicit `[V]` `Dockerfile`.
**Entrypoint contract:** `tini -g --` (PID 1, signal forwarding/reaping) then `comex-worker --config /etc/comex-worker/comex-worker.yaml supervisor run`; SIGTERM triggers supervisor drain (default `shutdown_timeout_seconds` 30 s plus 5 s grace) before Compose `stop_grace_period: 45s` / Docker kill `[V]` `Dockerfile`, `docker-compose.*.yml`, `supervisor/supervisor.py`.
**Healthcheck contract:** `comex-worker --config /etc/comex-worker/comex-worker.yaml host status --check`; interval 30 s, timeout 10 s, start period 20 s, retries 3 (both Dockerfile and Compose); exits 0 only when host is healthy, 5 otherwise; requires readable config/state and reachable loopback control; verified under read-only rootfs in local/CI smoke (`healthy=False` exit 5) `[V]` `Dockerfile`, `cli/app.py` `host_status`, `supervisor/status.py` `build_host_status`.
**Network contract:** no published ports; control binds `127.0.0.1` inside the container; healthcheck runs inside container; only outbound TCP 443 to worker gateway/S3 and TCP 1433 to SQL are required; no inbound corporate port `[V]` compose, `supervisor/control.py`, `docs/operations/corporate-dependencies.md`; target worker routes require HTTPS/1.1 through Zscaler `[V]` W-14.
**Volume/mount contract (examples):** config, queries and CA bundle read-only; CA bind-mounted over `/etc/ssl/certs/ca-certificates.crt`; project-scoped named volumes `comex-worker-state` -> `/var/lib/comex-worker`, `comex-worker-credentials` -> `/var/lib/comex-worker/credentials`, `comex-worker-logs` -> `/var/log/comex-worker`; `tmpfs /tmp:size=256m,mode=1777,noexec,nosuid,nodev` (single) or 512m (multi); SQL secret file via Compose secret at `/run/secrets/comex-sql-password` (0400, UID/GID 10001) `[V]` `deploy/docker/*.yml`.
**Environment (examples):** required `COMEX_INSTANCE`, `COMEX_WORKER_IMAGE` (digest-pinned), `COMEX_WORKER_CONFIG_PATH`, `COMEX_WORKER_CA_BUNDLE_PATH`, `COMEX_SQL_PASSWORD_PATH` (`:?` fails compose if unset); fixed `COMEX_SQL_PASSWORD_REF=file:/run/secrets/comex-sql-password`, `COMEX_WORKER_SERVICE_ACCOUNT/GROUP=comex`, `SSL_CERT_FILE`/`AWS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt`; optional `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY` default `127.0.0.1,localhost` `[V]` `deploy/docker/*.yml`. No `COMEX_WORKER_PASSWORD`, `COMEX_SQL_PASSWORD` or `REQUESTS_CA_BUNDLE` in target examples. Runtime code reads `conductor.ca_bundle` or `SSL_CERT_FILE`; `AWS_CA_BUNDLE` covers boto3/S3 `[V]` `security/tls.py`.
**Compose resource contract:** `mem_limit` 2g (single) or 4g (multi), `cpus` 2.0 or 4.0, `stop_grace_period: 45s`, `restart: unless-stopped`, `user: 10001:10001`, `read_only: true`, `security_opt: no-new-privileges:true`, `cap_drop: ALL`, `json-file` logging `max-size: 10m`, `max-file: 5` `[V]`.

**Per-instance Compose shape [V]:** one Compose project (`name: comex-worker-${COMEX_INSTANCE}`) and container (`container_name: comex-worker-${COMEX_INSTANCE}`) per enrolled worker identity, with own config mount and project-scoped state/log/credential volumes, own SQL secret, shared read-only CA bundle, same digest-pinned image; no shared state volume between instances; no published ports (W-10). A container's config may contain several `workers[]` entries; those entries are task-execution entries under the container's single identity and share its API key. Do not run two independent identities in one container; to add a second identity on the same host, run a second Compose project with a distinct `COMEX_INSTANCE`, config and volumes (the multi-worker example is for one identity with several task-execution entries, not for multiple identities).

## 9. Data models and state transitions

**Container lifecycle:** created -> running (supervisor starts workers) -> healthy/unhealthy (Docker health status) -> stopping (SIGTERM) -> stopped/removed; `restart: unless-stopped` restarts an exited container except deliberate stop; Docker health status does not automatically restart unhealthy containers `[V]`/`[A]`.
**State files inside container:** `/var/lib/comex-worker/host.json`, `registry.sqlite3` (+ WAL), `supervisor.lock`, `control.token`, `tmp/artifacts/`; config `/etc/comex-worker/comex-worker.yaml`; logs `/var/log/comex-worker/*.log`; artifacts under configured destination root (default `/var/lib/comex-worker/artifacts`) `[V]` `core/identity.py`, `registry/store.py`, `storage/manager.py`, `config/examples/production.yaml`.
**Persistence rule:** named state and log volumes must survive container recreate/upgrade; deleting them loses idempotency/outbox/host identity and may cause re-execution; artifact destinations outside volumes must be mounted separately `[V]` `docs/adr/0003-local-registry-idempotency-outbox.md` `[P]` backup guidance.
**Credentials:** one API key + one server-issued worker ID per container/supervisor instance (shared by its local `workers[]` entries) live in the writable credential volume (`/var/lib/comex-worker/credentials/credential.json`, `0600`, UID/GID 10001) for hot-reload rotation, or in a read-only mounted secret via `file:` ref (static-only, recreate to rotate); not in Compose environment or image layers `[V]` W-03/ADR-0010.

## 10. Configuration and environment variables

| Variable / mount | Example / default | Notes |
|---|---|---|
| `COMEX_WORKER_CONFIG_PATH` (host, Compose interpolation, required) | per-instance config path | Source config mounted ro at `/etc/comex-worker/comex-worker.yaml` `[V]` |
| `COMEX_WORKER_QUERIES_PATH` | `../../config/queries` | Mounted ro at `/etc/comex-worker/queries` `[V]` |
| `COMEX_WORKER_CA_BUNDLE_PATH` (required) | approved combined CA bundle | Mounted ro over `/etc/ssl/certs/ca-certificates.crt`; config `conductor.ca_bundle` and `SSL_CERT_FILE`/`AWS_CA_BUNDLE` use that path `[V]` |
| `COMEX_WORKER_IMAGE` (required) | digest-pinned GHCR image | No mutable default; pin digest for production `[V]` |
| `COMEX_INSTANCE` (required) | unique instance ID | Matches `host.instance_id`; Compose project/container name `comex-worker-<instance>` `[V]` |
| `COMEX_SQL_PASSWORD_PATH` (host, Compose interpolation, required) | host SQL secret file | Mounted as Compose secret `/run/secrets/comex-sql-password` (0400, UID/GID 10001) `[V]` |
| `COMEX_SQL_PASSWORD_REF` | `file:/run/secrets/comex-sql-password` | Config `password_ref` expansion; no SQL password in Compose env `[V]` |
| `COMEX_WORKER_SERVICE_ACCOUNT`, `COMEX_WORKER_SERVICE_GROUP` | `comex` | Matches container user for doctor identity check `[V]` |
| `COMEX_WORKER_CREDENTIAL_PATH` | `/var/lib/comex-worker/credentials/credential.json` | Image default credential path on the credential volume `[V]` |
| `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY` | empty / `127.0.0.1,localhost` | Proxy settings; NO_PROXY must not bypass required Zscaler path `[V]` `[P]` |
| `SSL_CERT_FILE`, `AWS_CA_BUNDLE` | `/etc/ssl/certs/ca-certificates.crt` | HTTPX TLS resolver and boto3/S3 trust path; `REQUESTS_CA_BUNDLE` removed `[V]` |
| `COMEX_WORKER_STATE_DIR`, `COMEX_WORKER_QUERIES_DIR`, `COMEX_WORKER_ARTIFACTS_DIR`, `COMEX_WORKER_LOG_FILE` | config defaults | Paths inside config examples; must be writable/mounted `[V]` |
| image `HEALTHCHECK` config path | `/etc/comex-worker/comex-worker.yaml` | Must match mounted config path; healthcheck has no alternate path `[V]` `Dockerfile` |

**Host compile-time args:** `PYTHON_IMAGE`, `UV_IMAGE` default digest-pinned refs `[V]` `Dockerfile`.

## 11. Authentication and authorization

- **Container identity:** non-root `comex` UID/GID 10001; read-only rootfs; no capabilities; no-new-privileges `[V]` `Dockerfile`, Compose; no Docker socket/host PID/privileged flags in examples `[V]`.
- **Worker identity:** one enrolled worker identity + one API key per container/supervisor instance, sent as the `apikey` header, issued by WM enrollment and stored in the credential volume or mounted secret; all local `workers[]` entries in the container share it and use the server-issued worker ID as canonical `workerid`/`workerId`; multiple independent identities need separate containers `[V]` W-03/W-04, ADR-0006/0007, ADR-0010.
- **Secrets:** credential volume default or read-only mounted secret; SQL secret file mount; no secret values in Compose env/image/config YAML/command line/labels/logs `[V]` `deploy/docker/*.yml`; config refs `file:` syntax.
- **Network exposure:** no published ports; control only loopback inside container; corporate firewall/Zscaler egress only; no inbound port or VPN `[V]` compose, `docs/architecture/architecture.md`, v3 §10.
- **CA trust:** combined approved CA mounted read-only over `/etc/ssl/certs/ca-certificates.crt`; TLS verification never disabled (`verify: Literal[True]`, `http2: Literal[False]`); ODBC uses the OS trust path replaced by that bundle `[V]` `Dockerfile`, `core/config.py`, `security/tls.py`; live ODBC/S3 check `[O]`.
- **SQL rights:** read-only login/grants enforced by DBA, not the container; container cannot elevate SQL permissions `[V]` `docs/adr/0007-authorization-and-trust.md`.

## 12. Error handling and failure scenarios

| Scenario | Behaviour | Status |
|---|---|---|
| Missing required env | Compose interpolation `:?` aborts before start | `[V]` compose |
| Image pull/tag unavailable | Compose fails; use digest-pinned image/registry credentials | `[O]` deployment procedure |
| CA missing/invalid | `TlsError` (`Configured CA bundle is missing or not a file` / load failure); worker DEGRADED; never disables verify | `[V]` `security/tls.py`, `conductor/client.py` |
| ODBC/SQL cert untrusted in container | SQL `TlsError` at doctor/probe/task; corporate CA must be in the combined mounted bundle | `[V]` `connectors/mssql/connector.py` `[O]` container ODBC live check |
| State volume missing/read-only | Registry/identity writes fail; supervisor start fails; healthcheck unhealthy | `[V]` `core/identity.py`, `registry/store.py`, read-only smoke |
| `read_only` rootfs write attempt | Python/temp/ODBC writes fail; writable paths are only `/tmp` tmpfs, state/log/credential volumes | `[V]` CI/local read-only smoke (pyarrow/Python/registry) `[O]` ODBC temp files live |
| UID/permission mismatch on bind mount | Config/secret unreadable or state unwritable; container fails | `[V]` documented uid 10001 ownership; image mountpoints pre-owned `[A]` live |
| Healthcheck fails | Container marked unhealthy; Compose does not auto-restart on unhealthy; external monitor must alert/restart | `[V]` Docker semantics, `restart: unless-stopped`, `host status --check` smoke |
| SIGTERM/stop | tini forwards; supervisor drains; Docker kills after 45 s; active task may be cancelled and CANCELED reported or outboxed | `[V]` `Dockerfile`, `runtime/worker.py` `[O]` live test |
| Supervisor crash | Container exits; `restart: unless-stopped` restarts whole container; worker restarts | `[V]` compose, `supervisor.py` |
| Disk full on state/log volume | Tasks fail `E_RESOURCE_LIMIT`/`E_STORAGE`; registry writes may fail; prune expired artifacts; operator frees space | `[V]` `storage/manager.py`, `processing/artifacts.py` `[O]` container volume sizing |
| Network/Zscaler failure | HTTPS poll fails; worker DEGRADED/backoff; outbox; no container exit | `[V]` `conductor/client.py`, `runtime/worker.py` |
| Build-time Microsoft repo/apt failure | Image build fails; use approved mirror or cached base | `[O]` supply chain policy |
| `docker compose down -v` | Deletes state/log volumes; loses idempotency/outbox/host identity; next start re-creates host identity | `[V]` compose named volumes `[P]` backup before removal |

## 13. Logging, monitoring and audit requirements

- Container stdout/stderr carry JSON logs (structlog) plus supervisor logs; Compose configures the `json-file` driver with `max-size: 10m`/`max-file: 5`; `/var/log/comex-worker` is an explicit named volume for the optional rotating file handler `[V]` `Dockerfile`, `deploy/docker/*.yml`, `observability/logging.py`.
- Redaction processor runs in-process for all handlers; no secrets/SQL rows/SQL text; logs include worker/task/workflow IDs; target instance/host metadata and correlation via headers `[V]` `core/redaction.py` `[P]` W-15.
- Health: Docker `HEALTHCHECK` uses `host status --check` (exit 5 unhealthy); `docker inspect`/Compose shows health; no Prometheus scrape by default; control metrics are loopback inside container `[V]` `Dockerfile`, `supervisor/control.py` `[O]` host-side scrape requires exec/sidecar/network.
- Target WM heartbeat (30 s/offline 90 s, one per container/supervisor instance reporting aggregate active/capacity across its `workers[]` entries) adds server-side liveness separate from container health; worker local heartbeat remains per supervisor `[P]` heartbeat contract / identity unit; no Prometheus/cAdvisor exists in current infrastructure (Beszel only) `[V]` brief §26.
- Audit: registry executions/idempotency/outbox on state volume; logs to Docker; no central worker audit sink; target collect via approved log driver or WM heartbeat/audit `[P]`.
- Support: operator can run `docker compose logs`, `docker inspect --format '{{json .State.Health}}'`, `docker exec <c> comex-worker --config ... doctor --json`, `host status`; no support bundle `[P]`.

## 14. Performance and resource constraints

- Compose limits: single-container 2 GiB / 2 CPU; multi-worker container 4 GiB / 4 CPU; tmpfs `/tmp` 256 MiB or 512 MiB; named volumes on host disk `[V]` `deploy/docker/*.yml`.
- Worker concurrency/SQL pools bounded by config invariants (`max_workers`, `max_concurrent_tasks`, `max_sql_connections`) per container `[V]` `core/config.py`.
- Multi-worker container reduces per-process overhead by sharing one Python image/volume and one supervisor/identity/state/failure domain (one credential covering its `workers[]` task-execution entries) `[V]` `deploy/docker/docker-compose.multi-worker.yml`; adding a second independent identity requires a second container/service with its own state and credential, trading memory for isolation `[P]`.
- Artifact limits/disk per W-09; state volume must hold SQLite registry, WAL, outbox and S3 temp staging; log volume bounded by rotation `[V]` `storage/manager.py` `[P]` volume sizing.
- Container startup includes Python/ODBC import; healthcheck start_period 20 s; heavy artifacts/ODBC work scales with CPU/memory limits; benchmark evidence is Linux synthetic, not container/Zscaler `[V]` `docs/operations/benchmarks.md` `[O]`.

## 15. Security considerations

- **Least privilege container:** non-root fixed UID/GID 10001; read-only root filesystem; `cap_drop: ALL`; `no-new-privileges`; no host mounts except explicit config/queries/CA/state/log; no Docker socket; no privileged mode `[V]` compose `[P]` keep enforced in deployment policy.
- **Image supply chain:** base images are digest-pinned in `Dockerfile`; Compose requires explicit `COMEX_WORKER_IMAGE` (pin digest in production); CI has pip-audit/Trivy per README/AGENTS; build in approved environment; verify provenance `[P]` `[V]` Dockerfile/Compose.
- **Secrets:** API key and SQL secret never in Compose env, image, config or logs; credential volume (0600 UID 10001) or read-only mounted secret; SQL secret via Compose secret `[V]` `docs/security/threat-model.md`.
- **Crypto/trust:** mount combined approved CA over OS bundle; do not add `verify: false` or ODBC `TrustServerCertificate=yes`; TLS verification and HTTP/1.1 enforced in config `[V]` `security/tls.py`, `core/config.py` `[O]` live ODBC/S3 CA validation.
- **Network:** no inbound; outbound only approved hosts; corporate firewall/Zscaler controls; avoid `network_mode: host` (not used) `[V]` compose `[P]` policy.
- **State/data:** state volume may contain inline task output/outbox/artifacts metadata; restrict host volume permissions/backups; artifacts may contain corporate data and require approved destination/TTL (W-09) `[V]` `docs/adr/0003-local-registry-idempotency-outbox.md` `[P]` volume encryption.
- **Defaults/tmpfs:** `noexec,nosuid,nodev` on tmpfs and curl/gnupg removed after build-time ODBC install; validated in image/CI smoke `[V]` `Dockerfile`, `.github/workflows/ci.yml`.
- **Docker host trust:** anyone with Docker daemon access is root-equivalent; restrict access; no socket mounted `[V]` `docs/security/threat-model.md` `[P]` host hardening.
- **Acceptance:** container worker through Zscaler with verified TLS and per-instance API key is required for production `[P]` v3 §11.

## 16. Testing and acceptance criteria

**Existing evidence:** Dockerfile + single/multi Compose; `tests/unit/test_docker_packaging.py` (hardening, CA/credential/secret env, per-instance names/volumes, config defaults); CI builds image and checks UID 10001, read-only rootfs runtime/parquet/pyodbc, ODBC driver, removal of curl/gnupg, credential volume write/read, `host status --check` exit 5 under read-only rootfs, Compose config validation; local Docker smoke verified the same on the clean image; no live deployment `[V]` `docs/architecture/acceptance-matrix.md` row 9, `README.md`, `.github/workflows/ci.yml`.
**Gaps (open):** running container through Zscaler with corporate CA; SQL connectivity from container with ODBC system trust; live read-only ODBC temp paths; mounted read-only credential secret with rotation/recreate; graceful stop/drain; two live instance containers; live upgrade/rollback with volumes; Docker Desktop/WSL or host networking path; S3 CA/proxy `[O]`.
**Target acceptance criteria:** (1) digest-pinned image starts as UID 10001 with read-only rootfs and healthy status; (2) config/CA/secret mounts work and secret is not in env/inspect; (3) container completes poll/update through Zscaler with verified TLS and API key; (4) SQL query/extraction works with corporate CA; (5) no published ports and only required egress; (6) stop drains within grace and restart recovers; (7) state volume persists across upgrade; (8) two instances run with separate state/identity/volumes `[P]`.

## 17. Architecture decisions and alternatives

- Single-worker-per-container vs supervisor-managed multi-worker container: examples document both. Decision: the container/supervisor instance is the identity and credential unit; multiple local `workers[]` entries under one supervisor are task-execution entries sharing its single credential, so the multi-worker example remains valid for one identity. Separate identities on one host require separate containers/services, each with own enrollment, state volume, credential and limits `[V]` `deploy/docker/` / `[P]` W-10 identity unit.
- Non-root UID 10001, read-only rootfs, cap drop, tini: chosen for least privilege and clean signal handling `[V]` `Dockerfile`, Compose.
- ODBC Driver 18 inside image: avoids host dependency drift, but image build requires Microsoft repository and EULA acceptance; alternative is host ODBC + bind mount (not chosen) `[V]` `Dockerfile`.
- CA via read-only mount to HTTPX bundle: simple, but ODBC/S3 trust stores need separate CA handling; alternatives: custom image with corporate CA in system store, or entrypoint CA injection (needs writable root or wrapper) `[P]` `[O]`.
- Entrypoint `tini -g --` + supervisor foreground: no systemd in container; signal/drain handled by supervisor `[V]` `Dockerfile`; alternative s6/systemd (rejected as heavier).
- Secrets: current env for development/examples vs production file/secret mount and target API key storage `[V]`/`[P]` W-03.
- Healthcheck via CLI `host status --check` rather than HTTP curl: no curl dependency for checks and exercises the real supervisor state; depends on control enabled `[V]` `Dockerfile`.

## 18. Open questions and technical blockers

1. **Resolved by ADR-0010 (CA trust):** bind-mount a combined approved CA bundle read-only over `/etc/ssl/certs/ca-certificates.crt` (base roots + corporate/Zscaler root); set `SSL_CERT_FILE`, `conductor.ca_bundle` and `AWS_CA_BUNDLE` to that path. ODBC uses the OS trust path, boto3 uses `AWS_CA_BUNDLE`, HTTPX uses `conductor.ca_bundle`; CA rotation replaces the host bundle + restarts the container. [V]
2. **Resolved by ADR-0010 (read-only rootfs):** read-only rootfs is required; writable paths are `/tmp` tmpfs, state volume, log volume and credential volume only. Implementation validates ODBC 18/pyarrow/Python writes; any unavoidable writable path becomes an explicit named volume. `[V]` local/CI smoke covers Python/pyarrow/SQLite; live ODBC temp paths remain `[O]`.
3. **Resolved by ADR-0010 (image pinning):** release images publish to GHCR (`ghcr.io/comex-dev/comex-worker`) and production Compose pins the worker image by digest; base `python`/`uv` images pinned by digest in Dockerfile/CI; provenance/CVE checks in release pipeline; approved internal registry may mirror the same digest. [V]
4. **Resolved by ADR-0010 (secrets):** default is writable named credential volume `/var/lib/comex-worker/credentials` mode `0600` UID/GID `10001:10001`; read-only mounted secret `/run/secrets/comex-worker-credential` via `credential_ref: file:/run/secrets/...` is the static alternative. Remove `COMEX_WORKER_PASSWORD`/Basic env from target examples; never put API key in Compose env. [V] implemented in Dockerfile/Compose; mounted-secret live check `[O]`.
5. **Resolved by ADR-0010 (hosting):** target is a corporate host with the Zscaler/proxy egress path; approved cloud host only with equivalent egress and security sign-off. Live Docker/WSL/Zscaler evidence remains a change-window validation item. [V]
6. **Resolved by ADR-0010 (CA env):** use `SSL_CERT_FILE`, config `conductor.ca_bundle` and `AWS_CA_BUNDLE`; remove `REQUESTS_CA_BUNDLE` from examples. [V]
7. **Resolved by ADR-0010 (healthcheck/restart):** keep Docker `HEALTHCHECK` and Compose `restart: unless-stopped`; no autoheal/watchdog component in v1; external monitoring/operator restarts unhealthy containers. [V]
8. **Resolved by ADR-0010 (upgrade/rollback):** operator switches the pinned image digest, drains/stops, backs up state/credential volumes, starts and runs doctor; rollback restores previous digest/volumes when state schema is compatible; never `docker compose down -v`. [V]
9. **Resolved by ADR-0010 (logs/metrics):** Compose uses Docker log driver with rotation limits (`max-size: 10m`, `max-file: 5` in examples); no Prometheus sidecar/stack in v1; loopback metrics via `docker exec`; WM heartbeat provides platform liveness. [V]

Resolved (canonical identity unit): one API key/credential covers one container/supervisor instance and its local `workers[]` task-execution entries; each independent identity needs its own container/service/credential. `[P]` W-10.

## 19. Dependencies on other architecture documents

- Host supervision/runtime: [architecture.md](architecture.md) (W-00), [05-worker-runtime.md](05-worker-runtime.md), [07-concurrency-resource-control.md](07-concurrency-resource-control.md), [11-windows-service.md](11-windows-service.md), [12-linux-systemd.md](12-linux-systemd.md).
- Multi-instance: [10-multi-instance-management.md](10-multi-instance-management.md); data/artifacts: [09-large-data-processing.md](09-large-data-processing.md).
- Credentials/transport/connectivity: [03-credential-storage.md](03-credential-storage.md), [04-http-transport.md](04-http-transport.md), [14-zscaler-compatibility.md](14-zscaler-compatibility.md).
- Logs/errors: [15-logging-telemetry.md](15-logging-telemetry.md), [16-error-recovery.md](16-error-recovery.md).
- Ops/security/acceptance: [../operations/runbook.md](../operations/runbook.md) §6, [../operations/corporate-dependencies.md](../operations/corporate-dependencies.md), [../security/threat-model.md](../security/threat-model.md), [../architecture/acceptance-matrix.md](../architecture/acceptance-matrix.md) row 9, [../adr/0005-supervision-and-services.md](../adr/0005-supervision-and-services.md), [../adr/0004-artifact-storage-and-governance.md](../adr/0004-artifact-storage-and-governance.md).
- Platform contracts (sibling repo): `ComEx-Conductor/docs/contracts/enrollment-contract.md`, `ComEx-Conductor/docs/contracts/heartbeat-contract.md`, `ComEx-Conductor/docs/contracts/worker-runtime-contract.md`.

## 20. Component owner and implementation boundary

**Owner:** Cross-platform Packaging Agent (Docker) with Worker Runtime Agent for supervisor/health behaviour; platform/DevOps owns the registry, image build pipeline, host Docker daemon and log driver; security owns registry/scanning policy and secret delivery standard. **Implementation boundary:** ComEx-Worker owns `Dockerfile`, `deploy/docker/*`, container docs/examples and image contents. ComEx-Conductor owns worker identity, enrollment and gateway contracts. Infrastructure owns corporate host egress/CA/proxy and Docker host hardening. This document is design and procedure only; no image build or deployment was performed by it.
