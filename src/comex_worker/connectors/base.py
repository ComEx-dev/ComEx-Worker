from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from comex_worker.core.errors import SqlExecutionError
from comex_worker.processing.models import ColumnMeta


@dataclass(slots=True)
class QueryBatch:
    columns: list[ColumnMeta]
    rows: list[tuple[Any, ...]]


@dataclass(slots=True)
class QueryTimings:
    db_connect_ms: float = 0.0
    sql_execute_ms: float = 0.0
    fetch_ms: float = 0.0


@dataclass(slots=True)
class PoolStats:
    in_use: int = 0
    idle: int = 0
    max_connections: int = 0
    created: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "in_use": self.in_use,
            "idle": self.idle,
            "max_connections": self.max_connections,
            "created": self.created,
            "utilization": round(self.in_use / self.max_connections, 4)
            if self.max_connections
            else 0.0,
        }


class SqlConnector(ABC):
    resource_id: str
    supports_pagination: bool = False

    @abstractmethod
    async def probe(self) -> float:
        """Run a fixed read-only connectivity probe; return latency in ms."""

    @abstractmethod
    def stream(
        self,
        sql: str,
        params: Sequence[Any],
        *,
        batch_rows: int,
        timeout_seconds: int,
        timings: QueryTimings,
    ) -> AsyncIterator[QueryBatch]:
        """Stream a bounded result set. First batch always carries columns."""

    async def execute_write(
        self,
        sql: str,
        params: Sequence[Any],
        *,
        timeout_seconds: int,
        timings: QueryTimings | None = None,
    ) -> int:
        """Execute one policy-checked mutation and return affected rows."""
        del sql, params, timeout_seconds, timings
        raise SqlExecutionError("SQL connector does not support write operations")

    @abstractmethod
    def pool_stats(self) -> PoolStats:
        """Return bounded connection-pool metrics."""

    @abstractmethod
    async def aclose(self) -> None:
        """Release connections and worker threads."""
