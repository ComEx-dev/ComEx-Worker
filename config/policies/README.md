# SQL policy examples

Runtime policies are configured in `sql_policies` in `comex-worker.yaml` (see
[`production.yaml`](../examples/production.yaml)).

`mssql-readonly-grants.sql` is a DBA-facing reference for the database-level
read-only boundary. It is **not** executed by ComEx-Worker. Adapt object names,
principals and roles to the approved change process.
