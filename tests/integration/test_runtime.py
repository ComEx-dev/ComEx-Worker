from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from comex_worker.conductor.models import serialized_output_bytes
from comex_worker.connectors.base import PoolStats, QueryBatch, QueryTimings, SqlConnector
from comex_worker.core.config import load_config
from comex_worker.core.constants import (
    TASK_DATA_EXPORT,
    TASK_DATA_TRANSFORM,
    TASK_SQL_EXTRACT,
    TASK_SQL_QUERY,
    TASK_WORKER_HEALTHCHECK,
)
from comex_worker.core.errors import AuthorizationError, DatabaseConnectionError
from comex_worker.observability.diagnostics import run_doctor
from comex_worker.observability.metrics import compute_metrics, render_prometheus
from comex_worker.processing.artifacts import iter_artifact_batches
from comex_worker.processing.models import ArtifactManifest, ColumnMeta
from comex_worker.registry.store import Registry
from comex_worker.runtime.worker import WorkerRuntime
from comex_worker.security.secrets import SecretResolver
from comex_worker.security.templates import load_templates
from comex_worker.storage.manager import StorageManager
from comex_worker.supervisor.heartbeat import (
    HeartbeatStateStore,
    read_runtime_compatibility_state,
)
from comex_worker.supervisor.status import build_host_status
from comex_worker.tasks.executor import TaskExecutor
from tests.fakes import FakeConductor
from tests.helpers import wait_until, write_project


def _setup(
    tmp_path: Path,
    fake: FakeConductor,
    *,
    rows: int = 30,
    mutate: Any = None,
) -> tuple[Any, Registry, dict[str, Any]]:
    path = write_project(tmp_path, rows=rows, conductor_url=fake.base_url, mutate=mutate)
    config = load_config(path)
    registry = Registry(config.host.state_dir / "registry.sqlite3")
    templates = load_templates(config.host.queries_dir or tmp_path / "queries", config.sql_policies)
    return config, registry, {"templates": templates, "config_path": path}


def _executor(
    config: Any, registry: Registry, templates: Any, connector: SqlConnector
) -> TaskExecutor:
    return TaskExecutor(
        config,
        config.workers[0],
        config.host.id or "test-host",
        registry,
        templates,
        StorageManager(config, SecretResolver()),
        secrets=SecretResolver(),
        connectors={"demo-sales": connector},
    )


async def _wait_result(fake: FakeConductor, task_id: str, timeout: float = 10.0) -> dict[str, Any]:
    return await asyncio.wait_for(
        asyncio.to_thread(fake.wait_for_result, task_id, timeout), timeout + 3
    )


async def _start_runtime(
    config: Any, registry: Registry, *, executor: TaskExecutor | None = None
) -> tuple[WorkerRuntime, asyncio.Task[None]]:
    runtime = WorkerRuntime(
        config,
        "dev-worker-1",
        config.host.id or "test-host",
        registry=registry,
        executor=executor,
    )
    task = asyncio.create_task(runtime.run())
    await wait_until(
        lambda: (
            runtime._loop_ready
            and (registry.get_worker("dev-worker-1") or {}).get("process_alive") == 1
        ),
        timeout=5,
    )
    return runtime, task


async def _stop_runtime(runtime: WorkerRuntime, task: asyncio.Task[None]) -> None:
    runtime.request_drain()
    await asyncio.wait_for(task, timeout=12)


