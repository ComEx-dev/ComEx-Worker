from __future__ import annotations

from typing import Any

import pytest
from conductor.client.http.models.task import Task as SdkTask
from conductor.client.http.models.task_result import TaskResult as SdkTaskResult
from pydantic import ValidationError

from comex_worker.conductor.models import ConductorTask, TaskExecLog, TaskResultPayload
from tests.fakes import make_task


def test_task_result_payload_matches_deployed_and_sdk_fields() -> None:
    payload = TaskResultPayload(
        workflow_instance_id="wf-1",
        task_id="task-1",
        status="COMPLETED",
        output_data={"artifact_id": "art_1", "row_count": 1},
        worker_id="win-sql-01",
    ).payload()
    sdk_camel = set(SdkTaskResult.attribute_map.values())
    # supportsCancellation exists in Conductor 3.34.12 TaskResult.java; the
    # pinned Python SDK 2.1.0 model does not yet expose it.
    assert set(payload) <= sdk_camel | {"supportsCancellation"}
    for required in ("workflowInstanceId", "taskId", "status", "outputData", "workerId"):
        assert required in payload
    kwargs = {
        field: payload[alias]
        for field, alias in SdkTaskResult.attribute_map.items()
        if alias in payload
    }
    sdk_result = SdkTaskResult(**kwargs)
    assert sdk_result.workflow_instance_id == "wf-1"
    assert sdk_result.task_id == "task-1"
    assert sdk_result.status == "COMPLETED"
    assert sdk_result.output_data["row_count"] == 1


def test_polled_task_fields_are_a_subset_of_conductor_task_model() -> None:
    raw = make_task("comex.sql.query", {"request_id": "r1"})
    parsed = ConductorTask.model_validate(raw)
    sdk_camel = set(SdkTask.attribute_map.values())
    assert set(raw) <= sdk_camel
    assert parsed.task_id == raw["taskId"]
    assert parsed.input_data == {"request_id": "r1"}


def test_task_result_status_literals_are_conductor_station_values() -> None:
    for status in (
        "IN_PROGRESS",
        "FAILED",
        "FAILED_WITH_TERMINAL_ERROR",
        "COMPLETED",
        "CANCELED",
    ):
        payload = TaskResultPayload(workflow_instance_id="wf", task_id="task", status=status)
        assert payload.status == status


def test_task_result_rejects_unknown_and_unsupported_fields() -> None:
    base = {
        "workflowInstanceId": "wf-1",
        "taskId": "task-1",
        "status": "COMPLETED",
        "outputData": {},
    }
    for extra in (
        {"unknownField": 1},
        {"externalOutputPayloadStoragePath": "path"},
        {"subWorkflowId": "wf-2"},
    ):
        with pytest.raises(ValidationError):
            TaskResultPayload.model_validate({**base, **extra})
    with pytest.raises(ValidationError):
        TaskExecLog.model_validate({"log": "ok", "unknownField": 1})


def test_task_result_field_bounds_and_supports_cancellation() -> None:
    base = {
        "workflowInstanceId": "wf-1",
        "taskId": "task-1",
        "status": "COMPLETED",
        "outputData": {},
    }
    assert TaskResultPayload.model_validate({**base, "reasonForIncompletion": "x" * 1024})
    with pytest.raises(ValidationError):
        TaskResultPayload.model_validate({**base, "reasonForIncompletion": "x" * 1025})
    assert TaskResultPayload.model_validate({**base, "callbackAfterSeconds": 3600})
    for invalid in (-1, 3601):
        with pytest.raises(ValidationError):
            TaskResultPayload.model_validate({**base, "callbackAfterSeconds": invalid})
    with pytest.raises(ValidationError):
        TaskResultPayload.model_validate({**base, "status": "BOGUS"})
    with pytest.raises(ValidationError):
        TaskResultPayload.model_validate({**base, "logs": [{"log": "ok"}] * 101})
    with pytest.raises(ValidationError):
        TaskResultPayload.model_validate({**base, "logs": [{"log": "x" * 4097}]})
    payload = TaskResultPayload.model_validate(
        {
            **base,
            "supportsCancellation": True,
            "logs": [{"log": "ok", "createdTime": 1700000000000}],
        }
    ).payload()
    assert payload["supportsCancellation"] is True
    assert payload["logs"] == [{"log": "ok", "createdTime": 1700000000000}]


def test_probe_payload_shapes_do_not_carry_secrets() -> None:
    raw: dict[str, Any] = make_task("comex.sql.query", {"request_id": "r1"})
    parsed = ConductorTask.model_validate(raw)
    dump = parsed.model_dump(by_alias=True)
    assert "password" not in str(dump).lower()
    assert "authorization" not in str(dump).lower()
