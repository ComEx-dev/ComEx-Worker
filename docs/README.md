# ComEx-Worker Documentation

This directory is the entry point for ComEx-Worker architecture, contracts,
decisions, security, validation and operations documentation.

ComEx-Worker is the execution-side consumer of the platform architecture and
contracts owned by the sibling `ComEx-Conductor` repository (platform docs
C-00..C-18, contracts, platform ADRs, platform validation). Worker docs hold
the consumer-side views and record the shared decisions sourced from
`ComEx-Conductor`; where platform contract text and worker docs differ, the
platform contract is authoritative and the worker doc must be reconciled.
Cross-repository references are written as path references such as
`ComEx-Conductor/docs/contracts/README.md` rather than relative links that
break on GitHub.

## Documentation map

| Area | Document | Status |
|---|---|---|
| Master architecture (W-00) | [architecture/architecture.md](architecture/architecture.md) | Current; authoritative for implemented runtime |
| W-01 CLI | [architecture/01-cli-design.md](architecture/01-cli-design.md) | Target design + current mapping |
| W-02 Registration client | [architecture/02-registration-client.md](architecture/02-registration-client.md) | Target design |
| W-03 Credential storage | [architecture/03-credential-storage.md](architecture/03-credential-storage.md) | Target design |
| W-04 HTTP transport | [architecture/04-http-transport.md](architecture/04-http-transport.md) | Current + target changes |
| W-05 Worker runtime | [architecture/05-worker-runtime.md](architecture/05-worker-runtime.md) | Current + target changes |
| W-06 Task execution | [architecture/06-task-execution.md](architecture/06-task-execution.md) | Current + target changes |
| W-07 Concurrency and resource control | [architecture/07-concurrency-resource-control.md](architecture/07-concurrency-resource-control.md) | Current + target changes |
| W-08 SQL Server integration | [architecture/08-sql-server-integration.md](architecture/08-sql-server-integration.md) | Current + target changes |
| W-09 Large data processing | [architecture/09-large-data-processing.md](architecture/09-large-data-processing.md) | Current + target changes |
| W-10 Multi-instance management | [architecture/10-multi-instance-management.md](architecture/10-multi-instance-management.md) | Current + target changes |
| W-11 Windows service | [architecture/11-windows-service.md](architecture/11-windows-service.md) | Current + target changes |
| W-12 Linux systemd | [architecture/12-linux-systemd.md](architecture/12-linux-systemd.md) | Current + target changes |
| W-13 Docker runtime | [architecture/13-docker-runtime.md](architecture/13-docker-runtime.md) | Current + target changes |
| W-14 Zscaler compatibility | [architecture/14-zscaler-compatibility.md](architecture/14-zscaler-compatibility.md) | Current + target changes |
| W-15 Logging and telemetry | [architecture/15-logging-telemetry.md](architecture/15-logging-telemetry.md) | Current + target changes |
| W-16 Error recovery | [architecture/16-error-recovery.md](architecture/16-error-recovery.md) | Current + target changes |

All 16 component documents W-01 through W-16 exist and are indexed above. The
master architecture and existing operations/security docs remain authoritative
for implemented behaviour; component docs distinguish current code from the
target with evidence markers.

## Numbering and the W-00 adaptation

- ComEx-Conductor component docs use `00`-`18` for platform components
  (`C-00`-`C-18`) under the new `ComEx-Conductor` repository.
- Worker release supporting contract 1.0.0 is `0.2.0`; see
  [contracts/consumer-compatibility.md](contracts/consumer-compatibility.md).
- ComEx-Worker component docs use `W-01`-`W-16` for worker-side concerns. The
  existing [architecture/architecture.md](architecture/architecture.md) is the
  master worker architecture and is intentionally treated as **W-00**; the
  section adaptation is deliberate, it is not duplicated into a new
  `00-worker-architecture.md`, and it keeps its filename with a pointer
  section linking W-01 to W-16.
- Numbering `01`-`16` was requested for the worker component set; the master
  document is referenced as W-00 so both repositories can be read side by side
  without renumbering the existing master architecture.

## Contracts

- [contracts/README.md](contracts/README.md) - consumer-side contract index,
  pinned contract version and endpoint mapping.
- [contracts/consumer-compatibility.md](contracts/consumer-compatibility.md) -
  current-to-target compatibility, breaking changes, migration plan and CI
  validation.
