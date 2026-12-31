from __future__ import annotations

import hashlib
import os
import platform as platform_module
import re
import socket
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import yaml
from pydantic import ValidationError

from comex_worker import __version__
from comex_worker.core.config import AppConfig, WorkerConfig, load_config
from comex_worker.core.constants import BOOTSTRAP_ENROLLMENT_TASK_TYPES
from comex_worker.core.errors import (
    AuthorizationError,
    ComexError,
    ConfigError,
    ConflictError,
    NetworkError,
    RequestValidationError,
    StorageError,
)
from comex_worker.credentials.store import (
    CredentialRecord,
    CredentialStore,
    PreviousCredential,
    fingerprint_for,
)
from comex_worker.registration.client import (
    InvalidExchangeResponseError,
    RegistrationClient,
    VerificationTaskTypeNotAllowed,
)
from comex_worker.registration.models import (
    EnrollmentRequest,
    EnrollmentSession,
    ExchangeResponse,
    Platform,
)
from comex_worker.registration.pending import (
    MAX_EXCHANGE_ATTEMPTS,
    PendingRegistration,
    PendingStore,
)
from comex_worker.security.credentials import validate_worker_slot
from comex_worker.supervisor.lock import InstanceLock

_NAME_CLEAN_RE = re.compile(r"[^A-Za-z0-9._ -]")
_NAME_VALID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]*$")
_HOSTNAME_CLEAN_RE = re.compile(r"[^A-Za-z0-9._-]")
_WORKER_ROUTE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")


def worker_credential_route_id(worker: WorkerConfig | None, name: str | None) -> str:
    if worker is not None and name is None:
        return worker.id
    if name is None:
        name = "worker"
    if _WORKER_ROUTE_RE.fullmatch(name):
        return name
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:19] or "worker"
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
    return f"{slug}-{digest}"


def detect_platform() -> Platform:
    if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists():
        return "docker"
    system = platform_module.system().lower()
    if system == "windows":
        return "windows"
    if system == "darwin":
        return "darwin"
    return "linux"


def _safe_worker_name(
    config: AppConfig,
    hostname: str,
    worker: WorkerConfig | None = None,
    name: str | None = None,
) -> str:
    if name is not None:
        raw = name
    elif worker is not None:
        raw = worker.name or worker.id
    else:
        raw = config.host.name or f"comex-worker-{hostname}"
    cleaned = _NAME_CLEAN_RE.sub("-", raw).strip()[:128]
    if not cleaned or not _NAME_VALID_RE.fullmatch(cleaned):
        return "comex-worker"
    return cleaned


def _safe_hostname() -> str:
    raw = socket.gethostname() or "localhost"
    cleaned = _HOSTNAME_CLEAN_RE.sub("-", raw).strip("._-")[:255]
    return cleaned or "localhost"


def resolve_worker(config: AppConfig, worker_id: str | None) -> WorkerConfig | None:
    if worker_id is None:
        if len(config.workers) == 1:
            return config.workers[0]
        if not config.workers:
            return None
        raise RequestValidationError(
            "Configuration defines multiple workers; select one with --worker WORKER_ID"
        )
    for worker in config.workers:
        if worker.id == worker_id:
            return worker
    raise RequestValidationError(f"Unknown worker {worker_id!r}")


def resolve_worker_route(
    config: AppConfig, worker_id: str | None
) -> tuple[WorkerConfig | None, str]:
    if worker_id is None:
        worker = resolve_worker(config, None)
        if worker is None:
            raise RequestValidationError(
                "No workers are configured; run 'comex-worker register' first"
            )
        return worker, worker.id
    for worker in config.workers:
        if worker.id == worker_id:
            return worker, worker.id
    try:
        route = validate_worker_slot(worker_id)
    except ConfigError:
        raise RequestValidationError(f"Unknown worker {worker_id!r}") from None
    return None, route


