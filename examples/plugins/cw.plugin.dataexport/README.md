# CW.Plugin.DataExport

Reference plugin that ports the `comex.data.export` task type to the documented
plugin runtime API. It declares its task types in `plugin.json` and uses only
`conductor-python` and `comex_worker.plugin_api`.

## Install

```bash
comex-worker plugin install cw.plugin.dataexport
```

## Task input

`request_id`, `artifact_id`, `destination_id`, optional `correlation_id`,
`idempotency_key`, `requester`, `output_format`, `compression`,
`expires_in_seconds`, `limits`.

## Output

The `ArtifactManifest` JSON object produced through `runtime.artifacts.export`,
with `mode: "export"`, `operation: "export"`, `source_artifacts: [artifact_id]`
and empty `transform_operations`.
