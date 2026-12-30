from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import ValidationError

from comex_worker.core.constants import VERSION
from comex_worker.supervisor.heartbeat import (
    HeartbeatLoop,
    HeartbeatPayload,
    HeartbeatPlugin,
    InstanceSnapshot,
)
from tests.heartbeat_fakes import FakeHeartbeatServer, make_credential


def _bind(config: Any, server: FakeHeartbeatServer) -> Any:
    config.conductor.heartbeat_url = server.heartbeat_url
    return make_credential(server)


def _snapshot() -> InstanceSnapshot:
    return InstanceSnapshot(
        state="running",
        active_tasks=1,
        capacity=2,
        instance_id="inst-01",
        host_id="HOST-01",
        service_name=None,
    )


def _record(plugin_id: str = "cw.plugin.helloworld", **over: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "plugin_id": plugin_id,
        "repo": "ComEx-dev/CW.Plugin.HelloWorld",
        "commit": "a" * 40,
        "task_types": ["hello_work"],
        "entry_point": "hello_world.py",
    }
    record.update(over)
    return record


def _write_record(config: Any, plugins: dict[str, Any]) -> None:
    path = config.host.state_dir / "plugins"
    path.mkdir(parents=True, exist_ok=True)
    (path / "installed.json").write_text(json.dumps({"plugins": plugins}), encoding="utf-8")


async def test_heartbeat_reports_installed_records_and_explicit_empty(dev_project: Any) -> None:
    config = dev_project.config
    with FakeHeartbeatServer() as server:
        loop = HeartbeatLoop(config, _bind(config, server), _snapshot, platform_fn=lambda: "linux")
        await loop.run_once()
        body = server.requests[-1]["json"]
        assert "plugins" not in body  # legacy shape when no installed record exists
        record = _record(extra_secret="SECRET-MARKER")
        _write_record(
            config,
            {
                "cw.plugin.zeta": _record(
                    plugin_id="cw.plugin.zeta", repo="ComEx-dev/CW.Plugin.Zeta"
                ),
                "cw.plugin.helloworld": record,
            },
        )
        await loop.run_once()
        body = server.requests[-1]["json"]
        assert [p["id"] for p in body["plugins"]] == ["cw.plugin.helloworld", "cw.plugin.zeta"]
        first = body["plugins"][0]
        assert set(first) == {"id", "repo", "commit", "task_types", "entry_point"}
        assert first == {
            "id": "cw.plugin.helloworld",
            "repo": "ComEx-dev/CW.Plugin.HelloWorld",
            "commit": "a" * 40,
            "task_types": ["hello_work"],
            "entry_point": "hello_world.py",
        }
        assert "SECRET-MARKER" not in json.dumps(body)
        _write_record(config, {})
        await loop.run_once()
        assert server.requests[-1]["json"]["plugins"] == []
        await loop.aclose()


def test_heartbeat_plugin_payload_bounds_and_validation() -> None:
    plugins = [
        HeartbeatPlugin(
            id=f"cw.plugin.p{i}",
            repo=f"ComEx-dev/CW.Plugin.P{i}",
            commit="b" * 40,
            task_types=["hello_work"],
            entry_point="hello_world.py",
        )
        for i in range(32)
    ]
    payload = HeartbeatPayload(
        worker_version=VERSION,
        platform="linux",
        state="running",
        active_tasks=0,
        capacity=1,
        plugins=plugins,
    )
    assert len(payload.to_wire()["plugins"]) == 32
    with pytest.raises(ValidationError):
        HeartbeatPayload(
            worker_version=VERSION,
            platform="linux",
            state="running",
            active_tasks=0,
            capacity=1,
            plugins=plugins + plugins[:1],
        )
    base = {
        "id": "cw.plugin.helloworld",
        "repo": "ComEx-dev/CW.Plugin.HelloWorld",
        "commit": "a" * 40,
        "task_types": ["hello_work"],
        "entry_point": "hello_world.py",
    }
    for over in (
        {"id": "Bad Id"},
        {"repo": "not-a-repo"},
        {"commit": "abc"},
        {"commit": "Z" * 40},
        {"task_types": []},
        {"task_types": "hello_work"},
        {"task_types": ["Bad Type"]},
        {"task_types": ["hello_work", "hello_work"]},
        {"entry_point": "../escape.py"},
        {"entry_point": "/abs.py"},
        {"entry_point": "win\\path.py"},
        {"extra": "x"},
    ):
        with pytest.raises(ValidationError):
            HeartbeatPlugin.model_validate({**base, **over})


async def test_heartbeat_skips_malformed_installed_record_entries(dev_project: Any) -> None:
    config = dev_project.config
    _write_record(
        config,
        {
            "cw.plugin.good": _record(plugin_id="cw.plugin.good", repo="ComEx-dev/CW.Plugin.Good"),
            "cw.plugin.bad": _record(plugin_id="cw.plugin.bad", commit="not-a-commit"),
        },
    )
    with FakeHeartbeatServer() as server:
        loop = HeartbeatLoop(config, _bind(config, server), _snapshot, platform_fn=lambda: "linux")
        await loop.run_once()
        body = server.requests[-1]["json"]
        assert [p["id"] for p in body["plugins"]] == ["cw.plugin.good"]
        await loop.aclose()
