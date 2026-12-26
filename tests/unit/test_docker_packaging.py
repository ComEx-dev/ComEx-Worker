from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from comex_worker.core.config import load_config

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "Dockerfile"
COMPOSE_FILES = [
    ROOT / "deploy/docker/docker-compose.single-worker.yml",
    ROOT / "deploy/docker/docker-compose.multi-worker.yml",
]


def _load_compose(path: Path, instance: str = "sales-a") -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    replacements = {
        "${COMEX_INSTANCE:?set COMEX_INSTANCE}": instance,
        "${COMEX_INSTANCE}": instance,
        "${COMEX_WORKER_IMAGE:?set COMEX_WORKER_IMAGE to a digest-pinned GHCR image}": (
            "ghcr.io/comex-dev/comex-worker@sha256:" + "a" * 64
        ),
        "${COMEX_WORKER_CONFIG_PATH:?set COMEX_WORKER_CONFIG_PATH}": "/etc/comex-worker/comex-worker.yaml",
        "${COMEX_WORKER_QUERIES_PATH:-../../config/queries}": "../../config/queries",
        "${COMEX_WORKER_CA_BUNDLE_PATH:?set COMEX_WORKER_CA_BUNDLE_PATH}": "/etc/ssl/certs/ca-certificates.crt",
        "${COMEX_SQL_PASSWORD_PATH:?set COMEX_SQL_PASSWORD_PATH to the SQL secret file}": "/run/secrets/sql-password",
        "${HTTP_PROXY:-}": "",
        "${HTTPS_PROXY:-}": "",
        "${NO_PROXY:-127.0.0.1,localhost}": "127.0.0.1,localhost",
    }
    for old, new in replacements.items():
        text = text.replace(old, new)
    assert "${" not in text, f"unsubstituted interpolation in {path.name}"
    return yaml.safe_load(text)


def test_dockerfile_is_pinned_hardened_and_outbound_only() -> None:
    text = DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"python:3\.12-slim-bookworm@sha256:[0-9a-f]{64}", text)
    assert re.search(r"ghcr\.io/astral-sh/uv:0\.12\.10@sha256:[0-9a-f]{64}", text)
    assert "USER 10001:10001" in text
    assert "msodbcsql18" in text
    assert "unixodbc" in text
    assert "tini" in text
    assert "apt-get purge -y --auto-remove curl gnupg" in text
    assert "SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt" in text
    assert "AWS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt" in text
    assert "COMEX_WORKER_CREDENTIAL_PATH=/var/lib/comex-worker/credentials/credential.json" in text
    assert "/var/lib/comex-worker/credentials" in text
    assert "HEALTHCHECK" in text
    assert '"host", "status", "--check"' in text
    assert 'ENTRYPOINT ["tini", "-g", "--"]' in text
    assert "EXPOSE" not in text
    assert "COMEX_WORKER_PASSWORD" not in text
    assert "REQUESTS_CA_BUNDLE" not in text


