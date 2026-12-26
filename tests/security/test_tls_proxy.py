from __future__ import annotations

import shutil
import socket
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from comex_worker.conductor.client import ConductorClient, preflight_unauthenticated_request
from comex_worker.core.config import ConductorConfig
from comex_worker.core.errors import ProxyError, TlsError
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.tls import build_ssl_context


def _generate_self_signed(tmp_path: Path) -> tuple[Path, Path] | None:
    if shutil.which("openssl") is None:
        return None
    cert = tmp_path / "server.crt"
    key = tmp_path / "server.key"
    completed = subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "2",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-addext",
            "basicConstraints=critical,CA:TRUE",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if completed.returncode != 0 or not cert.is_file() or not key.is_file():
        return None
    return cert, key


class _GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="ComEx worker"')
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()


def _start_https_gateway(tmp_path: Path) -> tuple[ThreadingHTTPServer, int] | None:
    generated = _generate_self_signed(tmp_path)
    if generated is None:
        return None
    cert, key = generated
    server = ThreadingHTTPServer(("127.0.0.1", 0), _GatewayHandler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key))
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    return server, int(server.server_address[1])


def _config(base_url: str, **overrides: Any) -> ConductorConfig:
    data = {
        "base_url": base_url,
        "auth_mode": "basic",
        "username": "worker-1",
        "password_ref": "env:COMEX_WORKER_PASSWORD",
        "poll_timeout_ms": 100,
        "read_timeout_seconds": 5.0,
        "connect_timeout_seconds": 2.0,
        "backoff_initial_seconds": 0.05,
        "backoff_max_seconds": 0.2,
    }
    data.update(overrides)
    return ConductorConfig.model_validate(data)


async def test_untrusted_tls_certificate_is_rejected_without_ca_and_trusted_with_bundle(
    tmp_path: Path,
) -> None:
    started = _start_https_gateway(tmp_path)
    if started is None:
        pytest.skip("openssl is unavailable; real self-signed TLS test skipped")
    server, port = started
    try:
        base_url = f"https://127.0.0.1:{port}/api"
        untrusted = await preflight_unauthenticated_request(_config(base_url), "comex.sql.query")
        assert untrusted.ok is False
        assert "TLS" in untrusted.detail or "preflight" in untrusted.detail
        assert untrusted.category == "tls_trust"
        assert untrusted.remediation is not None

        trusted = await preflight_unauthenticated_request(
            _config(base_url, ca_bundle=tmp_path / "server.crt"), "comex.sql.query"
        )
        assert trusted.ok is True, trusted.detail
        assert trusted.http_version == "HTTP/1.1"
        assert trusted.category is None
    finally:
        server.shutdown()
        server.server_close()


def test_tls_context_requires_existing_bundle_and_pair(tmp_path: Path) -> None:
    with pytest.raises(TlsError, match="CA bundle is missing"):
        build_ssl_context(tmp_path / "missing.pem")
    with pytest.raises(TlsError, match="client_cert and client_key"):
        build_ssl_context(None, client_cert=tmp_path / "cert.pem")
    assert build_ssl_context(None).verify_mode == ssl.CERT_REQUIRED


async def test_proxy_connection_failure_is_classified_and_does_not_leak_secret() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        dead_proxy_port = sock.getsockname()[1]
    config = _config(
        "https://worker.example.test/api",
        proxy=f"http://127.0.0.1:{dead_proxy_port}",
        connect_timeout_seconds=0.5,
        read_timeout_seconds=2.0,
    )
    client = ConductorClient(
        config,
        SecretResolver(environ={"COMEX_WORKER_PASSWORD": "proxy-test-secret"}),
    )
    try:
        with pytest.raises(ProxyError) as info:
            await client.poll("comex.sql.query", count=1, timeout_ms=100)
        assert info.value.code.value == "E_PROXY"
        assert info.value.retryable is True
        assert "proxy-test-secret" not in str(info.value)
    finally:
        await client.aclose()


class _ProxyAuthHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_CONNECT(self) -> None:
        self.send_response(407)
        self.send_header("Proxy-Authenticate", 'Basic realm="corp-proxy"')
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()


async def test_local_fake_proxy_auth_failure_is_classified_as_proxy_auth() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ProxyAuthHandler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    port = int(server.server_address[1])
    try:
        config = _config(
            "https://worker.hecvncomex.com/api",
            proxy=f"http://127.0.0.1:{port}",
            trust_env=False,
        )
        result = await preflight_unauthenticated_request(config, "comex.sql.query")
        assert result.ok is False
        assert result.category == "proxy_auth"
        assert "407" in result.detail
        assert "HTTP_PROXY" in (result.remediation or "")
    finally:
        server.shutdown()
        server.server_close()


class _RedirectHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        self.send_response(302)
        self.send_header("Location", "https://sso.example.test/login")
        self.send_header("Content-Length", "0")
        self.end_headers()


async def test_local_fake_redirect_is_not_followed_and_is_classified() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    port = int(server.server_address[1])
    try:
        config = _config(
            f"http://127.0.0.1:{port}/api",
            trust_env=False,
        )
        result = await preflight_unauthenticated_request(config, "comex.sql.query")
        assert result.ok is False
        assert result.status_code == 302
        assert result.category == "redirect"
        assert "redirects are disabled" in result.detail
    finally:
        server.shutdown()
        server.server_close()
