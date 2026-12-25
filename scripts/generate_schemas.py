#!/usr/bin/env python3
"""Generate machine-readable configuration and task contract JSON Schemas."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from comex_worker.core.config import AppConfig  # noqa: E402
from comex_worker.tasks.models import (  # noqa: E402
    TASK_INPUT_MODELS,
    TASK_OUTPUT_MODELS,
)

SCHEMA_DIR = SRC / "comex_worker" / "schemas"


def _slug(task_type: str) -> str:
    return task_type.replace(".", "_")


def _schema_files() -> dict[str, dict[str, Any]]:
    files: dict[str, dict[str, Any]] = {}
    config_schema = AppConfig.model_json_schema(
        ref_template="#/$defs/{model}",
    )
    config_schema["$id"] = "https://github.com/ComEx-dev/ComEx-Worker/schemas/config.schema.json"
    files["config.schema.json"] = config_schema
    for task_type, model in sorted(TASK_INPUT_MODELS.items()):
        schema = model.model_json_schema(ref_template="#/$defs/{model}")
        schema["$id"] = (
            f"https://github.com/ComEx-dev/ComEx-Worker/schemas/task/{task_type}.input.schema.json"
        )
        schema["title"] = f"{task_type} input"
        files[f"task.{_slug(task_type)}.input.schema.json"] = schema
    for task_type, output_model in sorted(TASK_OUTPUT_MODELS.items()):
        schema = output_model.model_json_schema(by_alias=True, ref_template="#/$defs/{model}")
        schema["$id"] = (
            f"https://github.com/ComEx-dev/ComEx-Worker/schemas/task/{task_type}.output.schema.json"
        )
        schema["title"] = f"{task_type} output"
        files[f"task.{_slug(task_type)}.output.schema.json"] = schema
    return files


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="Fail if generated files are stale.")
    args = parser.parse_args()
    files = _schema_files()
    SCHEMA_DIR.mkdir(parents=True, exist_ok=True)
    stale: list[str] = []
    for name, schema in files.items():
        text = json.dumps(schema, indent=2, sort_keys=True) + "\n"
        target = SCHEMA_DIR / name
        if args.check:
            if not target.is_file() or target.read_text(encoding="utf-8") != text:
                stale.append(name)
        else:
            target.write_text(text, encoding="utf-8")
    if args.check and stale:
        print("Stale schema files: " + ", ".join(stale), file=sys.stderr)
        return 1
    print(f"{'Checked' if args.check else 'Wrote'} {len(files)} schema files in {SCHEMA_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
