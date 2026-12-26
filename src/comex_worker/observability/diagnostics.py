from __future__ import annotations

import asyncio
import getpass
import os
import platform
import socket
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

from comex_worker.conductor.client import (
    ConductorClient,
    preflight_unauthenticated_request,
)
from comex_worker.connectors.factory import create_connector
from comex_worker.core.config import AppConfig, ConductorConfig
from comex_worker.core.errors import (
    ComexError,
    ErrorCode,
)
from comex_worker.core.identity import os_name
from comex_worker.credentials.store import CredentialStore
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.templates import load_templates
from comex_worker.storage.manager import StorageManager
from comex_worker.supervisor.heartbeat import read_heartbeat_state

CheckStatus = Literal["pass", "fail", "skip", "warn"]


@dataclass(slots=True)
class Check:
    name: str
    category: str
    status: CheckStatus
    evidence: str
    detail: str
    owner: str = "platform"
    cause: str | None = None
    retryable: bool = False
    remediation: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "category": self.category,
            "status": self.status,
            "evidence": self.evidence,
            "detail": self.detail,
            "owner": self.owner,
            "cause": self.cause,
            "retryable": self.retryable,
            "remediation": self.remediation,
        }


@dataclass(slots=True)
class _Collector:
    checks: list[Check] = field(default_factory=list)

    def add(self, check: Check) -> None:
        self.checks.append(check)

    def pass_(self, name: str, category: str, detail: str, **kwargs: Any) -> None:
        self.add(Check(name, category, "pass", "measured", detail, **kwargs))

    def fail(
        self,
        name: str,
        category: str,
        detail: str,
        *,
        cause: str | None = None,
        remediation: str | None = None,
        retryable: bool = False,
        owner: str = "platform",
        evidence: str = "measured",
    ) -> None:
        self.add(
            Check(
                name,
                category,
                "fail",
                evidence,
                detail,
                owner=owner,
                cause=cause,
                retryable=retryable,
                remediation=remediation,
            )
        )

    def skip(self, name: str, category: str, detail: str) -> None:
        self.add(Check(name, category, "skip", "unavailable", detail))

    def warn(self, name: str, category: str, detail: str, **kwargs: Any) -> None:
        self.add(Check(name, category, "warn", "measured", detail, **kwargs))


def current_identity() -> str:
    user = getpass.getuser()
    if os.name == "nt":
        domain = os.environ.get("USERDOMAIN")
        if domain:
            return f"{domain}\\{user}"
    return user


def _account_matches(expected: str, actual: str) -> bool:
    if expected.startswith(".\\"):
        expected = expected[2:]
    if expected.lower() == actual.lower():
        return True
    if "\\" not in expected:
        return expected.lower() == actual.split("\\")[-1].lower()
    return False


def _sanitized_url(url: str) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}"


def _default_port(scheme: str, port: int | None) -> int:
    if port is not None:
        return port
    return 443 if scheme == "https" else 80


def _conductor_target(config: ConductorConfig) -> tuple[str, int, bool]:
    parts = urlsplit(config.base_url)
    host = parts.hostname or ""
    port = _default_port(parts.scheme, parts.port)
    proxies = getproxies()
    proxy_url = config.proxy
    if proxy_url is None and config.trust_env and not proxy_bypass(host):
        proxy_url = proxies.get(parts.scheme) or proxies.get("all")
    return host, port, bool(proxy_url)


def _proxy_details(config: ConductorConfig) -> list[tuple[str, str]]:
    details: list[tuple[str, str]] = []
    if config.proxy:
        details.append(("config.conductor.proxy", _sanitized_url(config.proxy)))
    if config.trust_env:
        for key, value in sorted(getproxies().items()):
            if key in {"no", "ftp"} or not value:
                continue
            details.append((f"env:{key}", _sanitized_url(value)))
    return details


async def _resolve(host: str, port: int, timeout: float = 5.0) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(
        loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), timeout=timeout
    )
    addresses: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        address = str(sockaddr[0])
        if address not in addresses:
            addresses.append(address)
    return addresses


async def _tcp(host: str, port: int, timeout: float = 5.0) -> None:
    reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout=timeout)
    del reader
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout=2.0)
    except (TimeoutError, OSError):
        pass


