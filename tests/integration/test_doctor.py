from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from comex_worker.core.config import load_config
from comex_worker.observability.diagnostics import run_doctor
from tests.helpers import write_project


async def test_doctor_network_checks_against_fake_gateway(
    tmp_path: Path, fake_conductor: Any
) -> None:
    path = write_project(tmp_path, conductor_url=fake_conductor.base_url)
    config = load_config(path)
    result = await run_doctor(config)
    assert result["healthy"] is True, result
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["conductor_auth"]["status"] == "pass"
    assert checks["tls_conductor"]["status"] == "pass"
    assert checks["tcp_conductor"]["status"] == "pass"
    assert checks["dns_conductor"]["status"] == "pass"
    assert checks["storage:local-artifacts"]["status"] == "pass"
    assert checks["odbc_driver"]["status"] == "skip"
    assert fake_conductor.auth_challenges >= 1
    # No work is claimed by doctor: the authenticated probe uses count=0.
    assert fake_conductor.claimed == []


async def test_doctor_reports_auth_failure_but_preflight_passes(
    tmp_path: Path, fake_conductor: Any
) -> None:
    fake_conductor.allow_auth = False
    path = write_project(tmp_path, conductor_url=fake_conductor.base_url)
    config = load_config(path)
    result = await run_doctor(config)
    assert result["healthy"] is False
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["tls_conductor"]["status"] == "pass"  # 401 challenge still proves gateway/TLS
    assert checks["conductor_auth"]["status"] == "fail"
    assert checks["conductor_auth"]["owner"] == "corporate-it"


async def test_doctor_offline_skips_network(tmp_path: Path) -> None:
    path = write_project(tmp_path)
    config = load_config(path)
    result = await run_doctor(config, offline=True)
    assert result["healthy"] is True
    assert any(
        check["name"] == "network" and check["status"] == "skip" for check in result["checks"]
    )
    assert any(
        check["name"] == "odbc_driver" and check["status"] == "skip" for check in result["checks"]
    )


async def test_doctor_missing_secret_reports_auth_failure(
    tmp_path: Path, fake_conductor: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = write_project(tmp_path, conductor_url=fake_conductor.base_url)
    monkeypatch.delenv("COMEX_WORKER_PASSWORD", raising=False)
    config = load_config(path)
    result = await run_doctor(config)
    checks = {check["name"]: check for check in result["checks"]}
    assert checks["conductor_auth"]["status"] == "fail"
    assert checks["conductor_auth"]["evidence"] == "measured"
    assert result["healthy"] is False
