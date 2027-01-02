from __future__ import annotations

import asyncio
import getpass
import os
import platform
import socket
import stat
import sys
import time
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
from comex_worker.core.config import AppConfig, ConductorConfig, config_to_public_dict
from comex_worker.core.constants import (
    BOOTSTRAP_ENROLLMENT_TASK_TYPES,
    CANONICAL_HEARTBEAT_URL,
    CANONICAL_MANAGEMENT_URL,
    CANONICAL_REGISTRATION_URL,
    CANONICAL_SERVER_URL,
    CANONICAL_WORKER_MANAGEMENT_URL,
    COMPATIBILITY_GUIDANCE,
    CONTRACT_VERSION,
    SUPPORTED_WORKER_VERSION_MAX_EXCLUSIVE,
    SUPPORTED_WORKER_VERSION_MIN,
    VERSION,
)
from comex_worker.core.errors import (
    ComexError,
    ErrorCode,
)
from comex_worker.core.identity import os_name
from comex_worker.core.versioning import version_in_range
from comex_worker.credentials.store import CredentialStore
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.templates import load_templates
from comex_worker.security.tls import build_ssl_context, resolve_ca_bundle
from comex_worker.services.instances import (
    default_service_account,
    preflight_instance,
)
from comex_worker.storage.manager import StorageManager
from comex_worker.supervisor.heartbeat import (
    read_heartbeat_state,
    read_runtime_compatibility_state,
)

CheckStatus = Literal["pass", "fail", "skip", "warn"]
_EMBEDDED_CA_DETAIL = "Embedded renewed Zscaler root CA enabled via conductor.allow_cert"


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