async def _network_checks(config: AppConfig, collector: _Collector, task_type: str) -> None:
    conductor = config.conductor
    host, port, via_proxy = _conductor_target(conductor)
    # Proxy resolution and reachability
    proxy_details = _proxy_details(conductor)
    if not proxy_details:
        collector.skip(
            "proxy",
            "network",
            "No explicit or environment HTTP proxy is configured for Conductor; direct connection path",
        )
    else:
        proxy_hosts: list[tuple[str, int, str]] = []
        for source, url in proxy_details:
            parts = urlsplit(url)
            if parts.hostname:
                proxy_hosts.append(
                    (parts.hostname, _default_port(parts.scheme, parts.port), source)
                )
        failures: list[str] = []
        for proxy_host, proxy_port, source in proxy_hosts:
            try:
                await _resolve(proxy_host, proxy_port)
                await _tcp(proxy_host, proxy_port)
            except (OSError, TimeoutError) as exc:
                failures.append(f"{proxy_host}:{proxy_port} ({source}; {type(exc).__name__})")
        if failures:
            collector.fail(
                "proxy",
                "network",
                "Proxy endpoints not reachable: " + ", ".join(failures),
                cause="TCP/DNS to configured HTTP proxy failed",
                remediation="Corporate proxy/DNS policy must allow the configured proxy endpoint. Do not bypass Zscaler.",
                owner="corporate-it",
                retryable=True,
            )
        else:
            collector.pass_(
                "proxy",
                "network",
                "Proxy endpoints reachable: "
                + ", ".join(f"{source}={url}" for source, url in proxy_details),
            )

    # DNS
    try:
        addresses = await _resolve(host, port)
        collector.pass_(
            "dns_conductor",
            "network",
            f"Resolved {host} to {len(addresses)} address(es): {', '.join(addresses[:3])}",
        )
    except (OSError, TimeoutError) as exc:
        collector.fail(
            "dns_conductor",
            "network",
            "Conductor hostname could not be resolved locally"
            + ("; traffic is routed via proxy" if via_proxy else ""),
            cause=type(exc).__name__,
            remediation="Verify corporate DNS/proxy resolution policy for the Conductor worker hostname.",
            owner="corporate-it",
            retryable=True,
            evidence="unavailable" if via_proxy else "measured",
        )
    # TCP
    if via_proxy:
        collector.skip(
            "tcp_conductor",
            "network",
            "Conductor is routed through the configured proxy; proxy TCP reachability is checked separately",
        )
    else:
        try:
            await _tcp(host, port)
            collector.pass_("tcp_conductor", "network", f"TCP {host}:{port} connected")
        except (OSError, TimeoutError) as exc:
            collector.fail(
                "tcp_conductor",
                "network",
                f"TCP {host}:{port} failed ({type(exc).__name__})",
                cause="Outbound TCP to Conductor failed",
                remediation="Corporate egress policy/firewall must allow outbound HTTPS/1.1 to the approved Conductor worker endpoint.",
                owner="corporate-it",
                retryable=True,
            )

    # TLS + HTTP/1.1 + gateway challenge, without credentials
    preflight = await preflight_unauthenticated_request(conductor, task_type)
    if preflight.ok:
        collector.pass_(
            "tls_conductor",
            "tls",
            f"{preflight.detail}; http_version={preflight.http_version}; status={preflight.status_code}",
        )
    else:
        collector.fail(
            "tls_conductor",
            "tls",
            preflight.detail,
            cause="Conductor HTTPS/1.1 preflight failed (transport, certificate chain, redirect, or key-auth challenge)",
            remediation=(
                "Confirm the approved corporate CA bundle includes the issuing chain, TLS verification stays enabled, "
                "HTTP/2 is disabled for the worker, and the gateway returns an APISIX key-auth HTTP/1.1 401 without a Basic realm."
            ),
            owner="corporate-it",
            retryable=True,
        )

    if preflight.server_time:
        try:
            server_time = parsedate_to_datetime(preflight.server_time)
            if server_time.tzinfo is None:
                server_time = server_time.replace(tzinfo=UTC)
            skew_seconds = abs((datetime.now(UTC) - server_time).total_seconds())
        except (TypeError, ValueError):
            collector.skip(
                "clock", "network", "Gateway Date header is unreadable; clock skew not measured"
            )
        else:
            if skew_seconds > 60:
                collector.warn(
                    "clock",
                    "network",
                    f"Local clock differs from gateway time by {round(skew_seconds)}s; TLS and JWT/clock checks may fail",
                    cause="Host clock skew exceeds 60s",
                    remediation="Enable NTP/time synchronization on the worker host.",
                    owner="corporate-it",
                )
            else:
                collector.pass_(
                    "clock",
                    "network",
                    f"Local clock differs from gateway time by {round(skew_seconds)}s",
                )

    # Authenticated count=0 poll: validates credentials without claiming work
    try:
        client = ConductorClient(
            conductor,
            SecretResolver(),
            worker_id=config.registration.worker_id,
            credential_store=CredentialStore.default(config),
        )
    except ComexError as exc:
        collector.fail(
            "conductor_auth",
            "authentication",
            f"Worker credentials unavailable ({exc.code.value}: {exc.message})",
            cause="Credential store could not be loaded, worker identity mismatched, or TLS configuration is invalid",
            remediation=(
                "Enroll the instance with 'comex-worker register' (or fix conductor.credential_ref/"
                "registration.worker_id); never place the API key in config or logs."
            ),
            owner="platform",
        )
    else:
        try:
            auth = await client.probe_authenticated(task_type)
            if auth.ok:
                collector.pass_(
                    "conductor_auth",
                    "authentication",
                    "Authenticated count=0 poll accepted (no task claimed)",
                )
            else:
                collector.fail(
                    "conductor_auth",
                    "authentication",
                    auth.detail,
                    cause="Gateway rejected the worker identity or poll route",
                    remediation=(
                        "Verify the instance API key/credential is active, the worker ID matches the server-issued "
                        "identity, and the task type is allowed for this worker."
                    ),
                    owner="corporate-it",
                    retryable=auth.status_code is None or auth.status_code >= 500,
                )
        finally:
            await client.aclose()

    # SQL network reachability (direct on the corporate network, never via HTTP proxy)
    for resource_id, resource in config.resources.items():
        if resource.type != "mssql":
            continue
        assert resource.server is not None
        sql_host = resource.server.removeprefix("tcp:").split("\\")[0].strip()
        try:
            await _resolve(sql_host, resource.port)
            await _tcp(sql_host, resource.port)
            collector.pass_(
                f"sql_network:{resource_id}",
                "sql",
                f"TCP {sql_host}:{resource.port} connected (Encrypt=yes, TrustServerCertificate=no)",
                owner="corporate-it",
            )
        except (OSError, TimeoutError) as exc:
            collector.fail(
                f"sql_network:{resource_id}",
                "sql",
                f"TCP {sql_host}:{resource.port} failed ({type(exc).__name__})",
                cause="SQL Server DNS/TCP unreachable from this host",
                remediation="Verify DNS, SQL Server firewall/port 1433 and corporate network access from the approved worker host.",
                owner="corporate-it",
                retryable=True,
            )