def build_enrollment_request(
    config: AppConfig, *, worker: WorkerConfig | None = None, name: str | None = None
) -> EnrollmentRequest:
    hostname = _safe_hostname()
    if worker is not None:
        task_types = sorted(set(worker.task_types))
    elif config.workers:
        task_types = sorted({task for item in config.workers for task in item.task_types})
    else:
        task_types = sorted(BOOTSTRAP_ENROLLMENT_TASK_TYPES)
    if not task_types:
        raise RequestValidationError(
            "No task types configured for enrollment; set workers[].task_types or install a plugin "
            "that provides the task type"
        )
    resolved_name = _safe_worker_name(config, hostname, worker, name)
    if (
        name is None
        and worker is not None
        and len(config.workers) > 1
        and resolved_name != worker.id
    ):
        suffix = f"-{worker.id}"
        resolved_name = resolved_name[: 128 - len(suffix)].rstrip() + suffix
        if not _NAME_VALID_RE.fullmatch(resolved_name):
            resolved_name = "comex-worker"
    try:
        return EnrollmentRequest(
            name=resolved_name,
            hostname=hostname,
            platform=detect_platform(),
            worker_version=__version__,
            requested_task_types=task_types,
        )
    except ValidationError as exc:
        raise RequestValidationError(
            "Local configuration cannot produce a valid enrollment request"
        ) from exc


def build_credential_record(
    exchange: ExchangeResponse,
    *,
    previous: PreviousCredential | None = None,
    rotated_at: str | None = None,
) -> CredentialRecord:
    installed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    return CredentialRecord(
        worker_id=exchange.worker_id,
        server_url=exchange.server_url,
        heartbeat_url=exchange.heartbeat_url,
        registration_url=exchange.registration_url,
        consumer_name=f"worker-{exchange.worker_id}-v{exchange.credential_version}",
        credential_version=exchange.credential_version,
        api_key=exchange.api_key,
        fingerprint=fingerprint_for(exchange.api_key),
        contract_version=exchange.contract_version,
        installed_at=installed_at,
        rotated_at=rotated_at,
        previous=previous,
    )


def _replace_config_file(path: Path, raw: dict[str, Any]) -> None:
    mode = path.stat().st_mode & 0o777
    fd, temp_name = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    temporary = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            yaml.safe_dump(raw, handle, sort_keys=False)
        load_config(temporary)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def update_registration_worker_id(
    config: AppConfig,
    worker_id: str | None,
    *,
    store_path: Path,
) -> tuple[bool, str | None]:
    path = config.source_path
    if path is None:
        return (
            False,
            "Configuration path is unavailable; credential was installed but not referenced",
        )
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return (
                False,
                "Configuration root must be a mapping; credential was installed but not referenced",
            )
        registration = raw.get("registration")
        if registration is None:
            registration = {}
            raw["registration"] = registration
        if not isinstance(registration, dict):
            return (
                False,
                "registration section must be a mapping; credential was installed but not referenced",
            )
        if worker_id is None:
            registration.pop("worker_id", None)
            if not registration:
                raw.pop("registration", None)
        else:
            registration["worker_id"] = worker_id
        _replace_config_file(path, raw)
        return True, None
    except Exception:
        return (
            False,
            f"Credential is installed at {store_path} but the configuration file could not be updated; "
            "fix the configuration path/permissions and set registration.worker_id manually if needed",
        )


