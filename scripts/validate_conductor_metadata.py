#!/usr/bin/env python3
"""Validate checked-in Conductor task definitions and workflow examples."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from comex_worker.tasks.models import TASK_INPUT_MODELS, TASK_OUTPUT_MODELS  # noqa: E402

TASK_DIR = ROOT / "conductor" / "task-definitions"
WORKFLOW_DIR = ROOT / "conductor" / "workflows"
REQUIRED_TASK_DEFS = {
    "comex.sql.query",
    "comex.sql.extract",
    "comex.sql.procedure",
    "comex.sql.healthcheck",
    "comex.data.transform",
    "comex.data.export",
    "comex.worker.healthcheck",
}
REQUIRED_WORKFLOWS = {
    "comex_sql_query_example",
    "comex_sql_extract_async",
    "comex_sql_extract_incremental",
    "comex_sql_parallel_extract",
    "comex_sql_etl",
    "comex_sql_extract_dagster",
}
_EXPRESSION = re.compile(r"\$\{([^}]+)\}")


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _schema_keys(model: Any, *, by_alias: bool = False) -> set[str]:
    return set(model.model_json_schema(by_alias=by_alias).get("properties", {}))


def validate_task_defs() -> tuple[dict[str, dict[str, Any]], list[str]]:
    errors: list[str] = []
    defs: dict[str, dict[str, Any]] = {}
    for path in sorted(TASK_DIR.glob("*.json")):
        data = _load(path)
        if not isinstance(data, dict):
            errors.append(f"{path.name}: task definition must be an object")
            continue
        name = data.get("name")
        if not isinstance(name, str) or not name:
            errors.append(f"{path.name}: missing name")
            continue
        if path.stem != name:
            errors.append(f"{path.name}: filename does not match task name {name!r}")
        if name in defs:
            errors.append(f"{path.name}: duplicate task definition {name!r}")
        defs[name] = data
        for field in (
            "description",
            "ownerEmail",
            "retryCount",
            "retryLogic",
            "retryDelaySeconds",
            "timeoutPolicy",
            "timeoutSeconds",
            "responseTimeoutSeconds",
            "pollTimeoutSeconds",
            "concurrentExecLimit",
            "inputKeys",
            "outputKeys",
        ):
            if field not in data:
                errors.append(f"{name}: missing {field}")
        timeout = data.get("timeoutSeconds", 0)
        response = data.get("responseTimeoutSeconds", 0)
        poll = data.get("pollTimeoutSeconds", 0)
        if not (isinstance(timeout, int) and timeout > 0):
            errors.append(f"{name}: timeoutSeconds must be positive")
        if not (isinstance(response, int) and 0 < response < timeout):
            errors.append(f"{name}: responseTimeoutSeconds must be between 0 and timeoutSeconds")
        if not (isinstance(poll, int) and poll > 0):
            errors.append(f"{name}: pollTimeoutSeconds must be positive")
        if data.get("retryLogic") not in {"FIXED", "EXPONENTIAL_BACKOFF"}:
            errors.append(f"{name}: unexpected retryLogic")
        if data.get("timeoutPolicy") not in {"RETRY", "TIME_OUT_WF", "ALERT_ONLY"}:
            errors.append(f"{name}: unexpected timeoutPolicy")
        model = TASK_INPUT_MODELS.get(name)
        if model is None:
            errors.append(f"{name}: no runtime input model")
            continue
        expected_in = _schema_keys(model)
        expected_out = _schema_keys(TASK_OUTPUT_MODELS[name], by_alias=True)
        input_keys = set(data.get("inputKeys", []))
        output_keys = set(data.get("outputKeys", []))
        if not input_keys <= expected_in or not expected_in <= input_keys:
            errors.append(
                f"{name}: inputKeys differ from runtime model: "
                f"missing={sorted(expected_in - input_keys)} extra={sorted(input_keys - expected_in)}"
            )
        if name == "comex.sql.procedure":
            procedure_expected = _schema_keys(TASK_OUTPUT_MODELS[name], by_alias=True) | {
                "artifact_id",
                "artifact_ref",
                "destination_id",
                "format",
                "compression",
                "size_bytes",
                "sha256",
                "schema",
                "extracted_at",
                "processing_duration_ms",
                "expires_at",
                "resource_id",
                "template_id",
                "template_version",
                "procedure",
                "mode",
                "watermark",
                "source_artifacts",
                "operation",
                "transform_operations",
            }
            expected_out = procedure_expected
        if output_keys != expected_out:
            errors.append(
                f"{name}: outputKeys differ from runtime contract: "
                f"missing={sorted(expected_out - output_keys)} extra={sorted(output_keys - expected_out)}"
            )
    missing = REQUIRED_TASK_DEFS - set(defs)
    if missing:
        errors.append("missing required task definitions: " + ", ".join(sorted(missing)))
    return defs, errors


def _collect_refs(task: dict[str, Any], refs: list[str], errors: list[str], scope: str) -> None:
    ref = task.get("taskReferenceName")
    if not isinstance(ref, str) or not ref:
        errors.append(f"{scope}: task without taskReferenceName")
        return
    if ref in refs:
        errors.append(f"{scope}: duplicate taskReferenceName {ref!r}")
    refs.append(ref)


def _check_expressions(
    value: Any,
    *,
    scope: str,
    input_params: set[str],
    refs: set[str],
    errors: list[str],
) -> None:
    if isinstance(value, str):
        for expression in _EXPRESSION.findall(value):
            parts = expression.strip().split(".")
            if len(parts) == 2 and parts[1] == "output":
                if parts[0] not in refs:
                    errors.append(
                        f"{scope}: expression references unknown task output {parts[0]!r}"
                    )
                continue
            if len(parts) < 3:
                errors.append(f"{scope}: malformed expression ${{{expression}}}")
                continue
            root, channel, remainder = parts[0], parts[1], ".".join(parts[2:])
            if root == "workflow" and channel == "input":
                if remainder.split(".")[0] not in input_params:
                    errors.append(
                        f"{scope}: expression references undeclared workflow input {remainder!r}"
                    )
            elif channel == "output":
                if root not in refs:
                    errors.append(f"{scope}: expression references unknown task output {root!r}")
                if not remainder:
                    errors.append(f"{scope}: empty task output reference {root!r}")
            else:
                errors.append(
                    f"{scope}: expression ${{{expression}}} is not an input/output reference"
                )
    elif isinstance(value, dict):
        for item in value.values():
            _check_expressions(
                item, scope=scope, input_params=input_params, refs=refs, errors=errors
            )
    elif isinstance(value, list):
        for item in value:
            _check_expressions(
                item, scope=scope, input_params=input_params, refs=refs, errors=errors
            )


def _validate_simple_task(
    task: dict[str, Any],
    *,
    defs: dict[str, dict[str, Any]],
    workflow_name: str,
    refs: list[str],
    errors: list[str],
) -> None:
    if task.get("type") != "SIMPLE":
        errors.append(f"{workflow_name}: unsupported nested task type {task.get('type')!r}")
        return
    name = task.get("name")
    _collect_refs(task, refs, errors, f"{workflow_name}/{name}")
    if name not in defs:
        errors.append(f"{workflow_name}: task {name!r} is not defined")
        return
    params = task.get("inputParameters", {})
    if not isinstance(params, dict):
        errors.append(f"{workflow_name}/{name}: inputParameters must be an object")
        return
    allowed = set(defs[name].get("inputKeys", []))
    extra = set(params) - allowed
    if extra:
        errors.append(f"{workflow_name}/{name}: unknown input parameters {sorted(extra)}")


def validate_workflows(defs: dict[str, dict[str, Any]]) -> list[str]:
    errors: list[str] = []
    names: set[str] = set()
    for path in sorted(WORKFLOW_DIR.glob("*.json")):
        data = _load(path)
        if not isinstance(data, dict):
            errors.append(f"{path.name}: workflow must be an object")
            continue
        name = data.get("name")
        if not isinstance(name, str) or not name:
            errors.append(f"{path.name}: missing workflow name")
            continue
        if name in names:
            errors.append(f"{path.name}: duplicate workflow name {name!r}")
        names.add(name)
        if path.stem != name:
            errors.append(f"{path.name}: filename does not match workflow name {name!r}")
        if data.get("schemaVersion") != 2:
            errors.append(f"{name}: schemaVersion must be 2")
        if not isinstance(data.get("version"), int) or data["version"] < 1:
            errors.append(f"{name}: version must be a positive integer")
        if not data.get("ownerEmail"):
            errors.append(f"{name}: ownerEmail is required")
        timeout = data.get("timeoutSeconds")
        if not isinstance(timeout, int) or timeout <= 0:
            errors.append(f"{name}: timeoutSeconds must be positive")
        inputs = data.get("inputParameters")
        if not isinstance(inputs, list) or not all(isinstance(item, str) for item in inputs):
            errors.append(f"{name}: inputParameters must be a list of names")
            inputs = []
        input_set = set(inputs)
        tasks = data.get("tasks")
        if not isinstance(tasks, list) or not tasks:
            errors.append(f"{name}: tasks must be a non-empty list")
            continue
        refs: list[str] = []
        for task in tasks:
            if not isinstance(task, dict):
                errors.append(f"{name}: task must be an object")
                continue
            task_type = task.get("type")
            if task_type == "SIMPLE":
                _validate_simple_task(task, defs=defs, workflow_name=name, refs=refs, errors=errors)
            elif task_type == "FORK_JOIN":
                _collect_refs(task, refs, errors, f"{name}/fork")
                branches = task.get("forkTasks")
                if not isinstance(branches, list) or not branches:
                    errors.append(f"{name}: FORK_JOIN requires forkTasks")
                    continue
                for branch in branches:
                    if not isinstance(branch, list) or not branch:
                        errors.append(f"{name}: each fork branch must be a non-empty task list")
                        continue
                    for child in branch:
                        if isinstance(child, dict):
                            _validate_simple_task(
                                child, defs=defs, workflow_name=name, refs=refs, errors=errors
                            )
            elif task_type == "JOIN":
                _collect_refs(task, refs, errors, f"{name}/join")
                join_on = task.get("joinOn")
                if not isinstance(join_on, list) or not join_on:
                    errors.append(f"{name}: JOIN requires non-empty joinOn")
                else:
                    unknown = set(join_on) - set(refs)
                    if unknown:
                        errors.append(f"{name}: JOIN references unknown tasks {sorted(unknown)}")
            else:
                errors.append(f"{name}: unsupported task type {task_type!r}")
        ref_set = set(refs)
        _check_expressions(tasks, scope=name, input_params=input_set, refs=ref_set, errors=errors)
        _check_expressions(
            data.get("outputParameters", {}),
            scope=f"{name}/outputs",
            input_params=input_set,
            refs=ref_set,
            errors=errors,
        )
    missing = REQUIRED_WORKFLOWS - names
    if missing:
        errors.append("missing required workflows: " + ", ".join(sorted(missing)))
    return errors


def main() -> int:
    defs, errors = validate_task_defs()
    errors.extend(validate_workflows(defs))
    if errors:
        for error in errors:
            print(f"ERROR: {error}", file=sys.stderr)
        print(f"{len(errors)} metadata validation error(s)", file=sys.stderr)
        return 1
    workflow_count = len(list(WORKFLOW_DIR.glob("*.json")))
    print(f"Validated {len(defs)} task definitions and {workflow_count} workflows")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
