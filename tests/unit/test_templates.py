from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from comex_worker.core.config import SQLPolicyConfig
from comex_worker.core.errors import RequestValidationError
from comex_worker.security.templates import QueryTemplate, scan_placeholders


def _template(**overrides: object) -> QueryTemplate:
    data = {
        "id": "monthly_sales",
        "version": 1,
        "resource_id": "sales-db",
        "policy_id": "sales-read",
        "sql": (
            "SELECT id, territory, amount FROM sales.Orders "
            "WHERE (:territory IS NULL OR territory = :territory) "
            "AND sold_at >= :since ORDER BY id"
        ),
        "parameters": [
            {
                "name": "territory",
                "type": "string",
                "required": False,
                "default": None,
                "max_length": 64,
            },
            {"name": "since", "type": "datetime"},
        ],
        "watermark": {
            "column": "sold_at",
            "since_parameter": "since",
            "until_parameter": "since",
        },
    }
    data.update(overrides)
    return QueryTemplate.model_validate(data)


def test_placeholder_scanner_ignores_literals_comments_and_identifiers() -> None:
    sql = (
        "SELECT ':not', \"a:b\", [c:d] FROM dbo.y "
        "WHERE id = :id AND note = ':also' /* :comment */ -- :line\n"
        "AND x = :id AND cast_col::text = 'ok'"
    )
    placeholders, masked = scan_placeholders(sql)
    assert [item.name for item in placeholders] == ["id", "id"]
    assert masked.count("NULL") == 2
    assert ":not" in masked and "':also'" in masked and "/* :comment */" in masked
    assert ":line" in masked


def test_template_renders_bound_parameters_in_placeholder_order() -> None:
    template = _template()
    sql, bound = template.render({"territory": "north", "since": "2026-01-01T00:00:00Z"})
    assert sql.count("?") == 3
    assert bound[0] == "north"
    assert bound[1] == "north"
    assert bound[2].year == 2026


def test_template_rejects_undeclared_and_unused_parameters() -> None:
    with pytest.raises(ValidationError, match="undeclared"):
        _template(sql="SELECT id FROM sales.Orders WHERE id = :ghost")
    with pytest.raises(ValidationError, match="unused"):
        _template(
            sql="SELECT id FROM sales.Orders WHERE id = :id",
            parameters=[{"name": "id", "type": "integer"}, {"name": "unused", "type": "string"}],
            watermark=None,
        )


def test_template_parameter_validation_rejects_wrong_types_and_ranges() -> None:
    template = _template()
    with pytest.raises(RequestValidationError):
        template.validate_parameters({"territory": 12, "since": "2026-01-01T00:00:00Z"})
    with pytest.raises(RequestValidationError):
        template.validate_parameters({"territory": "x" * 65, "since": "2026-01-01T00:00:00Z"})
    with pytest.raises(RequestValidationError):
        template.validate_parameters({"territory": "north"})
    with pytest.raises(RequestValidationError):
        template.validate_parameters(
            {"territory": "north", "since": "2026-01-01T00:00:00Z", "extra": 1}
        )


def test_typed_literal_masking_parses_numeric_top() -> None:
    template = QueryTemplate.model_validate(
        {
            "id": "paged",
            "resource_id": "sales-db",
            "policy_id": "sales-read",
            "sql": (
                "SELECT TOP (:limit) id, amount FROM sales.Orders "
                "WHERE (:after_id IS NULL OR id > :after_id) ORDER BY id"
            ),
            "parameters": [
                {"name": "limit", "type": "integer", "required": False, "default": None},
                {"name": "after_id", "type": "integer", "required": False, "default": None},
            ],
            "pagination": {
                "key_column": "id",
                "parameter": "after_id",
                "limit_parameter": "limit",
                "page_size": 100,
            },
        }
    )
    assert "TOP (1)" in template.masked_sql
    sql, bound = template.render({"limit": 100, "after_id": 42})
    assert "TOP (?)" in sql and "id > ?" in sql
    assert bound == [100, 42, 42]


def test_pagination_parameter_must_be_optional_and_used() -> None:
    base = {
        "id": "paged",
        "resource_id": "sales-db",
        "policy_id": "sales-read",
        "sql": "SELECT id FROM sales.Orders WHERE id > :after_id ORDER BY id",
        "parameters": [{"name": "after_id", "type": "integer", "required": False, "default": None}],
    }
    with pytest.raises(ValidationError, match="unused"):
        QueryTemplate.model_validate(
            {
                **base,
                "sql": "SELECT id FROM sales.Orders ORDER BY id",
                "pagination": {"key_column": "id", "parameter": "after_id"},
            }
        )
    with pytest.raises(ValidationError, match="optional"):
        QueryTemplate.model_validate(
            {
                **base,
                "parameters": [{"name": "after_id", "type": "integer", "required": True}],
                "pagination": {"key_column": "id", "parameter": "after_id"},
            }
        )


