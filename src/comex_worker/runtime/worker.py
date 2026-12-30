from __future__ import annotations

import asyncio
import os
import threading
from contextlib import suppress
from typing import Any, Literal, TextIO

import psutil
import structlog

from comex_worker.conductor.client import ConductorClient
from comex_worker.core.config import AppConfig, WorkerConfig
from comex_worker.core.constants import (
    COMPATIBILITY_GUIDANCE,
    VERSION,
    WorkerState,
)
from comex_worker.core.errors import (
    ComexError,
    ErrorCode,
    WorkerRuntimeError,
)
from comex_worker.credentials.rotate import CredentialProvider
from comex_worker.credentials.store import CredentialStore
from comex_worker.observability.tracing import TracingHandle
from comex_worker.registry.store import Registry
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.templates import TemplateRegistry, load_templates
from comex_worker.security.worker_management import ManagedTemplateSource
from comex_worker.storage.manager import StorageManager
from comex_worker.supervisor.heartbeat import (
    HeartbeatLoop,
    HeartbeatStateStore,
    InstanceSnapshot,
    claiming_block_reason,
    clear_runtime_compatibility_state,
    read_heartbeat_state,
    write_runtime_compatibility_state,
)

logger = structlog.get_logger(__name__)


class WorkerRuntime:
    """Worker process lifecycle, heartbeat and maintenance; task work runs in plugin runners."""

    def __init__(
        self,
        config: AppConfig,
        worker_id: str,
        host_id: str,
        *,
        registry: Registry | None = None,
        conductor: Any | None = None,
        secrets: SecretResolver | None = None,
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
        self.storage = StorageManager(config, self.secrets)
        self.template_source: TemplateRegistry | None = None
        if config.host.template_source == "worker_management":
            source = ManagedTemplateSource(config, worker_id)
            source.load_or_refresh()
            self.template_source = source
        else:
            queries_dir = config.host.queries_dir or (config.host.state_dir / "queries")
            self.template_source = load_templates(queries_dir, config.sql_policies)
        self._drain_event = asyncio.Event()
        self._drain_requested = False
        self._stopping = False
        self._loop_ready = False
        self._conductor_connected = False
        self._last_error_code: str | None = None
        self._version_blocked = False
        self._compatibility_reason: str | None = None
        self._active: set[asyncio.Task[None]] = set()
        self._completed_tasks = 0
        self._failed_tasks = 0
        self._rows_total = 0
        self._bytes_total = 0
        self._process: psutil.Process | None = None
        self._control_attached = False
        self._heartbeat_task: asyncio.Task[None] | None = None
        self._conductor_heartbeat_loop: HeartbeatLoop | None = None
        self._conductor_heartbeat_task: asyncio.Task[None] | None = None
        self._maintenance_task: asyncio.Task[None] | None = None
        self._template_refresh_task: asyncio.Task[None] | None = None
        self.tracing = TracingHandle(config.tracing)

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
            concurrency=self.concurrency,
            version=VERSION,
        )
        self._heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        self._start_conductor_heartbeat()
        self._maintenance_task = asyncio.create_task(self._maintenance_loop())
        if self.template_source is not None:
            self._template_refresh_task = asyncio.create_task(self._template_refresh_loop())
        status_task = asyncio.create_task(self._status_loop())
        drain_waiter = asyncio.create_task(self._drain_event.wait())
        try:
            done, _ = await asyncio.wait(
                {status_task, drain_waiter}, return_when=asyncio.FIRST_COMPLETED
            )
            if status_task in done:
                exc = status_task.exception() if not status_task.cancelled() else None
                if exc is not None:
                    logger.error("worker.status_loop_failed", error_type=type(exc).__name__)
                    self._last_error_code = ErrorCode.INTERNAL.value
                    self._drain_requested = True
                    self._drain_event.set()
            if not status_task.done():
                status_task.cancel()
                with suppress(asyncio.CancelledError):
                    await status_task
            if not drain_waiter.done():
                drain_waiter.cancel()
                with suppress(asyncio.CancelledError):
                    await drain_waiter
        finally:
            self._drain_requested = True
            self._drain_event.set()
            if not status_task.done():
                status_task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await status_task
            if not drain_waiter.done():
                drain_waiter.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await drain_waiter
            await self._shutdown()
            structlog.contextvars.unbind_contextvars("host_id", "worker_id")

    async def _shutdown(self) -> None:
        self._stopping = True
        self.runtime_status["status"] = WorkerState.STOPPING.value
        if self._conductor_heartbeat_loop is not None:
            self._conductor_heartbeat_loop.stop()
        if self._conductor_heartbeat_task is not None and not self._conductor_heartbeat_task.done():
            self._conductor_heartbeat_task.cancel()
        for background in (
            self._heartbeat_task,
            self._maintenance_task,
            self._template_refresh_task,
        ):
            if background is not None and not background.done():
                background.cancel()
        backgrounds = [
            task
            for task in (
                self._heartbeat_task,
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

    # ---- Status loop ------------------------------------------------------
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

    async def _status_loop(self) -> None:
        while not self._drain_requested:
            reason = self._compatibility_block_reason()
            if reason is not None:
                self._apply_compatibility_block(reason)
                await self._sleep_or_drain(1.0)
                continue
            was_blocked = self._compatibility_reason is not None
            self._clear_compatibility_block()
            self._loop_ready = True
            self._conductor_connected = True
            self._last_error_code = None
            self.runtime_status["status"] = self._compute_status()
            self.runtime_status["conductor_connected"] = True
            if was_blocked:
                self._push_heartbeat()
            await self._sleep_or_drain(1.0)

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
        return WorkerState.IDLE.value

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
        states: dict[str, Literal["starting", "running", "draining", "degraded", "stopped"]] = {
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
        try:
            self.registry.heartbeat_worker(
                self.worker_id,
                service_status=str(self.runtime_status["status"]),
                active_tasks=0,
                completed_tasks=self._completed_tasks,
                failed_tasks=self._failed_tasks,
                cpu_percent=cpu_percent,
                memory_mb=memory_mb,
                conductor_connected=self._conductor_connected,
                pool_stats={},
                total_rows=self._rows_total,
                total_bytes=self._bytes_total,
                error_code=self._last_error_code,
            )
        except ComexError as exc:
            logger.warning("worker.heartbeat_failed", error_code=exc.code.value)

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
        if source is None or not isinstance(source, ManagedTemplateSource):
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
                    self.storage.delete,
                    artifact["destination_id"],
                    artifact["object_key"],
                )
            except ComexError:
                continue
            self.registry.delete_artifact_record(str(artifact["artifact_id"]))
        self.registry.prune_executions(older_than_days=self.config.limits.execution_retention_days)
        await asyncio.to_thread(self.storage.cleanup_stale_staging)