async def _sql_probe_checks(config: AppConfig, collector: _Collector) -> None:
    secrets = SecretResolver()
    for resource_id, resource in config.resources.items():
        if resource.type != "mssql":
            collector.skip(
                f"sql_connectivity:{resource_id}",
                "sql",
                "Synthetic development resource; no SQL Server connection exists",
            )
            continue
        connector = None
        try:
            connector = create_connector(resource_id, resource, secrets)
            latency = await connector.probe()
            collector.pass_(
                f"sql_connectivity:{resource_id}",
                "sql",
                f"Read-only probe succeeded; latency_ms={round(latency, 3)}; database={resource.database}",
                owner="corporate-it",
            )
            collector.pass_(
                f"sql_tls:{resource_id}",
                "tls",
                "TLS certificate validation and SQL login succeeded with Encrypt=yes and TrustServerCertificate=no",
                owner="corporate-it",
            )
        except ComexError as exc:
            code = exc.code
            collector.fail(
                f"sql_connectivity:{resource_id}",
                "sql",
                f"{code.value}: {exc.message}",
                cause=exc.message,
                remediation=(
                    "Verify the approved SQL Server hostname matches its certificate, the read-only login is valid, "
                    "and the corporate CA chain is trusted by the OS certificate store used by ODBC Driver 18."
                ),
                owner="corporate-it"
                if code in {ErrorCode.DB_CONNECTION, ErrorCode.TLS, ErrorCode.NETWORK}
                else "platform",
                retryable=exc.retryable,
            )
            if code == ErrorCode.TLS:
                collector.fail(
                    f"sql_tls:{resource_id}",
                    "tls",
                    exc.message,
                    cause="SQL Server certificate not trusted",
                    remediation=(
                        "Install the approved SQL Server issuing CA in the OS trust store used by ODBC Driver 18. "
                        "Do not enable TrustServerCertificate; HTTPX CA bundles do not configure ODBC SQL TLS."
                    ),
                    owner="corporate-it",
                )
            else:
                collector.skip(
                    f"sql_tls:{resource_id}",
                    "tls",
                    "SQL TLS trust was not reached because connection/login failed first",
                )
        finally:
            if connector is not None:
                await connector.aclose()


