from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from comex_worker.core.config import load_config
from comex_worker.core.errors import TlsError
from comex_worker.core.scaffold import init_project
from comex_worker.observability import diagnostics
from comex_worker.observability.diagnostics import run_doctor
from tests.fakes import FakeConductor
from tests.helpers import worker_credential_path, write_credential, write_project


async def test_doctor_network_checks_against_fake_gateway(
    tmp_path: Path, fake_conductor: Any
) -> None:
    path = write_project(tmp_path, conductor_url=fake_conductor.base_url)
    config = load_config(path)
    result = await run_doctor(config)
    assert result["healthy"] is True, result
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["conductor_auth"]["status"] == "pass"
    assert checks["tls_conductor"]["status"] == "pass"
    assert checks["tcp_conductor"]["status"] == "pass"
    assert checks["dns_conductor"]["status"] == "pass"
    assert checks["storage:local-artifacts"]["status"] == "pass"
    assert checks["odbc_driver"]["status"] == "skip"
    assert fake_conductor.auth_challenges >= 1
    # No work is claimed by doctor: the authenticated probe uses count=0.
    assert fake_conductor.claimed == []
    network = result["network"]
    assert network["conductor_url"] == f"http://127.0.0.1:{fake_conductor.port}"
    assert network["via_proxy"] is False
    assert network["http_version"] == "HTTP/1.1"
    assert network["status_code"] == 401
    assert network["tls_failure_category"] is None
    assert network["auth_failure_category"] is None
    assert network["timings_ms"]["preflight_ms"] >= 0
    assert network["timings_ms"]["auth_ms"] >= 0
    assert network["timings_ms"]["total_ms"] >= 0


async def test_doctor_reports_auth_failure_but_preflight_passes(
    tmp_path: Path, fake_conductor: Any
) -> None:
    fake_conductor.allow_auth = False
    path = write_project(tmp_path, conductor_url=fake_conductor.base_url)
    config = load_config(path)
    result = await run_doctor(config)
    assert result["healthy"] is False
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["tls_conductor"]["status"] == "pass"  # 401 challenge still proves gateway/TLS
    assert checks["conductor_auth"]["status"] == "fail"
    assert checks["conductor_auth"]["owner"] == "corporate-it"
    assert checks["conductor_auth"]["cause"] == "http_401"
    assert "rotate" in (checks["conductor_auth"]["remediation"] or "")
    assert result["network"]["auth_failure_category"] == "http_401"