def test_template_policy_validation_checks_allowlist_resource_and_tables() -> None:
    template = _template()
    policy = SQLPolicyConfig(
        resource_id="sales-db",
        allowed_schemas=["sales"],
        allowed_tables=["sales.Orders"],
        allowed_templates=["monthly_sales"],
        allow_restricted_sql=False,
    )
    template.validate_sql(policy)
    wrong_policy = policy.model_copy(update={"resource_id": "other"})
    with pytest.raises(Exception):
        template.validate_sql(wrong_policy)
    disallowed = policy.model_copy(update={"allowed_templates": ["other"]})
    with pytest.raises(Exception):
        template.validate_sql(disallowed)
    unauthorized_table = policy.model_copy(update={"allowed_tables": ["sales.Other"]})
    with pytest.raises(Exception):
        template.validate_sql(unauthorized_table)


def test_latest_version_resolution() -> None:
    from comex_worker.security.templates import TemplateRegistry

    older = QueryTemplate.model_validate(
        {
            "id": "t1",
            "version": 1,
            "resource_id": "sales-db",
            "policy_id": "p1",
            "sql": "SELECT 1 AS x",
        }
    )
    newer = older.model_copy(update={"version": 2})
    registry = TemplateRegistry([older, newer])
    assert registry.resolve("t1").version == 2
    assert registry.resolve("t1", 1).version == 1
    with pytest.raises(Exception):
        registry.resolve("missing")


def test_wildcard_allowed_templates_semantics_binding_and_load(tmp_path: Path) -> None:
    from comex_worker.core.errors import ConfigError, SqlPolicyError
    from comex_worker.security.templates import TemplateRegistry, load_template_file
    from comex_worker.tasks.models import SqlQueryRequest
    from comex_worker.tasks.sql_engine import build_sql_plan

    template = _template(version=2)
    pinned = SQLPolicyConfig(
        resource_id="sales-db",
        allowed_schemas=["sales"],
        allowed_tables=["sales.Orders"],
        allowed_templates=["monthly_sales@2"],
    )
    assert pinned.template_allowed("monthly_sales", 2)
    assert not pinned.template_allowed("monthly_sales", 1)
    assert not pinned.template_allowed("other", 2)
    loose = SQLPolicyConfig(
        resource_id="sales-db",
        allowed_schemas=["sales"],
        allowed_tables=["sales.Orders"],
        allowed_templates=["monthly_sales"],
    )
    assert loose.template_allowed("monthly_sales", 1)
    assert loose.template_allowed("monthly_sales", 99)
    assert not loose.template_allowed("other", 1)
    wildcard = SQLPolicyConfig(
        resource_id="sales-db",
        allowed_schemas=["sales"],
        allowed_tables=["sales.Orders"],
        allowed_templates=["*"],
    )
    assert wildcard.template_allowed("anything", 7)
    template.validate_sql(wildcard)

    registry = TemplateRegistry([template])
    request = SqlQueryRequest(
        request_id="req-1",
        resource_id="sales-db",
        template_id="monthly_sales",
        parameters={"since": "2026-01-01T00:00:00Z"},
    )
    plan = build_sql_plan(request, policy=wildcard, policy_id="sales-read", templates=registry)
    assert plan.template is template
    other_resource = wildcard.model_copy(
        update={"resource_id": "other-db", "allowed_schemas": ["sales"]}
    )
    with pytest.raises(SqlPolicyError):
        build_sql_plan(request, policy=other_resource, policy_id="sales-read", templates=registry)
    with pytest.raises(SqlPolicyError):
        build_sql_plan(request, policy=wildcard, policy_id="other-policy", templates=registry)

    bad = QueryTemplate.model_validate(
        {
            "id": "monthly_sales",
            "version": 3,
            "resource_id": "sales-db",
            "policy_id": "sales-read",
            "sql": "SELECT id FROM sales.Secret",
        }
    )
    bad_path = tmp_path / "bad.yaml"
    bad_path.write_text(bad.model_dump_json(), encoding="utf-8")
    with pytest.raises(ConfigError, match="violates SQL policy"):
        load_template_file(bad_path, {"sales-read": wildcard})
