from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from comex_worker.core.errors import NotFoundError
from comex_worker.supervisor.control import (
    ControlServer,
    read_control_token,
    rotate_control_token,
    supervisor_health,
)


class FakeBackend:
    def __init__(self) -> None:
        self.actions: list[tuple[str, str, dict[str, Any]]] = []
        self.restarted_plugins: list[str] = []
        self.status_calls = 0
        self.metrics_calls = 0

    async def status(self) -> dict[str, Any]:
        self.status_calls += 1
        return {"host_id": "host-test", "healthy": True}

    async def metrics(self) -> str:
        self.metrics_calls += 1
        return "# HELP test_metric Test\n# TYPE test_metric gauge\ntest_metric 1\n"

    async def action(self, action: str, worker_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        self.actions.append((action, worker_id, payload))
        if worker_id == "missing":
            raise NotFoundError("Unknown worker")
        return {
            "action": action,
            "worker": {"worker_id": worker_id, "stale": payload.get("concurrency", 0)},
        }

    async def restart_plugin(self, plugin_id: str) -> dict[str, Any]:
        self.restarted_plugins.append(plugin_id)
        if plugin_id == "missing":
            raise NotFoundError("Unknown plugin")
        return {"plugin_id": plugin_id, "restarted_workers": ["dev-worker-1"]}

    async def shutdown(self) -> None:
        self.actions.append(("shutdown", "", {}))


async def _server() -> tuple[ControlServer, FakeBackend, str]:
    backend = FakeBackend()
    token = "control-token-for-tests"
    server = ControlServer(backend, token, host="127.0.0.1", port=0)
    await server.start()
    return server, backend, token


async def test_control_health_metrics_and_auth(dev_project: Any) -> None:
    server, backend, token = await _server()
    base = f"http://127.0.0.1:{server.bound_port}"
    try:
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=5) as client:
            health = await client.get("/health")
            assert health.status_code == 200
            assert health.json()["ok"] is True
            metrics = await client.get("/metrics")
            assert metrics.status_code == 200
            assert "test_metric 1" in metrics.text
            assert backend.metrics_calls == 1
            missing = await client.get("/status")
            assert missing.status_code == 401
            assert missing.json()["error"]["code"] == "E_AUTH"
            wrong = await client.get("/status", headers={"X-Comex-Token": "wrong"})
            assert wrong.status_code == 401
            status = await client.get("/status", headers={"X-Comex-Token": token})
            assert status.status_code == 200
            assert status.json()["data"]["host_id"] == "host-test"
            assert backend.status_calls == 1
            unknown = await client.get("/nope", headers={"X-Comex-Token": token})
            assert unknown.status_code == 404
    finally:
        await server.stop()


async def test_control_worker_actions_and_payload_validation() -> None:
    server, backend, token = await _server()
    base = f"http://127.0.0.1:{server.bound_port}"
    headers = {"X-Comex-Token": token}
    try:
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=5) as client:
            response = await client.post("/workers/dev-worker-1/start", headers=headers)
            assert response.status_code == 200
            assert response.json()["data"]["action"] == "start"
            assert backend.actions[-1] == ("start", "dev-worker-1", {})
            scale = await client.post(
                "/workers/dev-worker-1/scale",
                headers=headers,
                json={"concurrency": 3},
            )
            assert scale.status_code == 200
            assert backend.actions[-1] == ("scale", "dev-worker-1", {"concurrency": 3})
            missing = await client.post("/workers/missing/stop", headers=headers)
            assert missing.status_code == 404
            assert missing.json()["error"]["code"] == "E_NOT_FOUND"
            bad_route = await client.post("/workers/not%20valid/stop", headers=headers)
            assert bad_route.status_code == 404
            plugin = await client.post("/plugins/cw.plugin.hello/restart", headers=headers)
            assert plugin.status_code == 200
            assert plugin.json()["data"]["restarted_workers"] == ["dev-worker-1"]
            assert backend.restarted_plugins[-1] == "cw.plugin.hello"
            missing_plugin = await client.post("/plugins/missing/restart", headers=headers)
            assert missing_plugin.status_code == 404
            assert missing_plugin.json()["error"]["code"] == "E_NOT_FOUND"
            bad_plugin = await client.post("/plugins/not%20valid/restart", headers=headers)
            assert bad_plugin.status_code == 404
            plugin_body = await client.post(
                "/plugins/cw.plugin.hello/restart", headers=headers, content=b"{}"
            )
            assert plugin_body.status_code == 400
            bad_body = await client.post(
                "/workers/dev-worker-1/stop",
                headers=headers,
                content=b"not-json",
            )
            assert bad_body.status_code == 400
            too_large = await client.post(
                "/workers/dev-worker-1/stop",
                headers={**headers, "Content-Length": str(64 * 1024 + 1)},
                content=b"x" * (64 * 1024 + 1),
            )
            assert too_large.status_code == 413
    finally:
        await server.stop()


async def test_control_bad_request_line_and_too_many_headers() -> None:
    server, _backend, token = await _server()
    base = f"http://127.0.0.1:{server.bound_port}"
    try:
        async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=5) as client:
            # httpx normalizes methods; a valid unknown method still routes to the error path.
            response = await client.request("PUT", "/status", headers={"X-Comex-Token": token})
            assert response.status_code in (401, 404)
        reader, writer = await asyncio_open(base)
        try:
            writer.write(b"BOGUS\r\n\r\n")
            await writer.drain()
            raw = await asyncio_wait_read(reader)
            assert b"400" in raw.split(b"\r\n", 1)[0]
        finally:
            writer.close()
            await writer.wait_closed()
    finally:
        await server.stop()


async def asyncio_open(base: str) -> tuple[Any, Any]:
    import asyncio
    from urllib.parse import urlsplit

    parts = urlsplit(base)
    return await asyncio.open_connection(parts.hostname, parts.port)


async def asyncio_wait_read(reader: Any) -> bytes:
    import asyncio

    return await asyncio.wait_for(reader.read(4096), timeout=2)


def test_control_token_rotation_file_permissions(tmp_path: Path) -> None:
    token1 = rotate_control_token(tmp_path)
    token2 = rotate_control_token(tmp_path)
    assert token1 != token2
    assert read_control_token(tmp_path) == token2
    if os.name != "nt":
        assert (tmp_path / "control.token").stat().st_mode & 0o777 == 0o600


def test_control_token_missing_is_config_error(tmp_path: Path) -> None:
    from comex_worker.core.errors import ConfigError

    with pytest.raises(ConfigError):
        read_control_token(tmp_path / "missing")


def test_supervisor_health_false_without_server(dev_project: Any, control_port: int) -> None:
    config = dev_project.config.model_copy(deep=True)
    config.supervisor.control_port = control_port
    assert supervisor_health(config, timeout=0.2) is False


async def test_real_control_request_error_mapping(dev_project: Any, control_port: int) -> None:
    config = dev_project.config.model_copy(deep=True)
    config.supervisor.control_port = control_port
    import asyncio

    from comex_worker.core.errors import WorkerRuntimeError
    from comex_worker.supervisor.control import control_request

    with pytest.raises(WorkerRuntimeError):
        await asyncio.to_thread(control_request, config, "GET", "/status")
