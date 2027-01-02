from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from datetime import date, datetime
from datetime import time as datetime_time
from decimal import Decimal
from typing import Any

import pytest

from comex_worker.connectors.base import QueryTimings
from comex_worker.connectors.mssql.connector import (
    PROBE_SQL,
    MSSQLConnector,
    build_connection_string,
    map_db_error,
)
from comex_worker.connectors.mssql.types import (
    SQL_BIGINT,
    SQL_DECIMAL,
    SQL_INTEGER,
    SQL_VARCHAR,
    map_description,
)
from comex_worker.core.config import ResourceConfig
from comex_worker.core.errors import (
    AuthenticationError,
    AuthorizationError,
    DatabaseConnectionError,
    QueryTimeoutError,
    SqlExecutionError,
    TlsError,
)
from comex_worker.security.secrets import SecretResolver


class DriverError(Exception):
    pass


def _resource(**overrides: Any) -> ResourceConfig:
    data: dict[str, Any] = {
        "type": "mssql",
        "server": "sql.corp.example",
        "database": "Reporting",
        "authentication": "sql",
        "username": "comex_reader",
        "password_ref": "env:COMEX_SQL_PASSWORD",
        "pool": {"max_connections": 2, "acquire_timeout_seconds": 1.0},
    }
    data.update(overrides)
    return ResourceConfig.model_validate(data)


def _description() -> list[tuple[Any, ...]]:
    return [
        ("id", SQL_INTEGER, None, None, 10, 0, False),
        ("big", SQL_BIGINT, None, None, 19, 0, True),
        ("amount", SQL_DECIMAL, None, None, 12, 2, True),
        ("name", SQL_VARCHAR, None, None, 64, 0, True),
    ]


class FakeCursor:
    def __init__(self, conn: FakeConnection) -> None:
        self.conn = conn
        self.description: list[tuple[Any, ...]] | None = None
        self.timeout = 0
        self.rowcount = -1
        self.closed = False
        self.cancelled = False
        self._rows: list[tuple[Any, ...]] = []
        self._index = 0
        self._fetch_calls = 0

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.executed.append((sql, list(params) if params is not None else []))
        self.rowcount = self.conn.rowcount
        if self.conn.execute_error is not None:
            raise self.conn.execute_error
        if sql == PROBE_SQL:
            self._rows = [(1,)]
            self.description = [("probe", SQL_INTEGER, None, None, 10, 0, False)]
        else:
            self._rows = list(self.conn.rows)
            self.description = self.conn.description
        self._index = 0

    def fetchone(self) -> tuple[Any, ...] | None:
        if not self._rows:
            return None
        return self._rows[0]

    def fetchmany(self, count: int) -> list[tuple[Any, ...]]:
        self._fetch_calls += 1
        if self.conn.block_fetch is not None and self._fetch_calls > self.conn.block_after_fetch:
            self.conn.block_fetch.wait(timeout=5)
            if self.cancelled:
                raise DriverError(("HYT00", "query timeout expired"))
        if self.conn.fetch_error is not None:
            raise self.conn.fetch_error
        chunk = self._rows[self._index : self._index + count]
        self._index += len(chunk)
        return chunk

    def cancel(self) -> None:
        self.cancelled = True
        if self.conn.block_fetch is not None:
            self.conn.block_fetch.set()

    def close(self) -> None:
        self.closed = True


class FakeConnection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, list[Any]]] = []
        self.rows: list[tuple[Any, ...]] = []
        self.description: list[tuple[Any, ...]] | None = _description()
        self.rowcount = 1
        self.execute_error: Exception | None = None
        self.fetch_error: Exception | None = None
        self.block_fetch: threading.Event | None = None
        self.block_after_fetch = 0
        self.closed = False
        self.cursors: list[FakeCursor] = []

    def cursor(self) -> FakeCursor:
        cursor = FakeCursor(self)
        self.cursors.append(cursor)
        return cursor

    def close(self) -> None:
        self.closed = True


def _connector(
    *, resource: ResourceConfig | None = None, factory: Any = None
) -> tuple[MSSQLConnector, list[str]]:
    calls: list[str] = []

    def default_factory(conn_str: str) -> FakeConnection:
        calls.append(conn_str)
        return FakeConnection()

    connector = MSSQLConnector(
        "sales-db",
        resource or _resource(),
        SecretResolver(environ={"COMEX_SQL_PASSWORD": "sql-secret"}),
        connect_factory=factory or default_factory,
    )
    return connector, calls


async def _collect(connector: MSSQLConnector, *, batch_rows: int = 2) -> list[Any]:
    timings = QueryTimings()
    batches = []
    async for batch in connector.stream(
        "SELECT id FROM dbo.y WHERE id > ?",
        [5],
        batch_rows=batch_rows,
        timeout_seconds=30,
        timings=timings,
    ):
        batches.append(batch)
    return batches


