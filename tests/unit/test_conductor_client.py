from __future__ import annotations

import base64
import json
import ssl
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from comex_worker.conductor.client import (
    ConductorClient,
    preflight_unauthenticated_request,
)
from comex_worker.conductor.models import TaskResultPayload, serialized_output_bytes
from comex_worker.core.config import ConductorConfig
from comex_worker.core.errors import (
    AuthenticationError,
    AuthorizationError,
    ConfigError,
    ErrorCode,
    NetworkError,
    ProxyError,
    RequestValidationError,
    ResourceLimitError,
    TlsError,
)
from comex_worker.security.secrets import SecretResolver


def _config(**overrides: Any) -> ConductorConfig:
    data = {
        "base_url": "https://worker.example.test/api",
        "username": "win-sql-01",
        "password_ref": "env:COMEX_WORKER_PASSWORD",
        "poll_timeout_ms": 1000,
        "read_timeout_seconds": 10.0,
        "update_retries": 0,
        "backoff_initial_seconds": 0.05,
        "backoff_max_seconds": 0.2,
        "circuit_failure_threshold": 50,
    }
    data.update(overrides)
    return ConductorConfig.model_validate(data)


def _client(
    handler: Callable[[httpx.Request], httpx.Response], **overrides: Any
) -> ConductorClient:
    secrets = SecretResolver(environ={"COMEX_WORKER_PASSWORD": "secret-pass"})
    config = _config(**overrides)
    return ConductorClient(
        config,
        secrets,
        transport=httpx.MockTransport(handler),
        sleeper=_noop_sleep,
    )


async def _noop_sleep(_delay: float) -> None:
    return None


def _payload() -> TaskResultPayload:
    return TaskResultPayload(
        workflow_instance_id="wf-1",
        task_id="task-1",
        status="COMPLETED",
        output_data={"ok": True},
        worker_id="win-sql-01",
    )


def _task(task_id: str = "task-next") -> dict[str, Any]:
    return {
        "taskId": task_id,
        "workflowInstanceId": "wf-2",
        "taskType": "comex.sql.query",
        "inputData": {"request_id": "req"},
    }


async def test_poll_request_shape_auth_http11_and_parsing() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["method"] = request.method
        captured["url"] = request.url
        captured["auth"] = request.headers.get("authorization")
        captured["user_agent"] = request.headers.get("user-agent")
        return httpx.Response(200, json=[_task()])

    client = _client(handler, domain="sales")
    tasks = await client.poll("comex.sql.query", count=2, timeout_ms=1000)
    await client.aclose()
    assert [task.task_id for task in tasks] == ["task-next"]
    assert captured["method"] == "GET"
    assert captured["url"].path == "/api/tasks/poll/batch/comex.sql.query"
    assert captured["url"].params["workerid"] == "win-sql-01"
    assert captured["url"].params["count"] == "2"
    assert captured["url"].params["timeout"] == "1000"
    assert captured["url"].params["domain"] == "sales"
    expected = base64.b64encode(b"win-sql-01:secret-pass").decode()
    assert captured["auth"] == f"Basic {expected}"
    assert "HTTP/1.1" in captured["user_agent"]
    assert "secret-pass" not in repr(client)


async def test_poll_count_zero_and_204() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.params.get("count") == "0":
            return httpx.Response(200, json=[])
        return httpx.Response(204)

    client = _client(handler)
    assert await client.poll("comex.sql.query", count=0, timeout_ms=0) == []
    assert await client.poll("comex.sql.query", count=1, timeout_ms=100) == []
    await client.aclose()
    assert calls[0].url.params["count"] == "0"
    assert calls[0].url.params["timeout"] == "0"


@pytest.mark.parametrize(
    ("status", "error_type", "retryable"),
    [
        (401, AuthenticationError, False),
        (403, AuthorizationError, False),
        (404, ConfigError, False),
        (405, ConfigError, False),
        (400, ConfigError, False),
        (429, NetworkError, True),
        (500, NetworkError, True),
        (503, NetworkError, True),
    ],
)
async def test_poll_http_status_classification(
    status: int, error_type: type[Exception], retryable: bool
) -> None:
    client = _client(lambda request: httpx.Response(status, text="<html>secret</html>"))
    with pytest.raises(error_type) as info:
        await client.poll("comex.sql.query", count=1, timeout_ms=100)
    await client.aclose()
    assert info.value.retryable is retryable  # type: ignore[attr-defined]
    assert "secret" not in str(info.value)


