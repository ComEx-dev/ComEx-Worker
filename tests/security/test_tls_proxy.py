from __future__ import annotations

import hashlib
import shutil
import socket
import ssl
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from comex_worker.conductor.client import ConductorClient, preflight_unauthenticated_request
from comex_worker.core.config import ConductorConfig
from comex_worker.core.errors import ProxyError, TlsError
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.tls import build_ssl_context

_ZSCALER_ROOT_SHA256 = "b5ca18b668d1d85b51e964ee06407b0d88e48df6daabd59e93f5b74c29229997"


def _ca_fingerprints(context: ssl.SSLContext) -> set[str]:
    return {hashlib.sha256(der).hexdigest() for der in context.get_ca_certs(binary_form=True)}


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
    default = build_ssl_context(None)
    assert default.verify_mode == ssl.CERT_REQUIRED
    assert default.check_hostname is True
    assert default.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_embedded_zscaler_root_is_trusted_only_when_allow_cert_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    pem = (
        resources.files("comex_worker.security")
        .joinpath("zscaler_root_ca.pem")
        .read_text(encoding="ascii")
    )
    assert hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem)).hexdigest() == _ZSCALER_ROOT_SHA256
    baseline = _ca_fingerprints(ssl.create_default_context())
    without_flag = build_ssl_context(None, allow_cert=False)
    with_flag = build_ssl_context(None, allow_cert=True)
    assert _ca_fingerprints(without_flag) == baseline
    assert _ca_fingerprints(with_flag) == {_ZSCALER_ROOT_SHA256}
    assert with_flag.verify_mode == ssl.CERT_REQUIRED
    assert with_flag.check_hostname is True
    assert with_flag.minimum_version >= ssl.TLSVersion.TLSv1_2


def test_explicit_ca_bundle_and_ssl_cert_file_take_precedence_over_embedded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    default_der = ssl.create_default_context().get_ca_certs(binary_form=True)
    if not default_der:
        pytest.skip("no platform default CA certificates available")
    bundle = tmp_path / "approved.pem"
    bundle.write_text(ssl.DER_cert_to_PEM_cert(default_der[0]), encoding="ascii")
    baseline = _ca_fingerprints(ssl.create_default_context())
    explicit = build_ssl_context(bundle, allow_cert=True)
    approved_fingerprint = hashlib.sha256(default_der[0]).hexdigest()
    assert _ca_fingerprints(explicit) == {approved_fingerprint}
    assert _ca_fingerprints(explicit) != baseline
    assert _ZSCALER_ROOT_SHA256 not in _ca_fingerprints(explicit)
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    from_env = build_ssl_context(None, allow_cert=True)
    assert _ca_fingerprints(from_env) == {approved_fingerprint}
    with pytest.raises(TlsError, match="CA bundle is missing"):
        build_ssl_context(tmp_path / "missing.pem", allow_cert=True)


def test_platform_store_is_ignored_when_explicit_trust_is_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    default_der = ssl.create_default_context().get_ca_certs(binary_form=True)
    if not default_der:
        pytest.skip("no platform default CA certificates available")
    approved_der = default_der[0]
    bundle = tmp_path / "approved.pem"
    bundle.write_text(ssl.DER_cert_to_PEM_cert(approved_der), encoding="ascii")
    embedded = (
        resources.files("comex_worker.security")
        .joinpath("zscaler_root_ca.pem")
        .read_text(encoding="ascii")
    )
    real_default = ssl.create_default_context

    def platform_store_with_embedded_root(*args: Any, **kwargs: Any) -> ssl.SSLContext:
        context = real_default(*args, **kwargs)
        context.load_verify_locations(cadata=embedded)
        return context

    monkeypatch.setattr(ssl, "create_default_context", platform_store_with_embedded_root)
    approved_fingerprint = hashlib.sha256(approved_der).hexdigest()
    explicit = build_ssl_context(bundle)
    assert _ca_fingerprints(explicit) == {approved_fingerprint}
    embedded_only = build_ssl_context(None, allow_cert=True)
    assert _ca_fingerprints(embedded_only) == {_ZSCALER_ROOT_SHA256}
    for context in (explicit, embedded_only):
        assert context.verify_mode == ssl.CERT_REQUIRED
        assert context.check_hostname is True
        assert context.minimum_version >= ssl.TLSVersion.TLSv1_2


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