def update_enrolled_worker_config(
    config: AppConfig,
    *,
    worker: WorkerConfig | None,
    route_worker_id: str,
    worker_name: str,
    server_worker_id: str,
    store_path: Path,
) -> tuple[bool, str | None]:
    path = config.source_path
    if path is None:
        return (
            False,
            "Configuration path is unavailable; credential was installed but not referenced",
        )
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return (
                False,
                "Configuration root must be a mapping; credential was installed but not referenced",
            )
        workers = raw.get("workers")
        if workers is None and worker is None:
            workers = []
        if not isinstance(workers, list):
            return (
                False,
                "workers must be a list; credential was installed but not referenced",
            )
        existing = next(
            (
                item
                for item in workers
                if isinstance(item, dict) and item.get("id") == route_worker_id
            ),
            None,
        )
        if worker is None:
            entry = WorkerConfig.model_validate(
                {
                    "id": route_worker_id,
                    "name": worker_name,
                    "task_types": [],
                    "resources": [],
                    "policies": {},
                }
            ).model_dump(exclude_none=True)
            if existing is not None:
                existing.update(entry)
            else:
                workers.append(entry)
        elif existing is not None:
            existing["name"] = worker_name
        else:
            if not any(isinstance(item, dict) and item.get("id") == worker.id for item in workers):
                return (
                    False,
                    f"Configured worker {worker.id!r} was not found in configuration; "
                    "credential was installed but not referenced",
                )
            entry = worker.model_dump(exclude_none=True)
            entry.update({"id": route_worker_id, "name": worker_name})
            workers.append(entry)
        raw["workers"] = workers
        if len(workers) == 1:
            registration = raw.get("registration")
            if registration is None:
                registration = {}
                raw["registration"] = registration
            if not isinstance(registration, dict):
                return (
                    False,
                    "registration section must be a mapping; credential was installed but not referenced",
                )
            registration["worker_id"] = server_worker_id
        _replace_config_file(path, raw)
        return True, None
    except Exception:
        return (
            False,
            f"Credential is installed at {store_path} but the configuration file could not be updated; "
            "fix the configuration path/permissions/capacity and add the worker entry manually",
        )


def _default_display(session: EnrollmentSession) -> None:
    print(f"Open this URL to approve the worker: {session.verification_uri}", flush=True)
    print(f"User code: {session.user_code}", flush=True)


def _open_browser(url: str) -> bool:
    try:
        import webbrowser

        return bool(webbrowser.open(url))
    except Exception:
        return False


def verification_uri_with_name(uri: str, name: str | None) -> str:
    if not name:
        return uri
    parts = urlsplit(uri)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["name"] = name
    return urlunsplit(parts._replace(query=urlencode(query)))