- Authoritative platform contracts live in the sibling `ComEx-Conductor`
  repository under `docs/contracts/` (OpenAPI `1.0.0` for management,
  enrollment, heartbeat and the worker runtime adapter). This repository does
  not duplicate the OpenAPI schemas; `docs/contracts/` here is the
  consumer-side index and compatibility/migration view only. Contract 1.0.0
  is the pinned baseline.

## Decisions

- [decisions/ADR-INDEX.md](decisions/ADR-INDEX.md) - worker ADR index and
  mapping to ComEx-Conductor ADRs.
- Existing accepted worker ADRs: [adr/0001-conductor-rest-transport.md](adr/0001-conductor-rest-transport.md),
  [adr/0002-sql-policy-and-parsing.md](adr/0002-sql-policy-and-parsing.md),
  [adr/0003-local-registry-idempotency-outbox.md](adr/0003-local-registry-idempotency-outbox.md),
  [adr/0004-artifact-storage-and-governance.md](adr/0004-artifact-storage-and-governance.md),
  [adr/0005-supervision-and-services.md](adr/0005-supervision-and-services.md),
  [adr/0006-pyarrow-streaming.md](adr/0006-pyarrow-streaming.md),
  [adr/0007-authorization-and-trust.md](adr/0007-authorization-and-trust.md).
- Proposed worker ADRs: [adr/0008-worker-registration-api-key-heartbeat.md](adr/0008-worker-registration-api-key-heartbeat.md),
  [adr/0009-worker-credential-storage-and-rotation.md](adr/0009-worker-credential-storage-and-rotation.md).

## Validation

- [validation/security-validation.md](validation/security-validation.md) -
  worker-side security evidence and pending validations.
- [validation/integration-validation.md](validation/integration-validation.md) -
  Conductor, gateway and host integration evidence.
- [validation/compatibility-validation.md](validation/compatibility-validation.md) -
  v3 compatibility, breaking changes and version support.
- Existing platform acceptance record: [architecture/acceptance-matrix.md](architecture/acceptance-matrix.md).
- Platform-side validation (reference only):
  `ComEx-Conductor/docs/validation/` -
  `ComEx-Conductor/docs/validation/security-validation.md`,
  `ComEx-Conductor/docs/validation/integration-validation.md`,
  `ComEx-Conductor/docs/validation/compatibility-validation.md`.

## Security, operations and development

- [security/threat-model.md](security/threat-model.md) - threats, controls and
  residual risks (current runtime plus target identity credential unit;
  target additions tracked in W-02, W-03, W-04).
- [operations/runbook.md](operations/runbook.md) - install, verify, operate,
  troubleshoot Windows/Linux/Docker workers.
- [operations/corporate-dependencies.md](operations/corporate-dependencies.md) -
  environment-dependent validations and owners.
- [operations/benchmarks.md](operations/benchmarks.md) and
  [operations/benchmark-results-latest.json](operations/benchmark-results-latest.json) -
  synthetic benchmark evidence.
- [development/DEVELOPMENT.md](development/DEVELOPMENT.md) - local development.
- Root [README.md](../README.md), [SECURITY.md](../SECURITY.md),
  [CONTRIBUTING.md](../CONTRIBUTING.md), [AGENTS.md](../AGENTS.md) -
  project overview, security reporting, contribution rules and agent
  instructions.

## Evidence markers

Component documents use:

- `[V]` verified fact with a named source (existing code, existing doc, pinned
  contract or inspected Conductor version);
- `[A]` assumption;
- `[P]` proposed target design (not implemented);
- `[O]` open / needs validation.

Existing code and existing docs are described as implemented only where the
source supports it. Anything that depends on the target APISIX gateway, Worker
Management service, enrollment or API-key credentials is `[P]`/`[O]` until the
platform side and tests exist.

## Cross-repository references

The worker repo expects a sibling checkout:

```text
ComEx/
  ComEx-Worker/       (this repo)
  ComEx-Conductor/    (platform, contracts, ADRs, validation)
  comex-infrastructure/ (host infrastructure, current Conductor deployment)
```

Cross-repo references use plain paths such as `ComEx-Conductor/docs/...` and
`comex-infrastructure/docs/...` that correspond to the sibling checkout
layout; they intentionally avoid relative Markdown links that would break on
GitHub. Use the relevant repository view for those documents.
