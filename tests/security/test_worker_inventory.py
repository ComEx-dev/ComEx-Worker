from __future__ import annotations

import json
from base64 import urlsafe_b64encode
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner, Result

from comex_worker.cli.app import app
from tests.helpers import env_for_config, write_project

MANAGEMENT_URL = "https://management.example.test/workers"
WORKERS_URL = f"{MANAGEMENT_URL}/api/v1/workers"
ACCESS_TOKEN = ".".join(
    [
        urlsafe_b64encode(b'{"alg":"RS256"}').decode("ascii").rstrip("="),
        urlsafe_b64encode(b'{"sub":"operator"}').decode("ascii").rstrip("="),
        "fixture-signature",
    ]
)
CURSOR = (
    "eyJjcmVhdGVkX2F0IjogIjIwMjYtMTItMjZUMTI6MDA6MDBaIiwgImlkIjog"
    "ImQ5ZjljMTg0LThlMzQtNGNmNC1iNDA4LWZmOTQ1MjJlYjc3ZCJ9"
)
WINDOWS_WORKER = {
    "worker_id": "d9f9c184-8e34-4cf4-b408-ff94522eb77d",
    "name": "Reporting [QA]",
    "hostname": "reporting-01",
    "platform": "windows",
    "status": "active",
    "liveness": "online",
    "task_types": ["comex.sql.query"],
}
DOCKER_WORKER = {
    "worker_id": "423b8f7e-25c7-4b0e-a161-9602727a95c1",
    "name": "Nightly export",
    "hostname": "reporting-01",
    "platform": "docker",
    "status": "revoked",
    "liveness": "unknown",
    "task_types": ["comex.sql.extract"],
}


def _invoke(config: Path, *args: str, json_output: bool = True) -> Result:
    options: list[str] = []
    if json_output:
        options.append("--json")
    env = env_for_config(config)
    env["COLUMNS"] = "94"
    return CliRunner().invoke(app, [*options, "list", *args], env=env)


def _response(status: int, payload: object, **headers: str) -> httpx.Response:
    return httpx.Response(
        status,
        stream=httpx.ByteStream(json.dumps(payload).encode()),
        headers={"Content-Type": "application/json", **headers},
    )


def _mock_transport(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs)
    )


def _unexpected_request(request: httpx.Request) -> httpx.Response:
    pytest.fail(f"Unexpected {request.method} request to {request.url.host}{request.url.path}")


@pytest.fixture
def operator_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("COMEX_WORKER_ACCESS_TOKEN", ACCESS_TOKEN)
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    return write_project(
        tmp_path,
        mutate=lambda raw: raw.update(registration={"management_url": MANAGEMENT_URL}),
    )


