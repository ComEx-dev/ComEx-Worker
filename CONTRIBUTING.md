# Contributing

## Workflow

1. Branch from `main`. Keep changes small and reviewable.
2. Update or add tests before relying on a behavior. Security and SQL-policy
   changes require regression tests in `tests/security/`.
3. Run the local gates:
   ```bash
   uv sync --frozen --extra dev
   uv run ruff check src tests scripts examples
   uv run ruff format --check src tests scripts examples
   uv run mypy
   uv run python scripts/generate_schemas.py --check
   uv run python scripts/validate_conductor_metadata.py
   uv run pytest -q --timeout=120
   ```
4. If task contracts or configuration change, regenerate schemas:
   `uv run python scripts/generate_schemas.py`. If Conductor metadata changes,
   update [conductor/](conductor/) and run the metadata validator.
5. Update [CHANGELOG.md](CHANGELOG.md) and relevant docs/ADRs. Architecture
   decisions get an ADR under `docs/adr/`.
6. Commit logically grouped changes and open a PR. Do not commit secrets,
   corporate data, certificate private keys or real connection strings.

## Rules

- Follow the security boundaries in [SECURITY.md](SECURITY.md) and the
  conventions in [AGENTS.md](AGENTS.md).
- Use the synthetic connector only in `development` environments; never add it
  to a production config.
- New dependencies require a documented reason, pinned lockfile update and
  license/security review.
- Never weaken a test, broad-except a security control, disable TLS
  verification, log raw task payloads, or add unsalted secret defaults.
- Prefer small, streaming, bounded implementations over in-memory bulk copies.
- Keep CLI JSON output backward compatible; add fields rather than renaming.

## Local tests

`uv run pytest -q` runs unit, security, integration, performance (100k
synthetic Parquet) and local e2e tests. Windows CI excludes the POSIX
subprocess/signal e2e and performance marker. Tests must not contact corporate
production systems; use fakes/mocks under `tests/fakes.py` and local ephemeral
listeners only.
