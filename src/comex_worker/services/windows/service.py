from __future__ import annotations

import asyncio
import sys
from contextlib import suppress
from typing import Any

import structlog

if sys.platform == "win32":  # pragma: no cover - exercised on Windows
    import servicemanager
    import win32event
    import win32service
    import win32serviceutil

    class ComexWorkerService(win32serviceutil.ServiceFramework):
        # pywin32 uses this as the Event Log source name; the SCM service name for
        # each instance is passed to SvcDoRun as args[0].
        _svc_name_ = "ComEx-Worker"
        _svc_display_name_ = "ComEx Worker Supervisor"
        _svc_description_ = "ComEx secure outbound worker supervisor"

        def __init__(self, args: list[str]) -> None:
            self.service_name = args[0] if args else ""
            super().__init__(args)
            self.hWaitStop = win32event.CreateEvent(None, 0, 0, None)
            self._loop: asyncio.AbstractEventLoop | None = None
            self._supervisor: Any = None
            self._stop_requested = False

        def SvcStop(self) -> None:
            self.ReportServiceStatus(win32service.SERVICE_STOP_PENDING, waitHint=60000)
            self._stop_requested = True
            if self._loop is not None and self._supervisor is not None:
                with suppress(RuntimeError):
                    self._loop.call_soon_threadsafe(self._supervisor.request_shutdown)
            win32event.SetEvent(self.hWaitStop)

        def SvcDoRun(self) -> None:
            from comex_worker.core.config import load_config
            from comex_worker.core.errors import ComexError
            from comex_worker.core.identity import load_or_create_host_identity
            from comex_worker.observability.logging import configure_logging
            from comex_worker.services.windows.scm import resolve_service_config_path
            from comex_worker.supervisor.supervisor import Supervisor

            servicemanager.LogMsg(
                servicemanager.EVENTLOG_INFORMATION_TYPE,
                servicemanager.PYS_SERVICE_STARTED,
                (self._svc_name_, ""),
            )
            try:
                config_path = resolve_service_config_path(self.service_name)
                config = load_config(config_path)
                configure_logging(
                    level=config.logging.level,
                    log_file=config.logging.file,
                    rotation_mb=config.logging.rotation_mb,
                    backup_count=config.logging.backup_count,
                    event_log=config.logging.event_log,
                )
                structlog.contextvars.bind_contextvars(
                    instance_id=config.host.instance_id,
                    service_name=self.service_name,
                )

                async def runner() -> None:
                    loop = asyncio.get_running_loop()
                    self._loop = loop
                    identity = load_or_create_host_identity(
                        config.host.state_dir, configured_id=config.host.id
                    )
                    supervisor = Supervisor(config, identity, config_path)
                    self._supervisor = supervisor
                    if self._stop_requested:
                        supervisor.request_shutdown()
                    await supervisor.run()

                asyncio.run(runner())
            except ComexError as exc:
                # Re-raise so the pywin32 host reports a non-zero service error and
                # SCM recovery actions apply to fatal startup failures.
                servicemanager.LogErrorMsg(
                    f"ComEx Worker service failed: {exc.code.value}: {exc.message}"
                )
                raise
            except Exception as exc:
                servicemanager.LogErrorMsg(
                    f"ComEx Worker service failed unexpectedly ({type(exc).__name__})"
                )
                raise

else:  # pragma: no cover - non-Windows placeholder

    class ComexWorkerService:
        _svc_name_ = "ComEx-Worker"
        _svc_display_name_ = "ComEx Worker Supervisor"
        _svc_description_ = "ComEx secure outbound worker supervisor"

        def __init__(self, args: list[str]) -> None:
            del args
            raise RuntimeError("Windows service runtime is only available on Windows")
