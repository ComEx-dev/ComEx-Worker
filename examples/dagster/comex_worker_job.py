"""Dagster example: start and verify a ComEx-Worker extraction via Conductor.

Run inside the existing Dagster code location with the approved control
credential in COMEX_DAGSTER_PASSWORD. This is an example, not a bundled
dependency of ComEx-Worker.
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Any

import dagster as dg
import httpx

CONTROL_URL = os.environ.get("COMEX_CONDUCTOR_CONTROL_URL", "http://comex-control:8083/api")


@dg.op(retry_policy=dg.RetryPolicy(max_retries=0))
def run_corporate_extraction(
    context: dg.OpExecutionContext,
    resource_id: str,
    template_id: str,
    parameters: dict[str, Any],
    destination_id: str,
) -> dict[str, Any]:
    request_id = str(uuid.UUID(context.run_id))
    payload = {
        "request_id": request_id,
        "idempotency_key": f"dagster-{request_id}",
        "resource_id": resource_id,
        "template_id": template_id,
        "parameters": parameters,
        "destination_id": destination_id,
        "output_format": "parquet",
        "compression": "zstd",
    }
    context.log.info("Conductor correlationId=%s", request_id)
    with httpx.Client(
        base_url=CONTROL_URL,
        auth=("dagster", os.environ["COMEX_DAGSTER_PASSWORD"]),
        timeout=httpx.Timeout(20, connect=5),
        trust_env=False,
        follow_redirects=False,
    ) as client:
        try:
            started = client.post(
                "/workflow/comex_sql_extract_dagster",
                params={"version": 1, "correlationId": request_id},
                json=payload,
            )
            started.raise_for_status()
            workflow_id = str(uuid.UUID(started.text.strip().strip('"')))
        except (httpx.HTTPError, ValueError) as exc:
            raise dg.Failure(
                f"Conductor start failed for correlation {request_id}; reconcile before retrying."
            ) from exc
        context.add_output_metadata(
            {"conductor_workflow_id": workflow_id, "correlation_id": request_id}
        )
        deadline = time.monotonic() + 1800
        while time.monotonic() < deadline:
            try:
                reply = client.get(f"/workflow/{workflow_id}", params={"includeTasks": "false"})
                if reply.status_code in {429, 502, 503, 504}:
                    time.sleep(5)
                    continue
                reply.raise_for_status()
            except httpx.TransportError:
                time.sleep(5)
                continue
            state = reply.json()
            status = state.get("status")
            if status == "COMPLETED":
                output = state.get("output") or {}
                if not output.get("artifact_id") or not output.get("sha256"):
                    raise dg.Failure(
                        f"Workflow {workflow_id} completed without an artifact manifest"
                    )
                return {
                    "workflow_id": workflow_id,
                    "request_id": request_id,
                    "artifact_id": output["artifact_id"],
                    "artifact_ref": output.get("artifact_ref"),
                    "sha256": output["sha256"],
                    "row_count": output.get("row_count"),
                }
            if status not in {"RUNNING", "PAUSED"}:
                raise dg.Failure(f"Conductor workflow {workflow_id} ended with {status}")
            time.sleep(5)
    raise dg.Failure(f"Workflow wait expired for {workflow_id}; reconcile before resubmitting.")


@dg.job
def corporate_extract_job() -> None:
    run_corporate_extraction(
        resource_id="sales-reporting",
        template_id="monthly_sales_by_territory",
        parameters={"year": 2026},
        destination_id="local-artifacts",
    )