async def test_poll_transport_failures_are_safe() -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    client = _client(timeout)
    with pytest.raises(NetworkError, match="timed out"):
        await client.poll("comex.sql.query", count=1, timeout_ms=100)
    await client.aclose()

    def tls_fail(request: httpx.Request) -> httpx.Response:
        error = httpx.ConnectError("connect failed", request=request)
        error.__cause__ = ssl.SSLError(1, "certificate verify failed")
        raise error

    client = _client(tls_fail)
    with pytest.raises(TlsError, match="certificate"):
        await client.poll("comex.sql.query", count=1, timeout_ms=100)
    await client.aclose()

    def proxy_fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ProxyError("proxy failure", request=request)

    client = _client(proxy_fail)
    with pytest.raises(ProxyError):
        await client.poll("comex.sql.query", count=1, timeout_ms=100)
    await client.aclose()


async def test_poll_malformed_payloads_raise_network_error() -> None:
    for payload in ("not json", "{}", '[{"bad": true}]'):
        client = _client(lambda request, body=payload: httpx.Response(200, text=body))
        with pytest.raises(NetworkError):
            await client.poll("comex.sql.query", count=1, timeout_ms=100)
        await client.aclose()


async def test_update_v2_returns_next_task_and_sends_expected_payload() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["path"] = request.url.path
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json=_task("task-2"))

    client = _client(handler)
    next_task = await client.update_task(_payload())
    await client.aclose()
    assert next_task is not None and next_task.task_id == "task-2"
    assert captured["path"] == "/api/tasks/update-v2"
    assert captured["body"]["taskId"] == "task-1"
    assert captured["body"]["status"] == "COMPLETED"
    assert captured["body"]["workerId"] == "win-sql-01"
    assert captured["body"]["outputData"] == {"ok": True}


async def test_update_v2_204_and_fallback_to_v1() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/tasks/update-v2":
            return httpx.Response(404)
        assert request.url.path == "/api/tasks"
        return httpx.Response(200, text="task-1")

    client = _client(handler)
    assert await client.update_task(_payload()) is None
    assert calls == [
        ("POST", "/api/tasks/update-v2"),
        ("POST", "/api/tasks"),
    ]
    # Subsequent updates stay on the fallback route.
    assert await client.update_task(_payload()) is None
    await client.aclose()
    assert calls[-1] == ("POST", "/api/tasks")

    client = _client(lambda request: httpx.Response(204))
    assert await client.update_task(_payload()) is None
    await client.aclose()


async def test_update_claim_next_false_uses_v1_route() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, text="task-1")

    client = _client(handler)
    assert await client.update_task(_payload(), claim_next=False) is None
    await client.aclose()
    assert paths == ["/api/tasks"]


async def test_update_rejects_oversized_output_before_sending_request() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200, json=_task("task-2"))

    client = _client(handler)

    def payload_of_size(size: int) -> TaskResultPayload:
        overhead = serialized_output_bytes({"v": ""})
        output = {"v": "x" * (size - overhead)}
        assert serialized_output_bytes(output) == size
        return _payload().model_copy(update={"output_data": output})

    await client.update_task(payload_of_size(65_536))
    assert len(calls) == 1
    with pytest.raises(ResourceLimitError) as info:
        await client.update_task(payload_of_size(65_537))
    await client.aclose()
    assert len(calls) == 1
    assert info.value.code is ErrorCode.RESOURCE_LIMIT
    assert "comex.sql.extract" in info.value.message
    assert "artifact" in info.value.message


@pytest.mark.parametrize(
    ("status", "error_type", "retryable"),
    [
        (400, RequestValidationError, False),
        (401, AuthenticationError, False),
        (403, AuthorizationError, False),
        (413, ResourceLimitError, False),
        (404, ConfigError, False),
        (405, ConfigError, False),
        (422, RequestValidationError, False),
        (429, NetworkError, True),
        (500, NetworkError, True),
    ],
)
async def test_update_error_classification(
    status: int, error_type: type[Exception], retryable: bool
) -> None:
    client = _client(lambda request: httpx.Response(status, text="raw upstream body"))
    with pytest.raises(error_type) as info:
        await client.update_task(_payload())
    await client.aclose()
    assert info.value.retryable is retryable  # type: ignore[attr-defined]
    assert "raw upstream body" not in str(info.value)


