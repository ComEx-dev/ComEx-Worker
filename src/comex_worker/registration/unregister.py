from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from typing import Any

from comex_worker.core.config import AppConfig
from comex_worker.core.errors import (
    ConflictError,
    NotFoundError,
    RequestValidationError,
    WorkerRuntimeError,
)
from comex_worker.credentials.store import CredentialStore
from comex_worker.registration.client import RegistrationClient
from comex_worker.registration.enroll import (
    resolve_worker_route,
    update_registration_worker_id,
)
from comex_worker.supervisor.control import control_request, supervisor_health
from comex_worker.supervisor.lock import InstanceLock


def stop_runtime_if_running(config: AppConfig, *, timeout: float | None = None) -> bool:
    """Drain and stop the local supervisor before revoking its credential."""
    if not supervisor_health(config, timeout=0.5):
        return False
    control_request(config, "POST", "/shutdown", timeout=timeout)
    wait_seconds = (
        timeout if timeout is not None else config.supervisor.shutdown_timeout_seconds + 10.0
    )
    deadline = time.monotonic() + max(1.0, wait_seconds)
    lock = InstanceLock(config.host.state_dir / "supervisor.lock")
    while time.monotonic() < deadline:
        if not supervisor_health(config, timeout=0.2) and lock.acquire():
            lock.release()
            return True
        time.sleep(0.1)
    raise WorkerRuntimeError(
        "Supervisor did not stop and drain workers before the timeout; unregister was "
        "aborted and the local credential was kept"
    )


def unregister_worker(
    config: AppConfig,
    *,
    worker_id: str | None = None,
    reason: str | None = None,
    client: RegistrationClient | None = None,
    store: CredentialStore | None = None,
    stop_runtime: Callable[[AppConfig], bool] | None = None,
) -> dict[str, Any]:
    if reason is not None and len(reason) > 256:
        raise RequestValidationError("--reason must be at most 256 characters")
    worker, route = resolve_worker_route(config, worker_id)
    credential_store = store or CredentialStore.default(config, worker_id=route)
    lock = InstanceLock(config.host.state_dir / "registration.lock")
    if not lock.acquire():
        raise ConflictError(
            "Another register or unregister operation is already in progress for this state directory"
        )
    owned_client = client is None
    active_client = client or RegistrationClient(config)
    try:
        record = credential_store.read()
        if record is None:
            raise NotFoundError(
                f"No installed credential was found for worker {route!r} to unregister"
            )
        runtime_stopped = (
            (stop_runtime or stop_runtime_if_running)(config) if worker is not None else False
        )
        outcome = active_client.unregister(
            record.api_key,
            reason=reason,
            idempotency_key=str(uuid.uuid4()),
        )
        credential_store.wipe()
        if worker is not None and len(config.workers) == 1:
            config_updated, warning = update_registration_worker_id(
                config, None, store_path=credential_store.path
            )
        else:
            config_updated, warning = False, None
        response = outcome.response
        result: dict[str, Any] = {
            "unregistered": True,
            "worker": route,
            "already_unregistered": outcome.already_unregistered,
            "worker_id": response.worker_id if response is not None else record.worker_id,
            "operation_id": response.operation_id if response is not None else None,
            "state": response.state if response is not None else "already_unregistered",
            "local_credential_wiped": True,
            "runtime_stopped": runtime_stopped,
            "store_path": str(credential_store.path),
            "config_updated": config_updated,
        }
        if warning:
            result["warning"] = warning
        return result
    finally:
        if owned_client:
            active_client.close()
        lock.release()