def test_connection_string_has_secure_tls_and_no_leak_in_config() -> None:
    conn = _resource()
    conn_str = build_connection_string(conn, "secret")
    assert "Encrypt=yes" in conn_str
    assert "TrustServerCertificate=no" in conn_str
    assert "PWD=secret" in conn_str
    assert "DATABASE=Reporting" in conn_str
    integrated = _resource(authentication="integrated", password_ref=None, username=None)
    integrated_str = build_connection_string(integrated, None)
    assert "Trusted_Connection=yes" in integrated_str
    assert "PWD=" not in integrated_str
    assert "PWD=secret" not in repr(conn)


def test_connection_string_trust_server_certificate_defaults_off() -> None:
    conn_str = build_connection_string(_resource(), "secret")
    assert "Encrypt=yes" in conn_str
    assert "TrustServerCertificate=no" in conn_str


def test_connection_string_trust_server_certificate_explicit_false_keeps_verification() -> None:
    conn_str = build_connection_string(_resource(trust_server_certificate=False), "secret")
    assert "Encrypt=yes" in conn_str
    assert "TrustServerCertificate=no" in conn_str


def test_connection_string_trust_server_certificate_explicit_true_enables_bypass() -> None:
    resource = _resource(trust_server_certificate=True)
    assert resource.encrypt is True
    conn_str = build_connection_string(resource, "secret")
    assert "Encrypt=yes" in conn_str
    assert "TrustServerCertificate=yes" in conn_str
    assert "TrustServerCertificate=no" not in conn_str


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (DriverError(("28000", "Login failed for user 'x'")), AuthenticationError),
        (DriverError(("08001", "SSL Provider: certificate verify failed")), TlsError),
        (DriverError(("08001", "TCP Provider: server is not found")), DatabaseConnectionError),
        (DriverError(("HYT00", "Query timeout expired")), QueryTimeoutError),
        (DriverError(("42000", "The user does not have permission to access")), AuthorizationError),
        (DriverError(("42000", "Invalid object name 'x'")), SqlExecutionError),
        (TimeoutError("slow"), QueryTimeoutError),
        (ConnectionError("network"), DatabaseConnectionError),
        (PermissionError("denied"), AuthorizationError),
    ],
)
def test_database_error_classification(error: Exception, expected: type[Exception]) -> None:
    mapped = map_db_error(error)
    assert isinstance(mapped, expected)
    if isinstance(error, DriverError):
        assert "Login failed" not in mapped.message
        assert "secret" not in mapped.message


def test_map_description_types_and_decimal_fallback() -> None:
    columns = map_description(_description())
    assert [(c.name, c.type) for c in columns] == [
        ("id", "int32"),
        ("big", "int64"),
        ("amount", "decimal"),
        ("name", "string"),
    ]
    assert columns[2].precision == 12 and columns[2].scale == 2
    bad = map_description([("x", SQL_DECIMAL, None, None, 0, 0, True)])
    assert bad[0].type == "string"


def test_map_description_pyodbc_python_types() -> None:
    columns = map_description(
        [
            ("name", str, None, None, 64, 0, True),
            ("id", int, None, None, 10, 0, False),
            ("amount", Decimal, None, None, 12, 2, True),
            ("flag", bool, None, None, 1, 0, False),
            ("when", datetime, None, None, None, None, True),
            ("day", date, None, None, None, None, True),
            ("at", datetime_time, None, None, None, None, True),
            ("raw", bytes, None, None, None, None, True),
            ("unknown", object, None, None, None, None, True),
        ]
    )
    assert [(c.name, c.type) for c in columns] == [
        ("name", "string"),
        ("id", "int64"),
        ("amount", "decimal"),
        ("flag", "bool"),
        ("when", "timestamp"),
        ("day", "date"),
        ("at", "time"),
        ("raw", "binary"),
        ("unknown", "string"),
    ]
    assert columns[2].precision == 12 and columns[2].scale == 2


async def test_probe_and_stream_use_parameterized_sql_and_pooling() -> None:
    calls: list[str] = []
    factory_connections: list[FakeConnection] = []

    def factory(conn_str: str) -> FakeConnection:
        calls.append(conn_str)
        conn = FakeConnection()
        conn.rows = [(1, 10, "12.50", "a"), (2, 20, "13.75", "b"), (3, 30, None, "c")]
        factory_connections.append(conn)
        return conn

    connector, _ = _connector(factory=factory)
    latency = await connector.probe()
    assert latency >= 0
    batches = await _collect(connector, batch_rows=2)
    assert [len(batch.rows) for batch in batches] == [2, 1]
    assert batches[0].columns[0].name == "id"
    assert batches[0].rows[0][0] == 1
    assert calls and "PWD=sql-secret" in calls[0]
    assert factory_connections[0].executed[-1] == (
        "SELECT id FROM dbo.y WHERE id > ?",
        [5],
    )
    stats = connector.pool_stats()
    assert stats.max_connections == 2
    assert stats.in_use == 0
    assert stats.idle >= 1
    await connector.aclose()
    assert all(conn.closed for conn in factory_connections)


