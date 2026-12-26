from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog

from comex_worker.core.errors import ConfigError
from comex_worker.credentials.store import CredentialRecord, CredentialStore

logger = structlog.get_logger(__name__)


def _timestamp_epoch(value: str) -> float:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _file_signature(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = os.stat(path)
    except OSError:
        return None
    return (info.st_mtime_ns, info.st_ctime_ns, info.st_size, info.st_ino)


class CredentialProvider:
    """Hot-reloading credential view with bounded rotation overlap handling."""

    def __init__(
        self,
        credential: Any,
        *,
        store: CredentialStore | None = None,
        clock: Callable[[], float] | None = None,
        expected_worker_id: str | None = None,
        expected_server_url: str | None = None,
    ) -> None:
        self._record = credential
        self._store = store
        self._clock = clock or time.time
        self._expected_worker_id = expected_worker_id.lower() if expected_worker_id else None
        self._expected_server_url = expected_server_url
        self._signature = _file_signature(store.path) if store is not None else None
        self._lock = threading.RLock()
        if store is not None:
            self._validate(credential)

    @classmethod
    def from_store(
        cls,
        store: CredentialStore,
        *,
        clock: Callable[[], float] | None = None,
        expected_worker_id: str | None = None,
        expected_server_url: str | None = None,
    ) -> CredentialProvider:
        record = store.read()
        if record is None:
            raise ConfigError(
                "Worker credential is not installed; run 'comex-worker register' first"
            )
        return cls(
            record,
            store=store,
            clock=clock,
            expected_worker_id=expected_worker_id,
            expected_server_url=expected_server_url,
        )

    def _validate(self, record: Any) -> None:
        if self._expected_worker_id is not None:
            worker_id = getattr(record, "worker_id", None)
            if worker_id != self._expected_worker_id:
                raise ConfigError("Credential worker_id does not match registration.worker_id")
        if self._expected_server_url is not None:
            server_url = getattr(record, "server_url", None)
            if server_url != self._expected_server_url:
                raise ConfigError("Credential server_url does not match conductor.base_url")

    def refresh(self) -> Any:
        with self._lock:
            if self._store is None:
                return self._record
            current_signature = _file_signature(self._store.path)
            if current_signature is None:
                raise ConfigError(
                    "Worker credential is not installed; run 'comex-worker register' first"
                )
            if current_signature != self._signature:
                record = self._store.read()
                if record is None:
                    raise ConfigError(
                        "Worker credential is not installed; run 'comex-worker register' first"
                    )
                self._validate(record)
                self._record = record
                self._signature = current_signature
            self._scrub_if_expired()
            return self._record

    def current(self) -> Any:
        return self.refresh()

    def _previous_if_valid(self, record: Any) -> Any | None:
        previous = getattr(record, "previous", None)
        if previous is None:
            return None
        try:
            valid_until = _timestamp_epoch(previous.valid_until)
        except (TypeError, ValueError):
            return None
        if valid_until <= self._clock():
            return None
        return previous

    def previous_candidate(self) -> Any | None:
        with self._lock:
            record = self.refresh()
            return self._previous_if_valid(record)

    def _scrub_if_expired(self) -> None:
        record = self._record
        previous = getattr(record, "previous", None)
        if previous is None or self._previous_if_valid(record) is not None:
            return
        if self._store is None or self._store.read_only:
            return
        try:
            self._write(record.model_copy(update={"previous": None}))
        except Exception as exc:
            logger.warning("credential.overlap_scrub_failed", error_type=type(exc).__name__)

    def _write(self, record: Any) -> None:
        assert self._store is not None
        self._store.write(record)
        self._record = record
        self._signature = _file_signature(self._store.path)

    def confirm_success(self, used_key: str) -> None:
        with self._lock:
            record = self.refresh()
            if getattr(record, "api_key", None) != used_key:
                return
            if getattr(record, "previous", None) is None:
                return
            if self._store is None or self._store.read_only:
                return
            try:
                self._write(record.model_copy(update={"previous": None}))
            except Exception as exc:
                logger.warning("credential.overlap_scrub_failed", error_type=type(exc).__name__)

    def revert_to_previous(self) -> Any | None:
        with self._lock:
            record = self.refresh()
            previous = self._previous_if_valid(record)
            if previous is None or self._store is None or self._store.read_only:
                return None
            if not isinstance(record, CredentialRecord):
                return None
            reverted = record.model_copy(
                update={
                    "credential_version": previous.credential_version,
                    "api_key": previous.api_key,
                    "fingerprint": previous.fingerprint,
                    "consumer_name": (f"worker-{record.worker_id}-v{previous.credential_version}"),
                    "rotated_at": record.rotated_at,
                    "previous": None,
                }
            )
            self._write(reverted)
            logger.warning(
                "credential.reverted_to_previous",
                worker_id=reverted.worker_id,
                credential_version=reverted.credential_version,
            )
            return reverted

    def confirm_revert(self) -> Any | None:
        return self.revert_to_previous()


__all__ = ["CredentialProvider"]
