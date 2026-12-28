from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from comex_worker.core.config import AppConfig
from comex_worker.core.errors import (
    ConfigError,
    ConflictError,
    NotFoundError,
    RequestValidationError,
    StorageError,
)
from comex_worker.core.redaction import GLOBAL_REDACTOR
from comex_worker.credentials.store import (
    CredentialStore,
    PreviousCredential,
    fingerprint_for,
)
from comex_worker.registration.client import RegistrationClient
from comex_worker.registration.enroll import (
    _safe_hostname,
    build_credential_record,
    detect_platform,
    resolve_worker_route,
    update_registration_worker_id,
)
from comex_worker.registration.models import EnrollmentSession
from comex_worker.supervisor.lock import InstanceLock

DEFAULT_OVERLAP_SECONDS = 300.0


def _iso_time(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).isoformat().replace("+00:00", "Z")


def rotate_worker(
    config: AppConfig,
    *,
    worker_id: str | None = None,
    timeout_seconds: float | None = None,
    client: RegistrationClient | None = None,
    store: CredentialStore | None = None,
    verify: Callable[[str, str], None] | None = None,
    clock: Callable[[], float] | None = None,
    overlap_seconds: float = DEFAULT_OVERLAP_SECONDS,
) -> dict[str, Any]:
    if timeout_seconds is not None and timeout_seconds <= 0:
        raise RequestValidationError("--timeout must be a positive number of seconds")
    if overlap_seconds < 30.0:
        raise RequestValidationError("rotation overlap must be at least 30 seconds")
    worker, route = resolve_worker_route(config, worker_id)
    credential_store = store or CredentialStore.default(config, worker_id=route)
    if credential_store.read_only:
        raise ConfigError(
            "The configured credential store is read-only and cannot be rotated in place; "
            "replace the credential file and restart the service, or configure a writable store"
        )
    lock = InstanceLock(config.host.state_dir / "registration.lock")
    if not lock.acquire():
        raise ConflictError(
            "Another register or unregister operation is already in progress for this state directory"
        )
    owned_client = client is None
    active_client = client or RegistrationClient(config)
    session: EnrollmentSession | None = None
    now = clock or time.time
    try:
        old = credential_store.read()
        if old is None:
            raise NotFoundError(
                "No installed credential was found to rotate; run 'comex-worker register' first"
            )
        GLOBAL_REDACTOR.register_secret(old.api_key)
        if worker is not None and len(config.workers) == 1:
            expected_worker_id = config.registration.worker_id
            if expected_worker_id is not None and old.worker_id != expected_worker_id:
                raise ConfigError("Credential worker_id does not match registration.worker_id")
        request_meta: dict[str, Any] = {
            "hostname": _safe_hostname(),
            "platform": detect_platform(),
        }
        rotation = active_client.rotate(
            old.api_key,
            worker_id=old.worker_id,
            hostname=request_meta["hostname"],
            platform=request_meta["platform"],
        )
        expected_version = old.credential_version + 1
        if rotation.credential_version_expected != expected_version:
            raise ConflictError(
                "Registration server returned an unexpected rotation credential version; "
                "the current credential record was kept"
            )
        session = EnrollmentSession(
            enrollment_id=rotation.enrollment_id,
            device_secret=rotation.device_secret,
            expires_at=active_client.monotonic() + rotation.expires_in,
            interval_seconds=float(rotation.interval),
            kind="rotation",
            credential_version_expected=rotation.credential_version_expected,
            worker_id=old.worker_id,
        )
        deadline = session.expires_at
        if timeout_seconds is not None:
            deadline = min(deadline, active_client.monotonic() + timeout_seconds)
        active_client.wait_for_ready(session, deadline=deadline)
        exchange = active_client.exchange_once(session)
        if exchange.worker_id != old.worker_id or exchange.credential_version != expected_version:
            raise ConflictError(
                "Registration server returned a rotation credential that does not match the "
                "current worker/expected version; the current credential record was kept"
            )
        if verify is None:
            active_client.verify_api_key(exchange.worker_id, exchange.api_key)
        else:
            verify(exchange.worker_id, exchange.api_key)
        rotated_epoch = now()
        previous = PreviousCredential(
            api_key=old.api_key,
            credential_version=old.credential_version,
            fingerprint=old.fingerprint,
            valid_until=_iso_time(rotated_epoch + overlap_seconds),
        )
        new_record = build_credential_record(
            exchange,
            previous=previous,
            rotated_at=_iso_time(rotated_epoch),
        )
        if new_record.fingerprint != fingerprint_for(exchange.api_key):
            raise ConflictError("Credential fingerprint validation failed; current record kept")
        try:
            credential_store.write(new_record)
        except StorageError as exc:
            raise StorageError(
                "Rotation exchange completed but the new credential could not be installed "
                "atomically; the existing credential record was kept. The server may have "
                "activated the new credential version; inspect Worker Management and revoke "
                "or re-enroll as needed"
            ) from exc
        config_updated = False
        warning: str | None = None
        if (
            worker is not None
            and len(config.workers) == 1
            and config.registration.worker_id != new_record.worker_id
        ):
            config_updated, warning = update_registration_worker_id(
                config, new_record.worker_id, store_path=credential_store.path
            )
        result: dict[str, Any] = {
            "rotated": True,
            "worker": route,
            "worker_id": new_record.worker_id,
            "credential_version": new_record.credential_version,
            "previous_credential_version": previous.credential_version,
            "fingerprint": new_record.fingerprint,
            "previous_fingerprint": previous.fingerprint,
            "consumer_name": new_record.consumer_name,
            "contract_version": new_record.contract_version,
            "rotated_at": new_record.rotated_at,
            "overlap_valid_until": previous.valid_until,
            "server_url": new_record.server_url,
            "store_type": credential_store.store_type,
            "store_path": str(credential_store.path),
            "config_updated": config_updated,
        }
        if warning:
            result["warning"] = warning
        return result
    finally:
        if session is not None:
            session.clear()
        if owned_client:
            active_client.close()
        lock.release()


__all__ = ["DEFAULT_OVERLAP_SECONDS", "rotate_worker"]