def test_disabled_resource_is_not_instantiated_or_executed(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["resources"]["demo-sales"]["enabled"] = False

    config, registry, parts = _setup(tmp_path, fake_conductor, mutate=mutate)
    executor = TaskExecutor(
        config,
        config.workers[0],
        config.host.id or "test-host",
        registry,
        parts["templates"],
        StorageManager(config, SecretResolver()),
        secrets=SecretResolver(),
    )
    assert "demo-sales" not in executor.connectors
    with pytest.raises(AuthorizationError, match="not enabled"):
        executor._connector("demo-sales")


def _query_payload(request_id: str, idem: str, **extra: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "request_id": request_id,
        "idempotency_key": idem,
        "resource_id": "demo-sales",
        "template_id": "demo_sales_extract",
        "parameters": {},
    }
    payload.update(extra)
    return payload


async def test_query_and_extract_complete_with_timings(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor)
    runtime, task = await _start_runtime(config, registry)
    try:
        query_task = fake_conductor.enqueue(TASK_SQL_QUERY, _query_payload("req-q", "idem-q"))
        query_result = await _wait_result(fake_conductor, query_task["taskId"])
        assert query_result["status"] == "COMPLETED"
        output = query_result["outputData"]
        assert output["row_count"] == 30
        assert len(output["rows"]) == 30
        assert output["columns"][0]["name"] == "sale_id"
        assert output["mode"] == "template"
        assert output["template_id"] == "demo_sales_extract"

        extract_task = fake_conductor.enqueue(
            TASK_SQL_EXTRACT,
            _query_payload(
                "req-e",
                "idem-e",
                output_format="parquet",
                compression="zstd",
                destination_id="local-artifacts",
                expires_in_seconds=3600,
            ),
        )
        extract_result = await _wait_result(fake_conductor, extract_task["taskId"])
        assert extract_result["status"] == "COMPLETED"
        manifest = ArtifactManifest.model_validate(extract_result["outputData"])
        assert manifest.row_count == 30
        assert manifest.format == "parquet"
        record = registry.get_artifact(manifest.artifact_id)
        assert record is not None
        path = config.storage.destinations[0].root / record["object_key"]
        assert path.is_file()
        rows = [row for batch in iter_artifact_batches(path, manifest) for row in batch]
        assert len(rows) == 30

        executions = registry.recent_executions(worker_id="dev-worker-1")
        assert len(executions) == 2
        for execution in executions:
            assert execution["status"] == "completed"
            timings = execution["timings"]
            for key in ("validation_ms", "query_ms", "fetch_ms", "e2e_ms", "report_ms", "total_ms"):
                assert key in timings
            assert execution["rows"] == 30
        assert registry.get_worker("dev-worker-1")["process_alive"] == 1
    finally:
        await _stop_runtime(runtime, task)
    assert registry.get_worker("dev-worker-1")["service_status"] == "STOPPED"
    assert registry.get_worker("dev-worker-1")["process_alive"] == 0


async def test_extract_transform_export_chain(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor, rows=40)
    runtime, task = await _start_runtime(config, registry)
    try:
        extract_task = fake_conductor.enqueue(
            TASK_SQL_EXTRACT,
            _query_payload(
                "req-e2",
                "idem-e2",
                output_format="parquet",
                compression="zstd",
                destination_id="local-artifacts",
            ),
        )
        extract_result = await _wait_result(fake_conductor, extract_task["taskId"])
        assert extract_result["status"] == "COMPLETED"
        artifact_id = extract_result["outputData"]["artifact_id"]

        transform_task = fake_conductor.enqueue(
            TASK_DATA_TRANSFORM,
            {
                "request_id": "req-t",
                "idempotency_key": "idem-t",
                "artifact_id": artifact_id,
                "operations": [
                    {
                        "op": "filter",
                        "conditions": [{"column": "sale_id", "operator": "lte", "value": 7}],
                    },
                    {"op": "select", "columns": ["sale_id", "amount"]},
                    {"op": "rename", "columns": {"sale_id": "id"}},
                    {"op": "limit", "count": 5},
                ],
                "output_format": "csv",
                "compression": "gzip",
                "expires_in_seconds": 3600,
            },
        )
        transform_result = await _wait_result(fake_conductor, transform_task["taskId"])
        assert transform_result["status"] == "COMPLETED", transform_result
        transformed = transform_result["outputData"]
        assert transformed["row_count"] == 5
        assert transformed["format"] == "csv"
        assert transformed["compression"] == "gzip"
        assert [column["name"] for column in transformed["schema"]["columns"]] == ["id", "amount"]
        assert transformed["source_artifacts"] == [artifact_id]

        export_task = fake_conductor.enqueue(
            TASK_DATA_EXPORT,
            {
                "request_id": "req-x",
                "idempotency_key": "idem-x",
                "artifact_id": transformed["artifact_id"],
                "destination_id": "local-artifacts",
                "output_format": "parquet",
                "compression": "zstd",
            },
        )
        export_result = await _wait_result(fake_conductor, export_task["taskId"])
        assert export_result["status"] == "COMPLETED", export_result
        exported = ArtifactManifest.model_validate(export_result["outputData"])
        assert exported.row_count == 5
        assert exported.format == "parquet"
        assert exported.operation == "export"
        record = registry.get_artifact(exported.artifact_id)
        assert record is not None
        rows = [
            row
            for batch in iter_artifact_batches(
                config.storage.destinations[0].root / record["object_key"], exported
            )
            for row in batch
        ]
        assert rows[0][0] == 1 and rows[-1][0] == 5
        assert all(isinstance(row[1], type(rows[0][1])) for row in rows)
    finally:
        await _stop_runtime(runtime, task)


async def test_duplicate_delivery_returns_cached_result_without_reexecution(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor)
    runtime, task = await _start_runtime(config, registry)
    try:
        first_task = fake_conductor.enqueue(TASK_SQL_QUERY, _query_payload("req-dup", "idem-dup"))
        first_result = await _wait_result(fake_conductor, first_task["taskId"])
        assert first_result["status"] == "COMPLETED"
        duplicate = fake_conductor.enqueue(
            TASK_SQL_QUERY,
            _query_payload("req-dup", "idem-dup"),
            task_id=first_task["taskId"],
            workflow_id=first_task["workflowInstanceId"],
            correlation_id=first_task["correlationId"],
        )
        await wait_until(
            lambda: len(fake_conductor.results.get(first_task["taskId"], [])) >= 2,
            timeout=5,
            message="duplicate update not delivered",
        )
        results = fake_conductor.results[first_task["taskId"]]
        assert results[0]["outputData"] == results[1]["outputData"]
        assert results[1]["status"] == "COMPLETED"
        executions = registry.recent_executions(worker_id="dev-worker-1")
        assert len(executions) == 1
        assert dup_id(duplicate) == first_task["taskId"]
    finally:
        await _stop_runtime(runtime, task)


def dup_id(task: dict[str, Any]) -> str:
    return str(task["taskId"])


async def test_idempotency_conflict_is_terminal_and_does_not_execute_again(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor)
    runtime, task = await _start_runtime(config, registry)
    try:
        first = fake_conductor.enqueue(TASK_SQL_QUERY, _query_payload("req-a", "idem-same"))
        assert (await _wait_result(fake_conductor, first["taskId"]))["status"] == "COMPLETED"
        conflicting = fake_conductor.enqueue(
            TASK_SQL_QUERY,
            _query_payload("req-b", "idem-same", parameters={"territory": "different"}),
        )
        result = await _wait_result(fake_conductor, conflicting["taskId"])
        assert result["status"] == "FAILED_WITH_TERMINAL_ERROR"
        assert "E_CONFLICT" in result["reasonForIncompletion"]
        executions = registry.recent_executions(worker_id="dev-worker-1")
        assert len(executions) == 2
        assert {item["status"] for item in executions} == {"completed", "failed"}
    finally:
        await _stop_runtime(runtime, task)


async def test_invalid_request_and_sql_policy_failures_are_terminal(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor)
    runtime, task = await _start_runtime(config, registry)
    try:
        invalid = fake_conductor.enqueue(
            TASK_SQL_QUERY,
            {
                "request_id": "req-bad",
                "resource_id": "demo-sales",
                "template_id": "demo_sales_extract",
                "sql": "SELECT 1",
            },
        )
        result = await _wait_result(fake_conductor, invalid["taskId"])
        assert result["status"] == "FAILED_WITH_TERMINAL_ERROR"
        assert "E_VALIDATION" in result["reasonForIncompletion"]

        restricted = fake_conductor.enqueue(
            TASK_SQL_QUERY,
            {
                "request_id": "req-sql",
                "resource_id": "demo-sales",
                "sql": "SELECT * FROM sys.tables",
            },
        )
        result = await _wait_result(fake_conductor, restricted["taskId"])
        assert result["status"] == "FAILED_WITH_TERMINAL_ERROR"
        assert "E_SQL_POLICY" in result["reasonForIncompletion"]
    finally:
        await _stop_runtime(runtime, task)


class FailingConnector(SqlConnector):
    supports_pagination = False

    async def probe(self) -> float:
        return 0.0

    async def stream(
        self,
        sql: str,
        params: list[Any],
        *,
        batch_rows: int,
        timeout_seconds: int,
        timings: QueryTimings,
    ) -> AsyncIterator[QueryBatch]:
        del sql, params, batch_rows, timeout_seconds, timings
        raise DatabaseConnectionError("Simulated SQL outage")
        yield QueryBatch(columns=[], rows=[])

    def pool_stats(self) -> PoolStats:
        return PoolStats()

    async def aclose(self) -> None:
        return None


class SlowConnector(SqlConnector):
    supports_pagination = False

    def __init__(self, delay: float = 0.15) -> None:
        self.delay = delay
        self.active = 0
        self.max_active = 0
        self.calls = 0

    async def probe(self) -> float:
        return 0.0

    async def stream(
        self,
        sql: str,
        params: list[Any],
        *,
        batch_rows: int,
        timeout_seconds: int,
        timings: QueryTimings,
    ) -> AsyncIterator[QueryBatch]:
        del sql, params, batch_rows, timeout_seconds, timings
        self.calls += 1
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            await asyncio.sleep(self.delay)
            yield QueryBatch(
                columns=[ColumnMeta(name="id", type="int64")],
                rows=[(1,), (2,)],
            )
        finally:
            self.active -= 1

    def pool_stats(self) -> PoolStats:
        return PoolStats(in_use=self.active, max_connections=2)

    async def aclose(self) -> None:
        return None


class WideEscapedConnector(SqlConnector):
    name = "wide-escaped"
    supports_pagination = False

    async def probe(self) -> None:
        return None

    async def stream(
        self,
        sql: str,
        params: list[Any],
        *,
        batch_rows: int,
        timeout_seconds: int,
        timings: QueryTimings,
    ) -> AsyncIterator[QueryBatch]:
        del sql, params, batch_rows, timeout_seconds, timings
        columns = [
            ColumnMeta(name=f"column_{index}_" + "x" * 240, type="string") for index in range(20)
        ]
        row = tuple("中" + '"' * 1499 for _ in columns)
        yield QueryBatch(columns=columns, rows=[row])

    def pool_stats(self) -> PoolStats:
        return PoolStats(in_use=0, max_connections=2)

    async def aclose(self) -> None:
        return None


async def test_oversized_serialized_inline_result_fails_before_update(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["sql_policies"]["demo-read"]["inline_max_bytes"] = 61_440

    config, registry, parts = _setup(tmp_path, fake_conductor, mutate=mutate)
    executor = _executor(config, registry, parts["templates"], WideEscapedConnector())
    runtime, task = await _start_runtime(config, registry, executor=executor)
    try:
        t = fake_conductor.enqueue(TASK_SQL_QUERY, _query_payload("req-big", "idem-big"))
        result = await _wait_result(fake_conductor, t["taskId"])
        assert result["status"] == "FAILED_WITH_TERMINAL_ERROR"
        assert "E_RESOURCE_LIMIT" in result["reasonForIncompletion"]
        assert "serialized output limit" in result["reasonForIncompletion"]
        assert "comex.sql.extract" in result["reasonForIncompletion"]
        assert "artifact" in result["reasonForIncompletion"]
        assert '"' * 20 not in result["reasonForIncompletion"]
        assert fake_conductor.updates
        for update in fake_conductor.updates:
            assert serialized_output_bytes(update["outputData"]) <= 65_536
        execution = registry.recent_executions(worker_id="dev-worker-1")[0]
        assert execution["status"] == "failed"
        assert execution["error_code"] == "E_RESOURCE_LIMIT"
        assert execution["retryable"] == 0
        assert '"' * 20 not in (execution["error_message"] or "")
    finally:
        await _stop_runtime(runtime, task)


async def test_legacy_oversized_pending_update_is_dropped_before_send(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor)
    legacy_output = {"rows": [["x" * 70_000]]}
    registry.upsert_pending_update(
        worker_id="dev-worker-1",
        task_id="task-legacy",
        workflow_id="wf-legacy",
        payload={
            "workflowInstanceId": "wf-legacy",
            "taskId": "task-legacy",
            "status": "COMPLETED",
            "outputData": legacy_output,
            "workerId": "dev-worker-1",
        },
        error_code="E_OLD",
    )
    runtime, task = await _start_runtime(config, registry)
    try:
        await wait_until(lambda: registry.pending_update_count() == 0, timeout=5)
        assert fake_conductor.updates == []
    finally:
        await _stop_runtime(runtime, task)


async def test_retryable_error_reports_failed(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, parts = _setup(tmp_path, fake_conductor)
    executor = _executor(config, registry, parts["templates"], FailingConnector())
    runtime, task = await _start_runtime(config, registry, executor=executor)
    try:
        t = fake_conductor.enqueue(TASK_SQL_QUERY, _query_payload("req-retry", "idem-retry"))
        result = await _wait_result(fake_conductor, t["taskId"])
        assert result["status"] == "FAILED"
        assert "E_DB_CONNECTION" in result["reasonForIncompletion"]
        execution = registry.recent_executions(worker_id="dev-worker-1")[0]
        assert execution["status"] == "failed"
        assert execution["error_code"] == "E_DB_CONNECTION"
        assert execution["retryable"] == 1
    finally:
        await _stop_runtime(runtime, task)


async def test_concurrency_limit_and_graceful_drain(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["concurrency"] = 2

    config, registry, parts = _setup(tmp_path, fake_conductor, mutate=mutate)
    connector = SlowConnector(delay=0.2)
    executor = _executor(config, registry, parts["templates"], connector)
    runtime, task = await _start_runtime(config, registry, executor=executor)
    try:
        tasks = [
            fake_conductor.enqueue(TASK_SQL_QUERY, _query_payload(f"req-c{i}", f"idem-c{i}"))
            for i in range(4)
        ]
        results = [await _wait_result(fake_conductor, item["taskId"]) for item in tasks]
        assert all(result["status"] == "COMPLETED" for result in results)
        assert connector.calls == 4
        assert connector.max_active <= 2
        assert registry.get_worker("dev-worker-1")["configured_concurrency"] == 2
    finally:
        await _stop_runtime(runtime, task)


async def test_pending_outbox_delivers_after_report_failure(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor)
    fake_conductor.fail_updates = 1
    runtime, task = await _start_runtime(config, registry)
    try:
        t = fake_conductor.enqueue(TASK_WORKER_HEALTHCHECK, {"request_id": "req-outbox"})
        result = await _wait_result(fake_conductor, t["taskId"], timeout=8)
        assert result["status"] == "COMPLETED"
        # First update failed (503) and was stored; reporter delivered via v1 exactly once.
        assert len(fake_conductor.failed_updates) == 1
        assert len(fake_conductor.results[t["taskId"]]) == 1
        assert fake_conductor.update_paths == ["/api/tasks/update-v2", "/api/tasks"]
        await wait_until(lambda: registry.pending_update_count() == 0, timeout=4)
        execution = registry.recent_executions(worker_id="dev-worker-1")[0]
        assert execution["status"] == "completed"
        assert execution["timings"]["report_ms"] > 0
    finally:
        await _stop_runtime(runtime, task)


async def test_lost_update_v2_response_recovers_via_v1_outbox_without_reexecution(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, parts = _setup(tmp_path, fake_conductor)
    connector = SlowConnector(delay=0.01)
    executor = _executor(config, registry, parts["templates"], connector)
    fake_conductor.apply_then_fail_updates = 1
    runtime, task = await _start_runtime(config, registry, executor=executor)
    try:
        t = fake_conductor.enqueue(TASK_SQL_QUERY, _query_payload("req-lost", "idem-lost"))
        result = await _wait_result(fake_conductor, t["taskId"], timeout=8)
        assert result["status"] == "COMPLETED"
        await wait_until(lambda: registry.pending_update_count() == 0, timeout=4)
        assert connector.calls == 1
        assert fake_conductor.update_paths[:2] == ["/api/tasks/update-v2", "/api/tasks"]
        assert len(registry.recent_executions(worker_id="dev-worker-1")) == 1
        assert all(not path.endswith("/ack") for path in fake_conductor.request_paths)
    finally:
        await _stop_runtime(runtime, task)


async def test_duplicate_terminal_conflict_retries_via_v1_outbox(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor)
    fake_conductor.fail_update_v2_conflicts = 1
    runtime, task = await _start_runtime(config, registry)
    try:
        t = fake_conductor.enqueue(TASK_WORKER_HEALTHCHECK, {"request_id": "req-dup-terminal"})
        result = await _wait_result(fake_conductor, t["taskId"], timeout=8)
        assert result["status"] == "COMPLETED"
        await wait_until(lambda: registry.pending_update_count() == 0, timeout=4)
        assert fake_conductor.update_paths == ["/api/tasks/update-v2", "/api/tasks"]
        assert len(fake_conductor.results[t["taskId"]]) == 1
    finally:
        await _stop_runtime(runtime, task)


async def test_drain_during_inflight_update_v2_does_not_start_returned_next_task(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["concurrency"] = 1

    config, registry, parts = _setup(tmp_path, fake_conductor, mutate=mutate)
    connector = SlowConnector(delay=0.05)
    executor = _executor(config, registry, parts["templates"], connector)
    fake_conductor.hold_updates = True
    runtime, task = await _start_runtime(config, registry, executor=executor)
    try:
        first = fake_conductor.enqueue(TASK_SQL_QUERY, _query_payload("req-race-1", "idem-race-1"))
        second = fake_conductor.enqueue(TASK_SQL_QUERY, _query_payload("req-race-2", "idem-race-2"))
        assert await asyncio.to_thread(fake_conductor.update_held.wait, 5)
        runtime.request_drain()
        fake_conductor.release_update.set()
        await asyncio.wait_for(task, timeout=8)
        assert connector.calls == 1
        assert fake_conductor.results.get(second["taskId"]) is None
        results = fake_conductor.results.get(first["taskId"], [])
        assert results and results[-1]["status"] == "COMPLETED"
    finally:
        fake_conductor.release_update.set()
        await _stop_runtime(runtime, task)


async def test_graceful_drain_finishes_inflight_task_without_claiming_more(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["workers"][0]["concurrency"] = 1

    config, registry, parts = _setup(tmp_path, fake_conductor, mutate=mutate)
    connector = SlowConnector(delay=1.0)
    executor = _executor(config, registry, parts["templates"], connector)
    runtime, task = await _start_runtime(config, registry, executor=executor)
    try:
        first = fake_conductor.enqueue(
            TASK_SQL_QUERY, _query_payload("req-drain-1", "idem-drain-1")
        )
        second = fake_conductor.enqueue(
            TASK_SQL_QUERY, _query_payload("req-drain-2", "idem-drain-2")
        )
        await wait_until(lambda: connector.active == 1, timeout=4)
        runtime.request_drain()
        await asyncio.wait_for(task, timeout=6)
        results = fake_conductor.results.get(first["taskId"], [])
        assert results and results[-1]["status"] == "COMPLETED"
        assert connector.calls == 1
        assert fake_conductor.results.get(second["taskId"]) is None
    finally:
        await _stop_runtime(runtime, task)


async def test_auth_failure_degrades_then_recovers(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor)
    fake_conductor.allow_auth = False
    runtime, task = await _start_runtime(config, registry)
    try:
        await wait_until(
            lambda: (
                registry.get_worker("dev-worker-1")["service_status"] == "DEGRADED"
                and registry.get_worker("dev-worker-1")["conductor_connected"] == 0
            ),
            timeout=5,
            message="worker did not enter DEGRADED on auth failure",
        )
        fake_conductor.allow_auth = True
        await wait_until(
            lambda: (
                registry.get_worker("dev-worker-1")["service_status"] == "IDLE"
                and registry.get_worker("dev-worker-1")["conductor_connected"] == 1
            ),
            timeout=6,
            message="worker did not recover after auth was restored",
        )
        t = fake_conductor.enqueue(TASK_WORKER_HEALTHCHECK, {"request_id": "req-recovered"})
        assert (await _wait_result(fake_conductor, t["taskId"]))["status"] == "COMPLETED"
    finally:
        await _stop_runtime(runtime, task)


async def test_forced_shutdown_cancels_active_task_and_stores_pending_cancel(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    def mutate(raw: dict[str, Any]) -> None:
        raw["supervisor"]["shutdown_timeout_seconds"] = 0.2

    config, registry, parts = _setup(tmp_path, fake_conductor, mutate=mutate)
    connector = SlowConnector(delay=5.0)
    executor = _executor(config, registry, parts["templates"], connector)
    runtime, task = await _start_runtime(config, registry, executor=executor)
    t = fake_conductor.enqueue(TASK_SQL_QUERY, _query_payload("req-cancel", "idem-cancel"))
    await wait_until(lambda: connector.active == 1, timeout=4)
    runtime.request_drain()
    await asyncio.wait_for(task, timeout=6)
    execution = registry.recent_executions(worker_id="dev-worker-1")[0]
    assert execution["status"] == "canceled"
    assert execution["error_code"] == "E_CANCELLED"
    pending = registry.pending_updates(worker_id="dev-worker-1")
    assert len(pending) == 1
    assert pending[0]["payload"]["status"] == "CANCELED"
    assert pending[0]["task_id"] == t["taskId"]


async def test_poll_426_stops_claiming_without_restart(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor)
    fake_conductor.poll_status = 426
    runtime, task = await _start_runtime(config, registry)
    try:
        await wait_until(
            lambda: registry.get_worker("dev-worker-1")["service_status"] == "DEGRADED",
            timeout=5,
            message="worker did not degrade on version denial",
        )
        fake_conductor.enqueue(TASK_WORKER_HEALTHCHECK, {"request_id": "req-version-426"})
        await asyncio.sleep(0.6)
        polls = sum(1 for path in fake_conductor.request_paths if "/poll/batch/" in path)
        assert polls == 1
        assert fake_conductor.claimed == []
        assert not task.done()
        assert registry.get_worker("dev-worker-1")["error_code"] == "E_CONFIG"
        marker = read_runtime_compatibility_state(config)
        assert marker is not None
        assert marker["present"] is True
        assert marker["operation"] == "poll"
        assert marker["error_code"] == "E_CONFIG"
        assert "0.4.10" in marker["reason"]
        status = build_host_status(config, registry, identity=None, supervisor_running=False)
        assert status["compatibility"]["runtime_denied"] is True
        assert status["compatibility"]["claiming_allowed"] is False
        assert "Upgrade comex-worker" in status["compatibility"]["guidance"]
        doctor = await run_doctor(config, offline=True)
        checks = {check["name"]: check for check in doctor["checks"]}
        assert checks["runtime"]["status"] == "fail"
        assert "HTTP 426" in checks["runtime"]["cause"]
        assert "Upgrade comex-worker" in checks["runtime"]["remediation"]
        metrics = compute_metrics(config, registry, status["workers"])
        assert metrics["compatibility"]["runtime_denied"] is True
        assert "comex_worker_compatibility_denied 1" in render_prometheus(metrics)
        await asyncio.sleep(0.5)
        assert sum(1 for path in fake_conductor.request_paths if "/poll/batch/" in path) == polls
    finally:
        await _stop_runtime(runtime, task)


async def test_update_426_retains_outbox_and_stops_claiming(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor)
    fake_conductor.update_status = 426
    runtime, task = await _start_runtime(config, registry)
    try:
        t = fake_conductor.enqueue(TASK_WORKER_HEALTHCHECK, {"request_id": "req-update-426"})
        await wait_until(
            lambda: (
                registry.get_worker("dev-worker-1")["service_status"] == "DEGRADED"
                and registry.pending_update_count("dev-worker-1") == 1
            ),
            timeout=6,
            message="worker did not retain the denied update",
        )
        assert fake_conductor.results.get(t["taskId"]) is None
        polls = sum(1 for path in fake_conductor.request_paths if "/poll/batch/" in path)
        await asyncio.sleep(0.7)
        assert sum(1 for path in fake_conductor.request_paths if "/poll/batch/" in path) == polls
        pending = registry.pending_updates(worker_id="dev-worker-1")
        assert len(pending) == 1
        assert pending[0]["payload"]["status"] == "COMPLETED"
        assert int(pending[0]["attempts"]) == 0
    finally:
        await _stop_runtime(runtime, task)


async def test_heartbeat_upgrade_required_blocks_claiming_until_cleared(
    tmp_path: Path, fake_conductor: FakeConductor
) -> None:
    config, registry, _parts = _setup(tmp_path, fake_conductor)
    store = HeartbeatStateStore(config, worker_id="dev-worker-1")
    store.write(
        {
            "present": True,
            "upgrade_required": True,
            "min_worker_version": "0.9.0",
            "contract_version": "1.0.0",
            "contract_version_compatibility": "ok",
            "claiming_allowed": False,
        }
    )
    runtime, task = await _start_runtime(config, registry)
    try:
        await wait_until(
            lambda: registry.get_worker("dev-worker-1")["service_status"] == "DEGRADED",
            timeout=5,
            message="worker did not degrade on heartbeat upgrade requirement",
        )
        pending = fake_conductor.enqueue(
            TASK_WORKER_HEALTHCHECK, {"request_id": "req-upgrade-required"}
        )
        await asyncio.sleep(1.2)
        assert fake_conductor.claimed == []
        assert registry.get_worker("dev-worker-1")["error_code"] == "E_CONFIG"
        store.write(
            {
                "present": True,
                "upgrade_required": False,
                "min_worker_version": "0.2.0",
                "contract_version": "1.0.0",
                "contract_version_compatibility": "ok",
                "claiming_allowed": True,
            }
        )
        result = await _wait_result(fake_conductor, pending["taskId"], timeout=8)
        assert result["status"] == "COMPLETED"
    finally:
        await _stop_runtime(runtime, task)