def _windows_platform_checks(config: AppConfig, collector: _Collector) -> None:
    from comex_worker.credentials.store import dpapi_roundtrip_probe
    from comex_worker.services.windows import scm

    config_path = config.source_path or scm.default_config_path(config.host.instance_id)
    try:
        status = scm.service_status(config)
    except ComexError as exc:
        collector.fail(
            "windows_service",
            "platform",
            f"Windows service status unavailable ({exc.code.value}: {exc.message})",
            cause="SCM status could not be read",
            remediation="Install or repair the Windows service and verify administrator rights.",
        )
    else:
        if status.get("installed") and status.get("state") == "RUNNING":
            collector.pass_(
                "windows_service",
                "platform",
                f"service={status.get('service_name')}; state=RUNNING; "
                f"account={status.get('service_account') or '-'}",
            )
        elif status.get("installed"):
            collector.fail(
                "windows_service",
                "platform",
                f"service={status.get('service_name')} is installed but not RUNNING "
                f"(state={status.get('state')})",
                cause="The Windows service is stopped or unhealthy",
                remediation="Start the service and inspect logs/Event Log for startup errors.",
            )
        else:
            collector.fail(
                "windows_service",
                "platform",
                f"service={status.get('service_name')} is not installed",
                cause="Windows service registration is missing",
                remediation="Run 'comex-worker service install' as an elevated administrator.",
            )
    try:
        preflight = scm.preflight_windows(config, config_path)
    except ComexError as exc:
        collector.fail(
            "windows_preflight",
            "configuration",
            f"Windows service preflight failed ({exc.code.value}: {exc.message})",
            remediation="Fix the service account, instance id and per-instance paths/ports.",
        )
    else:
        if preflight.get("ok"):
            detail = f"instance={preflight.get('instance_id')}; scanned_siblings={preflight.get('scanned')}"
            warnings = preflight.get("warnings") or []
            if warnings:
                collector.warn(
                    "windows_preflight", "configuration", detail + "; " + "; ".join(warnings)
                )
            else:
                collector.pass_("windows_preflight", "configuration", detail)
        else:
            collector.fail(
                "windows_preflight",
                "configuration",
                "Windows service preflight failed: " + "; ".join(preflight.get("issues", [])),
                cause="Service account or sibling instance uniqueness/isolation check failed",
                remediation="Assign a unique instance id, state directory, credential path and control port, and a dedicated non-admin service account.",
            )
    try:
        is_admin = scm.current_is_admin()
    except ComexError as exc:
        collector.warn(
            "service_account_privilege",
            "identity",
            f"Administrative token state could not be determined ({exc.code.value})",
        )
    else:
        if is_admin:
            collector.fail(
                "service_account_privilege",
                "identity",
                "Doctor is running with an administrative token; the service must run under a dedicated non-admin account",
                cause="Service identity is over-privileged",
                remediation="Run doctor under the configured service account (for example verify-connectivity.ps1 -Credential).",
            )
        else:
            collector.pass_(
                "service_account_privilege",
                "identity",
                "Process token is non-administrative",
            )
    try:
        probe = dpapi_roundtrip_probe()
    except ComexError as exc:
        collector.fail(
            "dpapi",
            "identity",
            f"DPAPI protect/unprotect roundtrip failed ({exc.code.value}: {exc.message})",
            cause="DPAPI is unavailable for the current service account profile",
            remediation="Ensure the service account has a loaded local profile and run doctor under that account.",
        )
    else:
        if probe:
            collector.pass_(
                "dpapi",
                "identity",
                "DPAPI protect/unprotect roundtrip succeeded for the current account",
            )
        else:
            collector.fail(
                "dpapi",
                "identity",
                "DPAPI protect/unprotect roundtrip returned unexpected data",
                remediation="Re-enroll after verifying the service account profile and DPAPI availability.",
            )
    try:
        acl_issues = scm.verify_acls(config, config_path)
    except ComexError as exc:
        collector.fail(
            "windows_acl",
            "security",
            f"Windows ACL verification failed ({exc.code.value}: {exc.message})",
            remediation="Re-run 'comex-worker service install' as an elevated administrator to apply ACLs.",
        )
    else:
        if acl_issues:
            collector.fail(
                "windows_acl",
                "security",
                "Windows ACL verification failed: " + "; ".join(acl_issues[:5]),
                cause="Configuration/state/credential/log ACLs are missing or over-broad",
                remediation="Re-run 'comex-worker service install' as an elevated administrator to apply ACLs.",
            )
        else:
            collector.pass_(
                "windows_acl",
                "security",
                "Configuration, state, credential and log ACLs are restrictive and verified",
            )
    bundle = config.conductor.ca_bundle
    if bundle is not None:
        if Path(bundle).is_file():
            collector.pass_("ca_bundle", "tls", f"Approved CA bundle present: {Path(bundle).name}")
        else:
            collector.fail(
                "ca_bundle",
                "tls",
                f"conductor.ca_bundle is not a readable file: {Path(bundle).name}",
                cause="Configured corporate CA bundle is missing",
                remediation="Install the approved CA bundle and set conductor.ca_bundle without disabling TLS verification.",
            )
    else:
        env_bundle = os.environ.get("SSL_CERT_FILE")
        if env_bundle:
            if Path(env_bundle).is_file():
                collector.pass_(
                    "ca_bundle", "tls", f"SSL_CERT_FILE bundle present: {Path(env_bundle).name}"
                )
            else:
                collector.fail(
                    "ca_bundle",
                    "tls",
                    "SSL_CERT_FILE does not point to a readable file",
                    remediation="Fix SSL_CERT_FILE or configure conductor.ca_bundle.",
                )
        else:
            collector.warn(
                "ca_bundle",
                "tls",
                "No conductor.ca_bundle or SSL_CERT_FILE configured; relying on the Windows trust store",
            )
    if config.logging.event_log:
        try:
            registered = scm.event_log_source_registered()
        except ComexError as exc:
            collector.fail(
                "event_log",
                "logging",
                f"Windows Event Log source check failed ({exc.code.value}: {exc.message})",
            )
        else:
            if registered:
                collector.pass_(
                    "event_log",
                    "logging",
                    f"Event Log source is registered: {scm.EVENT_LOG_SOURCE}",
                )
            else:
                collector.fail(
                    "event_log",
                    "logging",
                    f"Event Log source is not registered: {scm.EVENT_LOG_SOURCE}",
                    remediation="Re-run 'comex-worker service install' as an elevated administrator to register the Event Log source.",
                )
    else:
        collector.warn(
            "event_log",
            "logging",
            "logging.event_log is disabled; Windows Event Log output is not enabled",
        )


