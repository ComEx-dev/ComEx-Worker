from __future__ import annotations

import uuid
from typing import Any

from comex_worker.core.config import AppConfig
from comex_worker.core.errors import ConflictError, NotFoundError, RequestValidationError
from comex_worker.credentials.store import CredentialStore
from comex_worker.registration.client import RegistrationClient
from comex_worker.registration.enroll import update_registration_worker_id
from comex_worker.supervisor.lock import InstanceLock


def unregister_worker(
    config: AppConfig,
    *,
    reason: str | None = None,
    client: RegistrationClient | None = None,
    store: CredentialStore | None = None,
) -> dict[str, Any]:
    if reason is not None and len(reason) > 256:
        raise RequestValidationError("--reason must be at most 256 characters")
    credential_store = store or CredentialStore.default(config)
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
            raise NotFoundError("No installed credential was found to unregister")
        outcome = active_client.unregister(
            record.api_key,
            reason=reason,
            idempotency_key=str(uuid.uuid4()),
        )
        credential_store.wipe()
        config_updated, warning = update_registration_worker_id(
            config, None, store_path=credential_store.path
        )
        response = outcome.response
        result: dict[str, Any] = {
            "unregistered": True,
            "already_unregistered": outcome.already_unregistered,
            "worker_id": response.worker_id if response is not None else record.worker_id,
            "operation_id": response.operation_id if response is not None else None,
            "state": response.state if response is not None else "already_unregistered",
            "local_credential_wiped": True,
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
