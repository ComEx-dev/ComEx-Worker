from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Sequence
from datetime import date, datetime, timedelta
from datetime import time as time_value
from decimal import Decimal
from typing import Any

from comex_worker.connectors.base import PoolStats, QueryBatch, QueryTimings, SqlConnector
from comex_worker.core.config import SyntheticColumn, SyntheticConfig
from comex_worker.core.errors import SqlExecutionError
from comex_worker.processing.models import ColumnMeta


class SyntheticConnector(SqlConnector):
    """Development-only deterministic data generator used for local tests/benchmarks."""

    supports_pagination = False

    def __init__(self, resource_id: str, config: SyntheticConfig) -> None:
        self.resource_id = resource_id
        self._config = config
        self._columns = [
            ColumnMeta(
                name=column.name,
                type=column.type,
                nullable=False,
                precision=column.precision,
                scale=column.scale,
            )
            for column in config.columns
        ]

    async def probe(self) -> float:
        started = time.perf_counter()
        await asyncio.sleep(0)
        return (time.perf_counter() - started) * 1000.0

    def _value(self, column: SyntheticColumn, index: int) -> Any:
        row_number = self._config.start_id + index
        kind = column.type
        if kind == "string":
            return f"{column.name}-{index % 1000:04d}"
        if kind in ("int32", "int64"):
            return row_number
        if kind == "float64":
            return round(index * 1.25, 2)
        if kind == "bool":
            return index % 2 == 0
        if kind == "decimal":
            assert column.precision is not None and column.scale is not None
            integer_digits = column.precision - column.scale
            max_integer = (10**integer_digits) - 1 if integer_digits > 0 else 0
            integer_part = index % (max_integer + 1) if max_integer else 0
            frac = (index * 37) % (10**column.scale) if column.scale else 0
            return (Decimal(integer_part) + Decimal(frac) / (Decimal(10) ** column.scale)).quantize(
                Decimal(1).scaleb(-column.scale)
            )
        if kind == "binary":
            return f"bin-{index}".encode()
        if kind == "date":
            return date(2026, 1, 1) + timedelta(days=index % 3650)
        if kind == "time":
            return (
                datetime.combine(date(2026, 1, 1), time_value.min)
                + timedelta(seconds=index % 86400)
            ).time()
        if kind == "timestamp":
            return datetime(2026, 1, 1) + timedelta(seconds=index % 86400)
        raise ValueError("unsupported synthetic column type")

    def _rows(self, start: int, stop: int) -> list[tuple[Any, ...]]:
        columns = self._config.columns
        return [
            tuple(self._value(column, index) for column in columns) for index in range(start, stop)
        ]

    async def stream(
        self,
        sql: str,
        params: Sequence[Any],
        *,
        batch_rows: int,
        timeout_seconds: int,
        timings: QueryTimings,
    ) -> AsyncIterator[QueryBatch]:
        del sql, params, timeout_seconds
        started = time.perf_counter()
        total = self._config.rows
        if total == 0:
            yield QueryBatch(columns=list(self._columns), rows=[])
            timings.fetch_ms += (time.perf_counter() - started) * 1000.0
            return
        offset = 0
        while offset < total:
            await asyncio.sleep(0)
            end = min(total, offset + max(1, batch_rows))
            yield QueryBatch(columns=list(self._columns), rows=self._rows(offset, end))
            offset = end
        timings.fetch_ms += (time.perf_counter() - started) * 1000.0

    def pool_stats(self) -> PoolStats:
        return PoolStats(in_use=0, idle=0, max_connections=1, created=0)

    async def aclose(self) -> None:
        return None

    async def execute_write(
        self,
        sql: str,
        params: Sequence[Any],
        *,
        timeout_seconds: int,
        timings: QueryTimings | None = None,
    ) -> int:
        del params, timeout_seconds, timings
        await asyncio.sleep(0)
        if not sql.lstrip().upper().startswith(("UPDATE ", "DELETE ", "MERGE ")):
            raise SqlExecutionError("Synthetic connector accepts only mutation statements")
        return 1
