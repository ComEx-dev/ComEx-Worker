# SQL policy examples

Runtime policies are configured in `sql_policies` in `comex-worker.yaml` (see
[`production.yaml`](../examples/production.yaml)).

`inline_max_bytes` defaults to 32768 and accepts at most 61440 bytes; serialized
inline task output is capped at 65536 bytes. Route larger results to
`comex.sql.extract` or an artifact destination; legacy 1 MiB values are
rejected at configuration load.

`mssql-readonly-grants.sql` is a DBA-facing reference for the database-level
read-only boundary. It is **not** executed by ComEx-Worker. Adapt object names,
principals and roles to the approved change process.
