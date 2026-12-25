# ADR-0004 — Artifact storage, atomic finalization and data-egress governance

- **Status:** Accepted
- **Date:** 2026-12-25
- **Context:** Large corporate data must not be dumped into Conductor task
  output; corporate data may not be allowed outside the corporate network.
  Workers need bounded disk/memory, integrity proof and clean failure paths.
- **Decision:** Stream batches into a staging file with incremental row/byte
  limits and disk pre-checks; compute SHA-256 and size; build a typed manifest.
  - **Local**: staging under destination root `.staging`, fsync, chmod 0640
    (POSIX), atomic `os.replace`; path-escape protection; read allowed for
    transform/export.
  - **S3-compatible**: staging under state temp dir, boto3 `upload_file` with
    content type/metadata, staging deleted; requires endpoint HTTPS outside
    development and `allow_egress: true`; credentials via secret refs.
  - Destinations declare allowed resources/formats; transform/export authorize
    against source resource and target destination. TTL is bounded by
    destination default/max; expired artifacts and stale staging are cleaned.
  - Parquet/JSONL/CSV types: Decimal preserved (as string in JSON/CSV and
    decimal128 in Parquet), datetime/date/time ISO, binary base64 in text/raw in
    Parquet, nulls; duplicate/control column names are normalized.
- **Consequences:** Only local artifacts can be read by transform/export in
  this release; remote artifacts can be uploaded/exported and read by a
  downstream approved system. S3 retention/deletion relies on destination TTL
  and IAM policy. Governance approval (`allow_egress`, allowed resources) is a
  configuration/change-control responsibility, not a substitute for corporate
  data classification.
