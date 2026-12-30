from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

import comex_worker.security.worker_management as worker_management
from comex_worker.core.config import load_config
from comex_worker.core.errors import ConfigError, NetworkError, NotFoundError
from comex_worker.core.scaffold import dev_config
from comex_worker.credentials.store import CredentialStore
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.worker_management import (
    ManagedTemplateSource,
    TemplateBundle,
    WorkerManagementClient,
    WorkerManagementSecretProvider,
    WorkerSecretDelivery,
    _protected_read,
)
from tests.helpers import write_credential


def _config(tmp_path: Path) -> Any:
    root = tmp_path / "project"
    raw = dev_config(root)
    path = root / "config.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return load_config(path)


def _bundle() -> TemplateBundle:
    content = {
        "title": "Demo sales extraction",
        "description": "managed template",
        "sql": "SELECT sale_id FROM dbo.demo_sales",
        "parameters": [],
        "limits": {"max_rows": 10},
        "resource_id": "demo-sales",
        "policy_id": "demo-read",
    }
    canonical = json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    checksum = "sha256:" + hashlib.sha256(canonical).hexdigest()
    template = {
        "id": "demo_sales_extract",
        "version": 2,
        "checksum": checksum,
        **content,
    }
    digest = hashlib.sha256(
        json.dumps(
            [
                {
                    "id": template["id"],
                    "version": template["version"],
                    "checksum": checksum,
                }
            ],
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    return TemplateBundle.model_validate(
        {"etag": digest, "version": digest, "templates": [template]}
    )


class _TemplateClient:
    def __init__(self, bundle: TemplateBundle) -> None:
        self.bundle = bundle
        self.calls: list[str | None] = []

    def fetch_templates(self, etag: str | None = None) -> TemplateBundle | None:
        self.calls.append(etag)
        if etag == self.bundle.etag:
            return None
        return self.bundle


def test_template_fetch_and_304_cache(tmp_path: Path) -> None:
    config = _config(tmp_path)
    bundle = _bundle()
    client = _TemplateClient(bundle)
    source = ManagedTemplateSource(
        config,
        "dev-worker-1",
        client=client,  # type: ignore[arg-type]
        cache_path=tmp_path / "templates.json",
    )
    assert source.refresh() is True
    assert source.resolve("demo_sales_extract").version == 2
    assert source.refresh() is False
    assert client.calls == [None, bundle.etag]
    assert source.resolve("demo_sales_extract").version == 2


class _FailingSecretClient:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def fetch_secret(self, name: str) -> WorkerSecretDelivery:
        del name
        raise self.error


def test_secret_fetch_failure_fails_closed_without_fallback(tmp_path: Path) -> None:
    config = _config(tmp_path)
    provider = WorkerManagementSecretProvider(
        config,
        "dev-worker-1",
        client=_FailingSecretClient(NotFoundError("Secret not found")),  # type: ignore[arg-type]
        cache_path=tmp_path / "secrets.json",
    )
    resolver = SecretResolver()
    resolver.enable_worker_management(config, "dev-worker-1", provider=provider)
    with pytest.raises(ConfigError):
        resolver.resolve("wm:sql-main", label="resource.password_ref")
    raw_cache = _protected_read(tmp_path / "secrets.json")
    assert raw_cache is not None
    assert json.loads(raw_cache.decode("utf-8")) == {}

    provider2 = WorkerManagementSecretProvider(
        config,
        "dev-worker-1",
        client=_FailingSecretClient(NetworkError("unavailable", retryable=True)),  # type: ignore[arg-type]
        cache_path=tmp_path / "secrets2.json",
    )
    with pytest.raises(ConfigError):
        provider2.resolve("sql-main", label="resource.password_ref")


def test_worker_management_client_uses_configured_endpoint_tls_and_proxy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    raw = dev_config(root)
    raw["conductor"].update(
        {
            "ca_bundle": str(tmp_path / "conductor-ca.pem"),
            "allow_cert": False,
            "proxy": "http://conductor-proxy.example:8080",
            "trust_env": True,
        }
    )
    raw["worker_management"] = {
        "base_url": "https://wm.example.test/api/worker/v1",
        "ca_bundle": str(tmp_path / "wm-ca.pem"),
        "allow_cert": True,
        "client_cert": str(tmp_path / "wm-cert.pem"),
        "client_key": str(tmp_path / "wm-key.pem"),
        "proxy": "http://wm-proxy.example:3128",
        "trust_env": False,
    }
    path = root / "config.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    config = load_config(path)

    captured: dict[str, Any] = {}
    original_client = httpx.Client

    def spy_client(*args: Any, **kwargs: Any) -> Any:
        captured["client_kwargs"] = dict(kwargs)
        return original_client(*args, **kwargs)

    def spy_ssl(*args: Any, **kwargs: Any) -> Any:
        captured["ssl_args"] = args
        captured["ssl_kwargs"] = kwargs
        return True

    monkeypatch.setattr(worker_management.httpx, "Client", spy_client)
    monkeypatch.setattr(worker_management, "build_ssl_context", spy_ssl)
    client = WorkerManagementClient(
        config,
        "dev-worker-1",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
        credential_store=CredentialStore(tmp_path / "credential.json"),
    )
    try:
        assert client._base_url == "https://wm.example.test/api/worker/v1"
        assert captured["ssl_args"][0] == tmp_path / "wm-ca.pem"
        assert captured["ssl_kwargs"] == {
            "allow_cert": True,
            "client_cert": tmp_path / "wm-cert.pem",
            "client_key": tmp_path / "wm-key.pem",
        }
        assert captured["client_kwargs"]["trust_env"] is False
        assert captured["client_kwargs"]["proxy"] == "http://wm-proxy.example:3128"
        assert captured["client_kwargs"]["verify"] is True
    finally:
        client.close()


def test_worker_management_client_falls_back_to_conductor_and_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    raw = dev_config(root)
    raw["registration"] = {"base_url": "https://legacy.example:9443/registration"}
    raw["conductor"].update(
        {
            "ca_bundle": str(tmp_path / "conductor-ca.pem"),
            "allow_cert": True,
            "proxy": "http://conductor-proxy.example:8080",
            "trust_env": False,
        }
    )
    path = root / "config.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    config = load_config(path)
    assert "worker_management" not in raw
    captured: dict[str, Any] = {}
    original_client = httpx.Client

    def spy_client(*args: Any, **kwargs: Any) -> Any:
        captured["client_kwargs"] = dict(kwargs)
        return original_client(*args, **kwargs)

    def spy_ssl(*args: Any, **kwargs: Any) -> Any:
        captured["ssl_args"] = args
        captured["ssl_kwargs"] = kwargs
        return True

    monkeypatch.setattr(worker_management.httpx, "Client", spy_client)
    monkeypatch.setattr(worker_management, "build_ssl_context", spy_ssl)
    client = WorkerManagementClient(
        config,
        "dev-worker-1",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={})),
        credential_store=CredentialStore(tmp_path / "credential.json"),
    )
    try:
        assert client._base_url == "https://legacy.example:9443/api/worker/v1"
        assert captured["ssl_args"][0] == tmp_path / "conductor-ca.pem"
        assert captured["ssl_kwargs"] == {
            "allow_cert": True,
            "client_cert": None,
            "client_key": None,
        }
        assert captured["client_kwargs"]["trust_env"] is False
        assert captured["client_kwargs"]["proxy"] == "http://conductor-proxy.example:8080"
    finally:
        client.close()


