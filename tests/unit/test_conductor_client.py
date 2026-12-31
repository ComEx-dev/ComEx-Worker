from __future__ import annotations

import json
import socket
import ssl
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from comex_worker.conductor.client import (
    ConductorClient,
    preflight_unauthenticated_request,
)
from comex_worker.conductor.models import (
    TaskExecLog,
    TaskResultPayload,
    serialized_logs_bytes,
    serialized_output_bytes,
)
from comex_worker.core.config import ConductorConfig
from comex_worker.core.errors import (
    AuthenticationError,
    AuthorizationError,
    ConfigError,
    ConflictError,
    ErrorCode,
    NetworkError,
    ProxyError,
    RequestValidationError,
    ResourceLimitError,
    TlsError,
)
from comex_worker.security.secrets import SecretResolver
from tests.helpers import write_credential

API_KEY = "cw_" + "A" * 43
WORKER_UUID = "11111111-1111-4111-8111-111111111111"


def _credential_file() -> Path:
    path = Path(tempfile.mkdtemp(prefix="comex-cred-")) / "credential.json"
    return write_credential(path, worker_id=WORKER_UUID, api_key=API_KEY)


CREDENTIAL_PATH = _credential_file()


def _config(**overrides: Any) -> ConductorConfig:
    data = {
        "base_url": "https://worker.hecvncomex.com/api",
        "auth_mode": "api_key",
        "credential_ref": f"file:{CREDENTIAL_PATH}",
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
    worker_id = overrides.pop("expected_worker_id", None)
    secrets = SecretResolver(environ={})
    config = _config(**overrides)
    return ConductorClient(
        config,
        secrets,
        worker_id=worker_id,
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
        worker_id=WORKER_UUID,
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
        captured["apikey"] = request.headers.get("apikey")
        captured["user_agent"] = request.headers.get("user-agent")
        return httpx.Response(200, json=[_task()])

    client = _client(handler, domain="sales")
    tasks = await client.poll("comex.sql.query", count=2, timeout_ms=1000)
    await client.aclose()
    assert [task.task_id for task in tasks] == ["task-next"]
    assert captured["method"] == "GET"
    assert captured["url"].path == "/api/tasks/poll/batch/comex.sql.query"
    assert captured["url"].params["workerid"] == WORKER_UUID
    assert captured["url"].params["count"] == "2"
    assert captured["url"].params["timeout"] == "1000"
    assert "domain" not in captured["url"].params
    assert captured["auth"] is None
    assert captured["apikey"] == API_KEY
    assert "HTTP/1.1" in captured["user_agent"]
    assert API_KEY not in repr(client)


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


async def test_poll_clamps_count_and_timeout_to_contract_caps() -> None:
    captured: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(dict(request.url.params))
        return httpx.Response(200, json=[])

    client = _client(handler)
    await client.poll("comex.sql.query", count=99, timeout_ms=99_999)
    await client.poll("comex.sql.query", count=-5, timeout_ms=-100)
    await client.aclose()
    assert captured[0] == {"workerid": WORKER_UUID, "count": "10", "timeout": "5000"}
    assert captured[1] == {"workerid": WORKER_UUID, "count": "0", "timeout": "0"}


@pytest.mark.parametrize(
    ("status", "error_type", "retryable"),
    [
        (401, AuthenticationError, False),
        (403, AuthorizationError, False),
        (409, ConflictError, False),
        (410, ConflictError, False),
        (426, ConfigError, False),
        (302, ConfigError, False),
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


async def test_probe_authenticated_426_reports_version_guidance() -> None:
    client = _client(
        lambda request: httpx.Response(426, json={"error": {"code": "WORKER_VERSION_UNSUPPORTED"}})
    )
    result = await client.probe_authenticated("comex.sql.healthcheck")
    await client.aclose()
    assert result.ok is False
    assert result.status_code == 426
    assert "0.6.2" in result.detail
    assert "upgrade comex-worker" in result.detail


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
    assert captured["body"]["workerId"] == WORKER_UUID
    assert captured["body"]["outputData"] == {"ok": True}


async def test_update_passes_supports_cancellation_through() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = json.loads(request.content)
        return httpx.Response(204)

    client = _client(handler)
    payload = _payload().model_copy(update={"supports_cancellation": True})
    assert await client.update_task(payload) is None
    await client.aclose()
    assert captured["body"]["supportsCancellation"] is True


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
    assert "artifact destination" in info.value.message
    assert "artifact" in info.value.message


async def test_update_enforces_serialized_logs_limit_before_sending_request() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(204)

    client = _client(handler)
    valid = _payload().model_copy(update={"logs": [TaskExecLog(log="ok")]})
    assert await client.update_task(valid) is None
    assert len(bodies) == 1
    assert bodies[0]["logs"] == [{"log": "ok"}]

    logs = [TaskExecLog(log="x" * 4000) for _ in range(5)]
    assert serialized_logs_bytes(logs) > 16_384
    oversized = _payload().model_copy(update={"logs": logs})
    with pytest.raises(ResourceLimitError) as info:
        await client.update_task(oversized)
    await client.aclose()
    assert len(bodies) == 1
    assert "16384" in info.value.message


@pytest.mark.parametrize(
    ("status", "error_type", "retryable"),
    [
        (400, RequestValidationError, False),
        (401, AuthenticationError, False),
        (403, AuthorizationError, False),
        (409, ConflictError, False),
        (410, ConflictError, False),
        (426, ConfigError, False),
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
        SecretResolver(environ={}),
        transport=httpx.MockTransport(handler),
        sleeper=sleeper,
    )
    with pytest.raises(NetworkError) as info:
        await client.update_task(_payload(), claim_next=False)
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
        SecretResolver(environ={}),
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
            headers={
                "Date": "Fri, 26 Dec 2026 06:00:00 GMT",
            },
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
    assert result.server_time is not None
    assert captured["auth"] is None
    assert captured["path"] == "/api/tasks/poll/batch/comex.sql.query"
    assert captured["args"] == {"count": "0", "timeout": "0"}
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
        captured["apikey"] = request.headers.get("apikey")
        return httpx.Response(200, json=[])

    client = _client(handler)
    result = await client.probe_authenticated("comex.sql.query")
    await client.aclose()
    assert result.ok is True
    assert captured["args"]["count"] == "0"
    assert captured["args"]["timeout"] == "0"
    assert captured["args"]["workerid"] == WORKER_UUID
    assert captured["auth"] is None
    assert captured["apikey"] == API_KEY


async def test_authenticated_probe_reports_rejection_and_claim() -> None:
    client = _client(lambda request: httpx.Response(401))
    result = await client.probe_authenticated("comex.sql.query")
    await client.aclose()
    assert result.ok is False and result.status_code == 401

    client = _client(lambda request: httpx.Response(200, json=[_task()]))
    result = await client.probe_authenticated("comex.sql.query")
    await client.aclose()
    assert result.ok is False


async def test_credential_worker_id_matches_registration_identity() -> None:
    client = _client(lambda request: httpx.Response(200, json=[]), expected_worker_id=WORKER_UUID)
    assert client.worker_id == WORKER_UUID
    await client.aclose()
    with pytest.raises(ConfigError, match="worker_id"):
        _client(
            lambda request: httpx.Response(200, json=[]),
            expected_worker_id="22222222-2222-4222-8222-222222222222",
        )


async def test_basic_mode_keeps_migration_transport() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["auth"] = request.headers.get("authorization")
        captured["apikey"] = request.headers.get("apikey")
        captured["workerid"] = request.url.params.get("workerid")
        captured["domain"] = request.url.params.get("domain")
        return httpx.Response(404)

    config = _config(
        auth_mode="basic",
        username="win-sql-01",
        password_ref="env:COMEX_WORKER_PASSWORD",
        credential_ref="credential:default",
        domain="sales",
    )
    client = ConductorClient(
        config,
        SecretResolver(environ={"COMEX_WORKER_PASSWORD": "secret-pass"}),
        transport=httpx.MockTransport(handler),
        sleeper=_noop_sleep,
    )
    with pytest.raises(ConfigError):
        await client.poll("comex.sql.query", count=1, timeout_ms=100)
    await client.aclose()
    assert captured["auth"].startswith("Basic ")
    assert captured["apikey"] is None
    assert captured["workerid"] == "win-sql-01"
    assert captured["domain"] == "sales"


async def test_update_honors_retry_after_on_429() -> None:
    attempts = 0
    sleeps: list[float] = []

    async def sleeper(delay: float) -> None:
        sleeps.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(204)

    client = ConductorClient(
        _config(update_retries=2),
        SecretResolver(environ={}),
        transport=httpx.MockTransport(handler),
        sleeper=sleeper,
    )
    assert await client.update_task(_payload(), claim_next=False) is None
    await client.aclose()
    assert attempts == 2
    assert sleeps == [2.0]


async def test_error_code_is_surfaced_without_body_leak() -> None:
    client = _client(
        lambda request: httpx.Response(
            403, json={"error": {"code": "WORKER_NOT_ACTIVE", "message": "secret-body"}}
        )
    )
    with pytest.raises(AuthorizationError) as info:
        await client.poll("comex.sql.query", count=1, timeout_ms=100)
    await client.aclose()
    assert "WORKER_NOT_ACTIVE" in str(info.value)
    assert "secret-body" not in str(info.value)


async def test_update_v2_ambiguous_failure_is_not_retried() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503)

    client = ConductorClient(
        _config(update_retries=3),
        SecretResolver(environ={}),
        transport=httpx.MockTransport(handler),
        sleeper=_noop_sleep,
    )
    with pytest.raises(NetworkError) as info:
        await client.update_task(_payload())
    await client.aclose()
    assert attempts == 1
    assert info.value.retryable is True


async def test_update_v2_lost_response_timeout_not_retried_then_v1_replay() -> None:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/api/tasks/update-v2":
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, text="task-1")

    client = _client(handler, update_retries=3)
    with pytest.raises(NetworkError) as info:
        await client.update_task(_payload())
    assert info.value.retryable is True
    assert paths == ["/api/tasks/update-v2"]
    assert await client.update_task(_payload(), claim_next=False) is None
    await client.aclose()
    assert paths == ["/api/tasks/update-v2", "/api/tasks"]


async def test_update_429_without_retry_after_defaults_to_60s() -> None:
    attempts = 0
    sleeps: list[float] = []

    async def sleeper(delay: float) -> None:
        sleeps.append(delay)

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429)
        return httpx.Response(204)

    client = ConductorClient(
        _config(update_retries=2),
        SecretResolver(environ={}),
        transport=httpx.MockTransport(handler),
        sleeper=sleeper,
    )
    assert await client.update_task(_payload(), claim_next=False) is None
    await client.aclose()
    assert attempts == 2
    assert sleeps == [60.0]


async def test_update_rejects_foreign_worker_id_locally() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(204)

    client = _client(handler)
    payload = _payload().model_copy(update={"worker_id": "22222222-2222-4222-8222-222222222222"})
    with pytest.raises(ConfigError, match="worker_id"):
        await client.update_task(payload)
    await client.aclose()
    assert calls == []


async def test_update_surfaces_unsupported_field_error_code() -> None:
    client = _client(
        lambda request: httpx.Response(
            400, json={"error": {"code": "UNSUPPORTED_FIELD", "message": "nope"}}
        )
    )
    with pytest.raises(RequestValidationError) as info:
        await client.update_task(_payload())
    await client.aclose()
    assert "UNSUPPORTED_FIELD" in str(info.value)
    assert info.value.retryable is False


async def _preflight_with_transport(
    handler: Callable[[httpx.Request], httpx.Response], **overrides: Any
) -> Any:
    transport = httpx.MockTransport(handler)
    config = _config(**overrides)
    original_init = httpx.AsyncClient.__init__

    def patched_init(self: httpx.AsyncClient, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = transport
        original_init(self, *args, **kwargs)

    httpx.AsyncClient.__init__ = patched_init  # type: ignore[method-assign]
    try:
        return await preflight_unauthenticated_request(config, "comex.sql.query")
    finally:
        httpx.AsyncClient.__init__ = original_init  # type: ignore[method-assign]


@pytest.mark.parametrize(
    ("category", "remediation_fragment", "exception_factory"),
    [
        (
            "connect_timeout",
            "TCP 443",
            lambda request: httpx.ConnectTimeout("connect timed out", request=request),
        ),
        (
            "read_timeout",
            "read_timeout_seconds",
            lambda request: httpx.ReadTimeout("read timed out", request=request),
        ),
        (
            "proxy_auth",
            "HTTP_PROXY",
            lambda request: httpx.ProxyError("407 Proxy Authentication Required", request=request),
        ),
        (
            "proxy",
            "proxy",
            lambda request: httpx.ProxyError("proxy connect failed", request=request),
        ),
    ],
)
async def test_preflight_classifies_transport_failures(
    category: str, remediation_fragment: str, exception_factory: Any
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise exception_factory(request)

    result = await _preflight_with_transport(handler)
    assert result.ok is False
    assert result.category == category
    assert result.remediation is not None
    assert remediation_fragment in result.remediation
    assert result.latency_ms is not None and result.latency_ms >= 0


async def test_preflight_classifies_dns_failure_without_leaking_details() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        error = httpx.ConnectError("getaddrinfo failed secret-host", request=request)
        error.__cause__ = socket.gaierror(-2, "Name or service not known")
        raise error

    result = await _preflight_with_transport(handler)
    assert result.category == "dns"
    assert "DNS" in (result.remediation or "")
    assert result.detail == "DNS resolution failed for the Conductor hostname"


@pytest.mark.parametrize(
    ("error_text", "category"),
    [
        ("certificate verify failed", "tls_trust"),
        (
            "Basic Constraints of CA cert not marked critical",
            "legacy_zscaler_root",
        ),
    ],
)
async def test_preflight_classifies_tls_trust_and_legacy_zscaler_root(
    error_text: str, category: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        error = httpx.ConnectError("connect failed", request=request)
        error.__cause__ = ssl.SSLError(1, error_text)
        raise error

    result = await _preflight_with_transport(handler)
    assert result.category == category
    assert result.remediation is not None
    if category == "legacy_zscaler_root":
        assert "renewed" in result.remediation
        assert "never disable TLS verification" in result.remediation
    else:
        assert "CA" in result.remediation


async def test_preflight_classifies_redirect_and_http_statuses_without_body_leak() -> None:
    redirect = await _preflight_with_transport(
        lambda request: httpx.Response(
            302, headers={"Location": "https://sso.example.test/login"}, text="secret-body"
        )
    )
    assert redirect.category == "redirect"
    assert "redirects are disabled" in redirect.detail
    assert "secret-body" not in json.dumps(redirect.model_dump())

    for status, category in ((403, "http_403"), (429, "http_429"), (503, "http_5xx")):
        result = await _preflight_with_transport(
            lambda request, code=status: httpx.Response(code, text="secret-body")
        )
        assert result.category == category
        assert "secret-body" not in json.dumps(result.model_dump())


async def test_preflight_rejects_basic_realm_for_api_key_and_accepts_key_auth_401() -> None:
    basic = await _preflight_with_transport(
        lambda request: httpx.Response(
            401, headers={"WWW-Authenticate": 'Basic realm="ComEx worker"'}
        )
    )
    assert basic.ok is False
    assert basic.category == "basic_auth_challenge"
    assert "Basic realm" in (basic.remediation or "")

    key_auth = await _preflight_with_transport(
        lambda request: httpx.Response(401, headers={"Date": "Fri, 26 Dec 2026 06:00:00 GMT"})
    )
    assert key_auth.ok is True
    assert key_auth.category is None
    assert key_auth.status_code == 401


async def test_preflight_rejects_non_http11_gateway() -> None:
    result = await _preflight_with_transport(
        lambda request: httpx.Response(401, extensions={"http_version": b"HTTP/2"})
    )
    assert result.ok is False
    assert result.category == "http_version"


async def test_authenticated_probe_classifies_401_403_429_and_5xx() -> None:
    for status, category in (
        (401, "http_401"),
        (403, "http_403"),
        (429, "http_429"),
        (503, "http_5xx"),
    ):
        client = _client(lambda request, code=status: httpx.Response(code))
        result = await client.probe_authenticated("comex.sql.query")
        await client.aclose()
        assert result.ok is False
        assert result.category == category
        assert result.remediation
