from __future__ import annotations

import asyncio
import concurrent.futures
import queue
import ssl
import threading
import time
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import suppress
from typing import Any

from comex_worker.connectors.base import PoolStats, QueryBatch, QueryTimings, SqlConnector
from comex_worker.connectors.mssql.types import map_description
from comex_worker.core.config import ResourceConfig
from comex_worker.core.errors import (
    AuthenticationError,
    AuthorizationError,
    ComexError,
    DatabaseConnectionError,
    QueryTimeoutError,
    SqlExecutionError,
    TlsError,
)
from comex_worker.security.secrets import SecretResolver

PROBE_SQL = "SELECT CAST(1 AS int)"
_PUT_MAX_BLOCK_SECONDS = 0.25


def build_connection_string(config: ResourceConfig, password: str | None) -> str:
    trust_server_certificate = "yes" if config.trust_server_certificate else "no"
    parts = [
        f"DRIVER={{{config.driver}}}",
        f"SERVER=tcp:{config.server},{config.port}",
        f"DATABASE={config.database}",
        "APP=ComEx-Worker",
        "Encrypt=yes",
        f"TrustServerCertificate={trust_server_certificate}",
        f"Connection Timeout={config.connect_timeout_seconds}",
    ]
    if config.authentication == "integrated":
        parts.append("Trusted_Connection=yes")
    else:
        parts.append(f"UID={config.username}")
        parts.append(f"PWD={password or ''}")
    return ";".join(parts) + ";"


def _error_text(exc: BaseException) -> tuple[str, str]:
    args = getattr(exc, "args", ())
    sqlstate = getattr(exc, "sqlstate", None)
    if not sqlstate and args and isinstance(args[0], str):
        sqlstate = args[0]
    text = " ".join(str(item) for item in args)
    return (str(sqlstate or "").upper(), f"{text} {exc}".lower())


def map_db_error(exc: BaseException) -> ComexError:
    """Map a driver/runtime error to a safe, classified ComexError."""
    if isinstance(exc, ComexError):
        return exc
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return QueryTimeoutError("SQL query timed out")
    if isinstance(exc, ssl.SSLError):
        return TlsError("SQL Server TLS certificate validation failed")
    if isinstance(exc, ConnectionError):
        return DatabaseConnectionError("Unable to connect to SQL Server")
    if isinstance(exc, PermissionError):
        return AuthorizationError("Database permission denied")
    sqlstate, text = _error_text(exc)
    if any(
        marker in text
        for marker in (
            "certificate verify failed",
            "certificate chain",
            "certificate is not trusted",
            "certificate validation failed",
            "ssl provider",
            "ssl routines",
            "tls certificate",
        )
    ):
        return TlsError(
            "SQL Server TLS certificate validation failed; install the approved CA in the OS trust store"
        )
    if any(
        marker in text
        for marker in ("login failed", "authentication failed", "invalid credentials", "18456")
    ) or sqlstate.startswith("28000"):
        return AuthenticationError("SQL Server authentication failed")
    if any(
        marker in text
        for marker in (
            "permission denied",
            "not have permission",
            "authorization failed",
            "access denied",
        )
    ):
        return AuthorizationError("Database permission denied")
    if "query timeout expired" in text or ("timeout expired" in text and sqlstate == "HYT00"):
        return QueryTimeoutError("SQL query timed out")
    if sqlstate == "HYT00" or "query timeout" in text:
        return QueryTimeoutError("SQL query timed out")
    if "deadlock" in text or "1205" in text:
        return SqlExecutionError(
            "SQL execution failed due to a transient database conflict", retryable=True
        )
    if sqlstate.startswith("08") or any(
        marker in text
        for marker in (
            "tcp provider",
            "unable to connect",
            "server is not found",
            "network-related",
            "communication link",
            "login timeout expired",
            "connection failed",
            "connection is busy",
            "transport-level error",
        )
    ):
        return DatabaseConnectionError("Unable to connect to SQL Server")
    return SqlExecutionError("SQL execution failed")


class _ActiveQuery:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cursor: Any = None

    def set_cursor(self, cursor: Any) -> None:
        with self._lock:
            self._cursor = cursor

    def clear(self) -> None:
        with self._lock:
            self._cursor = None

    def cancel(self) -> None:
        with self._lock:
            cursor = self._cursor
            if cursor is not None:
                cancel = getattr(cursor, "cancel", None)
                if callable(cancel):
                    with suppress(Exception):
                        cancel()