async def test_execute_write_reports_affected_rows_and_maps_errors() -> None:
    connections: list[FakeConnection] = []

    def factory(conn_str: str) -> FakeConnection:
        del conn_str
        conn = FakeConnection()
        conn.rowcount = 3
        connections.append(conn)
        return conn

    connector, _ = _connector(factory=factory)
    timings = QueryTimings()
    affected = await connector.execute_write(
        "UPDATE dbo.y SET name = ? WHERE id = ?",
        ["north", 7],
        timeout_seconds=15,
        timings=timings,
    )
    assert affected == 3
    assert connections[0].executed == [("UPDATE dbo.y SET name = ? WHERE id = ?", ["north", 7])]
    assert connections[0].cursors[-1].timeout == 15
    connections[0].rowcount = -1
    with pytest.raises(SqlExecutionError):
        await connector.execute_write("DELETE FROM dbo.y WHERE id = ?", [7], timeout_seconds=15)
    await connector.aclose()

    error_conn = FakeConnection()
    error_conn.execute_error = DriverError(("HYT00", "Query timeout expired"))
    error_connector, _ = _connector(factory=lambda conn_str: error_conn)
    with pytest.raises(QueryTimeoutError):
        await error_connector.execute_write(
            "DELETE FROM dbo.y WHERE id = ?", [7], timeout_seconds=15
        )
    await error_connector.aclose()


async def test_empty_result_still_yields_columns() -> None:
    def factory(conn_str: str) -> FakeConnection:
        del conn_str
        conn = FakeConnection()
        conn.rows = []
        return conn

    connector, _ = _connector(factory=factory)
    batches = await _collect(connector)
    assert len(batches) == 1
    assert batches[0].rows == []
    assert batches[0].columns[0].name == "id"
    await connector.aclose()


async def test_probe_connection_failure_maps_to_safe_error() -> None:
    def factory(conn_str: str) -> FakeConnection:
        del conn_str
        raise DriverError(("08001", "TCP Provider: connection failed; PWD=secret"))

    connector, _ = _connector(factory=factory)
    with pytest.raises(DatabaseConnectionError) as info:
        await connector.probe()
    await connector.aclose()
    assert "PWD" not in info.value.message
    assert info.value.retryable is True


async def test_tls_certificate_failure_non_retryable() -> None:
    def factory(conn_str: str) -> FakeConnection:
        del conn_str
        raise DriverError(("08001", "SSL Provider: certificate verify failed"))

    connector, _ = _connector(factory=factory)
    with pytest.raises(TlsError) as info:
        await connector.probe()
    await connector.aclose()
    assert info.value.retryable is False


async def test_query_timeout_and_execution_error_paths() -> None:
    def factory(conn_str: str) -> FakeConnection:
        del conn_str
        conn = FakeConnection()
        conn.execute_error = DriverError(("HYT00", "Query timeout expired"))
        return conn

    connector, _ = _connector(factory=factory)
    with pytest.raises(QueryTimeoutError):
        await _collect(connector)
    await connector.aclose()

    def factory2(conn_str: str) -> FakeConnection:
        del conn_str
        conn = FakeConnection()
        conn.execute_error = DriverError(("42000", "The user does not have permission"))
        return conn

    connector2, _ = _connector(factory=factory2)
    with pytest.raises(AuthorizationError):
        await _collect(connector2)
    await connector2.aclose()


async def test_stream_close_cancels_blocked_fetch_promptly() -> None:
    gate = threading.Event()
    conn_holder: list[FakeConnection] = []

    def factory(conn_str: str) -> FakeConnection:
        del conn_str
        conn = FakeConnection()
        conn.rows = [(1, 10, "1.00", "a"), (2, 20, "2.00", "b"), (3, 30, "3.00", "c")]
        conn.block_fetch = gate
        conn.block_after_fetch = 1
        conn_holder.append(conn)
        return conn

    connector, _ = _connector(factory=factory)
    timings = QueryTimings()
    stream: AsyncIterator[Any] = connector.stream(
        "SELECT id FROM dbo.y",
        [],
        batch_rows=1,
        timeout_seconds=30,
        timings=timings,
    )
    first = await stream.__anext__()
    assert len(first.rows) == 1
    started = time.perf_counter()
    await asyncio.wait_for(stream.aclose(), timeout=2.0)
    assert time.perf_counter() - started < 1.5
    assert gate.is_set()
    await asyncio.sleep(0.1)
    await connector.aclose()


def test_pool_never_exceeds_max_connections() -> None:
    connector, _ = _connector()
    conn = connector._acquire(1.0)
    second = connector._acquire(1.0)
    assert connector.pool_stats().in_use == 2
    with pytest.raises(DatabaseConnectionError):
        connector._acquire(0.05)
    connector._release(conn)
    connector._release(second)
    assert connector.pool_stats().in_use == 0
