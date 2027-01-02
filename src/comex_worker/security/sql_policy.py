from __future__ import annotations

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

from comex_worker.core.config import SQLPolicyConfig
from comex_worker.core.constants import HARD_DENIED_FUNCTIONS, SYSTEM_SCHEMAS
from comex_worker.core.errors import SqlPolicyError

_ALLOWED_QUERY_ROOTS: tuple[type[exp.Expression], ...] = (
    exp.Select,
    exp.Union,
    exp.Intersect,
    exp.Except,
)

_FORBIDDEN_NODE_NAMES = (
    "Insert",
    "Update",
    "Delete",
    "Create",
    "Drop",
    "Alter",
    "Merge",
    "TruncateTable",
    "Command",
    "Transaction",
    "Commit",
    "Rollback",
    "Use",
    "Set",
    "Execute",
    "Grant",
    "Revoke",
    "Into",
    "LoadData",
    "Copy",
    "Pragma",
    "Describe",
    "Analyze",
    "Kill",
    "Show",
)
_FORBIDDEN_NODE_TYPES: tuple[type[exp.Expression], ...] = tuple(
    node_type
    for name in _FORBIDDEN_NODE_NAMES
    if (node_type := getattr(exp, name, None)) is not None
)


@dataclass(frozen=True, slots=True)
class ValidatedSQL:
    statement_types: tuple[str, ...]
    tables: tuple[str, ...]
    functions: tuple[str, ...]


def _function_name(func: exp.Func) -> str:
    if isinstance(func, exp.Anonymous):
        raw = func.this if isinstance(func.this, str) else func.name
    else:
        raw = func.sql_name() or type(func).__name__
    return raw.lower()


def validate_sql_policy(sql: str, policy: SQLPolicyConfig) -> ValidatedSQL:
    """Parse and validate a single read-only T-SQL statement.

    Fails closed on parse errors, multiple statements, non-query statements,
    table/view access outside the policy allowlist, cross-database/linked
    server references, variables/placeholders, CTEs, and functions outside the
    policy allowlist. Regexes are not used as the SQL security boundary.
    """
    if not sql or not sql.strip():
        raise SqlPolicyError("SQL statement is empty")
    try:
        statements = [stmt for stmt in sqlglot.parse(sql, read="tsql") if stmt is not None]
    except ParseError as exc:
        raise SqlPolicyError("SQL could not be parsed as a single T-SQL statement") from exc
    except Exception as exc:
        raise SqlPolicyError("SQL parsing failed closed") from exc
    if not statements:
        raise SqlPolicyError("SQL statement is empty")
    if len(statements) != 1:
        raise SqlPolicyError("Multiple SQL statements are not allowed")
    statement = statements[0]
    if not isinstance(statement, _ALLOWED_QUERY_ROOTS):
        raise SqlPolicyError("Only read-only SELECT statements are allowed")

    for node in statement.walk():
        if isinstance(node, _FORBIDDEN_NODE_TYPES):
            raise SqlPolicyError("Write, DDL, transaction and command SQL is not allowed")
        if isinstance(node, (exp.Parameter, exp.Placeholder)):
            raise SqlPolicyError("SQL variables and placeholders are not allowed in this mode")
        if isinstance(node, exp.With):
            raise SqlPolicyError(
                "Common table expressions are not supported by the restricted SQL policy"
            )
        if node.args.get("for_") or node.args.get("options"):
            raise SqlPolicyError("SQL FOR and OPTION clauses are not supported")
        if isinstance(node, exp.Anonymous) and node.name.lower() in HARD_DENIED_FUNCTIONS:
            raise SqlPolicyError("A disallowed SQL function was referenced")

    allowed_schemas = set(policy.allowed_schemas)
    allowed_objects = set(policy.allowed_tables) | set(policy.allowed_views)
    tables: list[str] = []
    for table in statement.find_all(exp.Table):
        catalog = table.catalog
        schema = table.db
        name = table.name
        if catalog:
            raise SqlPolicyError("Cross-database and linked-server references are not allowed")
        if not schema or not name:
            raise SqlPolicyError("Every table reference must be schema-qualified")
        full_name = f"{schema}.{name}"
        if schema in SYSTEM_SCHEMAS or schema.lower() in SYSTEM_SCHEMAS:
            raise SqlPolicyError("System catalog access is not allowed")
        schema_allowed = schema in allowed_schemas or "*" in allowed_schemas
        object_allowed = full_name in allowed_objects or "*" in allowed_objects
        if not schema_allowed or not object_allowed:
            raise SqlPolicyError("Table or view access is not authorized by the SQL policy")
        if full_name not in tables:
            tables.append(full_name)

    allowed_functions = set(policy.allowed_functions)
    functions: list[str] = []
    for func in statement.find_all(exp.Func):
        # sqlglot models operators (OR, AND, comparison, arithmetic) as Func
        # subclasses too; they are syntax, not function calls.
        if isinstance(func, (exp.Binary, exp.Unary, exp.Predicate, exp.Connector, exp.Case)):
            continue
        name = _function_name(func)
        if name in HARD_DENIED_FUNCTIONS or (
            name not in allowed_functions and "*" not in allowed_functions
        ):
            raise SqlPolicyError("A disallowed SQL function was referenced")
        if name not in functions:
            functions.append(name)

    return ValidatedSQL(
        statement_types=(type(statement).__name__,),
        tables=tuple(tables),
        functions=tuple(functions),
    )
