from conductor.client.worker.worker_task import worker_task

from comex_worker.plugin_api import PluginError, get_runtime


@worker_task(task_definition_name="comex.data.export", register_task_def=True)
async def export_artifact(
    request_id: str,
    artifact_id: str,
    destination_id: str,
    output_format: str = "",
    compression: str = "",
    expires_in_seconds: int = 0,
    limits: object = None,
) -> dict:
    runtime = get_runtime()
    if not request_id or not artifact_id or not destination_id:
        raise PluginError(
            "INVALID_INPUT", "request_id, artifact_id and destination_id are required"
        )
    source = await runtime.artifacts.get(artifact_id)
    resource_id = source.get("resource_id")
    if not isinstance(resource_id, str) or not resource_id:
        raise PluginError("ARTIFACT_SCOPE_MISSING", "Artifact has no authorized resource scope")
    source_format = str(source.get("format") or "")
    target_format = output_format or source_format
    if compression:
        target_compression = compression
    elif target_format == source_format:
        target_compression = str(source.get("compression") or "none")
    else:
        target_compression = "none"
    manifest = await runtime.artifacts.write(
        task_type="comex.data.export",
        idempotency_key=runtime.context.idempotency_key,
        destination_id=destination_id,
        format_name=target_format,
        compression=target_compression,
        batches=runtime.artifacts.read_batches(artifact_id),
        resource_id=resource_id,
        manifest_fields={
            "mode": "export",
            "request_id": request_id,
            "source_artifacts": [artifact_id],
            "operation": "export",
            "transform_operations": [],
        },
        ttl_seconds=expires_in_seconds or None,
        limits=limits if isinstance(limits, dict) else None,
    )
    return runtime.result.report(manifest)
