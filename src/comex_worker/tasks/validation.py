from __future__ import annotations

from typing import Any

from comex_worker.core.config import AppConfig, WorkerConfig
from comex_worker.core.errors import (
    AuthorizationError,
    ConflictError,
    RequestValidationError,
)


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
    task_type: str,
    data: Any,
    *,
    worker_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise RequestValidationError("Task input must be a JSON object")
    plugin_id = _installed_plugin_owner(config, task_type)
    if plugin_id is None:
        raise RequestValidationError(f"No installed plugin provides task type {task_type!r}")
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
