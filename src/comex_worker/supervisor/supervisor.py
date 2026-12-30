from __future__ import annotations

import asyncio
import os
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import structlog

from comex_worker.core.config import AppConfig, WorkerConfig, load_config
from comex_worker.core.constants import VERSION, WorkerState
from comex_worker.core.errors import (
    EXIT_CODES,
    ComexError,
    ConfigError,
    ConflictError,
    ErrorCode,
    NotFoundError,
    RequestValidationError,
    WorkerRuntimeError,
)
from comex_worker.core.identity import HostIdentity
from comex_worker.core.resilience import backoff_seconds
from comex_worker.credentials.rotate import CredentialProvider
from comex_worker.credentials.store import CredentialStore
from comex_worker.observability.logging import worker_log_file
from comex_worker.observability.metrics import compute_metrics, render_prometheus
from comex_worker.registry.store import Registry
from comex_worker.supervisor.control import (
    ControlServer,
    rotate_control_token,
)
from comex_worker.supervisor.heartbeat import (
    HeartbeatLoop,
    InstanceSnapshot,
    build_instance_snapshot,
    load_instance_credential,
)
from comex_worker.supervisor.lock import InstanceLock
from comex_worker.supervisor.status import build_host_status, build_worker_views

logger = structlog.get_logger(__name__)