def enroll_worker(
    config: AppConfig,
    *,
    worker_id: str | None = None,
    name: str | None = None,
    headless: bool = False,
    timeout_seconds: float | None = None,
    client: RegistrationClient | None = None,
    store: CredentialStore | None = None,
    display: Callable[[EnrollmentSession], None] | None = None,
    opener: Callable[[str], bool] | None = None,
    retry_exchange: bool = False,
) -> dict[str, Any]:
    if timeout_seconds is not None and timeout_seconds <= 0:
        raise RequestValidationError("--timeout must be a positive number of seconds")
    lock = InstanceLock(config.host.state_dir / "registration.lock")
    if not lock.acquire():
        raise ConflictError(
            "Another register or unregister operation is already in progress for this state directory"
        )
    owned_client = client is None
    active_client = client or RegistrationClient(config)
    session: EnrollmentSession | None = None
    try:
        if retry_exchange:
            pending_store = PendingStore.default(config)
            pending = pending_store.read()
            if pending is None:
                raise ConflictError(
                    "No pending worker registration to retry; run 'comex-worker register' first"
                )
            if pending.exchange_attempts >= MAX_EXCHANGE_ATTEMPTS:
                raise ConflictError(
                    "Pending registration reached its exchange attempt limit; no credential was "
                    "installed. Preserved diagnostics: "
                    f"diagnostic_ref={pending.diagnostic_ref or 'none'}. "
                    "Run 'comex-worker register' for a new enrollment"
                )
            if not pending.device_secret:
                raise ConflictError(
                    "Pending registration cannot be retried because its enrollment secret was "
                    "cleared; run 'comex-worker register' for a new enrollment"
                )
            worker = resolve_worker(config, pending.worker_config_id)
            route_worker_id = pending.route_worker_id
            credential_store = store or CredentialStore.default(config, worker_id=route_worker_id)
            if credential_store.read() is not None:
                pending_store.delete()
                raise ConflictError(
                    f"A credential is already installed for worker {route_worker_id!r}; "
                    "no retry is needed"
                )
            session = _session_from_pending(pending, active_client)
            deadline = session.expires_at
            if timeout_seconds is not None:
                deadline = min(deadline, active_client.monotonic() + timeout_seconds)
            (display or _default_display)(session)
            pending.state = "validating"
            pending_store.write(pending)
            try:
                active_client.wait_for_ready(session, deadline=deadline)
            except ComexError as exc:
                _record_failure(pending_store, pending, exc)
                raise
            return _exchange_and_install(
                config,
                active_client,
                session,
                pending,
                pending_store,
                credential_store,
                worker=worker,
                route_worker_id=route_worker_id,
                worker_name=pending.worker_name,
                requested_task_types=pending.requested_task_types,
            )

        worker = resolve_worker(config, worker_id)
        request = build_enrollment_request(config, worker=worker, name=name)
        route_worker_id = worker_credential_route_id(
            worker, name if worker is not None else request.name
        )
        credential_store = store or CredentialStore.default(config, worker_id=route_worker_id)
        if credential_store.read() is not None:
            if worker is not None and route_worker_id == worker.id:
                raise ConflictError(
                    f"A credential is already installed for worker {worker.id!r}; "
                    f"run 'comex-worker unregister --worker {worker.id}' then "
                    f"'comex-worker register --worker {worker.id}', run "
                    f"'comex-worker register --rotate --worker {worker.id}' to rotate it, or select "
                    "another configured worker with '--worker WORKER_ID'"
                )
            raise ConflictError(
                f"A credential is already installed for worker name {name!r}; use a new worker name"
            )
        response = active_client.request_enrollment(request)
        session = EnrollmentSession(
            enrollment_id=response.enrollment_id,
            user_code=response.user_code,
            verification_uri=response.verification_uri,
            device_secret=response.device_secret,
            expires_at=active_client.monotonic() + response.expires_in,
            interval_seconds=float(response.interval),
            worker_name=request.name,
            hostname=request.hostname,
        )
        pending_store = PendingStore.default(config)
        pending = PendingRegistration(
            enrollment_id=session.enrollment_id,
            device_secret=response.device_secret,
            user_code=session.user_code,
            verification_uri=session.verification_uri,
            expires_at=(datetime.now(UTC) + timedelta(seconds=response.expires_in))
            .isoformat()
            .replace("+00:00", "Z"),
            interval_seconds=session.interval_seconds,
            worker_name=request.name,
            hostname=request.hostname,
            requested_task_types=request.requested_task_types,
            worker_config_id=worker.id if worker is not None else None,
            route_worker_id=route_worker_id,
            state="pending",
        )
        pending_store.write(pending)
        deadline = session.expires_at
        if timeout_seconds is not None:
            deadline = min(deadline, active_client.monotonic() + timeout_seconds)
        (display or _default_display)(session)
        if not headless:
            try:
                (opener or _open_browser)(
                    verification_uri_with_name(session.verification_uri, request.name)
                )
            except Exception:
                pass
        try:
            active_client.wait_for_ready(session, deadline=deadline)
        except ComexError as exc:
            _record_failure(pending_store, pending, exc)
            raise
        return _exchange_and_install(
            config,
            active_client,
            session,
            pending,
            pending_store,
            credential_store,
            worker=worker,
            route_worker_id=route_worker_id,
            worker_name=request.name,
            requested_task_types=request.requested_task_types,
        )
    finally:
        if session is not None:
            session.clear()
        if owned_client:
            active_client.close()
        lock.release()


def _record_failure(
    pending_store: PendingStore,
    pending: PendingRegistration,
    exc: ComexError,
) -> None:
    pending.state = "failed"
    pending.diagnostic_ref = exc.diagnostic_ref
    if not exc.retryable:
        pending.device_secret = ""
    pending_store.write(pending)


