from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.core.config import load_config
from comex_worker.core.identity import load_or_create_host_identity
from comex_worker.supervisor.control import ControlServer, rotate_control_token
from comex_worker.supervisor.supervisor import Supervisor
from tests.helpers import env_for_config, free_port, write_project


@pytest.mark.parametrize("action", ["start", "restart"])
async def test_worker_lifecycle_guides_supervisor_reload_after_worker_add(
    tmp_path: Path, action: str
) -> None:
    """The registered-worker CLI audit requires reload guidance for stale supervisor config."""

    def allow_second_worker(raw: dict[str, Any]) -> None:
        raw["supervisor"]["max_workers"] = 2
        raw["supervisor"]["max_sql_connections"] = 8

    config_path = write_project(tmp_path, control_port=free_port(), mutate=allow_second_worker)
    config = load_config(config_path)
    identity = load_or_create_host_identity(config.host.state_dir, configured_id=config.host.id)
    supervisor = Supervisor(config, identity, config_path)
    token = rotate_control_token(config.host.state_dir)
    server = ControlServer(supervisor, token, port=config.supervisor.control_port)
    runner = CliRunner()
    env = env_for_config(config_path)
    await server.start()
    try:
        command = ["worker", action, "dev-worker-2"]
        unknown = await asyncio.to_thread(runner.invoke, app, ["--json", *command], env=env)
        assert unknown.exit_code == 4, unknown.output
        assert json.loads(unknown.output)["error"]["code"] == "E_NOT_FOUND"

        added = runner.invoke(
            app,
            [
                "--json",
                "worker",
                "add",
                "--id",
                "dev-worker-2",
                "--task",
                "comex.worker.healthcheck",
                "--resource",
                "demo-sales",
                "--policy",
                "demo-sales=demo-read",
            ],
            env=env,
        )
        assert added.exit_code == 0, added.output

        result = await asyncio.to_thread(runner.invoke, app, ["--json", *command], env=env)
        assert result.exit_code == 5, result.output
        payload = json.loads(result.output)
        assert payload["ok"] is False
        assert payload["error"]["code"] == "E_CONFLICT"
        message = payload["error"]["message"]
        assert "dev-worker-2" in message
        assert "Restart the supervisor" in message
        assert f"retry 'comex-worker worker {action}'" in message

        human = await asyncio.to_thread(runner.invoke, app, command, env=env)
        assert human.exit_code == 5, human.output
        assert "Restart the supervisor" in " ".join(human.stderr.split())
    finally:
        await server.stop()