async def _network_checks(
    config: AppConfig, collector: _Collector, task_type: str
) -> dict[str, Any]:
    started = time.perf_counter()
    conductor = config.conductor
    host, port, via_proxy = _conductor_target(conductor)
    # Proxy resolution and reachability
    proxy_details = _proxy_details(conductor)
    facts: dict[str, Any] = {
        "conductor_url": _sanitized_url(conductor.base_url),
        "heartbeat_url": _sanitized_url(conductor.heartbeat_url),
        "registration_url": _sanitized_url(config.registration.base_url),
        "worker_management_url": _sanitized_url(config.worker_management_base_url),
        "host": host,
        "port": port,
        "via_proxy": via_proxy,
        "proxy_sources": [{"source": source, "url": url} for source, url in proxy_details],
        "timings_ms": {},
    }
    timings: dict[str, float] = facts["timings_ms"]
    proxy_env = getproxies()
    proxy_env_configured = any(
        proxy_env.get(key) for key in (conductor.base_url.split(":", 1)[0], "http", "https", "all")
    )
    if conductor.trust_env and proxy_env_configured and proxy_bypass(host):
        collector.fail(
            "proxy_bypass",
            "network",
            f"{host} is excluded by NO_PROXY while a proxy is configured; worker traffic "
            "must not bypass the required corporate proxy/Zscaler path",
            cause="NO_PROXY bypasses the configured corporate proxy for the Conductor host",
            remediation=(
                "Remove the Conductor worker host from NO_PROXY/NO_PROXY env; never bypass "
                "Zscaler for worker traffic. Keep only local loopback exclusions."
            ),
            owner="corporate-it",
        )
    else:
        collector.pass_(
            "proxy_bypass",
            "network",
            f"{host} is not bypassing the configured proxy path",
        )
    if not proxy_details:
        collector.skip(
            "proxy",
            "network",
            "No explicit or environment HTTP proxy is configured for Conductor; direct connection path",
        )
    else:
        proxy_started = time.perf_counter()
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
            except (OSError, TimeoutError) as exc:
                failures.append(f"{proxy_host}:{proxy_port} ({source}; DNS {type(exc).__name__})")
                continue
            try:
                await _tcp(proxy_host, proxy_port)
            except (OSError, TimeoutError) as exc:
                failures.append(f"{proxy_host}:{proxy_port} ({source}; TCP {type(exc).__name__})")
        timings["proxy_check_ms"] = round((time.perf_counter() - proxy_started) * 1000.0, 3)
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
    dns_started = time.perf_counter()
    try:
        addresses = await _resolve(host, port)
        timings["dns_ms"] = round((time.perf_counter() - dns_started) * 1000.0, 3)
        facts["dns_addresses"] = addresses[:3]
        collector.pass_(
            "dns_conductor",
            "network",
            f"Resolved {host} to {len(addresses)} address(es): {', '.join(addresses[:3])}",
        )
    except (OSError, TimeoutError) as exc:
        timings["dns_ms"] = round((time.perf_counter() - dns_started) * 1000.0, 3)
        facts["dns_failure"] = type(exc).__name__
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
        tcp_started = time.perf_counter()
        try:
            await _tcp(host, port)
            timings["tcp_ms"] = round((time.perf_counter() - tcp_started) * 1000.0, 3)
            collector.pass_("tcp_conductor", "network", f"TCP {host}:{port} connected")
        except (OSError, TimeoutError) as exc:
            timings["tcp_ms"] = round((time.perf_counter() - tcp_started) * 1000.0, 3)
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
    preflight_started = time.perf_counter()
    preflight = await preflight_unauthenticated_request(conductor, task_type)
    preflight_latency = preflight.latency_ms
    if preflight_latency is None:
        preflight_latency = round((time.perf_counter() - preflight_started) * 1000.0, 3)
    timings["preflight_ms"] = preflight_latency
    facts["http_version"] = preflight.http_version
    facts["status_code"] = preflight.status_code
    facts["tls_failure_category"] = preflight.category
    if preflight.ok:
        collector.pass_(
            "tls_conductor",
            "tls",
            f"{preflight.detail}; http_version={preflight.http_version}; "
            f"status={preflight.status_code}; latency_ms={preflight_latency}",
        )
    else:
        collector.fail(
            "tls_conductor",
            "tls",
            f"{preflight.detail}; category={preflight.category}; latency_ms={preflight_latency}",
            cause=preflight.category
            or "Conductor HTTPS/1.1 preflight failed (transport, certificate chain, redirect, or key-auth challenge)",
            remediation=preflight.remediation
            or (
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
    auth_started = time.perf_counter()
    try:
        client = ConductorClient(
            conductor,
            SecretResolver(),
            worker_id=(config.registration.worker_id if len(config.workers) == 1 else None),
            credential_store=CredentialStore.default(
                config, worker_id=config.workers[0].id if config.workers else None
            ),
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
            auth_latency = auth.latency_ms
            if auth_latency is None:
                auth_latency = round((time.perf_counter() - auth_started) * 1000.0, 3)
            timings["auth_ms"] = auth_latency
            facts["auth_status_code"] = auth.status_code
            facts["auth_failure_category"] = auth.category
            if auth.ok:
                collector.pass_(
                    "conductor_auth",
                    "authentication",
                    "Authenticated count=0 poll accepted (no task claimed)",
                )
            elif auth.status_code == 426:
                collector.fail(
                    "conductor_auth",
                    "authentication",
                    f"{auth.detail}; category={auth.category}; latency_ms={auth_latency}",
                    cause="Platform rejected the worker version (HTTP 426 WORKER_VERSION_UNSUPPORTED)",
                    remediation=(
                        "Upgrade comex-worker to a supported version, restart the instance, "
                        "and rerun doctor; see docs/operations/runbook.md (Upgrade and rollback)."
                    ),
                    owner="platform",
                    retryable=False,
                )
            else:
                collector.fail(
                    "conductor_auth",
                    "authentication",
                    f"{auth.detail}; category={auth.category}; latency_ms={auth_latency}",
                    cause=auth.category or "Gateway rejected the worker identity or poll route",
                    remediation=auth.remediation
                    or (
                        "Verify the instance API key/credential is active, the worker ID matches the server-issued "
                        "identity, and the task type is allowed for this worker."
                    ),
                    owner="corporate-it",
                    retryable=auth.status_code is None
                    or auth.status_code == 429
                    or auth.status_code >= 500,
                )
        finally:
            await client.aclose()

    # SQL network reachability (direct on the corporate network, never via HTTP proxy)
    for resource_id, resource in config.resources.items():
        if resource.type != "mssql" or not resource.enabled:
            continue
        assert resource.server is not None
        sql_host = resource.server.removeprefix("tcp:").split("\\")[0].strip()
        trust_server_certificate = "yes" if resource.trust_server_certificate else "no"
        try:
            await _resolve(sql_host, resource.port)
            await _tcp(sql_host, resource.port)
            collector.pass_(
                f"sql_network:{resource_id}",
                "sql",
                f"TCP {sql_host}:{resource.port} connected (Encrypt=yes, TrustServerCertificate={trust_server_certificate})",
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
    timings["total_ms"] = round((time.perf_counter() - started) * 1000.0, 3)
    return facts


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
        if not resource.enabled:
            trust_server_certificate = "yes" if resource.trust_server_certificate else "no"
            collector.skip(
                f"sql_connectivity:{resource_id}",
                "sql",
                "SQL resource is disabled in configuration "
                f"(Encrypt=yes, TrustServerCertificate={trust_server_certificate})",
            )
            continue
        connector = None
        try:
            connector = create_connector(resource_id, resource, secrets)
            latency = await connector.probe()
            trust_server_certificate = "yes" if resource.trust_server_certificate else "no"
            collector.pass_(
                f"sql_connectivity:{resource_id}",
                "sql",
                f"Read-only probe succeeded; latency_ms={round(latency, 3)}; database={resource.database}",
                owner="corporate-it",
            )
            collector.pass_(
                f"sql_tls:{resource_id}",
                "tls",
                (
                    "SQL login succeeded with Encrypt=yes and TrustServerCertificate=yes "
                    "(certificate validation bypassed by explicit trust_server_certificate opt-in)"
                    if resource.trust_server_certificate
                    else (
                        "TLS certificate validation and SQL login succeeded with Encrypt=yes "
                        f"and TrustServerCertificate={trust_server_certificate}"
                    )
                ),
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
                        "Install the DKSH-approved SQL Server issuing CA in the OS trust store used by ODBC Driver 18, "
                        "then remove any temporary bypass. The explicit per-resource `trust_server_certificate: true` "
                        "opt-in permits `TrustServerCertificate=yes` only as a documented temporary stopgap; it is "
                        "never enabled automatically and is not recommended as the permanent fix. HTTPX CA bundles do "
                        "not configure ODBC SQL TLS."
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


def _account_uid(account: str) -> int | None:
    if os.name == "nt":
        return None
    import pwd

    try:
        return pwd.getpwnam(account).pw_uid
    except KeyError:
        return None


def _mode(value: int) -> str:
    return oct(stat.S_IMODE(value))


def _permission_checks(config: AppConfig, collector: _Collector) -> None:
    if os.name == "nt":
        collector.skip("permissions", "identity", "POSIX permission checks are Linux-only")
        return
    account = config.host.service_account
    if account is None:
        collector.skip(
            "state_permissions",
            "identity",
            "host.service_account is not pinned; POSIX permission verification skipped",
        )
        collector.skip(
            "config_permissions",
            "identity",
            "host.service_account is not pinned; POSIX permission verification skipped",
        )
        collector.skip(
            "credential_permissions",
            "identity",
            "host.service_account is not pinned; POSIX permission verification skipped",
        )
        return
    expected_uid = _account_uid(account)
    if expected_uid is None:
        expected_uid = _account_uid(default_service_account(config.host.instance_id))
    if expected_uid is None:
        collector.fail(
            "state_permissions",
            "identity",
            f"Service account {account!r} could not be resolved on this host",
            cause="Configured POSIX service account/group does not exist",
            remediation="Create the per-instance service account or fix host.service_account.",
        )
        collector.skip(
            "config_permissions",
            "identity",
            "Service account could not be resolved for ownership verification",
        )
        collector.skip(
            "credential_permissions",
            "identity",
            "Service account could not be resolved for ownership verification",
        )
        return

    state_dir = config.host.state_dir
    if not state_dir.exists():
        collector.fail(
            "state_permissions",
            "identity",
            f"State directory {state_dir} is missing",
            cause="State directory was not created for this instance",
            remediation="Run service install/install.sh for this instance and verify ownership.",
        )
    else:
        info = state_dir.stat()
        problems: list[str] = []
        if stat.S_IMODE(info.st_mode) != 0o700:
            problems.append(f"mode={_mode(info.st_mode)} expected=0o700")
        if expected_uid is not None and info.st_uid != expected_uid:
            problems.append(f"owner_uid={info.st_uid} expected={expected_uid}")
        if problems:
            collector.fail(
                "state_permissions",
                "identity",
                f"State directory {state_dir} has unsafe permissions: " + ", ".join(problems),
                cause="State directory is not restricted to the service account",
                remediation="Set state_dir mode 0700 owned by the instance service account.",
            )
        else:
            collector.pass_(
                "state_permissions",
                "identity",
                f"State directory {state_dir} mode={_mode(info.st_mode)} owner_uid={info.st_uid}",
            )

    config_path = config.source_path
    if config_path is None:
        collector.skip("config_permissions", "identity", "Configuration source path is unavailable")
    elif not config_path.exists():
        collector.fail(
            "config_permissions",
            "identity",
            "Configuration file is missing",
            remediation="Place the config at ~/.comex/config.yaml for this user.",
        )
    else:
        info = config_path.stat()
        mode = stat.S_IMODE(info.st_mode)
        problems = []
        if mode & 0o007:
            problems.append(f"world_access={_mode(mode)}")
        if mode & 0o020:
            problems.append(f"group_writable={_mode(mode)}")
        if expected_uid is not None and info.st_uid not in {0, expected_uid}:
            problems.append(f"owner_uid={info.st_uid} expected=0 or {expected_uid}")
        if problems:
            collector.fail(
                "config_permissions",
                "identity",
                "Configuration file permissions are unsafe: " + ", ".join(problems),
                cause="Configuration file is accessible beyond the service account/administrators",
                remediation="Set the instance config to 0640 root:<service-group>.",
            )
        else:
            collector.pass_(
                "config_permissions",
                "identity",
                f"Configuration file mode={_mode(mode)} owner_uid={info.st_uid}",
            )

    try:
        store = CredentialStore.default(
            config, worker_id=config.workers[0].id if config.workers else None
        )
    except ComexError as exc:
        collector.skip(
            "credential_permissions",
            "authentication",
            f"Credential store unavailable in this environment ({exc.code.value})",
        )
        return
    if store.store_type == "systemd":
        collector.skip(
            "credential_permissions",
            "authentication",
            "systemd credentials are managed read-only by the service manager",
        )
        return
    credential_path = store.path
    if not credential_path.exists():
        collector.skip(
            "credential_permissions",
            "authentication",
            "Credential record is not installed yet",
        )
        return
    if credential_path.is_symlink():
        collector.fail(
            "credential_permissions",
            "authentication",
            "Credential record is a symlink; refusing to trust it",
            remediation="Replace the symlink with a service-owned 0600 credential file.",
        )
        return
    info = credential_path.stat()
    problems = []
    if stat.S_IMODE(info.st_mode) != 0o600:
        problems.append(f"mode={_mode(info.st_mode)} expected=0o600")
    if expected_uid is not None and info.st_uid != expected_uid:
        problems.append(f"owner_uid={info.st_uid} expected={expected_uid}")
    if config.conductor.credential_ref == "credential:default":
        parent = credential_path.parent
        parent_info = parent.stat() if parent.exists() else None
        if parent_info is None or stat.S_IMODE(parent_info.st_mode) != 0o700:
            problems.append("credential directory mode must be 0o700")
        elif expected_uid is not None and parent_info.st_uid != expected_uid:
            problems.append("credential directory owner must be the service account")
    if problems:
        collector.fail(
            "credential_permissions",
            "authentication",
            "Credential permissions are unsafe: " + ", ".join(problems),
            cause="Credential file/directory is readable beyond the service account",
            remediation="Set credential directory 0700 and credential file 0600 owned by the service account.",
        )
    else:
        collector.pass_(
            "credential_permissions",
            "authentication",
            f"Credential store permissions are restrictive mode={_mode(info.st_mode)}",
        )


def _ca_bundle_check(config: AppConfig, collector: _Collector) -> None:
    bundle = resolve_ca_bundle(config.conductor.ca_bundle)
    if bundle is None and not config.conductor.allow_cert:
        collector.skip(
            "ca_bundle",
            "tls",
            "No explicit CA bundle configured; platform trust store is used",
        )
        return
    try:
        build_ssl_context(
            config.conductor.ca_bundle,
            allow_cert=config.conductor.allow_cert,
            client_cert=config.conductor.client_cert,
            client_key=config.conductor.client_key,
        )
    except ComexError as exc:
        collector.fail(
            "ca_bundle",
            "tls",
            f"{exc.code.value}: {exc.message}",
            cause="Configured CA bundle is missing, unreadable or invalid",
            remediation=(
                "Install the approved corporate CA bundle at the configured path; include the renewed "
                "Zscaler root with critical Basic Constraints (the legacy root fails strict OpenSSL "
                "verification). Keep TLS verification enabled and restart/reload the service."
            ),
            owner="corporate-it",
        )
    else:
        source = (
            f"CA bundle loaded and verified from {bundle}"
            if bundle is not None
            else _EMBEDDED_CA_DETAIL
        )
        collector.pass_(
            "ca_bundle",
            "tls",
            f"{source}; TLS verification stays enabled "
            "(legacy Zscaler root without critical Basic Constraints is rejected by OpenSSL)",
        )


def _instance_preflight_check(config: AppConfig, collector: _Collector) -> None:
    if config.source_path is None:
        collector.skip(
            "instance_preflight",
            "configuration",
            "Configuration source path is unavailable for sibling instance scan",
        )
        return
    conflicts = preflight_instance(config, config.source_path)
    if conflicts:
        collector.fail(
            "instance_preflight",
            "configuration",
            "Sibling instance conflict: " + "; ".join(conflicts),
            cause="Another instance config shares instance_id, state_dir, control_port or credential path",
            remediation="Give each host-local instance a unique instance_id, state_dir, control_port and credential path.",
        )
    else:
        collector.pass_(
            "instance_preflight",
            "configuration",
            f"Instance {config.host.instance_id!r} has unique paths, port and credential",
        )


def _fixed_endpoints_check(config: AppConfig, collector: _Collector) -> None:
    if config.host.environment == "development":
        collector.skip(
            "fixed_endpoints",
            "configuration",
            "Development environment allows local non-canonical endpoint URLs",
        )
        return
    expected = (
        ("conductor.base_url", config.conductor.base_url, CANONICAL_SERVER_URL),
        ("conductor.heartbeat_url", config.conductor.heartbeat_url, CANONICAL_HEARTBEAT_URL),
        ("registration.base_url", config.registration.base_url, CANONICAL_REGISTRATION_URL),
        (
            "worker_management.base_url",
            config.worker_management_base_url,
            CANONICAL_WORKER_MANAGEMENT_URL,
        ),
        (
            "registration.management_url",
            config.registration.management_url,
            CANONICAL_MANAGEMENT_URL,
        ),
    )
    mismatches = [
        f"{label} must equal {canonical}"
        for label, actual, canonical in expected
        if actual != canonical
    ]
    if mismatches:
        collector.fail(
            "fixed_endpoints",
            "configuration",
            "; ".join(mismatches),
            cause="Worker endpoint configuration differs from the fixed corporate endpoints",
            remediation=(
                "Use the fixed worker endpoints: "
                f"{CANONICAL_SERVER_URL}, {CANONICAL_HEARTBEAT_URL}, "
                f"{CANONICAL_REGISTRATION_URL}, {CANONICAL_WORKER_MANAGEMENT_URL}; "
                "do not derive URLs from WM_* env."
            ),
        )
    else:
        collector.pass_(
            "fixed_endpoints",
            "configuration",
            "Worker, heartbeat and registration URLs match the fixed endpoints",
        )


def build_support_bundle(config: AppConfig, doctor: dict[str, Any]) -> dict[str, Any]:
    """Redacted support bundle: config references, platform facts, doctor network diagnostics."""
    from comex_worker import __version__

    return {
        "schema_version": 1,
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "version": __version__,
        "platform": {
            "python": platform.python_version(),
            "os": os_name(),
            "hostname": socket.gethostname(),
        },
        "config": config_to_public_dict(config),
        "doctor": doctor,
        "redaction": "Secrets, credentials, SQL text/parameters/rows, registry and outbox are excluded",
    }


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
            if config.conductor.allow_cert:
                collector.pass_(
                    "ca_bundle",
                    "tls",
                    _EMBEDDED_CA_DETAIL,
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
    supported_max = (
        f"<{SUPPORTED_WORKER_VERSION_MAX_EXCLUSIVE}"
        if SUPPORTED_WORKER_VERSION_MAX_EXCLUSIVE
        else "no-max"
    )
    runtime_detail = (
        f"comex-worker={VERSION}; contract_version={CONTRACT_VERSION}; "
        f"supported_worker_versions>={SUPPORTED_WORKER_VERSION_MIN} ({supported_max}); "
        f"python={platform.python_version()}; os={os_name()}; host={socket.gethostname()}"
    )
    runtime_compat = read_runtime_compatibility_state(config)
    runtime_denied = isinstance(runtime_compat, dict) and bool(runtime_compat.get("present"))
    if runtime_denied and runtime_compat is not None:
        runtime_detail += (
            f"; runtime_denial={runtime_compat.get('reason') or 'platform rejected worker version'}"
            f" operation={runtime_compat.get('operation') or '-'}"
        )
    if runtime_denied or not version_in_range(
        VERSION, SUPPORTED_WORKER_VERSION_MIN, SUPPORTED_WORKER_VERSION_MAX_EXCLUSIVE
    ):
        collector.fail(
            "runtime",
            "platform",
            runtime_detail,
            cause=(
                "Platform denied the worker runtime compatibility (HTTP 426) or this build is "
                "outside the pinned supported version window"
            ),
            remediation=(
                COMPATIBILITY_GUIDANCE
                if runtime_denied
                else "Install a supported comex-worker release, restart the instance, and rerun doctor."
            ),
        )
    else:
        collector.pass_("runtime", "platform", runtime_detail)
    _instance_preflight_check(config, collector)
    _fixed_endpoints_check(config, collector)
    _permission_checks(config, collector)
    _ca_bundle_check(config, collector)
    if sys.platform == "win32" and config.host.environment == "production":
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
            f"contract_version_compatibility={heartbeat.get('contract_version_compatibility') or '-'} "
            f"claiming_allowed={heartbeat.get('claiming_allowed')} "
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
            or heartbeat.get("claiming_allowed") is False
            or heartbeat.get("contract_version_compatibility") == "refuse"
        ):
            collector.fail(
                "heartbeat",
                "platform",
                heartbeat_detail,
                cause=(
                    "Worker Management reports the installed version is below the platform minimum "
                    "or the platform contract is incompatible"
                ),
                remediation=(
                    "Upgrade comex-worker to a supported version and restart this instance; "
                    "see docs/operations/runbook.md (Upgrade and rollback)."
                ),
            )
        elif (
            heartbeat.get("rotation_requested")
            or abs(float(heartbeat.get("clock_skew_seconds") or 0)) > 60
        ):
            collector.warn("heartbeat", "platform", heartbeat_detail)
        else:
            collector.pass_("heartbeat", "platform", heartbeat_detail)
    if config.host.template_source == "worker_management":
        collector.pass_(
            "templates",
            "configuration",
            "Templates are sourced from Worker Management; no local queries directory required",
        )
    else:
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
    from comex_worker.plugins.install import task_type_owners

    try:
        owners = task_type_owners(config)
    except ComexError as exc:
        collector.fail(
            "task_types",
            "configuration",
            f"Installed plugin records could not be read: {exc.message}",
            cause=exc.message,
            remediation="Repair or reinstall the affected plugin records, then rerun doctor.",
        )
    else:
        configured = [
            (worker.id, task_type) for worker in config.workers for task_type in worker.task_types
        ]
        unserved = [
            f"worker={worker_id} task_type={task_type} owners={len(owners.get(task_type, []))}"
            for worker_id, task_type in configured
            if len(owners.get(task_type, [])) != 1
        ]
        if unserved:
            collector.fail(
                "task_types",
                "configuration",
                "Configured task types without exactly one serving plugin: " + "; ".join(unserved),
                cause="A configured worker task type has no installed plugin owner or has duplicate owners",
                remediation=(
                    "Install the plugin that declares each configured task type, remove stale "
                    "task types from workers[].task_types, and rerun doctor."
                ),
            )
        elif not configured:
            collector.skip("task_types", "configuration", "No worker task types are configured")
        else:
            collector.pass_(
                "task_types",
                "configuration",
                f"All {len({task_type for _, task_type in configured})} configured task type(s) "
                "are served by exactly one installed plugin",
            )

    # ODBC driver availability
    mssql_drivers = {
        resource.driver
        for resource in config.resources.values()
        if resource.type == "mssql" and resource.enabled
    }
    if not mssql_drivers:
        collector.skip("odbc_driver", "sql", "No enabled MSSQL resources are configured")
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

    network: dict[str, Any] = {
        "conductor_url": _sanitized_url(config.conductor.base_url),
        "heartbeat_url": _sanitized_url(config.conductor.heartbeat_url),
        "registration_url": _sanitized_url(config.registration.base_url),
        "timings_ms": {},
        "skipped": offline,
    }
    if offline:
        collector.skip(
            "network",
            "network",
            "Offline mode: DNS, proxy, TLS, Conductor authentication and SQL network checks were skipped",
        )
    else:
        task_type = (
            config.workers[0].task_types[0]
            if config.workers and config.workers[0].task_types
            else BOOTSTRAP_ENROLLMENT_TASK_TYPES[0]
        )
        network = await _network_checks(config, collector, task_type)
        if include_sql:
            await _sql_probe_checks(config, collector)
        else:
            collector.skip("sql_probe", "sql", "SQL login probes disabled by command option")

    failed = [check for check in collector.checks if check.status == "fail"]
    summary = {
        status: sum(1 for check in collector.checks if check.status == status)
        for status in ("pass", "fail", "skip", "warn")
    }
    try:
        credential_meta = CredentialStore.default(
            config, worker_id=config.workers[0].id if config.workers else None
        ).metadata()
    except ComexError as exc:
        credential_meta = {"present": False, "error": exc.message}
    from datetime import UTC, datetime

    return {
        "healthy": not failed,
        "summary": summary,
        "checks": [check.to_dict() for check in collector.checks],
        "identity": identity,
        "heartbeat": heartbeat,
        "credential": credential_meta,
        "network": network,
        "generated_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
