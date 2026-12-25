# ADR-0002 — Fail-closed T-SQL policy with `sqlglot`

- **Status:** Accepted
- **Date:** 2026-12-25
- **Context:** Regex-only validation is bypassable; agents must not receive
  arbitrary SQL execution. Preferred production mode is registered templates.
  The runtime needs read-only SQL, typed parameters, table/view allowlists,
  procedure approval and optional restricted SELECT support.
- **Decision:** Parse every template/restricted SQL with `sqlglot` (read="tsql").
  Require one statement, SELECT/UNION/INTERSECT/EXCEPT root, reject all
  DML/DDL/commands/transactions/EXEC/INTO/CTEs/FOR/OPTION/parameters and
  non-allowlisted functions/tables. Table references must be schema-qualified
  and exactly match allowlists; cross-database/catalog/linked references and
  system schemas fail closed. Templates use a literal/comment/bracket-aware
  scanner for `:name` placeholders and bind values positionally via pyodbc;
  placeholders never interpolate text. Types/ranges/enums/lengths/defaults are
  validated by Pydantic-backed `ParameterSpec`. Stored procedures require exact
  allowlist + typed parameters and build only bracketed fixed SQL with `?`.
  Restricted SQL is disabled by default and has no parameters; comments are
  accepted as comments but never alter the AST. Database read-only grants and
  object permissions remain the final boundary.
- **Consequences:** CTEs, temp tables and functions outside the allowlist are
  rejected; users/agents should use templates. Procedure behavior depends on DBA
  grants and explicit approval. The parser version must be upgraded and its
  allow/deny tests expanded together. Templates must use `:name`, not `@var`.
