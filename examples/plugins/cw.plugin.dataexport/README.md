# CW.Plugin.DataExport

Reference plugin that ports the `comex.data.export` task type to the documented
plugin runtime API. It declares its task types in `plugin.json` and uses only
`conductor-python` and `comex_worker.plugin_api`.

## Install

```bash
comex-worker plugin install cw.plugin.dataexport
```

## Task input

`request_id`, `artifact_id`, `destination_id`, optional `output_format`,
`compression`, `expires_in_seconds`, `idempotency_key`, `correlation_id`, `limits`.

## Output

An `ArtifactManifest` JSON object produced through `runtime.artifacts.write`.
