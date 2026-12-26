from __future__ import annotations

import json
from typing import Any

import pytest

from comex_worker.core.errors import ConfigError
from comex_worker.supervisor.heartbeat import (
    HeartbeatClient,
    HeartbeatLoop,
    InstanceSnapshot,
    read_heartbeat_state,
)
from tests.heartbeat_fakes import FakeHeartbeatServer, make_credential


def _snapshot() -> InstanceSnapshot:
    return InstanceSnapshot(state="running", active_tasks=1, capacity=2, instance_id="inst-01")


async def test_heartbeat_uses_apikey_header_only_and_never_leaks_key(dev_project: Any) -> None:
    config = dev_project.config
    with FakeHeartbeatServer() as server:
        config.conductor.heartbeat_url = server.heartbeat_url
        loop = HeartbeatLoop(
            config,
            make_credential(server),
            _snapshot,
            platform_fn=lambda: "linux",
        )
        await loop.run_once()
        await loop.aclose()
    request = server.requests[0]
    assert request["headers"]["apikey"] == server.api_key
    assert "authorization" not in request["headers"]
    assert server.api_key not in request["body"].decode("utf-8")
    state = read_heartbeat_state(config)
    assert state is not None
    assert server.api_key not in json.dumps(state)


async def test_heartbeat_refuses_redirects_and_insecure_production_url(
    dev_project: Any,
) -> None:
    config = dev_project.config
    with FakeHeartbeatServer() as server:
        server.push_response(302, "", headers={"Location": "https://evil.example/"})
        config.conductor.heartbeat_url = server.heartbeat_url
        loop = HeartbeatLoop(
            config,
            make_credential(server),
            _snapshot,
            platform_fn=lambda: "linux",
        )
        await loop.run_once()
        await loop.aclose()
        assert len(server.requests) == 1
        state = read_heartbeat_state(config)
        assert state is not None
        assert state["last_error_code"] == "redirect_error"
        config.host.environment = "production"
        config.conductor.heartbeat_url = "http://127.0.0.1:9/heartbeat/v1"
        with pytest.raises(ConfigError):
            HeartbeatClient(config, make_credential(server))