def test_issue_21_lists_registry_pages_using_only_operator_auth(
    operator_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []

    def read_workers(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if "cursor" in request.url.params:
            return _response(200, {"items": [DOCKER_WORKER], "next_cursor": None})
        return _response(
            200,
            {
                "items": [
                    {
                        **WINDOWS_WORKER,
                        "owner_subject": "09d91f07-68aa-461f-a4d7-d5d5f1a2efcb",
                        "created_at": "2026-12-26T12:00:00Z",
                        "updated_at": "2026-12-26T12:00:00Z",
                        "api_key": ACCESS_TOKEN,
                    }
                ],
                "next_cursor": CURSOR,
            },
        )

    _mock_transport(monkeypatch, read_workers)
    options = ("--registered", "--host", "reporting-01", "--limit", "1")
    first = _invoke(operator_config, *options)
    assert first.exit_code == 0, first.exception
    assert json.loads(first.stdout) == {
        "ok": True,
        "data": {"items": [WINDOWS_WORKER], "next_cursor": CURSOR},
    }
    next_cursor = json.loads(first.stdout)["data"]["next_cursor"]
    second = _invoke(operator_config, *options, "--cursor", next_cursor)
    assert second.exit_code == 0, second.exception
    assert json.loads(second.stdout) == {
        "ok": True,
        "data": {"items": [DOCKER_WORKER], "next_cursor": None},
    }
    assert [(req.method, str(req.url).split("?")[0]) for req in requests] == [
        ("GET", WORKERS_URL),
        ("GET", WORKERS_URL),
    ]
    assert [dict(req.url.params) for req in requests] == [
        {"limit": "1", "host": "reporting-01"},
        {"limit": "1", "host": "reporting-01", "cursor": CURSOR},
    ]
    for req in requests:
        assert req.headers["CF-Access-Token"] == ACCESS_TOKEN
        assert (
            not {"apikey", "authorization", "cookie", "cf-access-jwt-assertion"}
            & req.headers.keys()
        )


def test_issue_21_human_output_names_registry_and_the_next_cursor(
    operator_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def read_workers(request: httpx.Request) -> httpx.Response:
        assert dict(request.url.params) == {"limit": "50"}
        return _response(200, {"items": [WINDOWS_WORKER], "next_cursor": CURSOR})

    _mock_transport(monkeypatch, read_workers)
    result = _invoke(operator_config, "--registered", json_output=False)
    assert result.exit_code == 0, result.exception
    assert "Worker Management registry" in result.stdout
    assert "Reporting [QA]" in result.stdout
    assert "online" in result.stdout
    assert f"Next cursor (pass to --cursor): {CURSOR}" in result.stdout


def test_issue_21_no_matches_is_a_successful_empty_page(
    operator_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _mock_transport(monkeypatch, lambda _: _response(200, {"items": [], "next_cursor": None}))
    result = _invoke(operator_config, "--registered", json_output=False)
    assert result.exit_code == 0, result.exception
    assert result.stdout.strip() == "No Worker Management workers on this page."


@pytest.mark.parametrize(
    ("status", "exit_code", "code", "retryable"),
    [
        (302, 6, "E_AUTH", False),
        (400, 2, "E_VALIDATION", False),
        (401, 6, "E_AUTH", False),
        (403, 3, "E_AUTHORIZATION", False),
        (429, 7, "E_NETWORK", True),
        (503, 7, "E_NETWORK", True),
    ],
)
def test_issue_21_registry_errors_are_safe_and_do_not_follow_redirects(
    operator_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    exit_code: int,
    code: str,
    retryable: bool,
) -> None:
    def read_workers(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "management.example.test"
        return _response(
            status, {"error": {"message": ACCESS_TOKEN}}, Location="https://login.example.test/"
        )

    _mock_transport(monkeypatch, read_workers)
    result = _invoke(operator_config, "--registered")
    assert result.exit_code == exit_code, result.exception
    payload = json.loads(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == code
    assert payload["error"]["retryable"] is retryable
    assert ACCESS_TOKEN not in result.output


def test_issue_21_registry_does_not_use_local_credentials_as_operator_auth(
    operator_config: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("COMEX_WORKER_ACCESS_TOKEN")
    _mock_transport(monkeypatch, _unexpected_request)
    result = _invoke(operator_config, "--registered")
    assert result.exit_code == 2
    assert json.loads(result.stdout)["error"]["code"] == "E_CONFIG"
    assert "COMEX_WORKER_ACCESS_TOKEN" in result.stdout


def test_issue_21_operator_token_is_not_sent_over_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = write_project(
        tmp_path,
        mutate=lambda raw: raw.update(
            registration={"management_url": "http://127.0.0.1:8080/workers"}
        ),
    )
    monkeypatch.setenv("COMEX_WORKER_ACCESS_TOKEN", ACCESS_TOKEN)
    _mock_transport(monkeypatch, _unexpected_request)
    result = _invoke(config, "--registered")
    assert result.exit_code == 2
    assert "requires an HTTPS" in json.loads(result.stdout)["error"]["message"]


@pytest.mark.parametrize(
    ("page", "exit_code", "code"),
    [
        ({"items": [WINDOWS_WORKER]}, 7, "E_NETWORK"),
        ({"items": [WINDOWS_WORKER, DOCKER_WORKER], "next_cursor": None}, 7, "E_NETWORK"),
        (
            {"items": [{**WINDOWS_WORKER, "name": "reporting\x1b[2J"}], "next_cursor": None},
            7,
            "E_NETWORK",
        ),
        (
            {"items": [{**WINDOWS_WORKER, "name": "a" * (1024 * 1024)}], "next_cursor": None},
            7,
            "E_RESOURCE_LIMIT",
        ),
    ],
    ids=["missing-cursor-field", "too-many-rows", "terminal-control", "oversized-body"],
)
def test_issue_21_rejects_invalid_or_unbounded_pages(
    operator_config: Path,
    monkeypatch: pytest.MonkeyPatch,
    page: object,
    exit_code: int,
    code: str,
) -> None:
    _mock_transport(monkeypatch, lambda _: _response(200, page))
    result = _invoke(operator_config, "--registered", "--limit", "1")
    assert result.exit_code == exit_code, result.exception
    assert json.loads(result.stdout)["error"]["code"] == code