async def run_doctor(
    config: AppConfig,
    *,
    offline: bool = False,
    include_sql: bool = True,
) -> dict[str, Any]:
    collector = _Collector()
    identity = current_identity()
    expected = config.host.service_account
    if expected and not _account_matches(expected, identity):
        collector.fail(
            "service_account",
            "identity",
            f"Running as {identity!r}, expected service account {expected!r}",
            cause="Connectivity has not been verified under the service account",
            remediation="Run doctor from the actual service account context (Windows Service account or systemd User).",
            owner="platform",
        )
    else:
        collector.pass_(
            "service_account",
            "identity",
            f"Current identity={identity}; expected={expected or 'any (not pinned in config)'}",
        )
    collector.pass_(
        "runtime",
        "platform",
        f"python={platform.python_version()}; os={os_name()}; host={socket.gethostname()}",
    )
    if sys.platform == "win32":
        _windows_platform_checks(config, collector)
    heartbeat = read_heartbeat_state(config)
    if not isinstance(heartbeat, dict) or not heartbeat.get("present"):
        collector.skip(
            "heartbeat",
            "platform",
            "No Worker Management heartbeat state recorded for this instance",
        )
    else:
        heartbeat_detail = (
            f"state={heartbeat.get('state')} last_success={heartbeat.get('last_success_at') or '-'} "
            f"rotation_requested={heartbeat.get('rotation_requested')} "
            f"upgrade_required={heartbeat.get('upgrade_required')} "
            f"min_worker_version={heartbeat.get('min_worker_version') or '-'} "
            f"contract_version={heartbeat.get('contract_version') or '-'} "
            f"contract_version_supported={heartbeat.get('contract_version_supported')} "
            f"clock_skew_seconds={heartbeat.get('clock_skew_seconds')}"
        )
        if heartbeat.get("auth_failed"):
            collector.fail(
                "heartbeat",
                "authentication",
                heartbeat_detail + " auth_failed=true",
                cause="Worker Management rejected the heartbeat API key",
                remediation=(
                    "Re-enroll or rotate this instance credential through the documented flow; "
                    "do not retry a revoked key in a tight loop."
                ),
                owner="platform",
            )
        elif (
            heartbeat.get("upgrade_required")
            or heartbeat.get("rotation_requested")
            or abs(float(heartbeat.get("clock_skew_seconds") or 0)) > 60
        ):
            collector.warn("heartbeat", "platform", heartbeat_detail)
        else:
            collector.pass_("heartbeat", "platform", heartbeat_detail)
    try:
        templates = load_templates(
            config.host.queries_dir or config.host.state_dir / "queries", config.sql_policies
        )
        collector.pass_(
            "templates",
            "configuration",
            f"Loaded and policy-validated {len(templates)} query template(s)",
        )
    except ComexError as exc:
        collector.fail(
            "templates",
            "configuration",
            exc.message,
            cause=exc.message,
            remediation="Fix query template/policy configuration and rerun comex-worker config validate.",
        )

    # ODBC driver availability
    mssql_drivers = {
        resource.driver for resource in config.resources.values() if resource.type == "mssql"
    }
    if not mssql_drivers:
        collector.skip("odbc_driver", "sql", "No MSSQL resources are configured")
    else:
        try:
            import pyodbc

            installed = set(pyodbc.drivers())
        except Exception as exc:
            collector.fail(
                "odbc_driver",
                "sql",
                f"pyodbc could not load the ODBC driver manager ({type(exc).__name__})",
                cause="unixODBC or Microsoft ODBC Driver 18 is unavailable to this interpreter",
                remediation="Install Microsoft ODBC Driver 18 for SQL Server and the ODBC driver manager; verify pyodbc import.",
            )
        else:
            missing = sorted(driver for driver in mssql_drivers if driver not in installed)
            if missing:
                collector.fail(
                    "odbc_driver",
                    "sql",
                    "Required ODBC driver(s) missing: " + ", ".join(missing),
                    remediation="Install Microsoft ODBC Driver 18 for SQL Server (x64) on the worker host.",
                )
            else:
                collector.pass_(
                    "odbc_driver",
                    "sql",
                    "Installed ODBC drivers include: " + ", ".join(sorted(mssql_drivers)),
                )

    storage = StorageManager(config, SecretResolver())
    if not config.storage.destinations:
        collector.skip("storage", "storage", "No artifact storage destinations configured")
    else:
        for destination in config.storage.destinations:
            if offline and destination.type != "local":
                collector.skip(
                    f"storage:{destination.id}",
                    "storage",
                    "Offline mode: remote storage connectivity was not tested",
                )
                continue
            try:
                detail = await asyncio.to_thread(storage.check_destination, destination.id)
                collector.pass_(f"storage:{destination.id}", "storage", detail)
            except ComexError as exc:
                collector.fail(
                    f"storage:{destination.id}",
                    "storage",
                    f"{exc.code.value}: {exc.message}",
                    cause=exc.message,
                    remediation="Verify storage credentials, endpoint, bucket/root permissions and data governance approval.",
                    retryable=exc.retryable,
                )

    if offline:
        collector.skip(
            "network",
            "network",
            "Offline mode: DNS, proxy, TLS, Conductor authentication and SQL network checks were skipped",
        )
    else:
        task_type = config.workers[0].task_types[0]
        await _network_checks(config, collector, task_type)
        if include_sql:
            await _sql_probe_checks(config, collector)
        else:
            collector.skip("sql_probe", "sql", "SQL login probes disabled by command option")

    failed = [check for check in collector.checks if check.status == "fail"]
    summary = {
        status: sum(1 for check in collector.checks if check.status == status)
        for status in ("pass", "fail", "skip", "warn")
    }
    from datetime import UTC, datetime

    return {
        "healthy": not failed,
        "summary": summary,
        "checks": [check.to_dict() for check in collector.checks],
        "identity": identity,
        "heartbeat": heartbeat,
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
