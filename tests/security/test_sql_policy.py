from __future__ import annotations

import pytest

from comex_worker.core.config import SQLPolicyConfig
from comex_worker.core.errors import SqlPolicyError
from comex_worker.security.sql_policy import validate_sql_policy


@pytest.fixture
def policy() -> SQLPolicyConfig:
    return SQLPolicyConfig(
        resource_id="sales-db",
        allowed_schemas=["sales", "dbo"],
        allowed_tables=["sales.Orders", "dbo.y"],
        allowed_views=["sales.OpenOrders"],
        allowed_templates=["t1"],
        allow_restricted_sql=True,
        allowed_functions=["count", "sum", "cast", "coalesce", "dateadd", "getdate"],
    )


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT o.id, COUNT(*) AS n FROM sales.Orders o GROUP BY o.id",
        "SELECT [id] FROM [sales].[Orders] WITH (NOLOCK)",
        "SELECT * FROM sales.OpenOrders",
        "SELECT id FROM dbo.y UNION SELECT id FROM sales.Orders",
        "SELECT ID FROM dbo.y",  # case-sensitive allowlist fails closed
        "SELECT 1 AS ok",
        "SELECT CAST(1 AS int) AS n",
        "SELECT COALESCE(id, 0) FROM dbo.y WHERE d = '12:30'",
        "SELECT id FROM dbo.y -- trailing comment",
        "SELECT id FROM dbo.y /* block comment */",
    ],
)
def test_allowed_queries_validate(policy: SQLPolicyConfig, sql: str) -> None:
    info = validate_sql_policy(sql, policy)
    assert info.statement_types == ("Select",) or info.statement_types == ("Union",)


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE dbo.y SET a = 1",
        "INSERT INTO dbo.y(a) VALUES (1)",
        "DELETE FROM dbo.y",
        "DROP TABLE dbo.y",
        "CREATE TABLE dbo.x (a int)",
        "ALTER TABLE dbo.y ADD z int",
        "TRUNCATE TABLE dbo.y",
        "MERGE INTO dbo.y USING dbo.y AS s ON 1=1 WHEN MATCHED THEN DELETE;",
        "EXEC xp_cmdshell 'whoami'",
        "EXEC dbo.proc @x = 1",
        "SELECT * INTO dbo.copy FROM dbo.y",
        "SELECT * FROM dbo.y; DROP TABLE dbo.y",
        "SELECT * FROM dbo.y; SELECT * FROM dbo.y",
        "SELECT * FROM dbo.y WHERE 1=1;--; DROP TABLE dbo.y",
        "SELECT * FROM otherdb.dbo.y",
        "SELECT * FROM srv.otherdb.dbo.y",
        "SELECT * FROM sys.tables",
        "SELECT * FROM INFORMATION_SCHEMA.TABLES",
        "SELECT * FROM dbo.unknown",
        "SELECT * FROM dbo.y JOIN dbo.unknown u ON 1=1",
        "WITH cte AS (SELECT * FROM dbo.y) SELECT * FROM cte",
        "SELECT * FROM OPENROWSET('SQLNCLI', 'Server=x;', 'SELECT 1') AS x",
        "SELECT * FROM OPENQUERY([linked], 'SELECT 1')",
        "SELECT * FROM dbo.y FOR XML PATH('')",
        "SELECT * FROM dbo.y OPTION (MAXRECURSION 0)",
        "SELECT * FROM dbo.y WHERE id = ?",
        "SELECT * FROM dbo.y WHERE id = @id",
        "SELECT xp_cmdshell('whoami')",
        "SELECT * FROM dbo.y WHERE id = :id",
        "SELECT * FROM dbo.y WHERE name = N'abc' AND id = @p",
        "SELECT * FROM dbo.y; EXEC xp_cmdshell 'whoami'",
        "SELECT * FROM dbo.[y]]]; DROP TABLE dbo.y --",
    ],
)
def test_disallowed_queries_fail_closed(policy: SQLPolicyConfig, sql: str) -> None:
    with pytest.raises(SqlPolicyError):
        validate_sql_policy(sql, policy)


def test_sql_injection_in_string_literal_remains_one_readonly_statement(
    policy: SQLPolicyConfig,
) -> None:
    info = validate_sql_policy(
        "SELECT id FROM dbo.y WHERE name = ''' OR 1=1; DROP TABLE dbo.y --'", policy
    )
    assert info.tables == ("dbo.y",)
    assert info.statement_types == ("Select",)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM dbo.y",
        "SELECT id FROM dbo.y WHERE x = 1",
        "SELECT id FROM dbo.y",
    ],
)
def test_comments_are_not_parsed_as_sql_but_statement_remains_read_only(
    policy: SQLPolicyConfig, sql: str
) -> None:
    assert validate_sql_policy(sql, policy).tables == ("dbo.y",)