class MSSQLConnector(SqlConnector):
    supports_pagination = True

    def __init__(
        self,
        resource_id: str,
        config: ResourceConfig,
        secrets: SecretResolver,
        *,
        connect_factory: Callable[..., Any] | None = None,
    ) -> None:
        if config.type != "mssql":
            raise ValueError("MSSQLConnector requires an mssql resource")
        self.resource_id = resource_id
        self._config = config
        self._secrets = secrets
        self._connect_factory = connect_factory
        self._max = config.pool.max_connections
        self._idle: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=self._max)
        self._lock = threading.Lock()
        self._created = 0
        self._in_use = 0
        self._closed = False
        self._executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=self._max, thread_name_prefix=f"mssql-{resource_id}"
        )

    # ---- Pool -------------------------------------------------------------
    def _default_connect(self, conn_str: str) -> Any:
        try:
            import pyodbc
        except Exception as exc:
            raise DatabaseConnectionError(
                "Microsoft ODBC Driver 18 / pyodbc is unavailable"
            ) from exc
        return pyodbc.connect(
            conn_str,
            timeout=self._config.connect_timeout_seconds,
            autocommit=True,
        )

    def _new_connection(self) -> Any:
        password = (
            self._secrets.resolve(self._config.password_ref, label="resource.password_ref")
            if self._config.authentication == "sql" and self._config.password_ref
            else None
        )
        conn_str = build_connection_string(self._config, password)
        try:
            factory = self._connect_factory or self._default_connect
            return factory(conn_str)
        except Exception as exc:
            raise map_db_error(exc) from exc

    def _acquire(self, timeout_seconds: float) -> Any:
        deadline = time.monotonic() + timeout_seconds
        with self._lock:
            if self._closed:
                raise DatabaseConnectionError("SQL connection pool is closed")
        try:
            conn = self._idle.get_nowait()
            with self._lock:
                self._in_use += 1
            return conn
        except queue.Empty:
            pass
        with self._lock:
            can_create = self._created < self._max
            if can_create:
                self._created += 1
        if can_create:
            try:
                conn = self._new_connection()
            except Exception:
                with self._lock:
                    self._created -= 1
                raise
            with self._lock:
                self._in_use += 1
            return conn
        remaining = max(0.0, deadline - time.monotonic())
        if remaining <= 0:
            raise DatabaseConnectionError("SQL connection pool acquire timed out")
        try:
            conn = self._idle.get(timeout=remaining)
        except queue.Empty as exc:
            raise DatabaseConnectionError("SQL connection pool acquire timed out") from exc
        with self._lock:
            self._in_use += 1
        return conn

    def _release(self, conn: Any, *, broken: bool = False) -> None:
        close = broken
        with self._lock:
            self._in_use = max(0, self._in_use - 1)
            if self._closed:
                close = True
        if close:
            try:
                conn.close()
            except Exception:
                pass
            with self._lock:
                self._created = max(0, self._created - 1)
            return
        try:
            self._idle.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass
            with self._lock:
                self._created = max(0, self._created - 1)

    def pool_stats(self) -> PoolStats:
        with self._lock:
            return PoolStats(
                in_use=self._in_use,
                idle=max(0, self._idle.qsize()),
                max_connections=self._max,
                created=self._created,
            )

    # ---- Execution --------------------------------------------------------
    def _probe_sync(self) -> float:
        started = time.perf_counter()
        conn = self._acquire(self._config.pool.acquire_timeout_seconds)
        broken = False
        cursor = None
        try:
            cursor = conn.cursor()
            with suppress(Exception):
                cursor.timeout = self._config.query_timeout_seconds
            cursor.execute(PROBE_SQL)
            row = cursor.fetchone()
            if row is None or int(row[0]) != 1:
                raise SqlExecutionError("SQL connectivity probe returned an unexpected result")
            return (time.perf_counter() - started) * 1000.0
        except ComexError:
            broken = True
            raise
        except Exception as exc:
            broken = True
            raise map_db_error(exc) from exc
        finally:
            if cursor is not None:
                with suppress(Exception):
                    cursor.close()
            self._release(conn, broken=broken)

    async def probe(self) -> float:
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(self._executor, self._probe_sync)
        return await future

    def _execute_write_sync(
        self,
        sql: str,
        params: Sequence[Any],
        timeout_seconds: int,
        timings: QueryTimings | None,
    ) -> int:
        started = time.perf_counter()
        conn = self._acquire(self._config.pool.acquire_timeout_seconds)
        if timings is not None:
            timings.db_connect_ms += (time.perf_counter() - started) * 1000.0
        broken = False
        cursor = None
        try:
            cursor = conn.cursor()
            with suppress(Exception):
                cursor.timeout = timeout_seconds
            started = time.perf_counter()
            cursor.execute(sql, params)
            if timings is not None:
                timings.sql_execute_ms += (time.perf_counter() - started) * 1000.0
            rowcount = getattr(cursor, "rowcount", None)
            if isinstance(rowcount, bool) or not isinstance(rowcount, int) or rowcount < 0:
                raise SqlExecutionError("SQL statement did not report affected rows")
            return rowcount
        except ComexError:
            broken = True
            raise
        except Exception as exc:
            broken = True
            raise map_db_error(exc) from exc
        finally:
            if cursor is not None:
                with suppress(Exception):
                    cursor.close()
            self._release(conn, broken=broken)

    async def execute_write(
        self,
        sql: str,
        params: Sequence[Any],
        *,
        timeout_seconds: int,
        timings: QueryTimings | None = None,
    ) -> int:
        loop = asyncio.get_running_loop()
        future = loop.run_in_executor(
            self._executor, self._execute_write_sync, sql, params, timeout_seconds, timings
        )
        return await future

    def _put(
        self,
        queue_: asyncio.Queue[tuple[str, Any, Any]],
        loop: asyncio.AbstractEventLoop,
        stop: threading.Event,
        item: tuple[str, Any, Any],
    ) -> bool:
        if stop.is_set():
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(queue_.put(item), loop)
        except RuntimeError:
            return False
        while True:
            try:
                future.result(timeout=_PUT_MAX_BLOCK_SECONDS)
                return True
            except concurrent.futures.TimeoutError:
                if stop.is_set():
                    future.cancel()
                    return False
            except Exception:
                return False

    def _produce(
        self,
        sql: str,
        params: Sequence[Any],
        batch_rows: int,
        timeout_seconds: int,
        timings: QueryTimings,
        queue_: asyncio.Queue[tuple[str, Any, Any]],
        loop: asyncio.AbstractEventLoop,
        stop: threading.Event,
        active: _ActiveQuery,
    ) -> None:
        conn = None
        cursor = None
        broken = False
        pending_error: ComexError | None = None
        try:
            started = time.perf_counter()
            conn = self._acquire(self._config.pool.acquire_timeout_seconds)
            timings.db_connect_ms += (time.perf_counter() - started) * 1000.0
            cursor = conn.cursor()
            with suppress(Exception):
                cursor.timeout = timeout_seconds
            active.set_cursor(cursor)
            started = time.perf_counter()
            cursor.execute(sql, params)
            timings.sql_execute_ms += (time.perf_counter() - started) * 1000.0
            # Skip leading row-count-only result sets (common with stored procedures).
            sets_skipped = 0
            while cursor.description is None and sets_skipped < 10:
                nextset = getattr(cursor, "nextset", None)
                if not callable(nextset) or not nextset():
                    break
                sets_skipped += 1
            if cursor.description is None:
                raise SqlExecutionError("SQL statement did not return a result set")
            columns = map_description(cursor.description)
            first = True
            while not stop.is_set():
                started = time.perf_counter()
                fetched = cursor.fetchmany(max(1, batch_rows))
                timings.fetch_ms += (time.perf_counter() - started) * 1000.0
                rows = [tuple(row) for row in fetched]
                if not first and not rows:
                    break
                if not self._put(queue_, loop, stop, ("batch", columns, rows)):
                    return
                first = False
                if not rows:
                    break
        except Exception as exc:
            broken = True
            pending_error = map_db_error(exc)
        finally:
            active.clear()
            if cursor is not None:
                with suppress(Exception):
                    cursor.close()
            if conn is not None:
                self._release(conn, broken=broken)
            if pending_error is not None:
                self._put(queue_, loop, stop, ("error", pending_error, None))
            else:
                self._put(queue_, loop, stop, ("done", None, None))

    async def stream(
        self,
        sql: str,
        params: Sequence[Any],
        *,
        batch_rows: int,
        timeout_seconds: int,
        timings: QueryTimings,
    ) -> AsyncIterator[QueryBatch]:
        loop = asyncio.get_running_loop()
        queue_: asyncio.Queue[tuple[str, Any, Any]] = asyncio.Queue(maxsize=2)
        stop = threading.Event()
        active = _ActiveQuery()
        future = loop.run_in_executor(
            self._executor,
            self._produce,
            sql,
            params,
            batch_rows,
            timeout_seconds,
            timings,
            queue_,
            loop,
            stop,
            active,
        )
        future.add_done_callback(lambda fut: fut.exception() if not fut.cancelled() else None)
        try:
            while True:
                kind, first, second = await queue_.get()
                if kind == "batch":
                    yield QueryBatch(columns=first, rows=second)
                elif kind == "error":
                    raise first
                elif kind == "done":
                    return
        finally:
            stop.set()
            active.cancel()

    async def aclose(self) -> None:
        with self._lock:
            self._closed = True
        while True:
            try:
                conn = self._idle.get_nowait()
            except queue.Empty:
                break
            with suppress(Exception):
                conn.close()
            with self._lock:
                self._created = max(0, self._created - 1)
        self._executor.shutdown(wait=False, cancel_futures=True)
