from conductor.client.worker.worker_task import worker_task

from comex_worker.plugin_api import PluginError, get_runtime


@worker_task(task_definition_name="comex.data.export", register_task_def=True)
async def export_artifact(
    request_id: str,
    artifact_id: str,
    destination_id: str,
    correlation_id: str | None = None,
    idempotency_key: str | None = None,
    requester: str | None = None,
    output_format: str | None = None,
    compression: str | None = None,
    expires_in_seconds: int | None = None,
    limits: dict | None = None,
) -> dict:
    if not request_id or not artifact_id or not destination_id:
        raise PluginError(
            "INVALID_INPUT", "request_id, artifact_id and destination_id are required"
        )
    if limits is not None and not isinstance(limits, dict):
        raise PluginError("INVALID_INPUT", "limits must be an object")
    runtime = get_runtime()
    manifest = await runtime.artifacts.export(
        task_type="comex.data.export",
        idempotency_key=runtime.context.idempotency_key,
        request_id=request_id,
        artifact_id=artifact_id,
        destination_id=destination_id,
        output_format=output_format or None,
        compression=compression or None,
        expires_in_seconds=expires_in_seconds or None,
        limits=limits,
    )
    return runtime.result.report(manifest)
