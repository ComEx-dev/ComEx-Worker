# ADR-0007 — Authorization boundaries for tasks and agents

- **Status:** Accepted
- **Date:** 2026-12-25
- **Context:** Agents and upstream applications submit structured requests;
  workers execute corporate queries. Payloads may contain a `requester` label or
  natural-language context, but these are untrusted.
- **Decision:**
  - Conductor gateway Basic auth authorizes the channel/task type at the edge.
  - Worker config binds each resource to a single SQL policy; task input
    `resource_id`, `template_id`, `destination_id` are authorized against that
    binding/template policy/destination policy. `requester` is audit metadata
    only.
  - Large data egress requires explicit destination `allowed_resources`/
    `allowed_formats` and, for remote storage, `allow_egress: true`.
  - No LLM runs inside the worker; all requests are schema-validated Pydantic
    models and SQL is independently policy-validated. Database grants remain
    final for SQL objects/procedures.
  - Sensitive configuration uses secret references; logs/results redact or
    omit secrets/raw SQL/rows (inline bounded rows are intentional task output).
- **Consequences:** A misconfigured broad policy or DB grant is not rescued by
  the worker; policy/config review and DBA grants are security-critical.
  Multiple workers on a host share the Conductor gateway identity; local
  worker IDs are separate.