@pytest.mark.parametrize("compose_path", COMPOSE_FILES, ids=lambda p: p.name)
def test_compose_runs_unprivileged_read_only_and_secretless(
    compose_path: Path,
) -> None:
    raw = _load_compose(compose_path)
    assert raw["name"] == "comex-worker-sales-a"
    service = raw["services"]["comex-worker"]
    assert service["container_name"] == "comex-worker-sales-a"
    assert service["user"] == "10001:10001"
    assert service["read_only"] is True
    assert service["restart"] == "unless-stopped"
    assert "no-new-privileges:true" in service["security_opt"]
    assert service["cap_drop"] == ["ALL"]
    assert "ports" not in service
    assert "expose" not in service
    assert "network_mode" not in service
    assert any(
        "noexec" in item and "nosuid" in item and "nodev" in item for item in service["tmpfs"]
    )
    env = service["environment"]
    assert env["SSL_CERT_FILE"] == "/etc/ssl/certs/ca-certificates.crt"
    assert env["AWS_CA_BUNDLE"] == "/etc/ssl/certs/ca-certificates.crt"
    assert env["COMEX_SQL_PASSWORD_REF"] == "file:/run/secrets/comex-sql-password"
    assert env["COMEX_WORKER_SERVICE_ACCOUNT"] == "comex"
    for forbidden in (
        "COMEX_WORKER_PASSWORD",
        "COMEX_SQL_PASSWORD",
        "REQUESTS_CA_BUNDLE",
        "COMEX_WORKER_CREDENTIAL_PATH",
    ):
        assert forbidden not in env
    volumes = service["volumes"]
    assert any(v.endswith(":/etc/comex-worker/comex-worker.yaml:ro") for v in volumes)
    assert any(v.endswith(":/etc/comex-worker/queries:ro") for v in volumes)
    assert any(v.endswith(":/etc/ssl/certs/ca-certificates.crt:ro") for v in volumes)
    assert any(v.startswith("comex-worker-state:/var/lib/comex-worker") for v in volumes)
    assert any(
        v.startswith("comex-worker-credentials:/var/lib/comex-worker/credentials") for v in volumes
    )
    assert any(v.startswith("comex-worker-logs:/var/log/comex-worker") for v in volumes)
    secret = service["secrets"][0]
    assert secret["source"] == "comex-sql-password"
    assert secret["target"] == "/run/secrets/comex-sql-password"
    assert str(secret["uid"]) == "10001"
    assert str(secret["gid"]) == "10001"
    mode = secret["mode"]
    assert (int(mode, 8) if isinstance(mode, str) else mode) == 0o400
    assert service["logging"]["driver"] == "json-file"
    assert service["logging"]["options"] == {"max-size": "10m", "max-file": "5"}
    assert service["stop_grace_period"] == "45s"
    assert service["healthcheck"]["test"][-3:] == ["host", "status", "--check"]
    text = compose_path.read_text(encoding="utf-8")
    assert "${COMEX_SQL_PASSWORD_PATH:?" in text
    assert "COMEX_WORKER_PASSWORD" not in text
    assert "COMEX_SQL_PASSWORD:" not in text


@pytest.mark.parametrize("compose_path", COMPOSE_FILES, ids=lambda p: p.name)
def test_compose_instances_have_distinct_names_and_volumes(compose_path: Path) -> None:
    first = _load_compose(compose_path, "sales-a")
    second = _load_compose(compose_path, "sales-b")
    assert first["name"] != second["name"]
    assert (
        first["services"]["comex-worker"]["container_name"]
        != (second["services"]["comex-worker"]["container_name"])
    )
    assert first["services"]["comex-worker"]["volumes"] != []
    state_mount = "/var/lib/comex-worker"
    assert any(
        v.startswith("comex-worker-state:") and state_mount in v
        for v in first["services"]["comex-worker"]["volumes"]
    )


@pytest.mark.parametrize(
    "config_name",
    ["production.yaml", "production-multi-worker.yaml"],
)
def test_production_config_examples_use_docker_defaults(tmp_path: Path, config_name: str) -> None:
    path = ROOT / "config/examples" / config_name
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert raw["host"]["instance_id"] == "${COMEX_INSTANCE:-default}"
    assert raw["host"]["service_account"] == "${COMEX_WORKER_SERVICE_ACCOUNT:-comex-worker}"
    assert raw["conductor"]["credential_ref"] == "credential:default"
    assert raw["conductor"]["ca_bundle"] == "/etc/ssl/certs/ca-certificates.crt"
    assert (
        raw["resources"]["sales-reporting"]["password_ref"]
        == "${COMEX_SQL_PASSWORD_REF:-env:COMEX_SQL_PASSWORD}"
    )
    config = load_config(
        path,
        env={
            "COMEX_INSTANCE": "sales-a",
            "COMEX_WORKER_STATE_DIR": str(tmp_path / "state"),
            "COMEX_WORKER_SERVICE_ACCOUNT": "comex",
            "COMEX_WORKER_SERVICE_GROUP": "comex",
            "COMEX_SQL_PASSWORD_REF": "file:/run/secrets/comex-sql-password",
        },
    )
    assert config.host.instance_id == "sales-a"
    assert config.host.service_account == "comex"
    assert config.resources["sales-reporting"].password_ref == (
        "file:/run/secrets/comex-sql-password"
    )
