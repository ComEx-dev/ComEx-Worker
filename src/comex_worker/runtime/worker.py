from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import threading
import time
import uuid
from contextlib import suppress
from typing import Any, TextIO

import psutil
import structlog

from comex_worker.conductor.client import ConductorClient
from comex_worker.conductor.models import (
    ConductorTask,
    TaskResultPayload,
    serialized_output_bytes,
)
from comex_worker.core.config import AppConfig, WorkerConfig
from comex_worker.core.constants import (
    COMPATIBILITY_GUIDANCE,
    MAX_INLINE_RESULT_BYTES,
    VERSION,
    WorkerState,
)
from comex_worker.core.errors import (
    AppCancelledError,
    AuthenticationError,
    AuthorizationError,
    ComexError,
    ConflictError,
    ErrorCode,
    InternalError,
    ResourceLimitError,
    WorkerRuntimeError,
    WorkerVersionError,
)
from comex_worker.core.resilience import backoff_seconds
from comex_worker.credentials.rotate import CredentialProvider
from comex_worker.credentials.store import CredentialStore
from comex_worker.observability.tracing import TracingHandle
from comex_worker.plugins.install import installed_plugin_task_types
from comex_worker.registry.store import Registry
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.templates import load_templates
from comex_worker.security.worker_management import ManagedTemplateSource
from comex_worker.storage.manager import StorageManager
from comex_worker.supervisor.heartbeat import (
    HeartbeatLoop,
    HeartbeatState,
    HeartbeatStateStore,
    InstanceSnapshot,
    claiming_block_reason,
    clear_runtime_compatibility_state,
    read_heartbeat_state,
    write_runtime_compatibility_state,
)
from comex_worker.tasks.executor import TaskExecutor, TaskOutcome

logger = structlog.get_logger(__name__)

_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_TEMPLATE_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")


def _label(value: Any, *, pattern: re.Pattern[str] = _LABEL_RE) -> str | None:
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    return None