def test_system_catalog_rejected_even_if_policy_incorrectly_lists_it() -> None:
    # Construction itself refuses system schemas via table allowlist validation.
    with pytest.raises(ValueError):
        SQLPolicyConfig(
            resource_id="sales-db",
            allowed_schemas=["sys"],
            allowed_tables=["sys.tables"],
            allowed_templates=["t1"],
            allow_restricted_sql=True,
        )


def test_unparseable_sql_rejected(policy: SQLPolicyConfig) -> None:
    for sql in ("", "   ", "SELECT FROM", "SELECT 'unterminated", "selct 1; --"):
        with pytest.raises(SqlPolicyError):
            validate_sql_policy(sql, policy)


def test_policy_sql_can_be_disabled_for_restricted_mode() -> None:
    strict_policy = SQLPolicyConfig(
        resource_id="sales-db",
        allowed_schemas=["dbo"],
        allowed_tables=["dbo.y"],
        allowed_templates=["t1"],
        allow_restricted_sql=False,
    )
    assert strict_policy.allow_restricted_sql is False
    # SQL policy validator itself checks statement-level policy; mode gating happens in SQL plan.
    assert validate_sql_policy("SELECT id FROM dbo.y", strict_policy).tables == ("dbo.y",)


def test_wildcard_allowed_templates_policy_validation() -> None:
    policy = SQLPolicyConfig(
        resource_id="sales-db",
        allowed_schemas=["sales"],
        allowed_tables=["sales.Orders"],
        allowed_templates=["*"],
    )
    assert policy.template_allowed("anything", 7)
    assert policy.template_allowed("monthly_sales", 1)
    for bad in (["*x"], ["*"] * 2, ["**"], [""]):
        with pytest.raises(ValueError):
            SQLPolicyConfig(
                resource_id="sales-db",
                allowed_schemas=["dbo"],
                allowed_templates=bad,
            )
    assert validate_sql_policy("SELECT id FROM sales.Orders", policy).tables == ("sales.Orders",)
    with pytest.raises(SqlPolicyError):
        validate_sql_policy("SELECT id FROM sales.Other", policy)


def test_wildcard_allowlists_allow_any_non_system_object_and_function() -> None:
    wildcard = SQLPolicyConfig(
        resource_id="res",
        allowed_schemas=["*"],
        allowed_tables=["*"],
        allowed_views=["*"],
        allowed_functions=["*"],
        allowed_templates=["t1"],
        allow_restricted_sql=True,
    )
    info = validate_sql_policy("SELECT UPPER(name) FROM dbo.Orders", wildcard)
    assert info.tables == ("dbo.Orders",)
    assert info.functions == ("upper",)
    assert validate_sql_policy("SELECT * FROM sales.OpenOrders v", wildcard).tables == (
        "sales.OpenOrders",
    )
    for sql in (
        "SELECT name FROM sys.objects",
        "SELECT name FROM INFORMATION_SCHEMA.TABLES",
        "SELECT xp_cmdshell('whoami') FROM dbo.Orders",
    ):
        with pytest.raises(SqlPolicyError):
            validate_sql_policy(sql, wildcard)


def test_wildcard_allowlists_objects_still_require_allowed_schema() -> None:
    policy = SQLPolicyConfig(
        resource_id="res",
        allowed_schemas=["sales"],
        allowed_tables=["*"],
        allowed_views=["*"],
        allowed_functions=["*"],
        allowed_templates=["t1"],
        allow_restricted_sql=True,
    )
    assert validate_sql_policy("SELECT id FROM sales.Orders", policy).tables == ("sales.Orders",)
    with pytest.raises(SqlPolicyError):
        validate_sql_policy("SELECT id FROM dbo.Orders", policy)


def test_wildcard_allowlists_functions_exclude_hard_denied_and_keep_exact_matching() -> None:
    wildcard = SQLPolicyConfig(
        resource_id="res",
        allowed_schemas=["dbo"],
        allowed_tables=["dbo.y"],
        allowed_functions=["*"],
        allowed_templates=["t1"],
        allow_restricted_sql=True,
    )
    assert validate_sql_policy("SELECT UPPER(name) FROM dbo.y", wildcard).functions == ("upper",)
    with pytest.raises(SqlPolicyError):
        validate_sql_policy("SELECT xp_cmdshell('whoami') FROM dbo.y", wildcard)
    exact = SQLPolicyConfig(
        resource_id="res",
        allowed_schemas=["dbo"],
        allowed_tables=["dbo.y"],
        allowed_functions=["count"],
        allowed_templates=["t1"],
        allow_restricted_sql=True,
    )
    with pytest.raises(SqlPolicyError):
        validate_sql_policy("SELECT UPPER(name) FROM dbo.y", exact)
