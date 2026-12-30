from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ValidationError

from comex_worker.core.config import AppConfig, WorkerConfig
from comex_worker.core.errors import (
    AuthorizationError,
    ConflictError,
    RequestValidationError,
)
from comex_worker.security.templates import TemplateRegistry
from comex_worker.tasks.models import (
    TASK_INPUT_MODELS,
    DataExportRequest,
    DataTransformRequest,
    SqlExtractRequest,
    SqlHealthcheckRequest,
    SqlProcedureRequest,
    SqlQueryRequest,
    WorkerHealthcheckRequest,
)
from comex_worker.tasks.sql_engine import (
    authorize_destination,
    build_procedure_plan,
    build_sql_plan,
    effective_limits,
    validate_artifact_options,
)


def _format_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors(include_url=False, include_input=False):
        location = ".".join(str(part) for part in error.get("loc", ()))
        message = error.get("msg", "invalid value")
        parts.append(f"{location}: {message}" if location else message)
    return "Invalid task input: " + "; ".join(parts)


def _pick_worker(
    config: AppConfig,
    task_type: str,
    *,
    resource_id: str | None = None,
    worker_id: str | None = None,
) -> WorkerConfig:
    if resource_id is not None:
        resource = config.resources.get(resource_id)
        if resource is None or not resource.enabled:
            raise AuthorizationError("Resource is not enabled")
    if worker_id is not None:
        worker = config.worker(worker_id)
        if task_type not in worker.task_types:
            raise AuthorizationError("Task type is not enabled on the selected worker")
        if resource_id is not None and resource_id not in worker.resources:
            raise AuthorizationError("Resource is not authorized for the selected worker")
        return worker
    for worker in config.workers:
        if task_type not in worker.task_types:
            continue
        if resource_id is not None and resource_id not in worker.resources:
            continue
        return worker
    raise AuthorizationError("No configured worker is authorized for this task request")


def _installed_plugin_owner(config: AppConfig, task_type: str) -> str | None:
    from comex_worker.plugins.install import load_installed_plugins, record_task_types

    owners = [
        plugin_id
        for plugin_id, record in load_installed_plugins(config.host.state_dir).items()
        if task_type in record_task_types(record, plugin_id)
    ]
    if len(owners) > 1:
        raise ConflictError(
            f"Task type {task_type!r} is declared by multiple installed plugins: "
            + ", ".join(sorted(owners))
        )
    return owners[0] if owners else None


def _pick_plugin_worker(config: AppConfig, task_type: str, worker_id: str | None) -> WorkerConfig:
    if worker_id is not None:
        worker = config.worker(worker_id)
        if task_type not in worker.task_types:
            raise AuthorizationError("Task type is not enabled on the selected worker")
        return worker
    for worker in config.workers:
        if task_type in worker.task_types:
            return worker
    raise AuthorizationError("Task type is not enabled on any configured worker")


def validate_task_input(
    config: AppConfig,
    templates: TemplateRegistry,
    task_type: str,
    data: Any,
    *,
    worker_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RequestValidationError("Task input must be a JSON object")
    plugin_id = _installed_plugin_owner(config, task_type)
    if plugin_id is not None:
        worker = _pick_plugin_worker(config, task_type, worker_id)
        return {
            "task_type": task_type,
            "worker_id": worker.id,
            "resource_id": None,
            "mode": "plugin",
            "plugin_id": plugin_id,
            "template_id": None,
            "normalized": data,
        }
    input_model = TASK_INPUT_MODELS.get(task_type)
    if input_model is None:
        raise RequestValidationError(f"No installed plugin provides task type {task_type!r}")
    try:
        parsed: BaseModel = input_model.model_validate(data)
    except ValidationError as exc:
        raise RequestValidationError(_format_error(exc)) from exc
    normalized = parsed.model_dump(mode="json")
    details: dict[str, Any] = {
        "task_type": task_type,
        "worker_id": worker_id,
        "resource_id": None,
        "mode": None,
        "template_id": None,
        "normalized": normalized,
    }
    if isinstance(parsed, (SqlQueryRequest, SqlExtractRequest)):
        worker = _pick_worker(
            config,
            task_type,
            resource_id=parsed.resource_id,
            worker_id=worker_id,
        )
        policy, policy_id = config.policy_for(worker.id, parsed.resource_id)
        plan = build_sql_plan(parsed, policy=policy, policy_id=policy_id, templates=templates)
        inline = isinstance(parsed, SqlQueryRequest)
        effective_limits(plan, parsed.limits, config, inline=inline)
        if isinstance(parsed, SqlExtractRequest):
            validate_artifact_options(parsed.output_format, parsed.compression)
            authorize_destination(
                config,
                destination_id=parsed.destination_id,
                resource_id=parsed.resource_id,
                format_name=parsed.output_format,
            )
        details.update(
            {
                "worker_id": worker.id,
                "resource_id": parsed.resource_id,
                "mode": plan.mode,
                "template_id": plan.template.id if plan.template else None,
                "policy_id": policy_id,
            }
        )
    elif isinstance(parsed, SqlProcedureRequest):
        worker = _pick_worker(
            config,
            task_type,
            resource_id=parsed.resource_id,
            worker_id=worker_id,
        )
        policy, policy_id = config.policy_for(worker.id, parsed.resource_id)
        plan = build_procedure_plan(parsed, policy=policy, policy_id=policy_id)
        if parsed.destination_id is not None:
            validate_artifact_options(parsed.output_format, parsed.compression)
            authorize_destination(
                config,
                destination_id=parsed.destination_id,
                resource_id=parsed.resource_id,
                format_name=parsed.output_format,
            )
        details.update(
            {
                "worker_id": worker.id,
                "resource_id": parsed.resource_id,
                "mode": "procedure",
                "procedure": plan.procedure_name,
                "policy_id": policy_id,
            }
        )
    elif isinstance(parsed, SqlHealthcheckRequest):
        worker = _pick_worker(
            config,
            task_type,
            resource_id=parsed.resource_id,
            worker_id=worker_id,
        )
        policy, policy_id = config.policy_for(worker.id, parsed.resource_id)
        details.update(
            {
                "worker_id": worker.id,
                "resource_id": parsed.resource_id,
                "policy_id": policy_id,
                "mode": "healthcheck",
            }
        )
    elif isinstance(parsed, WorkerHealthcheckRequest):
        worker = _pick_worker(config, task_type, worker_id=worker_id)
        details.update({"worker_id": worker.id, "mode": "healthcheck"})
    elif isinstance(parsed, (DataTransformRequest, DataExportRequest)):
        worker = _pick_worker(config, task_type, worker_id=worker_id)
        destination_id = parsed.destination_id
        if destination_id is not None:
            # Resource scope comes from the stored artifact at runtime.
            config.destination(destination_id)
        details.update({"worker_id": worker.id, "mode": task_type})
    else:  # pragma: no cover - all task types are handled above
        raise RequestValidationError("Unsupported task type")
    return details
