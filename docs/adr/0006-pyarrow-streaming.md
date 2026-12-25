# ADR-0006 — PyArrow streaming for artifacts; Polars not required yet

- **Status:** Accepted
- **Date:** 2026-12-25
- **Context:** Preferred stack includes Polars and PyArrow. The runtime needs
  exact typing (Decimal/nulls/datetime/binary), bounded memory, deterministic
  Parquet schema, chunked CSV/JSONL writing and streaming transform with a
  small operation set.
- **Decision:** Use PyArrow for Parquet writing/reading and schema/type
  mapping; use stdlib json/csv/gzip for JSONL/CSV to control null/Decimal
  encodings and streaming byte caps. Transform operations are row-wise typed
  filters/projections/limits implemented in a streaming pipeline. Polars is not
  a runtime dependency; it can be added later for expression-heavy analytics
  without changing the connector/artifact contract.
- **Consequences:** No Polars lazy engine overhead/dependency for simple typed
  transforms; complex analytics joins/windows belong in SQL Server or a later
  Polars-backed transform extension. Parquet schema inference is explicit from
  SQL column metadata, avoiding inconsistent inferred decimal/null types.
