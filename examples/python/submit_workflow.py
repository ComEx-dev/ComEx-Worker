#!/usr/bin/env python3
"""Submit a ComEx-Worker Conductor workflow using an approved control identity.

Requires: COMEX_CONDUCTOR_BASE_URL, COMEX_CONDUCTOR_USERNAME, COMEX_CONDUCTOR_PASSWORD.
Example:
    COMEX_CONDUCTOR_BASE_URL=https://conductor.example.test/api \
    COMEX_CONDUCTOR_USERNAME=dagster \
    COMEX_CONDUCTOR_PASSWORD=... \
    python submit_workflow.py comex_sql_extract_async request.json --wait
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any

import httpx


def _request_payload(path: Path | None) -> dict[str, Any]:
    raw = sys.stdin.read() if path is None else path.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise SystemExit("Workflow input must be a JSON object")
    return data


def _client() -> httpx.Client:
    base_url = os.environ["COMEX_CONDUCTOR_BASE_URL"].rstrip("/")
    username = os.environ["COMEX_CONDUCTOR_USERNAME"]
    password = os.environ["COMEX_CONDUCTOR_PASSWORD"]
    return httpx.Client(
        base_url=base_url,
        auth=(username, password),
        timeout=httpx.Timeout(20, connect=5),
        trust_env=False,
        follow_redirects=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workflow", help="Workflow name, e.g. comex_sql_extract_async")
    parser.add_argument("payload", nargs="?", type=Path, help="JSON input; stdin when omitted")
    parser.add_argument("--version", type=int, default=1)
    parser.add_argument("--wait", action="store_true", help="Poll until the workflow is terminal")
    parser.add_argument("--timeout", type=float, default=1800.0)
    args = parser.parse_args()
    payload = _request_payload(args.payload)
    correlation_id = str(payload.get("request_id") or uuid.uuid4())
    with _client() as client:
        response = client.post(
            f"/workflow/{args.workflow}",
            params={"version": args.version, "correlationId": correlation_id},
            json=payload,
        )
        if response.status_code >= 400:
            print(
                f"Conductor rejected workflow start: HTTP {response.status_code}", file=sys.stderr
            )
            return 2
        workflow_id = response.text.strip().strip('"')
        print(json.dumps({"workflow_id": workflow_id, "correlation_id": correlation_id}))
        if not args.wait:
            return 0
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            reply = client.get(f"/workflow/{workflow_id}", params={"includeTasks": "false"})
            if reply.status_code in {429, 502, 503, 504}:
                time.sleep(5)
                continue
            if reply.status_code >= 400:
                print(f"Conductor status failed: HTTP {reply.status_code}", file=sys.stderr)
                return 2
            state = reply.json()
            status = state.get("status")
            if status == "COMPLETED":
                print(
                    json.dumps(
                        {
                            "workflow_id": workflow_id,
                            "status": status,
                            "output": state.get("output", {}),
                        },
                        default=str,
                    )
                )
                return 0
            if status not in {"RUNNING", "PAUSED"}:
                print(
                    json.dumps(
                        {
                            "workflow_id": workflow_id,
                            "status": status,
                            "reason": state.get("reasonForIncompletion"),
                        },
                        default=str,
                    )
                )
                return 1
            time.sleep(3)
    print("Timed out waiting for workflow; reconcile before resubmitting.", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
