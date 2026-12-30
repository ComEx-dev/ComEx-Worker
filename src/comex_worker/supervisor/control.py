from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import secrets
import tempfile
import time
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit

import httpx
import structlog

from comex_worker import __version__
from comex_worker.core.config import AppConfig
from comex_worker.core.errors import (
    AuthenticationError,
    ComexError,
    ConfigError,
    ErrorCode,
    NotFoundError,
    RequestValidationError,
    WorkerRuntimeError,
    error_from_code,
)

logger = structlog.get_logger(__name__)

TOKEN_FILENAME = "control.token"
TOKEN_HEADER = "x-comex-token"
MAX_BODY_BYTES = 64 * 1024
_WORKER_ACTION_RE = re.compile(r"^/workers/([^/]+)/(start|stop|restart|drain|scale)$")
_PLUGIN_RESTART_RE = re.compile(r"^/plugins/([^/]+)/restart$")
_WORKER_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,31}$")
_PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")


class ControlBackend(Protocol):
    async def status(self) -> dict[str, Any]: ...

    async def metrics(self) -> str: ...

    async def action(
        self, action: str, worker_id: str, payload: dict[str, Any]
    ) -> dict[str, Any]: ...

    async def shutdown(self) -> None: ...

    async def restart(self) -> None: ...

    async def restart_plugin(self, plugin_id: str) -> dict[str, Any]: ...


def token_path(state_dir: Path) -> Path:
    return state_dir / TOKEN_FILENAME


def rotate_control_token(state_dir: Path) -> str:
    state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    token = secrets.token_urlsafe(32)
    fd, temp_name = tempfile.mkstemp(prefix=".control-", suffix=".tmp", dir=str(state_dir))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(token)
            handle.flush()
            os.fsync(handle.fileno())
        if os.name != "nt":
            os.chmod(temp_path, 0o600)
        os.replace(temp_path, token_path(state_dir))
    except BaseException:
        temp_path.unlink(missing_ok=True)
        raise
    return token


def read_control_token(state_dir: Path) -> str:
    path = token_path(state_dir)
    try:
        token = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError("Supervisor control token is unavailable") from exc
    if not token:
        raise ConfigError("Supervisor control token is empty")
    return token


def _status_for_error(code: ErrorCode) -> int:
    if code == ErrorCode.AUTH:
        return 401
    if code == ErrorCode.AUTHORIZATION:
        return 403
    if code == ErrorCode.NOT_FOUND:
        return 404
    if code == ErrorCode.CONFLICT:
        return 409
    if code in (ErrorCode.VALIDATION, ErrorCode.CONFIG):
        return 400
    if code == ErrorCode.WORKER_RUNTIME:
        return 503
    return 500


