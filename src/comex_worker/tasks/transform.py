from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from comex_worker.connectors.base import QueryBatch
from comex_worker.core.errors import DataProcessingError
from comex_worker.processing.artifacts import coerce_value, iter_artifact_batches
from comex_worker.processing.models import ArtifactManifest, ColumnMeta
from comex_worker.tasks.models import (
    FilterCondition,
    FilterOperation,
    LimitOperation,
    RenameOperation,
    SelectOperation,
    TransformOperation,
)


@dataclass(slots=True)
class _FilterStep:
    conditions: list[tuple[int, str, Any]]


@dataclass(slots=True)
class _LimitStep:
    slot: int
    count: int


_Step = _FilterStep | _LimitStep


def _coerce_condition(column: ColumnMeta, condition: FilterCondition) -> Any:
    if condition.operator in ("is_null", "not_null"):
        return None
    if condition.operator in ("in", "not_in"):
        if not isinstance(condition.value, list):
            raise DataProcessingError("Filter list value is invalid")
        return [coerce_value(column, item) for item in condition.value]
    return coerce_value(column, condition.value)


def _matches(cell: Any, operator: str, value: Any) -> bool:
    if operator == "is_null":
        return cell is None
    if operator == "not_null":
        return cell is not None
    if cell is None:
        return False
    try:
        if operator == "eq":
            return bool(cell == value)
        if operator == "ne":
            return bool(cell != value)
        if operator == "gt":
            return bool(cell > value)
        if operator == "gte":
            return bool(cell >= value)
        if operator == "lt":
            return bool(cell < value)
        if operator == "lte":
            return bool(cell <= value)
        if operator == "in":
            return cell in value
        if operator == "not_in":
            return cell not in value
    except TypeError as exc:
        raise DataProcessingError("Filter value is incompatible with the column type") from exc
    raise DataProcessingError("Unsupported filter operator")


class TransformPlan:
    def __init__(
        self,
        source_columns: list[ColumnMeta],
        output_columns: list[ColumnMeta],
        projection: list[int],
        steps: list[_Step],
        limit_slots: int,
    ) -> None:
        self.source_columns = source_columns
        self.output_columns = output_columns
        self.projection = projection
        self.steps = steps
        self._limit_slots = limit_slots

    def new_state(self) -> list[int]:
        return [
            step.count if isinstance(step, _LimitStep) else 0
            for step in self.steps
            if isinstance(step, _LimitStep)
        ]

    def apply_batch(
        self, rows: Sequence[Sequence[Any]], limit_state: list[int]
    ) -> list[tuple[Any, ...]]:
        current: list[Sequence[Any]] = list(rows)
        for row in current:
            if len(row) != len(self.source_columns):
                raise DataProcessingError("Artifact row width does not match its schema")
        for step in self.steps:
            if isinstance(step, _FilterStep):
                current = [
                    row
                    for row in current
                    if all(
                        _matches(row[index], operator, value)
                        for index, operator, value in step.conditions
                    )
                ]
            else:
                remaining = limit_state[step.slot]
                if len(current) > remaining:
                    current = current[:remaining]
                limit_state[step.slot] = max(0, remaining - len(current))
            if not current:
                break
        return [tuple(row[index] for index in self.projection) for row in current]


def build_transform_plan(
    source_columns: list[ColumnMeta], operations: Sequence[TransformOperation]
) -> TransformPlan:
    current: list[tuple[str, int, ColumnMeta]] = [
        (column.name, index, column) for index, column in enumerate(source_columns)
    ]
    steps: list[_Step] = []
    limit_slots = 0
    for operation in operations:
        if isinstance(operation, SelectOperation):
            available = {name: (index, meta) for name, index, meta in current}
            selected: list[tuple[str, int, ColumnMeta]] = []
            for name in operation.columns:
                if name not in available:
                    raise DataProcessingError(
                        f"Selected column {name!r} is not present in the artifact"
                    )
                index, meta = available[name]
                selected.append((name, index, meta))
            current = selected
        elif isinstance(operation, RenameOperation):
            names = {name for name, _, _ in current}
            for old_name, _new_name in operation.columns.items():
                if old_name not in names:
                    raise DataProcessingError(
                        f"Renamed column {old_name!r} is not present in the artifact"
                    )
            current = [
                (operation.columns.get(name, name), index, meta) for name, index, meta in current
            ]
            if len({name for name, _, _ in current}) != len(current):
                raise DataProcessingError("Rename produces duplicate column names")
        elif isinstance(operation, FilterOperation):
            by_name = {name: (index, meta) for name, index, meta in current}
            conditions: list[tuple[int, str, Any]] = []
            for condition in operation.conditions:
                entry = by_name.get(condition.column)
                if entry is None:
                    raise DataProcessingError(
                        f"Filter column {condition.column!r} is not present in the artifact"
                    )
                source_index, meta = entry
                conditions.append(
                    (source_index, condition.operator, _coerce_condition(meta, condition))
                )
            steps.append(_FilterStep(conditions=conditions))
        elif isinstance(operation, LimitOperation):
            steps.append(_LimitStep(slot=limit_slots, count=operation.count))
            limit_slots += 1
    output_columns = [column.model_copy(update={"name": name}) for name, _, column in current]
    projection = [index for _, index, _ in current]
    return TransformPlan(
        source_columns=source_columns,
        output_columns=output_columns,
        projection=projection,
        steps=steps,
        limit_slots=limit_slots,
    )


async def artifact_batches_from_path(
    path: Path, manifest: ArtifactManifest, *, batch_rows: int
) -> AsyncIterator[QueryBatch]:
    iterator = iter_artifact_batches(path, manifest, batch_size=batch_rows)
    sentinel = object()
    columns = manifest.schema_metadata.columns
    while True:
        rows = await asyncio.to_thread(next, iterator, sentinel)
        if rows is sentinel:
            break
        yield QueryBatch(columns=columns, rows=cast(list[tuple[Any, ...]], rows))


async def transformed_batches(
    source_batches: AsyncIterator[QueryBatch],
    plan: TransformPlan,
    *,
    timeout_seconds: int,
) -> AsyncIterator[QueryBatch]:
    state = plan.new_state()
    emitted_rows = False
    try:
        async with asyncio.timeout(timeout_seconds):
            async for batch in source_batches:
                rows = plan.apply_batch(batch.rows, state)
                if rows:
                    emitted_rows = True
                    yield QueryBatch(columns=plan.output_columns, rows=rows)
    except TimeoutError as exc:
        raise DataProcessingError("Data transformation exceeded the configured time limit") from exc
    if not emitted_rows:
        yield QueryBatch(columns=plan.output_columns, rows=[])


async def export_batches(
    source_batches: AsyncIterator[QueryBatch],
    *,
    output_columns: list[ColumnMeta],
    timeout_seconds: int,
) -> AsyncIterator[QueryBatch]:
    emitted_rows = False
    try:
        async with asyncio.timeout(timeout_seconds):
            async for batch in source_batches:
                if batch.rows:
                    emitted_rows = True
                    yield QueryBatch(columns=output_columns, rows=batch.rows)
    except TimeoutError as exc:
        raise DataProcessingError("Data export exceeded the configured time limit") from exc
    if not emitted_rows:
        yield QueryBatch(columns=output_columns, rows=[])