class Supervisor:
    """Host supervisor for independent worker processes on one machine."""

    def __init__(
        self,
        config: AppConfig,
        identity: HostIdentity,
        config_path: Path,
        *,
        registry: Registry | None = None,
        credential_loader: Callable[[], Any | None] | None = None,
        heartbeat_client: Any | None = None,
        allow_restart: bool = False,
    ) -> None:
        self.config = config
        self.restart_config: AppConfig | None = None
        self._allow_restart = allow_restart
        self.identity = identity
        self.host_id = identity.host_id
        self.config_path = Path(config_path).expanduser().resolve()
        self.registry = registry or Registry(config.host.state_dir / "registry.sqlite3")
        self._lock = InstanceLock(config.host.state_dir / "supervisor.lock")
        self._shutdown_event = asyncio.Event()
        self._control_server: ControlServer | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        self._watchers: dict[str, asyncio.Task[None]] = {}
        self._started_at: dict[str, float] = {}
        self._next_restart: dict[str, float] = {}
        self._restart_attempts: dict[str, int] = {}
        self._expected_stop: set[str] = set()
        self._action_locks: dict[str, asyncio.Lock] = {}
        self._plugin_processes: dict[tuple[str, str], asyncio.subprocess.Process] = {}
        self._plugin_watchers: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._plugin_started_at: dict[tuple[str, str], float] = {}
        self._plugin_next_restart: dict[tuple[str, str], float] = {}
        self._plugin_restart_attempts: dict[tuple[str, str], int] = {}
        self._plugin_expected_stop: set[tuple[str, str]] = set()
        self._stopping = False
        self._shutdown_started = False
        self._credential_loader = credential_loader or (
            lambda: load_instance_credential(self.config)
        )
        self._live_heartbeat_credential = credential_loader is None
        self._heartbeat_client = heartbeat_client
        self._heartbeat_loop: HeartbeatLoop | None = None
        self._heartbeat_task: asyncio.Task[None] | None = None

    # ---- Lifecycle --------------------------------------------------------
    def request_shutdown(self) -> None:
        self.restart_config = None
        self._stopping = True
        self._shutdown_event.set()

    @staticmethod
    def install_signal_handlers(shutdown: Callable[[], None]) -> None:
        import signal

        loop = asyncio.get_running_loop()

        def handle(signum: int, _frame: Any) -> None:
            del signum
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(shutdown)

        for name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                signal.signal(sig, handle)
            except (ValueError, OSError):
                continue

    async def run(self) -> None:
        if not self._lock.acquire():
            raise ConflictError("Another supervisor already holds this host lock")
        try:
            self._validate_overrides(self.config)
            self.registry.upsert_host(
                self.host_id,
                hostname=self.identity.hostname,
                os_name=self.identity.os_name,
                pid=os.getpid(),
                version=VERSION,
                status="STARTING",
                started_at=time.time(),
            )
            for worker in self.config.workers:
                self.registry.ensure_worker(
                    worker.id,
                    worker_name=worker.name,
                    host_id=self.host_id,
                    task_types=list(worker.task_types),
                    concurrency=self._effective_concurrency(worker),
                )
            if self.config.supervisor.control_enabled:
                token = rotate_control_token(self.config.host.state_dir)
                self._control_server = ControlServer(
                    self,
                    token,
                    host=self.config.supervisor.control_host,
                    port=self.config.supervisor.control_port,
                    request_timeout_seconds=self.config.supervisor.shutdown_timeout_seconds + 60.0,
                )
                await self._control_server.start()
            self.registry.set_host_status(self.host_id, status="RUNNING")
            await self._ensure_workers()
            self._monitor_task = asyncio.create_task(self._monitor_loop())
            self._start_heartbeat()
            logger.info(
                "supervisor.started",
                host_id=self.host_id,
                workers=len(self.config.workers),
                control_port=self.config.supervisor.control_port
                if self.config.supervisor.control_enabled
                else None,
            )
            await self._shutdown_event.wait()
        finally:
            await self._shutdown()

    async def _shutdown(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        self._stopping = True
        self._shutdown_event.set()
        logger.info("supervisor.stopping")
        with suppress(Exception):
            self.registry.set_host_status(self.host_id, status="STOPPING")
        if self._control_server is not None:
            with suppress(Exception):
                await self._control_server.stop()
            self._control_server = None
        if self._monitor_task is not None:
            # Let an in-progress spawn register its process before taking the shutdown snapshot.
            await self._monitor_task
        if self._heartbeat_task is not None and not self._heartbeat_task.done():
            self._heartbeat_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._heartbeat_task
        await self._stop_all_processes()
        await self._stop_heartbeat()
        if self._lock.held:
            with suppress(ComexError):
                self.registry.set_host_status(self.host_id, status="STOPPED")
            self._lock.release()
        logger.info("supervisor.stopped")

    def _start_heartbeat(self) -> None:
        try:
            if self._live_heartbeat_credential:
                store = CredentialStore.default(self.config)
                credential = store.read()
                if credential is not None:
                    provider: Any = CredentialProvider.from_store(
                        store,
                        expected_worker_id=self.config.registration.worker_id,
                    )
                else:
                    provider = None
            else:
                credential = self._credential_loader()
                provider = (
                    credential
                    if isinstance(credential, CredentialProvider)
                    else (CredentialProvider(credential) if credential is not None else None)
                )
        except Exception as exc:
            logger.warning(
                "heartbeat.credential_unavailable",
                error_type=type(exc).__name__,
            )
            return
        if credential is None or provider is None:
            logger.info("heartbeat.disabled", reason="not_enrolled")
            return
        try:
            loop = HeartbeatLoop(
                self.config,
                provider,
                self._heartbeat_snapshot,
                client=self._heartbeat_client,
            )
        except Exception as exc:
            logger.error("heartbeat.start_failed", error_type=type(exc).__name__)
            return
        self._heartbeat_loop = loop
        self._heartbeat_task = asyncio.create_task(loop.run(), name="wm-heartbeat")
        logger.info(
            "heartbeat.started",
            worker_id=str(getattr(credential, "worker_id", "")),
            instance_id=getattr(self.config.host, "instance_id", None) or "default",
        )

    def _heartbeat_snapshot(self) -> InstanceSnapshot:
        workers, _controls = build_worker_views(self.config, self.registry)
        return build_instance_snapshot(
            self.config,
            workers,
            stopping=self._stopping,
            host_id=self.host_id,
        )

    def _notify_heartbeat(self) -> None:
        if self._heartbeat_loop is not None:
            self._heartbeat_loop.notify_state_change()

    async def _stop_heartbeat(self) -> None:
        loop = self._heartbeat_loop
        task = self._heartbeat_task
        self._heartbeat_loop = None
        self._heartbeat_task = None
        if loop is None:
            return
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        with suppress(Exception):
            await asyncio.wait_for(loop.run_once(), timeout=2.0)
        with suppress(Exception):
            await loop.aclose()

    async def _stop_all_processes(self) -> None:
        items = list(self._processes.items())
        plugin_items = list(self._plugin_processes.items())
        if not items and not plugin_items:
            return
        for worker_id, proc in items:
            if proc.returncode is None:
                self._expected_stop.add(worker_id)
                await self._send_control(proc, "STOP")
        for key, proc in plugin_items:
            if proc.returncode is None:
                self._plugin_expected_stop.add(key)
                await self._send_control(proc, "STOP")
        deadline = time.monotonic() + self.config.supervisor.shutdown_timeout_seconds + 5.0
        while time.monotonic() < deadline:
            if all(proc.returncode is not None for _worker_id, proc in items) and all(
                proc.returncode is not None for _key, proc in plugin_items
            ):
                break
            await asyncio.sleep(0.1)
        for worker_id, proc in items:
            if proc.returncode is None:
                self._expected_stop.add(worker_id)
                await self._terminate(proc)
        for key, proc in plugin_items:
            if proc.returncode is None:
                self._plugin_expected_stop.add(key)
                await self._terminate(proc)
        watchers = list(self._watchers.values()) + list(self._plugin_watchers.values())
        if watchers:
            with suppress(Exception):
                await asyncio.wait_for(
                    asyncio.gather(*watchers, return_exceptions=True), timeout=10.0
                )

    # ---- Spawn and watch --------------------------------------------------
    def _validate_overrides(self, config: AppConfig) -> None:
        total = 0
        for worker in config.workers:
            effective = self._effective_concurrency(worker)
            if effective < 1 or effective > 64:
                raise ConfigError(
                    f"Persisted concurrency override for {worker.id!r} is outside 1..64"
                )
            total += effective
        if total > config.supervisor.max_concurrent_tasks:
            raise ConfigError(
                "Persisted worker concurrency overrides exceed supervisor.max_concurrent_tasks; scale down before restarting"
            )

    def _effective_concurrency(self, worker: WorkerConfig) -> int:
        controls = self.registry.controls()
        override = controls.get(worker.id, {}).get("concurrency_override")
        if override is None:
            return worker.concurrency
        try:
            return int(override)
        except (TypeError, ValueError):
            return worker.concurrency

    def _schedule_restart(self, worker_id: str) -> float:
        attempts = self._restart_attempts.get(worker_id, 0)
        delay = backoff_seconds(
            attempts,
            initial=self.config.supervisor.restart_initial_seconds,
            maximum=self.config.supervisor.restart_max_seconds,
            jitter=0.2,
        )
        self._restart_attempts[worker_id] = attempts + 1
        self._next_restart[worker_id] = time.monotonic() + delay
        return delay

    def _action_lock(self, worker_id: str) -> asyncio.Lock:
        lock = self._action_locks.get(worker_id)
        if lock is None:
            lock = asyncio.Lock()
            self._action_locks[worker_id] = lock
        return lock

    def _installed_plugin_records(self) -> dict[str, dict[str, Any]]:
        from comex_worker.plugins.install import load_installed_plugins

        try:
            return load_installed_plugins(self.config.host.state_dir)
        except ComexError as exc:
            logger.warning("supervisor.plugin_records_unavailable", error_code=exc.code.value)
            return {}

    def _plugin_assignments(self, worker: WorkerConfig) -> list[tuple[str, dict[str, Any]]]:
        from comex_worker.plugins.install import record_task_types

        return [
            (plugin_id, record)
            for plugin_id, record in self._installed_plugin_records().items()
            if any(
                task_type in worker.task_types for task_type in record_task_types(record, plugin_id)
            )
        ]

    def _schedule_plugin_restart(self, key: tuple[str, str]) -> float:
        attempts = self._plugin_restart_attempts.get(key, 0)
        delay = backoff_seconds(
            attempts,
            initial=self.config.supervisor.restart_initial_seconds,
            maximum=self.config.supervisor.restart_max_seconds,
            jitter=0.2,
        )
        self._plugin_restart_attempts[key] = attempts + 1
        self._plugin_next_restart[key] = time.monotonic() + delay
        return delay

    async def _spawn_plugin_runner(
        self, worker: WorkerConfig, plugin_id: str, record: dict[str, Any]
    ) -> None:
        key = (worker.id, plugin_id)
        proc = self._plugin_processes.get(key)
        if proc is not None and proc.returncode is None:
            return
        command = [
            sys.executable,
            "-m",
            "comex_worker.plugins.runner",
            str(self.config_path),
            "--worker-id",
            worker.id,
            "--plugin-id",
            plugin_id,
            "--stdin-control",
        ]
        log_file = worker_log_file(self.config.logging.file, f"{worker.id}-plugin-{plugin_id}")
        if log_file is not None:
            command.extend(["--log-file", str(log_file)])
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=None,
            stderr=None,
            env=env,
            cwd=str(self.config_path.parent),
        )
        self._plugin_processes[key] = proc
        self._plugin_started_at[key] = time.monotonic()
        self._plugin_expected_stop.discard(key)
        watcher = asyncio.create_task(self._watch_plugin_runner(worker, plugin_id, proc))
        self._plugin_watchers[key] = watcher
        logger.info(
            "supervisor.plugin_runner_spawned",
            worker_id=worker.id,
            plugin_id=plugin_id,
            task_types=list(record.get("task_types") or []),
            pid=proc.pid,
        )

    async def _spawn_worker_plugins(self, worker: WorkerConfig) -> None:
        for plugin_id, record in self._plugin_assignments(worker):
            key = (worker.id, plugin_id)
            if key in self._plugin_processes:
                continue
            try:
                await self._spawn_plugin_runner(worker, plugin_id, record)
            except Exception as exc:
                delay = self._schedule_plugin_restart(key)
                logger.error(
                    "supervisor.plugin_runner_spawn_failed",
                    worker_id=worker.id,
                    plugin_id=plugin_id,
                    error_type=type(exc).__name__,
                    retry_delay_seconds=round(delay, 3),
                )

    async def _watch_plugin_runner(
        self,
        worker: WorkerConfig,
        plugin_id: str,
        proc: asyncio.subprocess.Process,
    ) -> None:
        key = (worker.id, plugin_id)
        try:
            code = await proc.wait()
        except asyncio.CancelledError:
            with suppress(Exception):
                if self._plugin_processes.get(key) is proc:
                    self._plugin_processes.pop(key, None)
                self._plugin_watchers.pop(key, None)
            raise
        if self._plugin_processes.get(key) is proc:
            self._plugin_processes.pop(key, None)
        self._plugin_started_at.pop(key, None)
        current_worker = next((item for item in self.config.workers if item.id == worker.id), None)
        assigned = current_worker is not None and plugin_id in {
            item_id for item_id, _record in self._plugin_assignments(current_worker)
        }
        expected = (
            self._stopping
            or key in self._plugin_expected_stop
            or self.registry.get_desired_state(worker.id) != "running"
            or not assigned
        )
        self._plugin_expected_stop.discard(key)
        if expected:
            self._plugin_restart_attempts.pop(key, None)
            self._plugin_next_restart.pop(key, None)
            logger.info(
                "supervisor.plugin_runner_stopped",
                worker_id=worker.id,
                plugin_id=plugin_id,
                exit_code=code,
            )
        else:
            attempts = self._plugin_restart_attempts.get(key, 0)
            delay = self._schedule_plugin_restart(key)
            logger.error(
                "supervisor.plugin_runner_crashed",
                worker_id=worker.id,
                plugin_id=plugin_id,
                exit_code=code,
                restart_delay_seconds=round(delay, 3),
                restart_attempt=attempts + 1,
            )
        self._plugin_watchers.pop(key, None)
        self._notify_heartbeat()

    async def _ensure_plugin_runners(self) -> None:
        from comex_worker.plugins.install import record_task_types

        records = self._installed_plugin_records()
        assigned: dict[tuple[str, str], tuple[WorkerConfig, dict[str, Any]]] = {}
        for worker in self.config.workers:
            for plugin_id, record in records.items():
                if any(
                    task_type in worker.task_types
                    for task_type in record_task_types(record, plugin_id)
                ):
                    assigned[(worker.id, plugin_id)] = (worker, record)
        for key, (worker, record) in assigned.items():
            if self._stopping:
                return
            if self.registry.get_desired_state(worker.id) != "running":
                continue
            if key in self._plugin_processes:
                continue
            if time.monotonic() < self._plugin_next_restart.get(key, 0.0):
                continue
            async with self._action_lock(worker.id):
                if key in self._plugin_processes:
                    continue
                if self.registry.get_desired_state(worker.id) != "running":
                    continue
                try:
                    await self._spawn_plugin_runner(worker, key[1], record)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    delay = self._schedule_plugin_restart(key)
                    logger.error(
                        "supervisor.plugin_runner_spawn_failed",
                        worker_id=worker.id,
                        plugin_id=key[1],
                        error_type=type(exc).__name__,
                        retry_delay_seconds=round(delay, 3),
                    )
        for key, proc in list(self._plugin_processes.items()):
            if key in assigned or proc.returncode is not None:
                continue
            self._plugin_expected_stop.add(key)
            await self._send_control(proc, "STOP")

    async def _stop_worker_plugin_runners(self, worker_id: str, *, command: str) -> None:
        keys = [key for key in self._plugin_processes if key[0] == worker_id]
        if not keys:
            return
        for key in keys:
            proc = self._plugin_processes.get(key)
            if proc is not None and proc.returncode is None:
                self._plugin_expected_stop.add(key)
                await self._send_control(proc, command)
        deadline = time.monotonic() + self.config.supervisor.shutdown_timeout_seconds + 5.0
        while time.monotonic() < deadline:
            if all(
                (self._plugin_processes.get(key) is None)
                or self._plugin_processes[key].returncode is not None
                for key in keys
            ):
                break
            await asyncio.sleep(0.1)
        for key in keys:
            proc = self._plugin_processes.get(key)
            if proc is not None and proc.returncode is None:
                self._plugin_expected_stop.add(key)
                await self._terminate(proc)
        for key in keys:
            watcher = self._plugin_watchers.get(key)
            if watcher is not None:
                with suppress(Exception):
                    await asyncio.gather(watcher, return_exceptions=True)
            self._plugin_restart_attempts.pop(key, None)
            self._plugin_next_restart.pop(key, None)
            self._plugin_expected_stop.discard(key)

    async def _spawn_worker(self, worker: WorkerConfig) -> None:
        effective = self._effective_concurrency(worker)
        self.registry.ensure_worker(
            worker.id,
            worker_name=worker.name,
            host_id=self.host_id,
            task_types=list(worker.task_types),
            concurrency=effective,
        )
        command = [
            sys.executable,
            "-m",
            "comex_worker.runtime.worker_process",
            str(self.config_path),
            "--worker-id",
            worker.id,
            "--host-id",
            self.host_id,
            "--concurrency",
            str(effective),
            "--stdin-control",
        ]
        log_file = worker_log_file(self.config.logging.file, worker.id)
        if log_file is not None:
            command.extend(["--log-file", str(log_file)])
        env = dict(os.environ)
        env["PYTHONUNBUFFERED"] = "1"
        proc = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=None,
            stderr=None,
            env=env,
            cwd=str(self.config_path.parent),
        )
        self._processes[worker.id] = proc
        self._started_at[worker.id] = time.monotonic()
        self._expected_stop.discard(worker.id)
        self.registry.prepare_worker_launch(worker.id, pid=proc.pid, concurrency=effective)
        watcher = asyncio.create_task(self._watch_worker(worker, proc, effective))
        self._watchers[worker.id] = watcher
        await self._spawn_worker_plugins(worker)
        self._notify_heartbeat()
        logger.info(
            "supervisor.worker_spawned",
            worker_id=worker.id,
            pid=proc.pid,
            concurrency=effective,
        )

    async def _watch_worker(
        self, worker: WorkerConfig, proc: asyncio.subprocess.Process, effective: int
    ) -> None:
        del effective
        worker_id = worker.id
        try:
            code = await proc.wait()
        except asyncio.CancelledError:
            with suppress(Exception):
                if self._processes.get(worker_id) is proc:
                    self._processes.pop(worker_id, None)
                self._watchers.pop(worker_id, None)
            raise
        if self._processes.get(worker_id) is proc:
            self._processes.pop(worker_id, None)
        self._started_at.pop(worker_id, None)
        expected = (
            self._stopping
            or worker_id in self._expected_stop
            or self.registry.get_desired_state(worker_id) != "running"
        )
        self._expected_stop.discard(worker_id)
        if expected:
            self._restart_attempts.pop(worker_id, None)
            self._next_restart.pop(worker_id, None)
            with suppress(ComexError):
                if code == 0:
                    self.registry.set_worker_status(
                        worker_id,
                        WorkerState.STOPPED.value,
                        process_alive=False,
                        clear_error=True,
                        last_heartbeat=time.time(),
                    )
                else:
                    self.registry.set_worker_status(
                        worker_id,
                        WorkerState.STOPPED.value,
                        process_alive=False,
                        error_code=ErrorCode.WORKER_RUNTIME.value,
                        last_heartbeat=time.time(),
                    )
            logger.info("supervisor.worker_stopped", worker_id=worker_id, exit_code=code)
        elif code == EXIT_CODES[ErrorCode.CONFIG]:
            # Config/validation exit codes (2) are deterministic: retrying the
            # child would crash-loop forever until an operator fixes the env.
            self._restart_attempts.pop(worker_id, None)
            self._next_restart.pop(worker_id, None)
            with suppress(ComexError):
                self.registry.set_desired_state(worker_id, "stopped")
                self.registry.set_worker_status(
                    worker_id,
                    WorkerState.CRASHED.value,
                    process_alive=False,
                    error_code=ErrorCode.CONFIG.value,
                )
            logger.error(
                "supervisor.worker_failed_permanently",
                worker_id=worker_id,
                exit_code=code,
                error_code=ErrorCode.CONFIG.value,
            )
        else:
            attempts = self._restart_attempts.get(worker_id, 0)
            delay = self._schedule_restart(worker_id)
            with suppress(ComexError):
                self.registry.set_worker_status(
                    worker_id,
                    WorkerState.CRASHED.value,
                    process_alive=False,
                    error_code=ErrorCode.WORKER_RUNTIME.value,
                    restart_count=attempts + 1,
                )
            logger.error(
                "supervisor.worker_crashed",
                worker_id=worker_id,
                exit_code=code,
                restart_delay_seconds=round(delay, 3),
                restart_attempt=attempts + 1,
            )
        self._watchers.pop(worker_id, None)
        self._notify_heartbeat()

    async def _monitor_loop(self) -> None:
        interval = max(0.5, self.config.supervisor.heartbeat_interval_seconds)
        while not self._stopping:
            try:
                self._heartbeat_host()
                self._mark_stale_workers()
                self._reset_stable_attempts()
                await self._ensure_workers()
                await self._ensure_plugin_runners()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("supervisor.monitor_iteration_failed", error_type=type(exc).__name__)
            try:
                await asyncio.wait_for(self._shutdown_event.wait(), timeout=interval)
                return
            except TimeoutError:
                continue

    def _heartbeat_host(self) -> None:
        try:
            self.registry.heartbeat_host(self.host_id, status="RUNNING")
        except ComexError as exc:
            logger.warning("supervisor.host_heartbeat_failed", error_code=exc.code.value)

    def _mark_stale_workers(self) -> None:
        now = time.time()
        for worker in self.config.workers:
            if worker.id not in self._processes:
                continue
            row = self.registry.get_worker(worker.id)
            if row is None:
                continue
            last = row.get("last_heartbeat")
            status = str(row.get("service_status") or "")
            if (
                last is not None
                and now - float(last) > self.config.supervisor.heartbeat_stale_seconds
                and status
                not in {
                    WorkerState.UNHEALTHY.value,
                    WorkerState.DRAINING.value,
                    WorkerState.STOPPING.value,
                    WorkerState.STOPPED.value,
                    WorkerState.CRASHED.value,
                }
            ):
                try:
                    self.registry.set_worker_status(
                        worker.id,
                        WorkerState.UNHEALTHY.value,
                        error_code=ErrorCode.WORKER_RUNTIME.value,
                    )
                    logger.warning(
                        "supervisor.worker_unhealthy",
                        worker_id=worker.id,
                        heartbeat_age_seconds=round(now - float(last), 3),
                    )
                except ComexError as exc:
                    logger.warning(
                        "supervisor.stale_mark_failed",
                        worker_id=worker.id,
                        error_code=exc.code.value,
                    )

    def _reset_stable_attempts(self) -> None:
        now = time.monotonic()
        for worker_id, started in list(self._started_at.items()):
            if (
                self._restart_attempts.get(worker_id, 0)
                and worker_id in self._processes
                and now - started >= self.config.supervisor.stable_seconds
            ):
                self._restart_attempts[worker_id] = 0
                self._next_restart.pop(worker_id, None)
                logger.info("supervisor.worker_stable", worker_id=worker_id)
        for key, started in list(self._plugin_started_at.items()):
            if (
                self._plugin_restart_attempts.get(key, 0)
                and key in self._plugin_processes
                and now - started >= self.config.supervisor.stable_seconds
            ):
                self._plugin_restart_attempts[key] = 0
                self._plugin_next_restart.pop(key, None)
                logger.info(
                    "supervisor.plugin_runner_stable",
                    worker_id=key[0],
                    plugin_id=key[1],
                )

    async def _ensure_workers(self) -> None:
        for worker in self.config.workers:
            if self._stopping:
                return
            if worker.id in self._processes:
                continue
            if self.registry.get_desired_state(worker.id) != "running":
                continue
            if time.monotonic() < self._next_restart.get(worker.id, 0.0):
                continue
            async with self._action_lock(worker.id):
                if self._stopping:
                    return
                if worker.id in self._processes:
                    continue
                if self.registry.get_desired_state(worker.id) != "running":
                    continue
                try:
                    await self._spawn_worker(worker)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    delay = self._schedule_restart(worker.id)
                    logger.error(
                        "supervisor.spawn_failed",
                        worker_id=worker.id,
                        error_type=type(exc).__name__,
                        retry_delay_seconds=round(delay, 3),
                    )

    # ---- Process control helpers -----------------------------------------
    async def _send_control(self, proc: asyncio.subprocess.Process, command: str) -> None:
        stdin = proc.stdin
        if stdin is None:
            return
        try:
            stdin.write(f"{command}\n".encode("ascii"))
            await stdin.drain()
        except (ConnectionError, BrokenPipeError, ProcessLookupError, RuntimeError):
            pass

    async def _wait_exit(self, proc: asyncio.subprocess.Process, timeout: float) -> bool:
        if proc.returncode is not None:
            return True
        try:
            await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=timeout)
            return True
        except TimeoutError:
            return proc.returncode is not None

    async def _terminate(self, proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        with suppress(ProcessLookupError):
            proc.terminate()
        if await self._wait_exit(proc, timeout=5.0):
            return
        with suppress(ProcessLookupError):
            proc.kill()
        await self._wait_exit(proc, timeout=3.0)

    async def _await_watcher(self, worker_id: str) -> None:
        watcher = self._watchers.get(worker_id)
        if watcher is not None and watcher is not asyncio.current_task():
            with suppress(Exception):
                await asyncio.gather(watcher, return_exceptions=True)

    async def _await_plugin_watcher(self, key: tuple[str, str]) -> None:
        watcher = self._plugin_watchers.get(key)
        if watcher is not None and watcher is not asyncio.current_task():
            with suppress(Exception):
                await asyncio.gather(watcher, return_exceptions=True)

    def _require_worker(self, worker_id: str) -> WorkerConfig:
        try:
            return self.config.worker(worker_id)
        except ConfigError as exc:
            raise NotFoundError(f"Unknown worker {worker_id!r}") from exc

    # ---- Control actions --------------------------------------------------
    async def _start_worker_locked(self, worker: WorkerConfig) -> None:
        self.registry.set_desired_state(worker.id, "running")
        self._restart_attempts.pop(worker.id, None)
        self._next_restart.pop(worker.id, None)
        proc = self._processes.get(worker.id)
        if proc is not None and proc.returncode is None:
            return
        if proc is not None:
            await self._wait_exit(proc, timeout=0.1)
        await self._await_watcher(worker.id)
        if worker.id in self._processes:
            return
        try:
            await self._spawn_worker(worker)
        except Exception as exc:
            self._schedule_restart(worker.id)
            raise WorkerRuntimeError("Failed to start worker process") from exc
        self._notify_heartbeat()

    async def _stop_worker_locked(self, worker: WorkerConfig, *, command: str) -> None:
        self.registry.set_desired_state(worker.id, "stopped")
        self._restart_attempts.pop(worker.id, None)
        self._next_restart.pop(worker.id, None)
        proc = self._processes.get(worker.id)
        if proc is not None and proc.returncode is None:
            self._expected_stop.add(worker.id)
            await self._send_control(proc, command)
            self._notify_heartbeat()
            exited = await self._wait_exit(
                proc, timeout=self.config.supervisor.shutdown_timeout_seconds + 5.0
            )
            if not exited:
                await self._terminate(proc)
        await self._await_watcher(worker.id)
        await self._stop_worker_plugin_runners(worker.id, command=command)
        if worker.id not in self._processes:
            with suppress(ComexError):
                self.registry.set_worker_status(
                    worker.id,
                    WorkerState.STOPPED.value,
                    process_alive=False,
                )

    async def start_worker(self, worker_id: str) -> dict[str, Any]:
        worker = self._require_worker(worker_id)
        async with self._action_lock(worker_id):
            await self._start_worker_locked(worker)
        return self._worker_view(worker_id)

    async def stop_worker(self, worker_id: str) -> dict[str, Any]:
        worker = self._require_worker(worker_id)
        async with self._action_lock(worker_id):
            await self._stop_worker_locked(worker, command="STOP")
        return self._worker_view(worker_id)

    async def drain_worker(self, worker_id: str) -> dict[str, Any]:
        worker = self._require_worker(worker_id)
        async with self._action_lock(worker_id):
            await self._stop_worker_locked(worker, command="DRAIN")
        return self._worker_view(worker_id)

    async def restart_worker(self, worker_id: str) -> dict[str, Any]:
        worker = self._require_worker(worker_id)
        async with self._action_lock(worker_id):
            await self._stop_worker_locked(worker, command="STOP")
            await self._start_worker_locked(worker)
        return self._worker_view(worker_id)

    async def scale_worker(self, worker_id: str, concurrency: int) -> dict[str, Any]:
        worker = self._require_worker(worker_id)
        if isinstance(concurrency, bool) or not isinstance(concurrency, int):
            raise RequestValidationError("concurrency must be an integer")
        if concurrency < 1 or concurrency > 64:
            raise RequestValidationError("concurrency must be between 1 and 64")
        async with self._action_lock(worker_id):
            total = concurrency + sum(
                self._effective_concurrency(other)
                for other in self.config.workers
                if other.id != worker_id
            )
            if total > self.config.supervisor.max_concurrent_tasks:
                raise ConflictError("Requested concurrency exceeds supervisor.max_concurrent_tasks")
            self.registry.set_concurrency_override(worker_id, concurrency)
            self.registry.ensure_worker(
                worker_id,
                worker_name=worker.name,
                host_id=self.host_id,
                task_types=list(worker.task_types),
                concurrency=concurrency,
            )
            running = worker_id in self._processes
            desired = self.registry.get_desired_state(worker_id)
            if running and desired == "running":
                await self._stop_worker_locked(worker, command="STOP")
                await self._start_worker_locked(worker)
            elif not running and desired == "running":
                await self._start_worker_locked(worker)
        return self._worker_view(worker_id)

    def _worker_view(self, worker_id: str) -> dict[str, Any]:
        status = build_host_status(
            self.config,
            self.registry,
            identity=self.identity,
            supervisor_running=True,
        )
        for worker in status["workers"]:
            if worker["worker_id"] == worker_id:
                return dict(worker)
        raise NotFoundError(f"Unknown worker {worker_id!r}")

    # ---- Control backend --------------------------------------------------
    async def status(self) -> dict[str, Any]:
        return build_host_status(
            self.config,
            self.registry,
            identity=self.identity,
            supervisor_running=True,
        )

    async def shutdown(self) -> None:
        self.request_shutdown()

    async def restart(self) -> None:
        if not self._allow_restart:
            raise ConflictError(
                "This supervisor is service-managed; use 'comex-worker service restart'"
            )
        config = await asyncio.to_thread(load_config, self.config_path)
        if self._stopping or any(lock.locked() for lock in self._action_locks.values()):
            raise ConflictError(
                "Supervisor is stopping or applying a worker action; retry when idle"
            )
        if (
            config.host.state_dir != self.config.host.state_dir
            or config.host.id != self.config.host.id
            or config.host.instance_id != self.config.host.instance_id
            or not config.supervisor.control_enabled
            or config.supervisor.control_port != self.config.supervisor.control_port
        ):
            raise ConflictError(
                "Stop and start the supervisor through its launcher to change its identity, state directory, or control listener"
            )
        self._validate_overrides(config)
        self.restart_config = config
        self._stopping = True
        self._shutdown_event.set()

    async def restart_plugin(self, plugin_id: str) -> dict[str, Any]:
        from comex_worker.plugins.install import record_task_types

        if self._stopping:
            raise ConflictError("Supervisor is stopping; retry once it is running")
        record = self._installed_plugin_records().get(plugin_id)
        if record is None:
            raise NotFoundError(f"Plugin {plugin_id!r} is not installed")
        config = await asyncio.to_thread(load_config, self.config_path)
        if (
            config.host.state_dir != self.config.host.state_dir
            or config.host.id != self.config.host.id
            or config.host.instance_id != self.config.host.instance_id
        ):
            raise ConflictError(
                "Stop and start the supervisor through its launcher to change its identity, "
                "state directory, or control listener"
            )
        self._validate_overrides(config)
        task_types = record_task_types(record, plugin_id)
        self.config = config
        restarted_workers: list[str] = []
        for worker in config.workers:
            key = (worker.id, plugin_id)
            assigned = any(task_type in worker.task_types for task_type in task_types)
            if not assigned and key not in self._plugin_processes:
                continue
            async with self._action_lock(worker.id):
                proc = self._plugin_processes.get(key)
                if proc is not None and proc.returncode is None:
                    self._plugin_expected_stop.add(key)
                    await self._send_control(proc, "STOP")
                    exited = await self._wait_exit(
                        proc, timeout=config.supervisor.shutdown_timeout_seconds + 5.0
                    )
                    if not exited:
                        await self._terminate(proc)
                await self._await_plugin_watcher(key)
                self._plugin_restart_attempts.pop(key, None)
                self._plugin_next_restart.pop(key, None)
                self._plugin_expected_stop.discard(key)
                if assigned and self.registry.get_desired_state(worker.id) == "running":
                    await self._spawn_plugin_runner(worker, plugin_id, record)
                    restarted_workers.append(worker.id)
        self._notify_heartbeat()
        return {
            "plugin_id": plugin_id,
            "restarted_workers": restarted_workers,
            "task_types": task_types,
        }

    async def metrics(self) -> str:
        status = await self.status()
        snapshot = await asyncio.to_thread(
            compute_metrics, self.config, self.registry, status["workers"]
        )
        return render_prometheus(snapshot)

    async def action(self, action: str, worker_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self._stopping:
            raise ConflictError("Supervisor is stopping; retry once it is running")
        self._require_worker(worker_id)
        if action == "scale":
            if set(payload) != {"concurrency"}:
                raise RequestValidationError('scale requires JSON body {"concurrency": <int>}')
            worker = await self.scale_worker(worker_id, payload["concurrency"])
        elif action in {"start", "stop", "restart", "drain"}:
            if payload:
                raise RequestValidationError("This control action takes no request body")
            if action == "start":
                worker = await self.start_worker(worker_id)
            elif action == "stop":
                worker = await self.stop_worker(worker_id)
            elif action == "restart":
                worker = await self.restart_worker(worker_id)
            else:
                worker = await self.drain_worker(worker_id)
        else:
            raise NotFoundError("Unknown control action")
        return {"action": action, "worker": worker}