class ControlServer:
    def __init__(
        self,
        backend: ControlBackend,
        token: str,
        *,
        host: str = "127.0.0.1",
        port: int = 8765,
        request_timeout_seconds: float = 180.0,
    ) -> None:
        self._backend = backend
        self._token = token
        self._host = host
        self._port = port
        self._request_timeout = request_timeout_seconds
        self._server: asyncio.Server | None = None

    @property
    def bound_port(self) -> int:
        if self._server is None or not self._server.sockets:
            return self._port
        return int(self._server.sockets[0].getsockname()[1])

    async def start(self) -> None:
        try:
            self._server = await asyncio.start_server(
                self._handle_client,
                self._host,
                self._port,
                limit=MAX_BODY_BYTES + 4096,
            )
        except OSError as exc:
            raise WorkerRuntimeError(
                f"Cannot bind supervisor control listener on {self._host}:{self._port}"
            ) from exc

    async def stop(self) -> None:
        if self._server is None:
            return
        self._server.close()
        await self._server.wait_closed()
        self._server = None

    async def _handle_client(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            await asyncio.wait_for(self._serve(reader, writer), timeout=self._request_timeout)
        except TimeoutError:
            await self._safe_send_error(
                writer,
                ComexError(
                    "Control request timed out", code=ErrorCode.WORKER_RUNTIME, retryable=True
                ),
            )
        except ConnectionError:
            pass
        except Exception as exc:
            logger.warning("control.internal_failure", error_type=type(exc).__name__)
            await self._safe_send_error(
                writer,
                ComexError("Control request failed", code=ErrorCode.INTERNAL),
            )
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def _safe_send_error(self, writer: asyncio.StreamWriter, error: ComexError) -> None:
        try:
            await self._send_json(
                writer, _status_for_error(error.code), {"ok": False, "error": error.to_dict()}
            )
        except (ConnectionError, OSError):
            pass

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request_line = await reader.readline()
        if not request_line:
            return
        try:
            method, target, version = request_line.decode("ascii").strip().split(" ", 2)
        except (UnicodeDecodeError, ValueError):
            await self._send_json(
                writer,
                400,
                {
                    "ok": False,
                    "error": {"code": "E_VALIDATION", "message": "Malformed request line"},
                },
            )
            return
        if version not in ("HTTP/1.1", "HTTP/1.0"):
            await self._send_json(
                writer,
                400,
                {
                    "ok": False,
                    "error": {"code": "E_VALIDATION", "message": "Unsupported HTTP version"},
                },
            )
            return
        headers: dict[str, str] = {}
        for _ in range(100):
            line = await reader.readline()
            if not line:
                return
            if line in (b"\r\n", b"\n"):
                break
            try:
                key, value = line.decode("latin-1").split(":", 1)
            except ValueError:
                await self._send_json(
                    writer,
                    400,
                    {"ok": False, "error": {"code": "E_VALIDATION", "message": "Malformed header"}},
                )
                return
            headers[key.strip().lower()] = value.strip()
        else:
            await self._send_json(
                writer,
                400,
                {"ok": False, "error": {"code": "E_VALIDATION", "message": "Too many headers"}},
            )
            return
        content_length_raw = headers.get("content-length", "0")
        try:
            content_length = int(content_length_raw)
        except ValueError:
            await self._send_json(
                writer,
                400,
                {
                    "ok": False,
                    "error": {"code": "E_VALIDATION", "message": "Invalid Content-Length"},
                },
            )
            return
        if content_length < 0 or content_length > MAX_BODY_BYTES:
            await self._send_json(
                writer,
                413,
                {
                    "ok": False,
                    "error": {
                        "code": "E_VALIDATION",
                        "message": "Control request body is too large",
                    },
                },
            )
            return
        body = await reader.readexactly(content_length) if content_length else b""
        path = urlsplit(target).path
        try:
            if method == "GET" and path == "/health":
                await self._send_json(
                    writer,
                    200,
                    {
                        "ok": True,
                        "data": {"status": "ok", "version": __version__, "timestamp": time.time()},
                    },
                )
                return
            if method == "GET" and path == "/metrics":
                text = await self._backend.metrics()
                await self._send_text(writer, 200, text, "text/plain; version=0.0.4; charset=utf-8")
                return
            provided = headers.get(TOKEN_HEADER, "")
            if not provided or not hmac.compare_digest(provided, self._token):
                raise AuthenticationError("Invalid control token")
            if method == "GET" and path == "/status":
                data = await self._backend.status()
                await self._send_json(writer, 200, {"ok": True, "data": data})
                return
            if method == "POST" and path == "/shutdown":
                if content_length:
                    raise RequestValidationError("shutdown takes no request body")
                await self._backend.shutdown()
                await self._send_json(writer, 200, {"ok": True, "data": {"stopping": True}})
                return
            if method == "POST" and path == "/restart":
                if content_length:
                    raise RequestValidationError("restart takes no request body")
                await self._backend.restart()
                await self._send_json(writer, 200, {"ok": True, "data": {"restarting": True}})
                return
            if method == "POST":
                plugin_match = _PLUGIN_RESTART_RE.fullmatch(path)
                if plugin_match is not None:
                    if content_length:
                        raise RequestValidationError("plugin restart takes no request body")
                    plugin_id = unquote(plugin_match.group(1))
                    if not _PLUGIN_ID_RE.fullmatch(plugin_id):
                        raise NotFoundError("Unknown plugin")
                    data = await self._backend.restart_plugin(plugin_id)
                    await self._send_json(writer, 200, {"ok": True, "data": data})
                    return
            if method == "POST":
                match = _WORKER_ACTION_RE.fullmatch(path)
                if match is None:
                    raise NotFoundError("Control route not found")
                raw_worker = unquote(match.group(1))
                if not _WORKER_ID_RE.fullmatch(raw_worker):
                    raise NotFoundError("Unknown worker")
                action = match.group(2)
                payload: dict[str, Any] = {}
                if content_length:
                    try:
                        parsed = json.loads(body)
                    except ValueError as exc:
                        raise RequestValidationError("Control body must be valid JSON") from exc
                    if not isinstance(parsed, dict):
                        raise RequestValidationError("Control body must be a JSON object")
                    payload = parsed
                data = await self._backend.action(action, raw_worker, payload)
                await self._send_json(writer, 200, {"ok": True, "data": data})
                return
            raise NotFoundError("Control route not found")
        except ComexError as exc:
            await self._send_json(
                writer, _status_for_error(exc.code), {"ok": False, "error": exc.to_dict()}
            )
        except Exception as exc:
            logger.warning("control.action_failed", error_type=type(exc).__name__)
            await self._send_json(
                writer,
                500,
                {
                    "ok": False,
                    "error": ComexError("Control action failed", code=ErrorCode.INTERNAL).to_dict(),
                },
            )

    @staticmethod
    async def _send_bytes(
        writer: asyncio.StreamWriter, status: int, payload: bytes, content_type: str
    ) -> None:
        reason = {
            200: "OK",
            400: "Bad Request",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            409: "Conflict",
            413: "Payload Too Large",
            500: "Internal Server Error",
            503: "Service Unavailable",
        }.get(status, "Error")
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: {content_type}\r\n"
            f"Content-Length: {len(payload)}\r\n"
            "Cache-Control: no-store\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).encode("ascii")
        writer.write(head + payload)
        await writer.drain()

    async def _send_json(
        self, writer: asyncio.StreamWriter, status: int, data: dict[str, Any]
    ) -> None:
        payload = json.dumps(data, default=str, separators=(",", ":")).encode("utf-8")
        await self._send_bytes(writer, status, payload, "application/json")

    async def _send_text(
        self, writer: asyncio.StreamWriter, status: int, text: str, content_type: str
    ) -> None:
        await self._send_bytes(writer, status, text.encode("utf-8"), content_type)


def supervisor_health(config: AppConfig, *, timeout: float = 1.0) -> bool:
    base_url = f"http://{config.supervisor.control_host}:{config.supervisor.control_port}"
    try:
        with httpx.Client(base_url=base_url, trust_env=False, timeout=timeout) as client:
            response = client.get("/health")
        if response.status_code != 200:
            return False
        payload = response.json()
        return bool(payload.get("ok"))
    except (httpx.HTTPError, ValueError):
        return False


def control_request(
    config: AppConfig,
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    base_url = f"http://{config.supervisor.control_host}:{config.supervisor.control_port}"
    try:
        token = read_control_token(config.host.state_dir)
    except ConfigError as exc:
        raise WorkerRuntimeError(
            "Supervisor control is unavailable; start the supervisor service first"
        ) from exc
    read_timeout = timeout or (config.supervisor.shutdown_timeout_seconds + 20.0)
    try:
        with httpx.Client(
            base_url=base_url,
            trust_env=False,
            timeout=httpx.Timeout(connect=2.0, read=read_timeout, write=5.0, pool=2.0),
        ) as client:
            response = client.request(method, path, json=json_body, headers={TOKEN_HEADER: token})
    except httpx.HTTPError as exc:
        raise WorkerRuntimeError(
            "Supervisor control is unavailable; start the supervisor service first"
        ) from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise WorkerRuntimeError("Supervisor returned an invalid control response") from exc
    if not isinstance(payload, dict):
        raise WorkerRuntimeError("Supervisor returned an invalid control response")
    if response.status_code == 200 and payload.get("ok") is True:
        data = payload.get("data")
        return data if isinstance(data, dict) else {"data": data}
    error = payload.get("error")
    if isinstance(error, dict):
        raise error_from_code(
            str(error.get("code") or ErrorCode.WORKER_RUNTIME.value),
            str(error.get("message") or "Supervisor control request failed"),
            retryable=bool(error.get("retryable", False)),
            diagnostic_ref=error.get("diagnostic_ref"),
        )
    raise WorkerRuntimeError(f"Supervisor control request failed with HTTP {response.status_code}")