def test_managed_template_and_secret_fetch_use_configured_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    raw = dev_config(root)
    raw["worker_management"] = {
        "base_url": "https://wm.local.test:9443/api/worker/v1",
        "ca_bundle": str(tmp_path / "wm-ca.pem"),
        "proxy": None,
        "trust_env": False,
    }
    path = root / "config.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    config = load_config(path)
    bundle = _bundle()
    fingerprint = "sha256:" + "b" * 64
    requests: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((str(request.url), request.headers.get("apikey")))
        if request.url.path == "/api/worker/v1/templates":
            return httpx.Response(200, json=bundle.model_dump(mode="json"))
        if request.url.path == "/api/worker/v1/secrets/sql-main":
            return httpx.Response(
                200,
                json={
                    "name": "sql-main",
                    "version": 1,
                    "fingerprint": fingerprint,
                    "payload": {"password": "managed-secret"},
                },
            )
        return httpx.Response(404)

    monkeypatch.setattr(worker_management, "build_ssl_context", lambda *a, **k: True)
    credential_path = tmp_path / "credential.json"
    write_credential(credential_path)
    client = WorkerManagementClient(
        config,
        "dev-worker-1",
        transport=httpx.MockTransport(handler),
        credential_store=CredentialStore(credential_path),
    )
    try:
        source = ManagedTemplateSource(
            config,
            "dev-worker-1",
            client=client,
            cache_path=tmp_path / "templates.json",
        )
        assert source.refresh() is True
        assert source.resolve("demo_sales_extract").version == 2
        provider = WorkerManagementSecretProvider(
            config,
            "dev-worker-1",
            client=client,
            cache_path=tmp_path / "secrets.json",
        )
        resolver = SecretResolver()
        resolver.enable_worker_management(config, "dev-worker-1", provider=provider)
        assert resolver.resolve("wm:sql-main", label="resource.password_ref") == ("managed-secret")
        assert requests == [
            ("https://wm.local.test:9443/api/worker/v1/templates", "cw_" + "A" * 43),
            ("https://wm.local.test:9443/api/worker/v1/secrets/sql-main", "cw_" + "A" * 43),
        ]
    finally:
        client.close()
