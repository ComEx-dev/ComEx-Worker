from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from comex_worker.core.constants import INLINE_OUTPUT_GUIDANCE, MAX_INLINE_RESULT_BYTES
from comex_worker.core.errors import ResourceLimitError

TaskResultStatus = Literal[
    "IN_PROGRESS", "FAILED", "FAILED_WITH_TERMINAL_ERROR", "COMPLETED", "CANCELED"
]


class ConductorTask(BaseModel):
    """Task payload returned by Conductor 3.34.x poll endpoints."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    task_id: str = Field(alias="taskId")
    workflow_instance_id: str = Field(alias="workflowInstanceId")
    task_type: str = Field(alias="taskType")
    status: str = "IN_PROGRESS"
    input_data: dict[str, Any] = Field(default_factory=dict, alias="inputData")
    retry_count: int = Field(default=0, alias="retryCount")
    scheduled_time: int = Field(default=0, alias="scheduledTime")
    start_time: int = Field(default=0, alias="startTime")
    response_timeout_seconds: int = Field(default=0, alias="responseTimeoutSeconds")
    callback_after_seconds: int = Field(default=0, alias="callbackAfterSeconds")
    correlation_id: str | None = Field(default=None, alias="correlationId")
    worker_id: str | None = Field(default=None, alias="workerId")
    task_def_name: str | None = Field(default=None, alias="taskDefName")
    domain: str | None = None


class TaskResultPayload(BaseModel):
    """Conductor TaskResult payload. Never include secrets or raw SQL."""

    model_config = ConfigDict(populate_by_name=True)

    workflow_instance_id: str = Field(alias="workflowInstanceId")
    task_id: str = Field(alias="taskId")
    status: TaskResultStatus
    output_data: dict[str, Any] = Field(default_factory=dict, alias="outputData")
    reason_for_incompletion: str | None = Field(default=None, alias="reasonForIncompletion")
    callback_after_seconds: int = Field(default=0, alias="callbackAfterSeconds")
    worker_id: str | None = Field(default=None, alias="workerId")
    supports_cancellation: bool = Field(default=False, alias="supportsCancellation")
    extend_lease: bool = Field(default=False, alias="extendLease")

    def payload(self) -> dict[str, Any]:
        return self.model_dump(by_alias=True, exclude_none=True)


def serialized_output_bytes(output_data: dict[str, Any]) -> int:
    return len(
        json.dumps(output_data, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode(
            "utf-8"
        )
    )


def ensure_inline_output_limit(output_data: dict[str, Any]) -> None:
    if serialized_output_bytes(output_data) > MAX_INLINE_RESULT_BYTES:
        raise ResourceLimitError(
            "Inline task result exceeds the 65536-byte serialized output limit; "
            + INLINE_OUTPUT_GUIDANCE
        )


class PollProbeResult(BaseModel):
    ok: bool
    http_version: str | None = None
    status_code: int | None = None
    server_time: str | None = None
    detail: str
