from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from comex_worker.core.config import load_config
from comex_worker.core.errors import ConfigError, NetworkError, NotFoundError
from comex_worker.core.scaffold import dev_config
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.worker_management import (
    ManagedTemplateSource,
    TemplateBundle,
    WorkerManagementSecretProvider,
    WorkerSecretDelivery,
    _protected_read,
)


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