class WorkerRuntime:
    """One worker process: poll, validate, execute, persist and update Conductor."""

    def __init__(
        self,
        config: AppConfig,
        worker_id: str,
        host_id: str,
        *,
        registry: Registry | None = None,
        conductor: Any | None = None,
        executor: TaskExecutor | None = None,
        secrets: SecretResolver | None = None,
        connector_factory: Any = None,
        concurrency: int | None = None,
        pid: int | None = None,
    ) -> None:
        self.config = config
        self.worker_id = worker_id
        self.host_id = host_id
        base_worker: WorkerConfig = config.worker(worker_id)
        effective_concurrency = concurrency or base_worker.concurrency
        if (
            effective_concurrency < 1
            or effective_concurrency > config.supervisor.max_concurrent_tasks
        ):
            raise WorkerRuntimeError("Effective worker concurrency is outside host capacity")
        self.worker = base_worker.model_copy(update={"concurrency": effective_concurrency})
        self.concurrency = effective_concurrency
        self.pid = pid if pid is not None else os.getpid()
        self.secrets = secrets or SecretResolver()
        self.secrets.enable_worker_management(config, worker_id)
        self.registry = registry or Registry(config.host.state_dir / "registry.sqlite3")
        self.credential_store = CredentialStore.default(config, worker_id=worker_id)
        self.runtime_status: dict[str, Any] = {
            "status": WorkerState.STARTING.value,
            "conductor_connected": False,
        }
        self.conductor = conductor or ConductorClient(
            config.conductor,
            self.secrets,
            credential_store=self.credential_store,
        )
        if executor is None:
            if config.host.template_source == "worker_management":
                source = ManagedTemplateSource(config, worker_id)
                source.load_or_refresh()
                template_source: ManagedTemplateSource | None = source
                templates: Any = source
            else:
                queries_dir = config.host.queries_dir or (config.host.state_dir / "queries")
                templates = load_templates(queries_dir, config.sql_policies)
                template_source = None
            self.template_source = template_source
            storage = StorageManager(config, self.secrets)
            self.executor = TaskExecutor(
                config,
                self.worker,
                host_id,
                self.registry,
                templates,
                storage,
                secrets=self.secrets,
                connector_factory=connector_factory,
                runtime_status=self.runtime_status,
            )
        else:
            self.executor = executor
            self.executor.runtime_status = self.runtime_status
            self.template_source = None
        self._drain_event = asyncio.Event()
        self._slot_event = asyncio.Event()
        self._drain_requested = False
        self._stopping = False
        self._loop_ready = False
        self._conductor_connected = False
        self._last_error_code: str | None = None
        self._version_blocked = False
        self._compatibility_reason: str | None = None
        self._active: set[asyncio.Task[None]] = set()
        self._claimed_ids: set[str] = set()
        self._completed_tasks = 0
        self._failed_tasks = 0
        self._rows_total = 0
        self._bytes_total = 0
        self._last_poll_ms = 0.0
        self._poll_task_types = self._refresh_poll_task_types()
        self._process: psutil.Process | None = None
        self._seen_lock = threading.Lock()
        self._control_attached = False
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._conductor_heartbeat_loop: HeartbeatLoop | None = None
        self._conductor_heartbeat_task: asyncio.Task[None] | None = None
        self._reporter_task: asyncio.Task[None] | None = None
        self._maintenance_task: asyncio.Task[None] | None = None
        self._template_refresh_task: asyncio.Task[None] | None = None
        self.tracing = TracingHandle(config.tracing)

    def _refresh_poll_task_types(self) -> list[str]:
        excluded = installed_plugin_task_types(self.config.host.state_dir)
        return [task_type for task_type in self.worker.task_types if task_type not in excluded]

    def _claim_next_allowed(self) -> bool:
        excluded = installed_plugin_task_types(self.config.host.state_dir)
        return not any(task_type in excluded for task_type in self.worker.task_types)

    # ---- Public control ---------------------------------------------------
    def request_drain(self) -> None:
        if not self._drain_requested:
            self._drain_requested = True
            self._drain_event.set()
            logger.info("worker.drain_requested")

    def attach_control_stream(self, stream: TextIO) -> None:
        if self._control_attached:
            return
        self._control_attached = True
        loop = asyncio.get_running_loop()

        def watch() -> None:
            try:
                for line in stream:
                    command = line.strip().upper()
                    if command in {"STOP", "DRAIN", "TERMINATE", "QUIT"}:
                        with suppress(RuntimeError):
                            loop.call_soon_threadsafe(self.request_drain)
                        return
            except (OSError, ValueError):
                pass
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self.request_drain)

        thread = threading.Thread(target=watch, name="comex-control", daemon=True)
        thread.start()

    def install_signal_handlers(self) -> None:
        import signal

        loop = asyncio.get_running_loop()

        def handle(signum: int, _frame: Any) -> None:
            del signum
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self.request_drain)

        for name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                signal.signal(sig, handle)
            except (ValueError, OSError):
                continue

    # ---- Lifecycle --------------------------------------------------------
    async def run(self) -> None:
        structlog.contextvars.bind_contextvars(host_id=self.host_id, worker_id=self.worker_id)
        self.tracing.setup()
        with suppress(Exception):
            clear_runtime_compatibility_state(self.config)
        self._process = psutil.Process(self.pid)
        with suppress(Exception):
            self._process.cpu_percent(None)
        self.registry.register_worker(
            self.worker_id,
            worker_name=self.worker.name,
            host_id=self.host_id,
            pid=self.pid,
            version=VERSION,
            task_types=list(self.worker.task_types),
            task_domain=self.worker.task_domain,
            concurrency=self.concurrency,
        )
        logger.info(
            "worker.starting",
            task_types=list(self.worker.task_types),
            poll_task_types=list(self._poll_task_types),
            concurrency=self.concurrency,
            version=VERSION,
        )
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        self._start_conductor_heartbeat()
        self._reporter_task = asyncio.create_task(self._pending_reporter_loop())
        self._maintenance_task = asyncio.create_task(self._maintenance_loop())
        if self.template_source is not None:
            self._template_refresh_task = asyncio.create_task(self._template_refresh_loop())
        poll_task = asyncio.create_task(self._poll_loop())
        drain_waiter = asyncio.create_task(self._drain_event.wait())
        try:
            done, _ = await asyncio.wait(
                {poll_task, drain_waiter}, return_when=asyncio.FIRST_COMPLETED
            )
            if poll_task in done:
                exc = poll_task.exception() if not poll_task.cancelled() else None
                if exc is not None:
                    logger.error("worker.poll_loop_failed", error_type=type(exc).__name__)
                    self._last_error_code = ErrorCode.INTERNAL.value
                    self._drain_requested = True
                    self._drain_event.set()
            if not poll_task.done():
                poll_task.cancel()
                with suppress(asyncio.CancelledError):
                    await poll_task
            if not drain_waiter.done():
                drain_waiter.cancel()
                with suppress(asyncio.CancelledError):
                    await drain_waiter
            await self._drain_active()
        finally:
            self._drain_requested = True
            self._drain_event.set()
            if not poll_task.done():
                poll_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await poll_task
            if not drain_waiter.done():
                drain_waiter.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await drain_waiter
            if self._active:
                for task in list(self._active):
                    task.cancel()
                await asyncio.gather(*list(self._active), return_exceptions=True)
            await self._shutdown()
            structlog.contextvars.unbind_contextvars("host_id", "worker_id")

    async def _drain_active(self) -> None:
        self.runtime_status["status"] = WorkerState.DRAINING.value
        if not self._active:
            return
        logger.info("worker.draining", active_tasks=len(self._active))
        deadline = time.monotonic() + self.config.supervisor.shutdown_timeout_seconds
        while self._active:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await asyncio.wait(
                list(self._active), timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
        if self._active:
            logger.warning("worker.drain_timeout", active_tasks=len(self._active))
            tasks = list(self._active)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _shutdown(self) -> None:
        self._stopping = True
        self.runtime_status["status"] = WorkerState.STOPPING.value
        if self._conductor_heartbeat_loop is not None:
            self._conductor_heartbeat_loop.stop()
        if self._conductor_heartbeat_task is not None and not self._conductor_heartbeat_task.done():
            self._conductor_heartbeat_task.cancel()
        for background in (
            self._heartbeat_task,
            self._reporter_task,
            self._maintenance_task,
            self._template_refresh_task,
        ):
            if background is not None and not background.done():
                background.cancel()
        backgrounds = [
            task
            for task in (
                self._heartbeat_task,
                self._reporter_task,
                self._maintenance_task,
                self._template_refresh_task,
            )
            if task is not None
        ]
        if backgrounds:
            await asyncio.gather(*backgrounds, return_exceptions=True)
        if self._conductor_heartbeat_task is not None:
            await asyncio.gather(self._conductor_heartbeat_task, return_exceptions=True)
        if self._conductor_heartbeat_loop is not None:
            with suppress(Exception):
                await self._conductor_heartbeat_loop.aclose()
        with suppress(Exception):
            await self.executor.aclose()
        self.tracing.shutdown()
        with suppress(Exception):
            aclose = getattr(self.conductor, "aclose", None)
            if callable(aclose):
                await aclose()
        self.runtime_status["status"] = WorkerState.STOPPED.value
        try:
            self.registry.heartbeat_worker(
                self.worker_id,
                service_status=WorkerState.STOPPED.value,
                active_tasks=0,
                completed_tasks=self._completed_tasks,
                failed_tasks=self._failed_tasks,
                cpu_percent=0.0,
                memory_mb=0.0,
                conductor_connected=self._conductor_connected,
                pool_stats={},
                total_rows=self._rows_total,
                total_bytes=self._bytes_total,
                error_code=self._last_error_code,
            )
            self.registry.set_worker_status(
                self.worker_id,
                WorkerState.STOPPED.value,
                process_alive=False,
                error_code=self._last_error_code,
            )
        except ComexError:
            logger.warning("worker.registry_shutdown_update_failed")
        logger.info(
            "worker.stopped",
            completed_tasks=self._completed_tasks,
            failed_tasks=self._failed_tasks,
        )

    # ---- Poll loop --------------------------------------------------------
    def _compatibility_block_reason(self) -> str | None:
        return claiming_block_reason(read_heartbeat_state(self.config, worker_id=self.worker_id))

    def _persist_compatibility_denial(self, *, reason: str, operation: str) -> None:
        try:
            write_runtime_compatibility_state(
                self.config,
                reason=reason,
                operation=operation,
                error_code=ErrorCode.CONFIG.value,
            )
        except Exception as exc:
            logger.warning(
                "worker.compatibility_state_write_failed",
                error_type=type(exc).__name__,
            )

    def _apply_compatibility_block(self, reason: str) -> None:
        self._loop_ready = True
        self._conductor_connected = False
        self._last_error_code = ErrorCode.CONFIG.value
        self.runtime_status["status"] = self._compute_status()
        self.runtime_status["conductor_connected"] = False
        if reason != self._compatibility_reason:
            self._compatibility_reason = reason
            self._persist_compatibility_denial(reason=reason, operation="heartbeat")
            logger.error(
                "worker.compatibility_denied",
                error_code=ErrorCode.CONFIG.value,
                worker_version=VERSION,
                reason=reason,
                operator_message=COMPATIBILITY_GUIDANCE,
            )
            self._push_heartbeat()

    def _clear_compatibility_block(self) -> None:
        if self._compatibility_reason is not None and not self._version_blocked:
            self._compatibility_reason = None
            with suppress(Exception):
                clear_runtime_compatibility_state(self.config)
            logger.info("worker.compatibility_restored")

    def _block_on_version_error(self, exc: WorkerVersionError, operation: str) -> None:
        self._version_blocked = True
        self._compatibility_reason = exc.message
        self._loop_ready = True
        self._conductor_connected = False
        self._last_error_code = exc.code.value
        self.runtime_status["status"] = self._compute_status()
        self.runtime_status["conductor_connected"] = False
        self._persist_compatibility_denial(reason=exc.message, operation=operation)
        logger.error(
            "worker.compatibility_denied",
            error_code=exc.code.value,
            message=exc.message,
            diagnostic_ref=exc.diagnostic_ref,
            operation=operation,
            worker_version=VERSION,
            operator_message=COMPATIBILITY_GUIDANCE,
        )
        self._push_heartbeat()

    async def _poll_loop(self) -> None:
        index = 0
        empty_attempts = 0
        error_attempts = 0
        while not self._drain_requested:
            if self._version_blocked:
                await self._drain_event.wait()
                return
            heartbeat_reason = self._compatibility_block_reason()
            if heartbeat_reason is not None:
                self._apply_compatibility_block(heartbeat_reason)
                await self._sleep_or_drain(1.0)
                continue
            was_blocked = self._compatibility_reason is not None
            self._clear_compatibility_block()
            previous_poll_task_types = self._poll_task_types
            self._poll_task_types = self._refresh_poll_task_types()
            if self._poll_task_types != previous_poll_task_types:
                index = 0
                logger.info(
                    "worker.poll_task_types_changed",
                    poll_task_types=list(self._poll_task_types),
                )
            task_types = self._poll_task_types
            if not task_types:
                self._loop_ready = True
                self._conductor_connected = True
                self._last_error_code = None
                self.runtime_status["status"] = self._compute_status()
                self.runtime_status["conductor_connected"] = True
                await self._sleep_or_drain(1.0)
                continue
            available = self.concurrency - len(self._active)
            if available <= 0:
                self._slot_event.clear()
                if self.concurrency - len(self._active) <= 0:
                    with suppress(TimeoutError):
                        await asyncio.wait_for(self._slot_event.wait(), timeout=1.0)
                continue
            task_type = task_types[index % len(task_types)]
            index += 1
            poll_started = time.perf_counter()
            try:
                tasks = await self.conductor.poll(
                    task_type,
                    count=available,
                    timeout_ms=self.config.conductor.poll_timeout_ms,
                    domain=self.worker.task_domain,
                )
            except asyncio.CancelledError:
                raise
            except WorkerVersionError as exc:
                self._block_on_version_error(exc, "poll")
                await self._drain_event.wait()
                return
            except ComexError as exc:
                self._last_poll_ms = 0.0
                self._loop_ready = True
                self._conductor_connected = False
                self._last_error_code = exc.code.value
                self.runtime_status["status"] = self._compute_status()
                self.runtime_status["conductor_connected"] = False
                delay = backoff_seconds(
                    error_attempts,
                    initial=self.config.conductor.backoff_initial_seconds,
                    maximum=self.config.conductor.backoff_max_seconds,
                    jitter=0.25,
                )
                error_attempts += 1
                empty_attempts = 0
                logger.warning(
                    "worker.poll_failed",
                    error_code=exc.code.value,
                    retryable=exc.retryable,
                    diagnostic_ref=exc.diagnostic_ref,
                    backoff_seconds=round(delay, 3),
                )
                if isinstance(exc, (AuthenticationError, AuthorizationError)):
                    delay = max(delay, 1.0)
                    logger.error(
                        "worker.auth_failed",
                        error_code=exc.code.value,
                        message=exc.message,
                        operator_message=(
                            "Worker credential was rejected; polling is degraded and "
                            "bounded. Rotate or re-enroll this instance; the local "
                            "credential record was kept."
                        ),
                        backoff_seconds=round(delay, 3),
                    )
                await self._sleep_or_drain(delay)
                continue
            except Exception as exc:
                self._last_poll_ms = 0.0
                self._loop_ready = True
                self._conductor_connected = False
                self._last_error_code = ErrorCode.INTERNAL.value
                self.runtime_status["status"] = self._compute_status()
                self.runtime_status["conductor_connected"] = False
                delay = backoff_seconds(
                    error_attempts,
                    initial=self.config.conductor.backoff_initial_seconds,
                    maximum=self.config.conductor.backoff_max_seconds,
                    jitter=0.25,
                )
                error_attempts += 1
                empty_attempts = 0
                logger.error("worker.poll_internal_error", error_type=type(exc).__name__)
                await self._sleep_or_drain(delay)
                continue
            self._last_poll_ms = (time.perf_counter() - poll_started) * 1000.0
            became_ready = not self._loop_ready
            self._loop_ready = True
            self._conductor_connected = True
            self._last_error_code = None
            self.runtime_status["status"] = self._compute_status()
            self.runtime_status["conductor_connected"] = True
            if became_ready or was_blocked:
                self._push_heartbeat()
            error_attempts = 0
            if tasks:
                empty_attempts = 0
                for task in tasks:
                    if self._drain_requested:
                        break
                    if len(self._active) >= self.concurrency:
                        logger.warning(
                            "worker.poll_capacity_guard",
                            task_id=task.task_id,
                            task_type=task.task_type,
                        )
                        break
                    if task.task_type not in self._poll_task_types:
                        logger.warning(
                            "worker.poll_unexpected_task_type",
                            task_id=task.task_id,
                            task_type=task.task_type,
                        )
                        continue
                    if task.task_id in self._claimed_ids:
                        logger.warning("worker.poll_duplicate_task", task_id=task.task_id)
                        continue
                    self._spawn_task(task)
                continue
            empty_attempts += 1
            delay = backoff_seconds(
                max(0, empty_attempts - 1),
                initial=max(0.1, self.worker.poll_interval_ms / 1000.0),
                maximum=max(0.1, self.worker.max_poll_interval_ms / 1000.0),
                jitter=0.2,
            )
            await self._sleep_or_drain(delay)

    async def _sleep_or_drain(self, delay: float) -> None:
        if self._drain_requested:
            return
        with suppress(TimeoutError):
            await asyncio.wait_for(self._drain_event.wait(), timeout=max(0.0, delay))

    def _compute_status(self) -> str:
        if self._stopping:
            return WorkerState.STOPPED.value
        if self._drain_requested:
            return WorkerState.DRAINING.value
        if not self._loop_ready:
            return WorkerState.STARTING.value
        if not self._conductor_connected:
            return WorkerState.DEGRADED.value
        if self._active:
            return WorkerState.BUSY.value
        return WorkerState.IDLE.value

    def _spawn_task(self, task: ConductorTask) -> None:
        self._claimed_ids.add(task.task_id)
        future = asyncio.create_task(self._run_slot(task))
        self._active.add(future)

        def done_callback(finished: asyncio.Task[None]) -> None:
            self._active.discard(finished)
            self._slot_event.set()

        future.add_done_callback(done_callback)

    async def _run_slot(self, initial_task: ConductorTask) -> None:
        current: ConductorTask | None = initial_task
        try:
            while current is not None:
                next_task = await self._execute_one(current)
                self._claimed_ids.discard(current.task_id)
                if next_task is None:
                    current = None
                    break
                if self._drain_requested or self._stopping:
                    logger.info("worker.next_task_deferred_for_drain", task_id=next_task.task_id)
                    current = None
                    break
                if next_task.task_id in self._claimed_ids:
                    logger.warning("worker.next_task_duplicate", task_id=next_task.task_id)
                    current = None
                    break
                if next_task.task_type not in self._poll_task_types:
                    logger.warning(
                        "worker.next_task_type_mismatch",
                        task_id=next_task.task_id,
                        task_type=next_task.task_type,
                    )
                    current = None
                    break
                self._claimed_ids.add(next_task.task_id)
                current = next_task
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error("worker.slot_failed", error_type=type(exc).__name__)
        finally:
            if current is not None:
                self._claimed_ids.discard(current.task_id)
            self._slot_event.set()

    # ---- Single task lifecycle -------------------------------------------
    async def _execute_one(self, task: ConductorTask) -> ConductorTask | None:
        raw_input = task.input_data if isinstance(task.input_data, dict) else {}
        request_id = _label(raw_input.get("request_id"))
        idempotency_key = _label(raw_input.get("idempotency_key")) or request_id or task.task_id
        template_id = _label(raw_input.get("template_id"), pattern=_TEMPLATE_RE)
        correlation_id = task.correlation_id or (
            raw_input.get("correlation_id")
            if isinstance(raw_input.get("correlation_id"), str)
            else None
        )
        payload_hash = hashlib.sha256(
            json.dumps(raw_input, sort_keys=True, separators=(",", ":"), default=str).encode()
        ).hexdigest()
        execution_id = f"ex_{uuid.uuid4().hex}"
        token = uuid.uuid4().hex
        started_wall = time.time()
        exec_started = time.perf_counter()
        timings: dict[str, float] = {
            "poll_ms": round(self._last_poll_ms, 3),
            "queue_wait_ms": max(0.0, started_wall * 1000.0 - float(task.scheduled_time))
            if task.scheduled_time
            else 0.0,
        }
        timings["queue_wait_ms"] = round(timings["queue_wait_ms"], 3)
        common_fields: dict[str, Any] = {
            "workflow_id": task.workflow_instance_id,
            "task_id": task.task_id,
            "task_type": task.task_type,
            "request_id": request_id,
            "correlation_id": correlation_id,
            "template_id": template_id,
            "retry_count": task.retry_count,
        }
        reservation = self.registry.reserve_idempotency(
            idempotency_key,
            payload_hash=payload_hash,
            worker_id=self.worker_id,
            execution_id=execution_id,
            token=token,
            stale_seconds=self.config.limits.idempotency_stale_seconds,
        )
        if reservation.status == "completed":
            cached = reservation.result if isinstance(reservation.result, dict) else {}
            (
                cached_next_task,
                cached_report_ms,
                cached_report_ok,
                cached_report_error,
            ) = await self._report_result(task, "COMPLETED", cached, None)
            self._completed_tasks += 1
            logger.info(
                "task.duplicate_completed",
                **common_fields,
                status="COMPLETED",
                duration_ms=0.0,
                row_count=int(cached.get("row_count", 0) or 0),
                error_code=None,
                report_ok=cached_report_ok,
                report_ms=round(cached_report_ms, 3),
                report_error_code=cached_report_error,
                cached=True,
            )
            return cached_next_task
        if reservation.status in ("conflict", "in_progress"):
            retryable = reservation.status == "in_progress"
            conflict_error = (
                ConflictError(
                    "An identical task is already in progress",
                    retryable=True,
                )
                if retryable
                else ConflictError("Idempotency key was reused with a different task payload")
            )
            self.registry.start_execution(
                execution_id,
                request_id=request_id,
                workflow_id=task.workflow_instance_id,
                task_id=task.task_id,
                worker_id=self.worker_id,
                task_type=task.task_type,
                template_id=template_id,
                correlation_id=correlation_id,
                idempotency_key=idempotency_key,
                retry_count=task.retry_count,
                started_at=started_wall,
            )
            status = "FAILED" if retryable else "FAILED_WITH_TERMINAL_ERROR"
            conflict_reason = self._reason(conflict_error)
            (
                conflict_next_task,
                conflict_report_ms,
                conflict_report_ok,
                conflict_report_error,
            ) = await self._report_result(task, status, {}, conflict_reason)
            timings["report_ms"] = round(conflict_report_ms, 3)
            timings["e2e_ms"] = round((time.perf_counter() - exec_started) * 1000.0, 3)
            self.registry.finish_execution(
                execution_id,
                status="failed",
                duration_ms=timings["e2e_ms"],
                rows=0,
                bytes=0,
                error_code=conflict_error.code.value,
                retryable=conflict_error.retryable,
                timings=timings,
                error_message=conflict_error.message,
            )
            self._failed_tasks += 1
            logger.warning(
                "task.failed",
                **common_fields,
                status=status,
                duration_ms=timings["e2e_ms"],
                row_count=0,
                error_code=conflict_error.code.value,
                diagnostic_ref=conflict_error.diagnostic_ref,
                report_ok=conflict_report_ok,
                report_error_code=conflict_report_error,
            )
            return conflict_next_task

        self.registry.start_execution(
            execution_id,
            request_id=request_id,
            workflow_id=task.workflow_instance_id,
            task_id=task.task_id,
            worker_id=self.worker_id,
            task_type=task.task_type,
            template_id=template_id,
            correlation_id=correlation_id,
            idempotency_key=idempotency_key,
            retry_count=task.retry_count,
            started_at=started_wall,
        )
        outcome: TaskOutcome | None = None
        error: ComexError | None = None
        idem_completed = False
        idem_lost = False
        execution_finalized = False
        reporting_status: str | None = None
        try:
            try:
                with self.tracing.span(
                    "comex_worker.task.execute",
                    {
                        "task.type": task.task_type,
                        "task.id": task.task_id,
                        "workflow.id": task.workflow_instance_id,
                        "request.id": request_id,
                        "correlation.id": correlation_id,
                        "template.id": template_id,
                        "retry.count": task.retry_count,
                    },
                ):
                    outcome = await self.executor.execute(
                        task.task_type,
                        raw_input,
                        task_id=task.task_id,
                        workflow_id=task.workflow_instance_id,
                        correlation_id=correlation_id,
                        idempotency_key=idempotency_key,
                    )
            except asyncio.CancelledError:
                raise
            except ComexError as exc:
                error = exc
            except Exception as exc:
                logger.error(
                    "task.unexpected_error",
                    **common_fields,
                    error_type=type(exc).__name__,
                )
                error = InternalError("Unexpected task execution error")

            if error is None and outcome is not None:
                timings.update({key: float(value) for key, value in outcome.timings.items()})
                completed_ok = self.registry.complete_idempotency(
                    idempotency_key,
                    token=token,
                    result=outcome.output,
                    artifact_id=outcome.artifact_id,
                )
                if completed_ok:
                    idem_completed = True
                else:
                    idem_lost = True
                    error = WorkerRuntimeError(
                        "Idempotency reservation was lost before completion",
                        retryable=True,
                    )
                    outcome = None
            if error is not None:
                if not idem_completed and not idem_lost:
                    self.registry.fail_idempotency(idempotency_key, token=token)
                status = "FAILED" if error.retryable else "FAILED_WITH_TERMINAL_ERROR"
                reason = self._reason(error)
                next_task: ConductorTask | None = None
                report_ms = 0.0
                report_ok = False
                report_error: str | None = None
                if not idem_lost:
                    reporting_status = status
                    next_task, report_ms, report_ok, report_error = await self._report_result(
                        task, status, {}, reason
                    )
                    reporting_status = None
                timings["report_ms"] = round(report_ms, 3)
                timings["e2e_ms"] = round((time.perf_counter() - exec_started) * 1000.0, 3)
                self.registry.finish_execution(
                    execution_id,
                    status="failed",
                    duration_ms=timings["e2e_ms"],
                    rows=0,
                    bytes=0,
                    error_code=error.code.value,
                    retryable=error.retryable,
                    timings=timings,
                    error_message=error.message,
                )
                execution_finalized = True
                self._failed_tasks += 1
                logger.warning(
                    "task.failed",
                    **common_fields,
                    status=status,
                    duration_ms=timings["e2e_ms"],
                    row_count=0,
                    error_code=error.code.value,
                    diagnostic_ref=error.diagnostic_ref,
                    report_ok=report_ok,
                    report_error_code=report_error,
                )
                return next_task

            assert outcome is not None
            reporting_status = "COMPLETED"
            next_task, report_ms, report_ok, report_error = await self._report_result(
                task, "COMPLETED", outcome.output, None
            )
            reporting_status = None
            timings["report_ms"] = round(report_ms, 3)
            timings["e2e_ms"] = round((time.perf_counter() - exec_started) * 1000.0, 3)
            self.registry.finish_execution(
                execution_id,
                status="completed",
                duration_ms=timings["e2e_ms"],
                rows=outcome.rows,
                bytes=outcome.bytes,
                error_code=None,
                retryable=None,
                timings=timings,
                error_message=None,
            )
            execution_finalized = True
            self._completed_tasks += 1
            self._rows_total += outcome.rows
            self._bytes_total += outcome.bytes
            logger.info(
                "task.completed",
                **common_fields,
                status="COMPLETED",
                duration_ms=timings["e2e_ms"],
                row_count=outcome.rows,
                error_code=None,
                bytes_processed=outcome.bytes,
                report_ok=report_ok,
                report_ms=round(report_ms, 3),
                report_error_code=report_error,
            )
            return next_task
        except asyncio.CancelledError:
            if reporting_status is None:
                if idem_completed and outcome is not None:
                    payload_fields = (
                        "COMPLETED",
                        outcome.output,
                        None,
                    )
                    self._store_pending(
                        task, payload_fields[0], payload_fields[1], payload_fields[2]
                    )
                elif not idem_completed and not idem_lost:
                    self.registry.fail_idempotency(idempotency_key, token=token)
                    canceled = AppCancelledError("Task cancelled during worker shutdown")
                    self._store_pending(task, "CANCELED", {}, self._reason(canceled))
            if not execution_finalized:
                timings["e2e_ms"] = round((time.perf_counter() - exec_started) * 1000.0, 3)
                if idem_completed and outcome is not None:
                    self.registry.finish_execution(
                        execution_id,
                        status="completed",
                        duration_ms=timings["e2e_ms"],
                        rows=outcome.rows,
                        bytes=outcome.bytes,
                        error_code=None,
                        retryable=None,
                        timings=timings,
                        error_message=None,
                    )
                    self._completed_tasks += 1
                    self._rows_total += outcome.rows
                    self._bytes_total += outcome.bytes
                    logger.info(
                        "task.completed",
                        **common_fields,
                        status="COMPLETED",
                        duration_ms=timings["e2e_ms"],
                        row_count=outcome.rows,
                        error_code=None,
                        report_ok=False,
                        report_pending=True,
                    )
                elif error is not None:
                    self.registry.finish_execution(
                        execution_id,
                        status="failed",
                        duration_ms=timings["e2e_ms"],
                        rows=0,
                        bytes=0,
                        error_code=error.code.value,
                        retryable=error.retryable,
                        timings=timings,
                        error_message=error.message,
                    )
                    self._failed_tasks += 1
                    logger.warning(
                        "task.failed",
                        **common_fields,
                        status="FAILED",
                        duration_ms=timings["e2e_ms"],
                        row_count=0,
                        error_code=error.code.value,
                        diagnostic_ref=error.diagnostic_ref,
                        report_ok=False,
                        report_pending=True,
                    )
                else:
                    canceled = AppCancelledError("Task cancelled during worker shutdown")
                    self.registry.finish_execution(
                        execution_id,
                        status="canceled",
                        duration_ms=timings["e2e_ms"],
                        rows=0,
                        bytes=0,
                        error_code=ErrorCode.CANCELLED.value,
                        retryable=True,
                        timings=timings,
                        error_message=canceled.message,
                    )
                    self._failed_tasks += 1
                    logger.warning(
                        "task.cancelled",
                        **common_fields,
                        status="CANCELED",
                        duration_ms=timings["e2e_ms"],
                        row_count=0,
                        error_code=ErrorCode.CANCELLED.value,
                        diagnostic_ref=canceled.diagnostic_ref,
                        report_ok=False,
                        report_pending=True,
                    )
            raise

    @staticmethod
    def _reason(error: ComexError) -> str:
        return f"{error.code.value}: {error.message} (diagnostic {error.diagnostic_ref})"

    def _conductor_worker_id(self) -> str:
        identity = getattr(self.conductor, "worker_id", None)
        if isinstance(identity, str) and identity:
            return identity
        raise WorkerRuntimeError("Conductor client has no worker identity")

    def _store_pending(
        self,
        task: ConductorTask,
        status: str,
        output: dict[str, Any],
        reason: str | None,
    ) -> None:
        if serialized_output_bytes(output) > MAX_INLINE_RESULT_BYTES:
            logger.error(
                "task.result_outbox_oversized_skipped",
                task_id=task.task_id,
                error_code=ErrorCode.RESOURCE_LIMIT.value,
            )
            return
        try:
            payload = TaskResultPayload.model_validate(
                {
                    "workflowInstanceId": task.workflow_instance_id,
                    "taskId": task.task_id,
                    "status": status,
                    "outputData": output,
                    "reasonForIncompletion": reason,
                    "workerId": self._conductor_worker_id(),
                }
            )
            self.registry.upsert_pending_update(
                worker_id=self.worker_id,
                task_id=task.task_id,
                workflow_id=task.workflow_instance_id,
                payload=payload.payload(),
                error_code=ErrorCode.WORKER_RUNTIME.value,
            )
        except Exception as exc:
            logger.error("task.result_outbox_store_failed", error_type=type(exc).__name__)

    async def _report_result(
        self,
        task: ConductorTask,
        status: str,
        output: dict[str, Any],
        reason: str | None,
    ) -> tuple[ConductorTask | None, float, bool, str | None]:
        started = time.perf_counter()
        try:
            payload = TaskResultPayload.model_validate(
                {
                    "workflowInstanceId": task.workflow_instance_id,
                    "taskId": task.task_id,
                    "status": status,
                    "outputData": output,
                    "reasonForIncompletion": reason,
                    "workerId": self._conductor_worker_id(),
                }
            )
        except Exception as exc:
            logger.error("task.result_payload_invalid", error_type=type(exc).__name__)
            elapsed = (time.perf_counter() - started) * 1000.0
            return None, elapsed, False, ErrorCode.WORKER_RUNTIME.value
        try:
            claim_next = not (
                self._drain_requested or self._stopping or not self._claim_next_allowed()
            )
            next_task = await self.conductor.update_task(payload, claim_next=claim_next)
        except asyncio.CancelledError:
            self._store_pending(task, status, output, reason)
            raise
        except ComexError as exc:
            self._store_pending(task, status, output, reason)
            if isinstance(exc, WorkerVersionError):
                self._block_on_version_error(exc, "update")
            elapsed = (time.perf_counter() - started) * 1000.0
            logger.warning(
                "task.result_report_failed",
                task_id=task.task_id,
                workflow_id=task.workflow_instance_id,
                error_code=exc.code.value,
                retryable=exc.retryable,
                diagnostic_ref=exc.diagnostic_ref,
                queued_for_retry=True,
            )
            return None, elapsed, False, exc.code.value
        except Exception as exc:
            self._store_pending(task, status, output, reason)
            elapsed = (time.perf_counter() - started) * 1000.0
            logger.error(
                "task.result_report_failed",
                task_id=task.task_id,
                workflow_id=task.workflow_instance_id,
                error_type=type(exc).__name__,
                queued_for_retry=True,
            )
            return None, elapsed, False, ErrorCode.INTERNAL.value
        elapsed = (time.perf_counter() - started) * 1000.0
        try:
            self.registry.delete_pending_for_task(self.worker_id, task.task_id)
        except Exception as exc:
            logger.warning(
                "task.result_outbox_cleanup_failed",
                task_id=task.task_id,
                error_type=type(exc).__name__,
            )
        return next_task, elapsed, True, None

    # ---- Background loops -------------------------------------------------
    def _start_conductor_heartbeat(self) -> None:
        if self.config.conductor.auth_mode != "api_key":
            return
        try:
            if self.credential_store.read() is None:
                return
            provider: Any = CredentialProvider.from_store(self.credential_store)
            self._conductor_heartbeat_loop = HeartbeatLoop(
                self.config,
                provider,
                self._heartbeat_snapshot,
                state_store=HeartbeatStateStore(self.config, worker_id=self.worker_id),
            )
        except Exception as exc:
            logger.warning(
                "worker.conductor_heartbeat_start_failed",
                error_type=type(exc).__name__,
            )
            return
        self._conductor_heartbeat_task = asyncio.create_task(
            self._conductor_heartbeat_loop.run(),
            name=f"conductor-heartbeat-{self.worker_id}",
        )

    def _heartbeat_snapshot(self) -> InstanceSnapshot:
        states: dict[str, HeartbeatState] = {
            WorkerState.STARTING.value: "starting",
            WorkerState.IDLE.value: "running",
            WorkerState.BUSY.value: "running",
            WorkerState.DRAINING.value: "draining",
            WorkerState.STOPPING.value: "draining",
            WorkerState.STOPPED.value: "stopped",
            WorkerState.DEGRADED.value: "degraded",
            WorkerState.UNHEALTHY.value: "degraded",
            WorkerState.CRASHED.value: "degraded",
        }
        active = min(len(self._active), self.concurrency)
        return InstanceSnapshot(
            state=states.get(self._compute_status(), "degraded"),
            active_tasks=active,
            capacity=self.concurrency,
            instance_id=self.config.host.instance_id or "default",
            host_id=self.host_id,
            service_name=self.worker_id,
        )

    async def _heartbeat_loop(self) -> None:
        interval = max(0.5, self.config.supervisor.heartbeat_interval_seconds)
        while True:
            self._push_heartbeat()
            await asyncio.sleep(interval)

    def _push_heartbeat(self) -> None:
        self.runtime_status["status"] = self._compute_status()
        self.runtime_status["conductor_connected"] = self._conductor_connected
        cpu_percent = 0.0
        memory_mb = 0.0
        if self._process is not None:
            with suppress(Exception):
                cpu_percent = float(self._process.cpu_percent(None))
            with suppress(Exception):
                memory_mb = float(self._process.memory_info().rss) / (1024 * 1024)
        pool_stats: dict[str, Any] = {}
        stats_method = getattr(self.executor, "connectors", {})
        if isinstance(stats_method, dict):
            for resource_id, connector in stats_method.items():
                with suppress(Exception):
                    pool_stats[resource_id] = connector.pool_stats().to_dict()
        try:
            self.registry.heartbeat_worker(
                self.worker_id,
                service_status=str(self.runtime_status["status"]),
                active_tasks=len(self._active),
                completed_tasks=self._completed_tasks,
                failed_tasks=self._failed_tasks,
                cpu_percent=cpu_percent,
                memory_mb=memory_mb,
                conductor_connected=self._conductor_connected,
                pool_stats=pool_stats,
                total_rows=self._rows_total,
                total_bytes=self._bytes_total,
                error_code=self._last_error_code,
            )
        except ComexError as exc:
            logger.warning("worker.heartbeat_failed", error_code=exc.code.value)

    async def _pending_reporter_loop(self) -> None:
        interval = max(0.5, min(5.0, self.config.supervisor.heartbeat_interval_seconds))
        while True:
            if self._version_blocked or self._compatibility_block_reason() is not None:
                await asyncio.sleep(interval)
                continue
            try:
                pending = self.registry.pending_updates(worker_id=self.worker_id, limit=20)
                for row in pending:
                    payload_raw = row.get("payload")
                    try:
                        payload = TaskResultPayload.model_validate(payload_raw)
                    except Exception:
                        self.registry.delete_pending_update(int(row["id"]))
                        continue
                    try:
                        await self.conductor.update_task(payload, claim_next=False)
                    except asyncio.CancelledError:
                        raise
                    except ResourceLimitError:
                        self.registry.delete_pending_update(int(row["id"]))
                        logger.warning(
                            "task.result_outbox_oversized_dropped",
                            task_id=payload.task_id,
                            error_code=ErrorCode.RESOURCE_LIMIT.value,
                        )
                        continue
                    except ComexError as exc:
                        self.registry.mark_pending_attempt(
                            int(row["id"]), error_code=exc.code.value
                        )
                        break
                    except Exception as exc:
                        self.registry.mark_pending_attempt(
                            int(row["id"]), error_code=ErrorCode.INTERNAL.value
                        )
                        logger.warning(
                            "worker.pending_report_failed",
                            error_type=type(exc).__name__,
                        )
                        break
                    self.registry.delete_pending_update(int(row["id"]))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("worker.pending_reporter_failed", error_type=type(exc).__name__)
            await asyncio.sleep(interval)

    async def _maintenance_loop(self) -> None:
        interval = max(10.0, self.config.limits.cleanup_interval_seconds)
        while True:
            try:
                await self._maintenance_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("worker.maintenance_failed", error_type=type(exc).__name__)
            try:
                await asyncio.wait_for(self._drain_event.wait(), timeout=interval)
                return
            except TimeoutError:
                continue

    async def _template_refresh_loop(self) -> None:
        source = self.template_source
        if source is None:
            return
        interval = float(self.config.host.template_refresh_seconds)
        while True:
            try:
                await asyncio.wait_for(self._drain_event.wait(), timeout=interval)
                return
            except TimeoutError:
                pass
            try:
                changed = await asyncio.to_thread(source.refresh)
                if changed:
                    logger.info("worker.templates_refreshed")
            except asyncio.CancelledError:
                raise
            except ComexError as exc:
                logger.warning(
                    "worker.template_refresh_failed",
                    error_code=exc.code.value,
                    retryable=exc.retryable,
                )
            except Exception as exc:
                logger.warning("worker.template_refresh_failed", error_type=type(exc).__name__)

    async def _maintenance_once(self) -> None:
        expired = self.registry.expired_artifacts(limit=100)
        for artifact in expired:
            try:
                await asyncio.to_thread(
                    self.executor.storage.delete,
                    artifact["destination_id"],
                    artifact["object_key"],
                )
            except ComexError:
                continue
            self.registry.delete_artifact_record(str(artifact["artifact_id"]))
        self.registry.prune_executions(older_than_days=self.config.limits.execution_retention_days)
        storage = getattr(self.executor, "storage", None)
        if storage is not None:
            await asyncio.to_thread(storage.cleanup_stale_staging)
