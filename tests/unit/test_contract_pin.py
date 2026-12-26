from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from comex_worker.core.constants import CONTRACT_VERSION

ROOT = Path(__file__).resolve().parents[2]
PIN_PATH = ROOT / "docs" / "contracts" / "pin.json"


def test_contract_pin_manifest_matches_worker() -> None:
    pin = json.loads(PIN_PATH.read_text(encoding="utf-8"))
    assert pin["version"] == "1.0.0"
    assert pin["version"] == CONTRACT_VERSION
    assert pin["tag"] == "contracts-v1.0.0"
    assert len(pin["commit"]) == 40
    assert len(pin["release_asset_sha256"]) == 64
    assert len(pin["contract_checksums"]) == 9
    assert any(line.endswith("  openapi.yaml") for line in pin["contract_checksums"])
    assert pin["min_worker_version"] == "0.2.0"


def test_contract_pin_script_structural_check() -> None:
    result = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "check_contract_pin.py")],
        capture_output=True,
        text=True,
        cwd=ROOT,
    )
    assert result.returncode == 0, result.stderr
    assert "contract pin" in result.stdout