async def test_doctor_offline_skips_network(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    config = load_config(path)
    result = await run_doctor(config, offline=True)
    assert result["healthy"] is True
    assert any(
        check["name"] == "network" and check["status"] == "skip" for check in result["checks"]
    )
    assert any(
        check["name"] == "odbc_driver" and check["status"] == "skip" for check in result["checks"]
    )
    assert result["network"]["skipped"] is True
    assert result["network"]["timings_ms"] == {}


async def test_doctor_offline_accepts_worker_management_templates_without_local_queries_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    scaffold = init_project()
    config = load_config(scaffold["config"])
    assert config.host.template_source == "worker_management"
    assert not (tmp_path / ".comex" / "queries").exists()
    result = await run_doctor(config, offline=True)
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["templates"]["status"] == "pass", checks["templates"]


async def test_doctor_missing_secret_reports_auth_failure(
    tmp_path: Path, fake_conductor: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_project(tmp_path, conductor_url=fake_conductor.base_url)
    monkeypatch.delenv("COMEX_WORKER_PASSWORD", raising=False)
    config = load_config(path)
    result = await run_doctor(config)
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["conductor_auth"]["status"] == "fail"
    assert checks["conductor_auth"]["evidence"] == "measured"
    assert result["healthy"] is False


async def test_doctor_api_key_mode_uses_key_auth_probe_and_clock(tmp_path: Path) -> None:
    api_key = "cw_" + "E" * 43
    worker_id = "11111111-1111-4111-8111-111111111111"
    base_credential_path = tmp_path / "credential.json"
    credential_path = worker_credential_path(base_credential_path)
    write_credential(credential_path, worker_id=worker_id, api_key=api_key)
    with FakeConductor(api_key=api_key) as fake:

        def mutate(raw: dict[str, Any]) -> None:
            raw["conductor"].pop("auth_mode")
            raw["conductor"].pop("username")
            raw["conductor"].pop("password_ref")
            raw["conductor"]["credential_ref"] = f"file:{base_credential_path}"
            raw["registration"] = {"worker_id": worker_id}

        path = write_project(tmp_path, conductor_url=fake.base_url, mutate=mutate)
        config = load_config(path)
        result = await run_doctor(config)
        checks = {check["name"]: check for check in result["checks"]}
        assert checks["tls_conductor"]["status"] == "pass"
        assert "realm" not in checks["tls_conductor"]["detail"].lower()
        assert checks["conductor_auth"]["status"] == "pass"
        assert checks["clock"]["status"] in {"pass", "warn"}
        assert fake.claimed == []
        assert api_key not in json.dumps(result)
        assert result["healthy"] is True


async def test_doctor_uses_bootstrap_task_type_when_worker_task_types_empty(
    tmp_path: Path, fake_conductor: Any
) -> None:
    fake_conductor.blocked_poll_task_types.add("probe")

    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = []

    path = write_project(tmp_path, conductor_url=fake_conductor.base_url, mutate=mutate)
    config = load_config(path)
    result = await run_doctor(config)
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["conductor_auth"]["status"] == "pass", checks["conductor_auth"]
    assert checks["task_types"]["status"] == "skip"
    assert all(not path.endswith("/probe") for path in fake_conductor.request_paths)
    assert any(path.endswith("/comex.sql.healthcheck") for path in fake_conductor.request_paths)


async def test_doctor_redacts_proxy_credentials_and_records_proxy_source(
    tmp_path: Path, fake_conductor: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        dead_proxy_port = sock.getsockname()[1]
    monkeypatch.setenv("HTTP_PROXY", f"http://alice:topsecret@127.0.0.1:{dead_proxy_port}")
    monkeypatch.setenv("HTTPS_PROXY", f"http://bob:hunter2@127.0.0.1:{dead_proxy_port}")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    monkeypatch.delenv("ALL_PROXY", raising=False)
    path = write_project(tmp_path, conductor_url=fake_conductor.base_url)
    config = load_config(path)
    result = await run_doctor(config, include_sql=False)
    serialized = json.dumps(result)
    assert "topsecret" not in serialized
    assert "hunter2" not in serialized
    assert "alice" not in serialized
    assert "bob" not in serialized
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["proxy"]["status"] == "fail"
    network = result["network"]
    assert network["via_proxy"] is True
    assert network["proxy_sources"]
    assert all("127.0.0.1" in source["url"] for source in network["proxy_sources"])
    assert network["auth_failure_category"] == "proxy"


async def test_doctor_rejects_no_proxy_bypassing_configured_proxy(
    tmp_path: Path, fake_conductor: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        dead_proxy_port = sock.getsockname()[1]
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{dead_proxy_port}")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    path = write_project(tmp_path, conductor_url=fake_conductor.base_url)
    config = load_config(path)
    result = await run_doctor(config, include_sql=False)
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["proxy_bypass"]["status"] == "fail"
    assert "NO_PROXY" in (checks["proxy_bypass"]["remediation"] or "")
    assert result["network"]["via_proxy"] is False


class _RedirectGateway(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        self.send_response(302)
        self.send_header("Location", "https://sso.example.test/login")
        self.send_header("Content-Length", "0")
        self.end_headers()


async def test_doctor_classifies_redirect_failure_with_guidance(tmp_path: Path) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectGateway)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    port = int(server.server_address[1])
    try:
        path = write_project(tmp_path, conductor_url=f"http://127.0.0.1:{port}/api")
        config = load_config(path)
        result = await run_doctor(config, include_sql=False)
        checks = {check["name"]: check for check in result["checks"]}
        assert checks["tls_conductor"]["status"] == "fail"
        assert checks["tls_conductor"]["cause"] == "redirect"
        assert "redirects are disabled" in (checks["tls_conductor"]["remediation"] or "").lower()
        assert result["network"]["tls_failure_category"] == "redirect"
    finally:
        server.shutdown()
        server.server_close()


async def test_doctor_identifies_configured_task_types_without_serving_plugin(
    tmp_path: Path,
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["task_types"] = ["unserved.task"]

    path = write_project(tmp_path, mutate=mutate)
    config = load_config(path, validate_task_types=False)
    result = await run_doctor(config, offline=True)
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["task_types"]["status"] == "fail"
    assert "worker=dev-worker-1 task_type=unserved.task" in checks["task_types"]["detail"]
    assert "install" in (checks["task_types"]["remediation"] or "").lower()
    assert result["healthy"] is False


class _FakeSqlConnector:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def probe(self) -> float:
        if self.error is not None:
            raise self.error
        return 0.01

    async def aclose(self) -> None:
        return None


def _mssql_resource(port: int, trust_server_certificate: bool) -> dict[str, Any]:
    return {
        "type": "mssql",
        "server": "127.0.0.1",
        "port": port,
        "database": "Reporting",
        "authentication": "sql",
        "username": "comex_reader",
        "password_ref": "env:COMEX_SQL_PASSWORD",
        "trust_server_certificate": trust_server_certificate,
    }


@pytest.mark.parametrize(
    ("trust_server_certificate", "expected"),
    [(False, "TrustServerCertificate=no"), (True, "TrustServerCertificate=yes")],
)
async def test_doctor_reports_effective_sql_trust_server_certificate(
    tmp_path: Path,
    fake_conductor: Any,
    monkeypatch: pytest.MonkeyPatch,
    trust_server_certificate: bool,
    expected: str,
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["resources"]["demo-sales"] = _mssql_resource(
            fake_conductor.port, trust_server_certificate
        )

    path = write_project(tmp_path, conductor_url=fake_conductor.base_url, mutate=mutate)
    monkeypatch.setattr(
        diagnostics, "create_connector", lambda *args, **kwargs: _FakeSqlConnector()
    )
    config = load_config(path)
    result = await run_doctor(config)
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["sql_network:demo-sales"]["status"] == "pass"
    assert expected in checks["sql_network:demo-sales"]["detail"]
    assert checks["sql_tls:demo-sales"]["status"] == "pass"
    assert expected in checks["sql_tls:demo-sales"]["detail"]


async def test_doctor_tls_failure_guidance_mentions_explicit_opt_in_without_recommending(
    tmp_path: Path, fake_conductor: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["resources"]["demo-sales"] = _mssql_resource(fake_conductor.port, False)

    path = write_project(tmp_path, conductor_url=fake_conductor.base_url, mutate=mutate)
    monkeypatch.setattr(
        diagnostics,
        "create_connector",
        lambda *args, **kwargs: _FakeSqlConnector(
            TlsError("SQL Server TLS certificate validation failed")
        ),
    )
    config = load_config(path)
    result = await run_doctor(config)
    checks = {check["name"]: check for check in result["checks"]}
    tls_check = checks["sql_tls:demo-sales"]
    assert tls_check["status"] == "fail"
    remediation = tls_check["remediation"] or ""
    assert "trust_server_certificate: true" in remediation
    assert "not recommended" in remediation.lower()


@pytest.mark.parametrize(
    ("trust_server_certificate", "expected"),
    [(False, "TrustServerCertificate=no"), (True, "TrustServerCertificate=yes")],
)
async def test_doctor_reports_effective_sql_trust_server_certificate_for_disabled_resource(
    tmp_path: Path,
    fake_conductor: Any,
    trust_server_certificate: bool,
    expected: str,
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        resource = _mssql_resource(fake_conductor.port, trust_server_certificate)
        resource["enabled"] = False
        raw["resources"]["demo-sales"] = resource

    path = write_project(tmp_path, conductor_url=fake_conductor.base_url, mutate=mutate)
    config = load_config(path)
    result = await run_doctor(config)
    checks = {check["name"]: check for check in result["checks"]}
    check = checks["sql_connectivity:demo-sales"]
    assert check["status"] == "skip"
    assert expected in check["detail"]
