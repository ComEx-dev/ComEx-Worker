from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from comex_worker.core.config import SQLPolicyConfig, config_to_public_dict, load_config
from comex_worker.core.constants import (
    DEFAULT_INLINE_MAX_BYTES,
    MAX_INLINE_POLICY_BYTES,
)
from comex_worker.core.errors import ConfigError
from comex_worker.core.scaffold import dev_config, dev_template
from comex_worker.security.templates import load_templates
from tests.helpers import write_installed_plugins, write_project


def _write_raw(tmp_path: Path, raw: dict[str, Any]) -> Path:
    path = tmp_path / "comex-worker.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return path


def test_dev_config_resolves_relative_paths_and_env(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    raw = yaml.safe_load(path.read_text())
    raw["host"]["state_dir"] = "relative-state"
    raw["host"]["queries_dir"] = "relative-queries"
    raw["conductor"]["base_url"] = "${TEST_CONDUCTOR_URL}"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    config = load_config(path, env={"TEST_CONDUCTOR_URL": "http://127.0.0.1:9999/api"})
    assert config.host.state_dir == (tmp_path / ".comex" / "relative-state").resolve()
    assert config.host.queries_dir == (tmp_path / ".comex" / "relative-queries").resolve()
    assert config.conductor.base_url == "http://127.0.0.1:9999/api"


def test_state_dir_defaults_to_comex_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from comex_worker.core.paths import comex_home

    primary_home, secondary_home = (
        ("USERPROFILE", "HOME") if os.name == "nt" else ("HOME", "USERPROFILE")
    )
    monkeypatch.setenv(primary_home, str(tmp_path))
    monkeypatch.setenv(secondary_home, str(tmp_path / "other-home"))
    path = write_project(tmp_path / "project")
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    raw["host"].pop("state_dir")
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    config = load_config(path)
    assert config.host.state_dir == (tmp_path / ".comex" / "state").resolve()
    assert comex_home({"USERPROFILE": str(tmp_path)}) == tmp_path / ".comex"


def test_missing_env_without_default_is_config_error(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["conductor"]["base_url"] = "${MISSING_CONDUCTOR_URL}"
    path = _write_raw(tmp_path, raw)
    with pytest.raises(ConfigError, match="Environment variable MISSING_CONDUCTOR_URL"):
        load_config(path, env={})


def test_unknown_env_fields_rejected(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["conductor"]["verify"] = False
    with pytest.raises(ConfigError, match="verify"):
        load_config(_write_raw(tmp_path, raw))


def test_production_requires_https_and_keeps_verification(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["host"]["environment"] = "production"
    raw["resources"] = {
        "sales-db": {
            "type": "mssql",
            "server": "sql.corp.example",
            "database": "Reporting",
        }
    }
    raw["sql_policies"]["demo-read"]["resource_id"] = "sales-db"
    raw["workers"][0]["resources"] = ["sales-db"]
    raw["workers"][0]["policies"] = {"sales-db": "demo-read"}
    raw["storage"]["destinations"][0]["allowed_resources"] = ["sales-db"]
    raw["conductor"]["base_url"] = "http://worker.hecvncomex.com/api"
    raw["supervisor"]["max_sql_connections"] = 4
    # Query template is not loaded by AppConfig, so policy/table mismatch is fine at config stage.
    with pytest.raises(ConfigError, match="https"):
        load_config(_write_raw(tmp_path, raw))
    raw["conductor"]["base_url"] = "https://worker.hecvncomex.com/api"
    config = load_config(_write_raw(tmp_path, raw))
    assert config.conductor.verify is True
    assert config.conductor.http2 is False
    raw["conductor"]["base_url"] = "https://other.example.com/api"
    with pytest.raises(ConfigError, match="fixed worker endpoint"):
        load_config(_write_raw(tmp_path, raw))


def test_resource_enabled_defaults_true_and_accepts_false(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    assert load_config(_write_raw(tmp_path, raw)).resources["demo-sales"].enabled is True
    raw["resources"]["demo-sales"]["enabled"] = False
    assert load_config(_write_raw(tmp_path, raw)).resources["demo-sales"].enabled is False


def test_synthetic_resource_rejected_outside_development(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["host"]["environment"] = "production"
    raw["conductor"]["base_url"] = "https://worker.hecvncomex.com/api"
    with pytest.raises(ConfigError, match="synthetic resources are only allowed in development"):
        load_config(_write_raw(tmp_path, raw))


def test_host_instance_id_defaults_and_validation(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    assert load_config(_write_raw(tmp_path, raw)).host.instance_id == "default"
    raw["host"]["instance_id"] = "sales-a"
    assert load_config(_write_raw(tmp_path, raw)).host.instance_id == "sales-a"
    for bad in ("Sales-A", "a", "-a", "a_b", "a" * 33):
        raw["host"]["instance_id"] = bad
        with pytest.raises(ConfigError, match="instance_id"):
            load_config(_write_raw(tmp_path, raw))


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ({"base_url": "https://worker.example.com"}, "/api"),
        ({"base_url": "https://user:pass@worker.example.com/api"}, "credentials"),
        ({"base_url": "ftp://worker.example.com/api"}, "http or https"),
        ({"poll_timeout_ms": 5001}, "poll_timeout_ms"),
        ({"poll_timeout_ms": 5000, "read_timeout_seconds": 4}, "read_timeout_seconds"),
        ({"http2": True}, "http2"),
        ({"password_ref": "plaintext-password"}, "password_ref"),
        ({"proxy": "http://user:pass@proxy.example:8080"}, "proxy credentials"),
        ({"user_agent": "x"}, "Extra inputs"),
    ],
)
def test_conductor_config_validation(
    tmp_path: Path, mutation: dict[str, Any], message: str
) -> None:
    raw = dev_config(tmp_path)
    raw["conductor"].update(mutation)
    with pytest.raises(ConfigError) as exc_info:
        load_config(_write_raw(tmp_path, raw))
    assert message.lower() in str(exc_info.value).lower()


def test_capacity_limits_are_enforced_at_config_load(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["supervisor"]["max_concurrent_tasks"] = 1
    with pytest.raises(ConfigError, match="concurrency exceeds"):
        load_config(_write_raw(tmp_path, raw))
    raw = dev_config(tmp_path)
    raw["supervisor"]["max_sql_connections"] = 3
    with pytest.raises(ConfigError, match="connection pools"):
        load_config(_write_raw(tmp_path, raw))
    raw = dev_config(tmp_path)
    raw["supervisor"]["max_workers"] = 0
    with pytest.raises(ConfigError):
        load_config(_write_raw(tmp_path, raw))


def test_scaffold_worker_cap_accepts_eight_and_rejects_nine(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    workers = [
        {**raw["workers"][0], "id": f"sales-worker-{i}", "name": f"Sales Worker {i}"}
        for i in range(1, 10)
    ]
    raw["workers"] = workers[:8]
    assert len(load_config(_write_raw(tmp_path, raw)).workers) == 8

    raw["workers"].append(workers[8])
    with pytest.raises(ConfigError, match=r"configured workers exceed supervisor\.max_workers"):
        load_config(_write_raw(tmp_path, raw))


def test_worker_task_types_require_exactly_one_installed_plugin_owner(
    tmp_path: Path,
) -> None:
    raw = dev_config(tmp_path)
    assert load_config(_write_raw(tmp_path, raw)).workers[0].task_types == []

    raw = dev_config(tmp_path, task_types=("plugin.hello_work",))
    write_installed_plugins(tmp_path / "state", {"test.fixture": ["plugin.hello_work"]})
    config = load_config(_write_raw(tmp_path, raw))
    assert config.workers[0].task_types == ["plugin.hello_work"]

    raw = dev_config(tmp_path, task_types=("plugin.unserved",))
    with pytest.raises(ConfigError, match="not served by any installed plugin"):
        load_config(_write_raw(tmp_path, raw))

    write_installed_plugins(
        tmp_path / "state",
        {"test.fixture": ["plugin.hello_work"], "test.duplicate": ["plugin.hello_work"]},
    )
    raw = dev_config(tmp_path, task_types=("plugin.hello_work",))
    with pytest.raises(ConfigError, match="served by multiple installed plugins"):
        load_config(_write_raw(tmp_path, raw))

    raw = dev_config(tmp_path, task_types=("Bad-Type",))
    with pytest.raises(ConfigError, match="invalid task type"):
        load_config(_write_raw(tmp_path, raw))
    raw = dev_config(tmp_path)
    raw["workers"][0]["policies"] = {"demo-sales": "missing-policy"}
    with pytest.raises(ConfigError, match="unknown policy"):
        load_config(_write_raw(tmp_path, raw))
    raw = dev_config(tmp_path)
    raw["sql_policies"]["demo-read"]["resource_id"] = "other"
    with pytest.raises(ConfigError, match="references unknown resource"):
        load_config(_write_raw(tmp_path, raw))


def test_secret_reference_validation(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["conductor"]["password_ref"] = "env:COMEX_WORKER_PASSWORD"
    config = load_config(_write_raw(tmp_path, raw))
    assert config.conductor.password_ref == "env:COMEX_WORKER_PASSWORD"
    for bad in ("COMEX_WORKER_PASSWORD", "env:", "vault:secret", "file:"):
        raw = dev_config(tmp_path)
        raw["conductor"]["password_ref"] = bad
        with pytest.raises(ConfigError, match="password_ref"):
            load_config(_write_raw(tmp_path, raw))


def test_validation_error_does_not_include_secret_inputs(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["conductor"]["password_ref"] = "super-secret-value"
    with pytest.raises(ConfigError) as exc_info:
        load_config(_write_raw(tmp_path, raw))
    # No resolved secret exists at config time; the invalid literal reference is not echoed as input.
    assert "super-secret-value" not in str(exc_info.value)


def test_public_config_dump_excludes_source_and_has_references_only(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    config = load_config(path)
    public = config_to_public_dict(config)
    assert "source_path" not in public
    assert public["conductor"]["password_ref"] == "env:COMEX_WORKER_PASSWORD"
    assert "password" not in public["conductor"]


def test_template_loading_rejects_policy_and_sql_violations(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    config = load_config(path)
    queries = config.host.queries_dir
    assert queries is not None
    template = dev_template()
    template["sql"] = (
        "SELECT sale_id FROM dbo.unauthorized WHERE (:territory IS NULL OR territory = :territory)"
    )
    (queries / "bad_table.yaml").write_text(yaml.safe_dump(template), encoding="utf-8")
    with pytest.raises(ConfigError, match="violates SQL policy"):
        load_templates(queries, config.sql_policies)


def test_template_loading_rejects_unlisted_template(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    config = load_config(path)
    queries = config.host.queries_dir
    assert queries is not None
    template = dev_template()
    template["id"] = "not_listed"
    (queries / "not_listed.yaml").write_text(yaml.safe_dump(template), encoding="utf-8")
    with pytest.raises(ConfigError, match="allowed_templates"):
        load_templates(queries, config.sql_policies)


def test_wildcard_allowed_templates_config_loads_and_rejects_malformed(tmp_path: Path) -> None:
    def allow_star(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"]["allowed_templates"] = ["*"]

    config = load_config(write_project(tmp_path / "star", mutate=allow_star))
    queries = config.host.queries_dir
    assert queries is not None
    assert config.sql_policies["demo-read"].template_allowed("anything", 3)
    assert "demo_sales_extract" in load_templates(queries, config.sql_policies).ids()

    def allow_bad(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"]["allowed_templates"] = ["*x"]

    with pytest.raises(ConfigError, match="allowed_templates"):
        load_config(write_project(tmp_path / "bad", mutate=allow_bad))


def test_template_loading_rejects_undeclared_placeholder(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    config = load_config(path)
    queries = config.host.queries_dir
    assert queries is not None
    template = dev_template()
    template["sql"] += "AND :ghost = 1\n"
    (queries / "bad_placeholder.yaml").write_text(yaml.safe_dump(template), encoding="utf-8")
    with pytest.raises(ConfigError, match="placeholder"):
        load_templates(queries, config.sql_policies)


def test_template_loading_rejects_duplicate_id_version(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    config = load_config(path)
    queries = config.host.queries_dir
    assert queries is not None
    (queries / "duplicate.yaml").write_text(yaml.safe_dump(dev_template()), encoding="utf-8")
    with pytest.raises(ConfigError, match="Duplicate query template"):
        load_templates(queries, config.sql_policies)


def test_config_path_must_exist(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Cannot read configuration"):
        load_config(tmp_path / "missing.yaml")


def test_production_examples_load_and_templates_validate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = Path(__file__).resolve().parents[2]
    monkeypatch.setenv("COMEX_WORKER_QUERIES_DIR", str(root / "config" / "queries"))
    for name in (
        "production.yaml",
        "production-multi-worker.yaml",
        "windows-production.yaml",
    ):
        config = load_config(root / "config" / "examples" / name)
        templates = load_templates(
            config.host.queries_dir or root / "config" / "queries",
            config.sql_policies,
        )
        assert config.host.environment == "production"
        assert templates.resolve("monthly_sales_by_territory").resource_id == "sales-reporting"
        assert templates.resolve("sales_incremental_extract").watermark is not None
        assert config.limits.idempotency_stale_seconds >= config.limits.max_task_seconds + 300


def test_stale_idempotency_window_must_exceed_task_budget(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["limits"]["idempotency_stale_seconds"] = 600
    with pytest.raises(ConfigError, match="idempotency_stale_seconds"):
        load_config(_write_raw(tmp_path, raw))


def test_inline_policy_migrates_off_legacy_one_mib_cap(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    assert raw["sql_policies"]["demo-read"]["inline_max_bytes"] == DEFAULT_INLINE_MAX_BYTES
    legacy = dev_config(tmp_path)
    legacy["sql_policies"]["demo-read"]["inline_max_bytes"] = 1024 * 1024
    with pytest.raises(ConfigError, match="inline_max_bytes"):
        load_config(_write_raw(tmp_path, legacy))
    highest = dev_config(tmp_path)
    highest["sql_policies"]["demo-read"]["inline_max_bytes"] = MAX_INLINE_POLICY_BYTES
    assert (
        load_config(_write_raw(tmp_path, highest)).sql_policies["demo-read"].inline_max_bytes
        == MAX_INLINE_POLICY_BYTES
    )
    too_high = dev_config(tmp_path)
    too_high["sql_policies"]["demo-read"]["inline_max_bytes"] = MAX_INLINE_POLICY_BYTES + 1
    with pytest.raises(ConfigError, match="inline_max_bytes"):
        load_config(_write_raw(tmp_path, too_high))


def test_api_key_mode_rejects_basic_credentials_and_validates_credential_ref(
    tmp_path: Path,
) -> None:
    raw = dev_config(tmp_path)
    raw["conductor"].pop("auth_mode")
    raw["conductor"].pop("username")
    raw["conductor"].pop("password_ref")
    raw["conductor"]["credential_ref"] = f"file:{tmp_path / 'credential.json'}"
    config = load_config(_write_raw(tmp_path, raw))
    assert config.conductor.auth_mode == "api_key"
    assert config.conductor.credential_ref == f"file:{tmp_path / 'credential.json'}"

    raw_basic = dev_config(tmp_path)
    raw_basic["conductor"].pop("auth_mode")
    with pytest.raises(ConfigError, match="not allowed in api_key mode"):
        load_config(_write_raw(tmp_path, raw_basic))

    for bad in (
        "env:COMEX_WORKER_API_KEY",
        "credential:other",
        "file:relative/credential.json",
        "vault:secret",
    ):
        raw_bad = dev_config(tmp_path)
        raw_bad["conductor"]["credential_ref"] = bad
        with pytest.raises(ConfigError, match="credential_ref"):
            load_config(_write_raw(tmp_path, raw_bad))


def test_registration_worker_id_and_urls_validate(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["registration"] = {
        "base_url": "https://worker.hecvncomex.com/registration",
        "management_url": "https://conductor.hecvncomex.com/workers",
        "worker_id": "11111111-1111-4111-8111-111111111111",
    }
    config = load_config(_write_raw(tmp_path, raw))
    assert config.registration.worker_id == "11111111-1111-4111-8111-111111111111"

    bad = dev_config(tmp_path)
    bad["registration"] = {"worker_id": "not-a-uuid"}
    with pytest.raises(ConfigError, match="worker_id"):
        load_config(_write_raw(tmp_path, bad))

    bad_url = dev_config(tmp_path)
    bad_url["registration"] = {"base_url": "https://user:pass@worker.hecvncomex.com/registration"}
    with pytest.raises(ConfigError, match="credentials"):
        load_config(_write_raw(tmp_path, bad_url))

    bad_heartbeat = dev_config(tmp_path)
    bad_heartbeat["conductor"]["heartbeat_url"] = "ftp://worker.hecvncomex.com/heartbeat/v1"
    with pytest.raises(ConfigError, match="heartbeat_url"):
        load_config(_write_raw(tmp_path, bad_heartbeat))


def _production_without_resources(tmp_path: Path) -> dict[str, Any]:
    raw = dev_config(tmp_path, task_types=())
    raw["host"]["environment"] = "production"
    raw["conductor"]["base_url"] = "https://worker.hecvncomex.com/api"
    raw.pop("resources", None)
    raw.pop("sql_policies", None)
    raw.pop("storage", None)
    raw.pop("workers", None)
    return raw


def test_worker_management_defaults_fall_back_to_legacy_sources(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["conductor"]["ca_bundle"] = str(tmp_path / "conductor-ca.pem")
    raw["conductor"]["allow_cert"] = True
    raw["conductor"]["proxy"] = "http://proxy.example:8080"
    raw["conductor"]["trust_env"] = False
    config = load_config(_write_raw(tmp_path, raw))
    assert config.worker_management.model_dump() == {
        "base_url": None,
        "ca_bundle": None,
        "allow_cert": None,
        "client_cert": None,
        "client_key": None,
        "proxy": None,
        "trust_env": None,
    }
    effective = config.resolved_worker_management()
    assert effective.base_url == "https://worker.hecvncomex.com/api/worker/v1"
    assert effective.ca_bundle == (tmp_path / "conductor-ca.pem").resolve()
    assert effective.allow_cert is True
    assert effective.proxy == "http://proxy.example:8080"
    assert effective.trust_env is False

    raw["registration"] = {"base_url": "https://local.example:9443/registration"}
    legacy = load_config(_write_raw(tmp_path, raw))
    assert legacy.resolved_worker_management().base_url == (
        "https://local.example:9443/api/worker/v1"
    )


def test_worker_management_explicit_values_take_precedence(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["conductor"].update(
        {
            "ca_bundle": str(tmp_path / "conductor-ca.pem"),
            "allow_cert": False,
            "proxy": "http://proxy.example:8080",
            "trust_env": True,
            "client_cert": str(tmp_path / "conductor-cert.pem"),
            "client_key": str(tmp_path / "conductor-key.pem"),
        }
    )
    raw["worker_management"] = {
        "base_url": "https://127.0.0.1:9443/api/worker/v1/",
        "ca_bundle": "wm-ca.pem",
        "allow_cert": True,
        "client_cert": str(tmp_path / "wm-cert.pem"),
        "client_key": str(tmp_path / "wm-key.pem"),
        "proxy": "http://wm-proxy.example:3128",
        "trust_env": False,
    }
    config = load_config(_write_raw(tmp_path, raw))
    effective = config.resolved_worker_management()
    assert effective.base_url == "https://127.0.0.1:9443/api/worker/v1"
    assert effective.ca_bundle == (tmp_path / "wm-ca.pem").resolve()
    assert effective.allow_cert is True
    assert effective.client_cert == (tmp_path / "wm-cert.pem").resolve()
    assert effective.client_key == (tmp_path / "wm-key.pem").resolve()
    assert effective.proxy == "http://wm-proxy.example:3128"
    assert effective.trust_env is False


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ({"base_url": "ftp://worker.example.com/api/worker/v1"}, "http or https"),
        ({"base_url": "https://user:pass@worker.example.com/api/worker/v1"}, "credentials"),
        ({"base_url": "https://worker.example.com/api/worker/v1?x=1"}, "query or fragment"),
        ({"base_url": "https://worker.example.com/api"}, "/api/worker/v1"),
        ({"proxy": "http://user:pass@proxy.example:8080"}, "proxy credentials"),
        ({"verify": False}, "Extra inputs"),
        ({"unknown": True}, "Extra inputs"),
        ({"client_cert": "cert.pem"}, "configured together"),
    ],
)
def test_worker_management_config_validation(
    tmp_path: Path, mutation: dict[str, Any], message: str
) -> None:
    raw = dev_config(tmp_path)
    raw["worker_management"] = mutation
    with pytest.raises(ConfigError) as exc_info:
        load_config(_write_raw(tmp_path, raw))
    assert message.lower() in str(exc_info.value).lower()


def test_worker_management_production_requires_canonical_endpoint(tmp_path: Path) -> None:
    raw = _production_without_resources(tmp_path)
    config = load_config(_write_raw(tmp_path, raw))
    assert config.worker_management_base_url == ("https://worker.hecvncomex.com/api/worker/v1")
    raw["worker_management"] = {"base_url": "https://worker.hecvncomex.com/api/worker/v1"}
    assert load_config(_write_raw(tmp_path, raw)).resolved_worker_management().base_url == (
        "https://worker.hecvncomex.com/api/worker/v1"
    )
    raw["worker_management"] = {"base_url": "https://other.example.com/api/worker/v1"}
    with pytest.raises(ConfigError, match="fixed worker endpoint"):
        load_config(_write_raw(tmp_path, raw))
    raw["worker_management"] = {"base_url": "http://worker.hecvncomex.com/api/worker/v1"}
    with pytest.raises(ConfigError, match="https"):
        load_config(_write_raw(tmp_path, raw))
    local = dev_config(tmp_path)
    local["worker_management"] = {"base_url": "http://127.0.0.1:9443/api/worker/v1"}
    assert load_config(_write_raw(tmp_path, local)).worker_management_base_url == (
        "http://127.0.0.1:9443/api/worker/v1"
    )


def test_storage_destination_wildcard_allowed_resources_loads(tmp_path: Path) -> None:
    raw = dev_config(tmp_path)
    raw["storage"]["destinations"][0]["allowed_resources"] = ["*"]
    config = load_config(_write_raw(tmp_path, raw))
    destination = config.storage.destinations[0]
    assert destination.allowed_resources == ["*"]


@pytest.mark.parametrize(
    "allowed_resources",
    [["sales-*"], ["foo*"], ["*", "*"], ["*", "ghost-resource"]],
)
def test_storage_destination_wildcard_allowed_resources_rejects_invalid_entries(
    tmp_path: Path, allowed_resources: list[str]
) -> None:
    raw = dev_config(tmp_path)
    raw["storage"]["destinations"][0]["allowed_resources"] = allowed_resources
    with pytest.raises(ConfigError):
        load_config(_write_raw(tmp_path, raw))


def test_wildcard_allowlists_config_validation_and_binding(tmp_path: Path) -> None:
    wildcard = SQLPolicyConfig(
        resource_id="res",
        allowed_schemas=["*"],
        allowed_tables=["*"],
        allowed_views=["*"],
        allowed_functions=["*"],
        allowed_templates=["t1"],
        allow_restricted_sql=True,
    )
    assert wildcard.allowed_schemas == ["*"]
    assert wildcard.allowed_tables == ["*"]
    assert wildcard.allowed_functions == ["*"]
    for bad in (
        {"allowed_schemas": ["*x"]},
        {"allowed_tables": ["*x"]},
        {"allowed_views": ["dbo.*"]},
        {"allowed_functions": ["*x"]},
        {"allowed_schemas": ["*", "*"]},
        {"allowed_tables": ["*", "*"]},
        {"allowed_schemas": ["sales"], "allowed_tables": ["dbo.Orders"]},
    ):
        with pytest.raises(ValueError):
            SQLPolicyConfig(resource_id="res", allowed_templates=["t1"], **bad)
    with pytest.raises(ValueError, match="no SQL access mode"):
        SQLPolicyConfig(resource_id="res", allowed_schemas=["*"], allowed_tables=["*"])
    config = load_config(_write_raw(tmp_path, dev_config(tmp_path)))
    worker_id = config.workers[0].id
    with pytest.raises(ConfigError, match="not authorized for resource"):
        config.policy_for(worker_id, "missing-resource")