def _session_from_pending(
    pending: PendingRegistration, active_client: RegistrationClient
) -> EnrollmentSession:
    try:
        expires = datetime.fromisoformat(pending.expires_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ConflictError(
            "Pending registration expiry is invalid; run 'comex-worker register' again"
        ) from exc
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    remaining = (expires - datetime.now(UTC)).total_seconds()
    if remaining <= 0:
        raise ConflictError(
            "Pending registration expired; no credential was installed. "
            "Run 'comex-worker register' for a new enrollment"
        )
    return EnrollmentSession(
        enrollment_id=pending.enrollment_id,
        user_code=pending.user_code,
        verification_uri=pending.verification_uri,
        device_secret=pending.device_secret,
        expires_at=active_client.monotonic() + remaining,
        interval_seconds=pending.interval_seconds,
        worker_name=pending.worker_name,
        hostname=pending.hostname,
        state="pending",
    )


def _exchange_and_install(
    config: AppConfig,
    active_client: RegistrationClient,
    session: EnrollmentSession,
    pending: PendingRegistration,
    pending_store: PendingStore,
    credential_store: CredentialStore,
    *,
    worker: WorkerConfig | None,
    route_worker_id: str,
    worker_name: str,
    requested_task_types: list[str],
) -> dict[str, Any]:
    pending.state = "validating"
    pending_store.write(pending)
    try:
        exchange = active_client.exchange_once(session)
    except InvalidExchangeResponseError as exc:
        pending.exchange_attempts += 1
        pending.diagnostic_ref = exc.diagnostic_ref
        if pending.exchange_attempts >= MAX_EXCHANGE_ATTEMPTS:
            pending.state = "failed"
            pending.device_secret = ""
            pending_store.write(pending)
            raise NetworkError(
                "Registration server returned an invalid exchange response; "
                f"maximum exchange attempts ({MAX_EXCHANGE_ATTEMPTS}) reached and no credential "
                "was installed. Diagnostics were preserved in the failed registration state "
                f"(diagnostic_ref={exc.diagnostic_ref}). Run 'comex-worker register' for a new "
                "enrollment.",
                retryable=False,
                diagnostic_ref=exc.diagnostic_ref,
            ) from exc
        pending.state = "failed"
        pending_store.write(pending)
        raise NetworkError(
            "Registration server returned an invalid exchange response; no credential was "
            f"installed. The pending registration was kept (attempt {pending.exchange_attempts} "
            f"of {MAX_EXCHANGE_ATTEMPTS}) and can be retried explicitly with "
            "'comex-worker register --retry-exchange'.",
            retryable=True,
            diagnostic_ref=exc.diagnostic_ref,
        ) from exc
    task_type = (
        worker.task_types[0]
        if worker is not None and worker.task_types
        else requested_task_types[0]
    )
    try:
        active_client.verify_api_key(exchange.worker_id, exchange.api_key, task_type=task_type)
    except VerificationTaskTypeNotAllowed as exc:
        _record_failure(pending_store, pending, exc)
        raise AuthorizationError(
            f"The configured task type '{exc.task_type}' was not approved "
            "(HTTP 403 TASK_TYPE_NOT_ALLOWED). The enrollment exchange succeeded and cannot "
            "be repeated. No credential was installed and configuration was not changed. "
            "Align workers[].task_types with the approved policy or arrange approval for the "
            "task types you need. Ask an administrator to revoke worker "
            f"{exchange.worker_id} in Worker Management, then run 'comex-worker register' "
            "for a fresh enrollment."
        ) from exc
    record = build_credential_record(exchange)
    try:
        credential_store.write(record)
    except StorageError as exc:
        _record_failure(pending_store, pending, exc)
        raise StorageError(
            "Enrollment exchange succeeded but the credential could not be installed; "
            f"run 'comex-worker register' again and revoke any orphan worker in {active_client.management_url}"
        ) from exc
    config_updated, warning = update_enrolled_worker_config(
        config,
        worker=worker,
        route_worker_id=route_worker_id,
        worker_name=worker_name,
        server_worker_id=record.worker_id,
        store_path=credential_store.path,
    )
    pending_store.delete()
    result: dict[str, Any] = {
        "enrolled": True,
        "state": "installed",
        "worker": worker.id if worker is not None else route_worker_id,
        "worker_name": worker_name,
        "name": exchange.name,
        "worker_id": record.worker_id,
        "credential_version": record.credential_version,
        "fingerprint": record.fingerprint,
        "consumer_name": record.consumer_name,
        "contract_version": record.contract_version,
        "server_url": record.server_url,
        "heartbeat_url": record.heartbeat_url,
        "registration_url": record.registration_url,
        "installed_at": record.installed_at,
        "store_type": credential_store.store_type,
        "store_path": str(credential_store.path),
        "config_updated": config_updated,
    }
    if warning:
        result["warning"] = warning
    return result