async def test_update_retries_network_5xx_with_bounded_attempts() -> None:
    attempts = 0
    sleeps: list[float] = []

    async def sleeper(delay: float) -> None:
        sleeps.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503)

    client = ConductorClient(
        _config(update_retries=2),
        SecretResolver(environ={"COMEX_WORKER_PASSWORD": "secret-pass"}),
        transport=httpx.MockTransport(handler),
        sleeper=sleeper,
    )
    with pytest.raises(NetworkError) as info:
        await client.update_task(_payload())
    await client.aclose()
    assert attempts == 3
    assert len(sleeps) == 2
    assert info.value.retryable is True


async def test_update_401_not_retried() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(401)

    client = ConductorClient(
        _config(update_retries=3),
        SecretResolver(environ={"COMEX_WORKER_PASSWORD": "secret-pass"}),
        transport=httpx.MockTransport(handler),
        sleeper=_noop_sleep,
    )
    with pytest.raises(AuthenticationError):
        await client.update_task(_payload())
    await client.aclose()
    assert attempts == 1


async def test_circuit_breaker_opens_after_failures() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503)

    client = _client(handler, circuit_failure_threshold=2, update_retries=0)
    for _ in range(2):
        with pytest.raises(NetworkError):
            await client.update_task(_payload())
    with pytest.raises(NetworkError, match="circuit"):
        await client.update_task(_payload())
    await client.aclose()
    assert attempts == 2


async def test_unauthenticated_preflight_never_sends_authorization() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["path"] = request.url.path
        captured["args"] = dict(request.url.params)
        return httpx.Response(
            401,
            headers={"WWW-Authenticate": 'Basic realm="ComEx worker"'},
            text="Unauthorized",
        )

    transport = httpx.MockTransport(handler)
    config = _config()
    original_init = httpx.AsyncClient.__init__
    created: dict[str, Any] = {}

    def fake_init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        captured["transport"] = kwargs.get("transport", transport)
        original_init(self, *args, **kwargs)

    # Use a direct AsyncClient with the MockTransport for preflight.
    def patched_init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        original_init(self, *args, **kwargs)

    httpx.AsyncClient.__init__ = patched_init  # type: ignore[method-assign]
    try:
        result = await preflight_unauthenticated_request(config, "comex.sql.query")
    finally:
        httpx.AsyncClient.__init__ = original_init  # type: ignore[method-assign]
    assert result.ok is True
    assert result.http_version == "HTTP/1.1"
    assert result.status_code == 401
    assert result.auth_realm == "ComEx worker"
    assert captured["auth"] is None
    assert captured["path"] == "/api/tasks/poll/batch/comex.sql.query"
    assert captured["args"] == {"workerid": "win-sql-01", "count": "0", "timeout": "0"}
    del created


async def test_preflight_rejects_open_or_wrong_realm_gateway() -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=[]))
    original_init = httpx.AsyncClient.__init__

    def patched_init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        original_init(self, *args, **kwargs)

    httpx.AsyncClient.__init__ = patched_init  # type: ignore[method-assign]
    try:
        result = await preflight_unauthenticated_request(_config(), "comex.sql.query")
    finally:
        httpx.AsyncClient.__init__ = original_init  # type: ignore[method-assign]
    assert result.ok is False
    assert result.status_code == 200

    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            401, headers={"WWW-Authenticate": 'Basic realm="Other realm"'}
        )
    )

    def patched_init2(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        original_init(self, *args, **kwargs)

    httpx.AsyncClient.__init__ = patched_init2  # type: ignore[method-assign]
    try:
        result = await preflight_unauthenticated_request(_config(), "comex.sql.query")
    finally:
        httpx.AsyncClient.__init__ = original_init  # type: ignore[method-assign]
    assert result.ok is False


async def test_authenticated_probe_uses_count_zero_and_auth() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["args"] = dict(request.url.params)
        captured["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json=[])

    client = _client(handler)
    result = await client.probe_authenticated("comex.sql.query")
    await client.aclose()
    assert result.ok is True
    assert captured["args"]["count"] == "0"
    assert captured["args"]["timeout"] == "0"
    assert captured["auth"].startswith("Basic ")


async def test_authenticated_probe_reports_rejection_and_claim() -> None:
    client = _client(lambda request: httpx.Response(401))
    result = await client.probe_authenticated("comex.sql.query")
    await client.aclose()
    assert result.ok is False and result.status_code == 401

    client = _client(lambda request: httpx.Response(200, json=[_task()]))
    result = await client.probe_authenticated("comex.sql.query")
    await client.aclose()
    assert result.ok is False
