#!/usr/bin/env python3
"""Generate the machine-readable configuration JSON Schema."""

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

SCHEMA_DIR = SRC / "comex_worker" / "schemas"


def _schema_files() -> dict[str, dict[str, Any]]:
    files: dict[str, dict[str, Any]] = {}
    config_schema = AppConfig.model_json_schema(
        ref_template="#/$defs/{model}",
    )
    config_schema["$id"] = "https://github.com/ComEx-dev/ComEx-Worker/schemas/config.schema.json"
    files["config.schema.json"] = config_schema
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
