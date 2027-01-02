from __future__ import annotations

import asyncio
import copy
import io
import json
import ssl
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml
from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.core.config import load_config
from comex_worker.core.errors import NetworkError
from comex_worker.core.identity import load_or_create_host_identity
from comex_worker.plugins import install as plugin_install_module
from comex_worker.registry.store import Registry
from comex_worker.supervisor.control import ControlServer, rotate_control_token
from comex_worker.supervisor.heartbeat import installed_plugin_inventory
from comex_worker.supervisor.supervisor import Supervisor
from tests.fakes import FakeConductor
from tests.helpers import (
    env_for_config,
    free_port,
    wait_until,
    write_credential,
    write_installed_plugins,
    write_project,
)

runner = CliRunner()

COMMIT_A = "a" * 40
COMMIT_B = "b" * 40
PLUGIN_ID = "cw.plugin.helloworld"
REPO = "ComEx-dev/CW.Plugin.HelloWorld"
REPO_NAME = "CW.Plugin.HelloWorld"
WORKER_UUID = "11111111-1111-4111-8111-111111111111"
SECOND_WORKER_UUID = "22222222-2222-4222-8222-222222222222"
API_KEY = "cw_" + "A" * 43

_UPDATE_FIELDS = {
    "plugin_id",
    "repo",
    "old_commit",
    "new_commit",
    "task_types",
    "added_task_types",
    "removed_task_types",
    "affected_workers",
    "entry_point",
    "installed_path",
    "config_path",
    "restart_state",
    "restart_required",
    "restarted_workers",
}

_ENTRY_SOURCE = (
    "from conductor.client.worker.worker_task import worker_task\n\n"
    '@worker_task(task_definition_name="{task}", register_task_def={register})\n'
    "def greet_{function}(name: str) -> dict:\n"
    '    return {{"result": f"Hello {{name}}"}}\n'
)


def _entry_source(*task_names: str, register: bool = True) -> bytes:
    names = task_names or ("hello_work",)
    blocks = [
        _ENTRY_SOURCE.format(
            task=name,
            function=name.replace(".", "_"),
            register=register,
        ).rstrip()
        for name in names
    ]
    return ("\n\n".join(blocks) + "\n").encode()


def _manifest(
    *,
    plugin_id: str = PLUGIN_ID,
    repo: str = REPO,
    task_name: str = "hello_work",
    task_types: list[str] | None = None,
    entry_point: str = "hello_world.py",
    **extra: Any,
) -> bytes:
    data: dict[str, Any] = {
        "id": plugin_id,
        "repo": repo,
        "task_types": list(task_types) if task_types is not None else [task_name],
        "entry_point": entry_point,
        "version": "0.1.0",
        "dependencies": ["conductor-python==2.1.0"],
    }
    data.update(extra)
    return json.dumps(data, indent=2).encode()


def _plugin_files(
    task_name: str = "hello_work",
    *,
    register: bool = True,
    task_types: list[str] | None = None,
) -> dict[str, bytes]:
    names = list(task_types) if task_types is not None else [task_name]
    return {
        "plugin.json": _manifest(task_name=task_name, task_types=names),
        "hello_world.py": _entry_source(*names, register=register),
        "README.md": b"# CW.Plugin.HelloWorld\n",
    }


class _FakeGitHubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def fake(self) -> _FakeGitHub:
        return self.server.fake  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, status: int, payload: Any, content_type: str) -> None:
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        fake = self.fake
        path = urlsplit(self.path).path
        fake.request_paths.append(path)
        parts = path.strip("/").split("/")
        if len(parts) < 3 or parts[0] != "repos":
            self._send(404, {"message": "Not Found"}, "application/json")
            return
        owner, repo = parts[1], parts[2]
        if owner.lower() != fake.owner.lower() or repo.lower() != fake.repo_name.lower():
            self._send(404, {"message": "Not Found"}, "application/json")
            return
        if len(parts) == 3:
            if fake.repo_status is not None:
                self._send(fake.repo_status, {"message": "error"}, "application/json")
                return
            self._send(
                200,
                {
                    "name": fake.repo_name,
                    "full_name": f"{fake.owner}/{fake.repo_name}",
                    "default_branch": fake.default_branch,
                    "private": False,
                },
                "application/json",
            )
            return
        if len(parts) == 5 and parts[3] == "commits" and parts[4] == fake.default_branch:
            self._send(200, {"sha": fake.current_commit}, "application/json")
            return
        if len(parts) == 5 and parts[3] == "zipball" and parts[4] == fake.current_commit:
            if fake.archive_status is not None:
                self._send(fake.archive_status, {"message": "error"}, "application/json")
                return
            self._send(200, fake.archive_bytes(), "application/zip")
            return
        self._send(404, {"message": "Not Found"}, "application/json")


class _FakeGitHubServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], fake: _FakeGitHub) -> None:
        self.fake = fake
        super().__init__(address, _FakeGitHubHandler)


class _FakeGitHub:
    def __init__(
        self,
        files: dict[str, bytes] | None = None,
        *,
        owner: str = "ComEx-dev",
        repo_name: str = REPO_NAME,
        default_branch: str = "main",
        commit: str = COMMIT_A,
    ) -> None:
        self.owner = owner
        self.repo_name = repo_name
        self.default_branch = default_branch
        self.current_commit = commit
        self.commits: dict[str, dict[str, bytes]] = {
            commit: files if files is not None else _plugin_files()
        }
        self.entries: list[tuple[str, bytes]] | None = None
        self.repo_status: int | None = None
        self.archive_status: int | None = None
        self.request_paths: list[str] = []
        self._server: _FakeGitHubServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{int(self._server.server_address[1])}"

    def set_version(self, commit: str, files: dict[str, bytes]) -> None:
        self.current_commit = commit
        self.commits[commit] = files

    def archive_bytes(self) -> bytes:
        entries = self.entries
        if entries is None:
            prefix = f"{self.repo_name}-{self.current_commit}/"
            entries = [
                (prefix + name, content)
                for name, content in self.commits[self.current_commit].items()
            ]
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, content in entries:
                archive.writestr(name, content)
        return buffer.getvalue()

    def start(self) -> _FakeGitHub:
        self._server = _FakeGitHubServer(("127.0.0.1", 0), self)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.05},
            name="fake-github",
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> _FakeGitHub:
        return self.start()

    def __exit__(self, *args: Any) -> None:
        self.stop()


def _use_github(monkeypatch: Any, github: _FakeGitHub) -> None:
    monkeypatch.setattr(plugin_install_module, "GITHUB_API_URL", github.url)


def _invoke(config_path: Path, *args: str) -> Any:
    return runner.invoke(app, ["--json", *args], env=env_for_config(config_path))


def _cli_payload(output: str) -> dict[str, Any]:
    decoder = json.JSONDecoder()
    for index, char in enumerate(output):
        if char != "{":
            continue
        try:
            payload, _end = decoder.raw_decode(output[index:])
        except ValueError:
            continue
        if isinstance(payload, dict) and "ok" in payload:
            return payload
    raise AssertionError(f"No CLI JSON envelope found in output: {output!r}")


def _two_workers(raw: dict[str, Any]) -> None:
    second = copy.deepcopy(raw["workers"][0])
    second["id"] = "dev-worker-2"
    second["name"] = "Second Worker"
    raw["workers"].append(second)
    raw["supervisor"]["max_workers"] = 4
    raw["supervisor"]["max_concurrent_tasks"] = 8
    raw["supervisor"]["max_sql_connections"] = 8


def _api_key_config(
    tmp_path: Path,
    conductor_url: str,
    monkeypatch: Any,
    *,
    mutate: Any = None,
    slots: tuple[str, ...] = ("dev-worker-1",),
) -> Path:
    credential_base = tmp_path / "credential.json"
    uuids = {"dev-worker-1": WORKER_UUID, "dev-worker-2": SECOND_WORKER_UUID}
    for slot in slots:
        write_credential(
            tmp_path / "workers" / slot / "credential.json",
            worker_id=uuids[slot],
            api_key=API_KEY,
        )
    monkeypatch.setenv("COMEX_WORKER_CREDENTIAL_PATH", str(credential_base))

    def api_mutate(raw: dict[str, Any]) -> None:
        conductor = raw["conductor"]
        conductor["auth_mode"] = "api_key"
        conductor.pop("username", None)
        conductor.pop("password_ref", None)
        conductor["credential_ref"] = f"file:{credential_base.resolve().as_posix()}"
        if mutate is not None:
            mutate(raw)

    return write_project(tmp_path, conductor_url=conductor_url, mutate=api_mutate)


def test_github_api_client_uses_configured_corporate_tls(tmp_path: Path, monkeypatch: Any) -> None:
    config_path = write_project(
        tmp_path,
        mutate=lambda raw: raw["conductor"].update({"allow_cert": True}),
    )
    config = load_config(config_path)
    captured: dict[str, Any] = {}

    def fake_build_ssl_context(
        ca_bundle: Any,
        *,
        allow_cert: bool = False,
        client_cert: Any = None,
        client_key: Any = None,
    ) -> ssl.SSLContext:
        captured.update(
            {
                "ca_bundle": ca_bundle,
                "allow_cert": allow_cert,
                "client_cert": client_cert,
                "client_key": client_key,
            }
        )
        return ssl.create_default_context()

    monkeypatch.setattr(plugin_install_module, "build_ssl_context", fake_build_ssl_context)
    with plugin_install_module.github_api_client(
        config,
        base_url="https://api.github.com",
        headers={},
    ) as client:
        assert client.base_url.host == "api.github.com"
    assert captured == {
        "ca_bundle": None,
        "allow_cert": True,
        "client_cert": None,
        "client_key": None,
    }


def test_install_passes_configured_conductor_to_github_api(
    tmp_path: Path, monkeypatch: Any
) -> None:
    config_path = write_project(
        tmp_path,
        mutate=lambda raw: raw["conductor"].update({"allow_cert": True}),
    )
    captured: dict[str, Any] = {}

    def fake_fetch(owner: str, name: str, config: Any) -> Any:
        captured.update({"owner": owner, "name": name, "allow_cert": config.conductor.allow_cert})
        raise NetworkError("stop")

    monkeypatch.setattr(plugin_install_module, "_fetch_plugin", fake_fetch)
    with pytest.raises(NetworkError, match="stop"):
        plugin_install_module.install_plugin(REPO, config_path)
    assert captured == {"owner": "ComEx-dev", "name": "CW.Plugin.HelloWorld", "allow_cert": True}


@pytest.mark.parametrize(
    "reference",
    [
        "cw.plugin.helloworld",
        "ComEx-dev/CW.Plugin.HelloWorld",
        "https://github.com/ComEx-dev/CW.Plugin.HelloWorld",
    ],
)
def test_install_accepts_reference_forms_and_persists_state(
    tmp_path: Path, monkeypatch: Any, reference: str
) -> None:
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub() as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        result = _invoke(config_path, "plugin", "install", reference)
        request_paths = list(github.request_paths)
        conductor_paths = list(conductor.request_paths)
        conductor_keys = list(conductor.request_api_keys)
    assert result.exit_code == 0, result.output
    assert any(path.endswith("/metadata/taskdefs/hello_work") for path in conductor_paths)
    assert all(key == API_KEY for path, key in conductor_keys if path.startswith("/api/"))
    payload = json.loads(result.output)
    assert payload["ok"] is True
    data = payload["data"]
    assert data["plugin_id"] == PLUGIN_ID
    assert data["repo"] == REPO
    assert data["commit"] == COMMIT_A
    assert data["task_types"] == ["hello_work"]
    assert data["entry_point"] == "hello_world.py"
    assert data["worker_id"] == "dev-worker-1"
    plugins_dir = tmp_path / "state" / "plugins"
    installed = plugins_dir / PLUGIN_ID
    assert json.loads((installed / "plugin.json").read_text(encoding="utf-8"))["id"] == PLUGIN_ID
    assert (installed / "hello_world.py").read_bytes() == _entry_source()
    record = json.loads((plugins_dir / "installed.json").read_text(encoding="utf-8"))
    assert record["plugins"][PLUGIN_ID] == {
        "plugin_id": PLUGIN_ID,
        "repo": REPO,
        "commit": COMMIT_A,
        "task_types": ["hello_work"],
        "entry_point": "hello_world.py",
        "version": "0.1.0",
        "dependencies": ["conductor-python==2.1.0"],
        "required_env": [],
        "task_schemas": {},
    }
    config = load_config(config_path)
    assert "hello_work" in config.workers[0].task_types
    assert any(path.endswith("/commits/main") for path in request_paths)
    assert any(path.endswith(f"/zipball/{COMMIT_A}") for path in request_paths)


@pytest.mark.parametrize(
    "schemas_input",
    [
        {"hello_work": {"input_keys": ["name"], "output_keys": ["result"]}},
        "hello_work:\n  input_keys: [name]\n  output_keys: [result]\n",
    ],
)
def test_install_persists_task_schemas_and_runner_uses_task_def_template(
    tmp_path: Path, monkeypatch: Any, schemas_input: Any
) -> None:
    files = _plugin_files()
    files["plugin.json"] = _manifest(task_schemas=schemas_input)
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(files) as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        result = _invoke(config_path, "plugin", "install", PLUGIN_ID)
    assert result.exit_code == 0, result.output
    record = json.loads(
        (tmp_path / "state" / "plugins" / "installed.json").read_text(encoding="utf-8")
    )["plugins"][PLUGIN_ID]
    assert record["task_schemas"] == {
        "hello_work": {"input_keys": ["name"], "output_keys": ["result"]}
    }
    assert conductor.task_defs["hello_work"]["inputKeys"] == ["name"]
    assert conductor.task_defs["hello_work"]["outputKeys"] == ["result"]


def test_install_starts_runner_registers_task_def_without_leaking_secrets(
    tmp_path: Path, monkeypatch: Any
) -> None:
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub() as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        result = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert result.exit_code == 0, result.output
        assert conductor.task_defs["hello_work"]["name"] == "hello_work"
        assert any(write["method"] in {"POST", "PUT"} for write in conductor.metadata_writes)
        assert any(
            path.endswith("/metadata/taskdefs/hello_work") for path in conductor.request_paths
        )
        assert all(
            key == API_KEY for path, key in conductor.request_api_keys if path.startswith("/api/")
        )
        assert API_KEY not in result.output
        assert "test-worker-password" not in result.output


def test_install_rejects_unknown_worker_for_single_worker_config(
    tmp_path: Path, monkeypatch: Any
) -> None:
    config_path = write_project(tmp_path)
    original = config_path.read_text(encoding="utf-8")
    with _FakeGitHub() as github:
        _use_github(monkeypatch, github)
        result = _invoke(config_path, "plugin", "install", PLUGIN_ID, "--worker", "missing")
    assert result.exit_code == 4
    assert json.loads(result.output)["error"]["code"] == "E_NOT_FOUND"
    assert config_path.read_text(encoding="utf-8") == original
    assert not (tmp_path / "state" / "plugins").exists()


def test_install_multiple_workers_requires_selection_and_updates_only_target(
    tmp_path: Path, monkeypatch: Any
) -> None:
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub() as github:
        config_path = _api_key_config(
            tmp_path,
            conductor.base_url,
            monkeypatch,
            mutate=_two_workers,
            slots=("dev-worker-1", "dev-worker-2"),
        )
        original = config_path.read_text(encoding="utf-8")
        _use_github(monkeypatch, github)
        missing = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert missing.exit_code == 2
        assert json.loads(missing.output)["error"]["code"] == "E_VALIDATION"
        unknown = _invoke(config_path, "plugin", "install", PLUGIN_ID, "--worker", "nope")
        assert unknown.exit_code == 4
        assert json.loads(unknown.output)["error"]["code"] == "E_NOT_FOUND"
        assert config_path.read_text(encoding="utf-8") == original
        assert not (tmp_path / "state" / "plugins").exists()
        ok = _invoke(config_path, "plugin", "install", PLUGIN_ID, "--worker", "dev-worker-2")
        assert ok.exit_code == 0, ok.output
        assert conductor.task_defs["hello_work"]["name"] == "hello_work"
    config = load_config(config_path)
    by_id = {worker.id: worker for worker in config.workers}
    assert "hello_work" not in by_id["dev-worker-1"].task_types
    assert "hello_work" in by_id["dev-worker-2"].task_types
    assert not list(config_path.parent.glob("*.tmp"))


def _rejection_scenario(
    tmp_path: Path, kind: str
) -> tuple[dict[str, bytes] | None, list[tuple[str, bytes]] | None, str]:
    files = _plugin_files()
    entries: list[tuple[str, bytes]] | None = None
    prefix = f"{REPO_NAME}-{COMMIT_A}/"
    if kind == "missing_manifest":
        files.pop("plugin.json")
        return files, None, "plugin.json is missing"
    if kind == "malformed_manifest":
        files["plugin.json"] = b"{not-json"
        return files, None, "not valid JSON"
    if kind == "extra_manifest_field":
        files["plugin.json"] = _manifest(description="extra")
        return files, None, "unsupported field(s): description"
    if kind == "missing_manifest_field":
        manifest = json.loads(_manifest())
        manifest.pop("dependencies")
        files["plugin.json"] = json.dumps(manifest).encode()
        return files, None, "missing required field(s): dependencies"
    if kind == "bad_version":
        files["plugin.json"] = _manifest(version="v1")
        return files, None, "version must be a semantic version"
    if kind == "bad_inputs":
        files["plugin.json"] = _manifest(inputs="name: str")
        return files, None, "unsupported field(s): inputs"
    if kind == "bad_dependencies":
        files["plugin.json"] = _manifest(dependencies=[""])
        return files, None, "dependencies must be a list of non-empty strings"
    if kind == "bad_required_env":
        files["plugin.json"] = _manifest(required_env=["BAD-NAME"])
        return files, None, "required_env must be a list of unique environment variable names"
    if kind == "bad_required_env_duplicate":
        files["plugin.json"] = _manifest(required_env=["A", "A"])
        return files, None, "required_env must be a list of unique environment variable names"
    if kind == "bad_task_schemas":
        files["plugin.json"] = _manifest(
            task_schemas={"other_task": {"input_keys": ["name"], "output_keys": ["result"]}}
        )
        return files, None, "missing task type(s): hello_work"
    if kind == "bad_task_schemas_keys":
        files["plugin.json"] = _manifest(
            task_schemas={"hello_work": {"input_keys": ["bad-key"], "output_keys": ["result"]}}
        )
        return files, None, "invalid input_keys"
    if kind == "id_mismatch":
        files["plugin.json"] = _manifest(plugin_id="cw.plugin.other")
        return files, None, "id does not match"
    if kind == "repo_mismatch":
        files["plugin.json"] = _manifest(repo="ComEx-dev/CW.Plugin.Other")
        return files, None, "repo does not match"
    if kind == "invalid_task_name":
        files["plugin.json"] = _manifest(task_types=["Hello Work"])
        return files, None, "task_types contains an invalid task type"
    if kind == "old_task_definition_name_field":
        manifest = json.loads(_manifest())
        manifest.pop("task_types")
        manifest["task_definition_name"] = "hello_work"
        files["plugin.json"] = json.dumps(manifest).encode()
        return files, None, "missing required field(s): task_types"
    if kind == "empty_task_types":
        files["plugin.json"] = _manifest(task_types=[])
        return files, None, "task_types must be a non-empty list of task types"
    if kind == "non_list_task_types":
        manifest = json.loads(_manifest())
        manifest["task_types"] = "hello_work"
        files["plugin.json"] = json.dumps(manifest).encode()
        return files, None, "task_types must be a non-empty list of task types"
    if kind == "duplicate_task_types":
        files["plugin.json"] = _manifest(task_types=["hello_work", "hello_work"])
        return files, None, "task_types must be unique"
    if kind == "missing_decorated_task":
        files["plugin.json"] = _manifest(task_types=["hello_work", "second_task"])
        files["hello_world.py"] = _entry_source("hello_work")
        return files, None, "does not declare a worker for 'second_task'"
    if kind == "missing_register_flag_on_second_task":
        files["plugin.json"] = _manifest(task_types=["hello_work", "second_task"])
        files["hello_world.py"] = (
            _entry_source("hello_work")
            + b'\n@worker_task(task_definition_name="second_task", register_task_def=False)\n'
            + b"def greet_second(name: str) -> dict:\n    return {'result': name}\n"
        )
        return files, None, "Plugin worker 'second_task' must set register_task_def=True"
    if kind == "missing_entry_point":
        files.pop("hello_world.py")
        return files, None, "entry_point does not exist"
    if kind == "wrong_register_flag":
        files["hello_world.py"] = _entry_source("hello_work", register=False)
        return files, None, "register_task_def=True"
    if kind == "wrong_decorated_task":
        files["hello_world.py"] = _entry_source("other_task")
        return files, None, "does not declare a worker"
    if kind == "unsafe_archive_path":
        entries = [(prefix + "plugin.json", _manifest()), (prefix + "../escape.txt", b"x")]
        return None, entries, "unsafe path"
    if kind == "absolute_archive_path":
        escape = str(tmp_path / "escape.txt")
        entries = [(prefix + "plugin.json", _manifest()), (escape, b"x")]
        return None, entries, "unsafe path"
    raise AssertionError(f"unknown scenario {kind}")


@pytest.mark.parametrize(
    "kind",
    [
        "missing_manifest",
        "malformed_manifest",
        "extra_manifest_field",
        "missing_manifest_field",
        "bad_version",
        "bad_inputs",
        "bad_dependencies",
        "bad_required_env",
        "bad_required_env_duplicate",
        "bad_task_schemas",
        "bad_task_schemas_keys",
        "old_task_definition_name_field",
        "empty_task_types",
        "non_list_task_types",
        "duplicate_task_types",
        "missing_decorated_task",
        "missing_register_flag_on_second_task",
        "id_mismatch",
        "repo_mismatch",
        "invalid_task_name",
        "missing_entry_point",
        "wrong_register_flag",
        "wrong_decorated_task",
        "unsafe_archive_path",
        "absolute_archive_path",
    ],
)
def test_install_rejects_invalid_plugin_without_changes(
    tmp_path: Path, monkeypatch: Any, kind: str
) -> None:
    config_path = write_project(tmp_path)
    original = config_path.read_text(encoding="utf-8")
    files, entries, expected_message = _rejection_scenario(tmp_path, kind)
    with _FakeGitHub(files) as github:
        github.entries = entries
        _use_github(monkeypatch, github)
        result = _invoke(config_path, "plugin", "install", PLUGIN_ID)
    assert result.exit_code == 2, result.output
    payload = json.loads(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_VALIDATION"
    assert expected_message in payload["error"]["message"]
    assert config_path.read_text(encoding="utf-8") == original
    assert not (tmp_path / "state" / "plugins").exists()
    assert not (tmp_path / "escape.txt").exists()


def test_reinstall_replaces_atomically_and_failed_validation_preserves_previous(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files_a = _plugin_files()
    files_a["old.txt"] = b"v1"
    files_b = _plugin_files()
    files_b["README.md"] = b"# v2\n"
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(files_a) as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        first = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert first.exit_code == 0, first.output
        plugins_dir = tmp_path / "state" / "plugins"
        plugin_dir = plugins_dir / PLUGIN_ID
        record_path = plugins_dir / "installed.json"
        original_config = config_path.read_text(encoding="utf-8")
        assert (plugin_dir / "old.txt").is_file()
        github.set_version(COMMIT_B, {**files_b, "plugin.json": b"{bad"})
        failed = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert failed.exit_code == 2, failed.output
        assert (plugin_dir / "old.txt").is_file()
        assert (plugin_dir / "README.md").read_bytes() == b"# CW.Plugin.HelloWorld\n"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        assert record["plugins"][PLUGIN_ID]["commit"] == COMMIT_A
        assert config_path.read_text(encoding="utf-8") == original_config
        github.set_version(COMMIT_B, files_b)
        second = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert second.exit_code == 0, second.output
        data = json.loads(second.output)["data"]
        assert data["commit"] == COMMIT_B
        assert not (plugin_dir / "old.txt").exists()
        assert (plugin_dir / "README.md").read_bytes() == b"# v2\n"
        record = json.loads(record_path.read_text(encoding="utf-8"))
        assert record["plugins"][PLUGIN_ID]["commit"] == COMMIT_B
        config = load_config(config_path)
        assert config.workers[0].task_types.count("hello_work") == 1
        leftovers = [path.name for path in plugins_dir.iterdir() if path.name.startswith(".")]
        assert leftovers == []


def test_config_write_failure_preserves_previous_install_and_config(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files_b = _plugin_files(task_name="hello_work_two")
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub() as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        first = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert first.exit_code == 0, first.output
        plugins_dir = tmp_path / "state" / "plugins"
        plugin_dir = plugins_dir / PLUGIN_ID
        record_path = plugins_dir / "installed.json"
        original_config = config_path.read_text(encoding="utf-8")
        original_record = record_path.read_text(encoding="utf-8")
        original_entry = (plugin_dir / "hello_world.py").read_bytes()
        github.set_version(COMMIT_B, files_b)
        original_replace = plugin_install_module._atomic_replace_text

        def failing_replace(path: Path, text: str, *, validate_config: bool = False) -> None:
            if Path(path) == config_path:
                raise OSError("injected config failure")
            original_replace(path, text, validate_config=validate_config)

        monkeypatch.setattr(plugin_install_module, "_atomic_replace_text", failing_replace)
        failed = _invoke(config_path, "plugin", "install", PLUGIN_ID)
    assert failed.exit_code != 0
    assert config_path.read_text(encoding="utf-8") == original_config
    assert record_path.read_text(encoding="utf-8") == original_record
    assert (plugin_dir / "hello_world.py").read_bytes() == original_entry
    assert not list(config_path.parent.glob("*.tmp"))


def test_stage_failure_preserves_previous_install_and_config(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files_b = _plugin_files(task_name="hello_work_two")
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub() as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        first = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert first.exit_code == 0, first.output
        plugins_dir = tmp_path / "state" / "plugins"
        plugin_dir = plugins_dir / PLUGIN_ID
        record_path = plugins_dir / "installed.json"
        original_config = config_path.read_text(encoding="utf-8")
        original_record = record_path.read_text(encoding="utf-8")
        original_entry = (plugin_dir / "hello_world.py").read_bytes()
        github.set_version(COMMIT_B, files_b)

        def failing_copytree(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
            raise OSError("injected stage failure")

        monkeypatch.setattr(plugin_install_module.shutil, "copytree", failing_copytree)
        failed = _invoke(config_path, "plugin", "install", PLUGIN_ID)
    assert failed.exit_code != 0
    assert config_path.read_text(encoding="utf-8") == original_config
    assert record_path.read_text(encoding="utf-8") == original_record
    assert (plugin_dir / "hello_world.py").read_bytes() == original_entry
    leftovers = [path.name for path in plugins_dir.iterdir() if path.name.startswith(".")]
    assert leftovers == []


def test_registration_failure_rolls_back_install_and_config(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files_a = _plugin_files()
    files_b = _plugin_files(task_name="hello_work_two")
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(files_a) as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        first = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert first.exit_code == 0, first.output
        plugins_dir = tmp_path / "state" / "plugins"
        plugin_dir = plugins_dir / PLUGIN_ID
        record_path = plugins_dir / "installed.json"
        original_config = config_path.read_text(encoding="utf-8")
        original_record = record_path.read_text(encoding="utf-8")
        original_entry = (plugin_dir / "hello_world.py").read_bytes()
        github.set_version(COMMIT_B, files_b)
        conductor.metadata_status = 500
        conductor.metadata_read_status = 500
        failed = _invoke(config_path, "plugin", "install", PLUGIN_ID)
    assert failed.exit_code != 0
    assert config_path.read_text(encoding="utf-8") == original_config
    assert record_path.read_text(encoding="utf-8") == original_record
    assert (plugin_dir / "hello_world.py").read_bytes() == original_entry
    leftovers = [path.name for path in plugins_dir.iterdir() if path.name.startswith(".")]
    assert leftovers == []


def test_install_rejects_task_definition_collision_with_another_installed_plugin(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files_other = {
        "plugin.json": _manifest(
            plugin_id="cw.plugin.other",
            repo="ComEx-dev/CW.Plugin.Other",
            task_name="hello_work",
        ),
        "hello_world.py": _entry_source("hello_work"),
    }
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub() as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        first = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert first.exit_code == 0, first.output
        plugins_dir = tmp_path / "state" / "plugins"
        original_record = (plugins_dir / "installed.json").read_text(encoding="utf-8")
        original_config = config_path.read_text(encoding="utf-8")
        with _FakeGitHub(files_other, repo_name="CW.Plugin.Other") as other:
            _use_github(monkeypatch, other)
            second = _invoke(config_path, "plugin", "install", "ComEx-dev/CW.Plugin.Other")
        assert second.exit_code == 5, second.output
        payload = json.loads(second.output)
        assert payload["error"]["code"] == "E_CONFLICT"
        assert "already provided" in payload["error"]["message"]
        assert "cw.plugin.helloworld" in payload["error"]["message"]
        assert (plugins_dir / "installed.json").read_text(encoding="utf-8") == original_record
        assert config_path.read_text(encoding="utf-8") == original_config
        assert not (plugins_dir / "cw.plugin.other").exists()
        assert [path.name for path in plugins_dir.iterdir() if path.name.startswith(".")] == []


def test_install_requires_declared_env_and_lists_missing_names_without_values(
    tmp_path: Path, monkeypatch: Any
) -> None:
    missing_names = ["COMEX_PLUGIN_TEST_TOKEN", "COMEX_PLUGIN_TEST_SECOND"]
    for name in missing_names:
        monkeypatch.delenv(name, raising=False)
    files = _plugin_files()
    files["plugin.json"] = _manifest(required_env=missing_names)
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(files) as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        result = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert result.exit_code == 2, result.output
        payload = json.loads(result.output)
        assert payload["error"]["code"] == "E_VALIDATION"
        assert "environment variable(s) that are not set" in payload["error"]["message"]
        for name in missing_names:
            assert name in payload["error"]["message"]
        assert not (tmp_path / "state" / "plugins").exists()
        monkeypatch.setenv(missing_names[0], "token-value-must-not-leak")
        monkeypatch.setenv(missing_names[1], "second-value-must-not-leak")
        ok = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert ok.exit_code == 0, ok.output
        assert "token-value-must-not-leak" not in ok.output
        assert "second-value-must-not-leak" not in ok.output
    record = json.loads(
        (tmp_path / "state" / "plugins" / "installed.json").read_text(encoding="utf-8")
    )
    assert record["plugins"][PLUGIN_ID]["required_env"] == missing_names


def test_install_declares_multiple_task_types_and_reports_safe_cli_output(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files = _plugin_files(task_types=["hello_work", "second_task"])
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(files) as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        result = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert result.exit_code == 0, result.output
        assert conductor.task_defs["hello_work"]["name"] == "hello_work"
        assert conductor.task_defs["second_task"]["name"] == "second_task"
        assert API_KEY not in result.output
        data = json.loads(result.output)["data"]
        assert data["plugin_id"] == PLUGIN_ID
        assert data["repo"] == REPO
        assert data["commit"] == COMMIT_A
        assert data["task_types"] == ["hello_work", "second_task"]
        assert data["worker_id"] == "dev-worker-1"
        assert "test-worker-password" not in result.output
    record = json.loads(
        (tmp_path / "state" / "plugins" / "installed.json").read_text(encoding="utf-8")
    )
    assert record["plugins"][PLUGIN_ID]["task_types"] == ["hello_work", "second_task"]
    config = load_config(config_path)
    assert {"hello_work", "second_task"}.issubset(config.workers[0].task_types)


def test_install_rejects_partial_task_type_claim_without_assigning_other_types(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files_other = {
        "plugin.json": _manifest(
            plugin_id="cw.plugin.other",
            repo="ComEx-dev/CW.Plugin.Other",
            task_types=["fresh_task", "hello_work"],
        ),
        "hello_world.py": _entry_source("fresh_task", "hello_work"),
    }
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub() as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        first = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert first.exit_code == 0, first.output
        original_config = config_path.read_text(encoding="utf-8")
        plugins_dir = tmp_path / "state" / "plugins"
        original_record = (plugins_dir / "installed.json").read_text(encoding="utf-8")
        with _FakeGitHub(files_other, repo_name="CW.Plugin.Other") as other:
            _use_github(monkeypatch, other)
            second = _invoke(config_path, "plugin", "install", "ComEx-dev/CW.Plugin.Other")
        assert second.exit_code == 5, second.output
        payload = json.loads(second.output)
        assert payload["error"]["code"] == "E_CONFLICT"
        assert "hello_work" in payload["error"]["message"]
        assert "cw.plugin.helloworld" in payload["error"]["message"]
        assert (plugins_dir / "installed.json").read_text(encoding="utf-8") == original_record
        assert config_path.read_text(encoding="utf-8") == original_config
        assert not (plugins_dir / "cw.plugin.other").exists()
    config = load_config(config_path)
    assert "fresh_task" not in config.workers[0].task_types


def test_update_reports_commit_type_delta_assignments_and_preserves_unrelated(
    tmp_path: Path, monkeypatch: Any
) -> None:
    initial_files = _plugin_files(task_types=["hello_work", "old_task"])
    next_files = _plugin_files(task_types=["hello_work", "second_task", "extra_task"])
    next_files["plugin.json"] = _manifest(
        task_types=["hello_work", "second_task", "extra_task"], version="0.2.0"
    )

    def mutate(raw: dict[str, Any]) -> None:
        _two_workers(raw)
        raw["workers"][1]["task_types"] = ["unrelated_task"]

    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(initial_files) as github:
        config_path = _api_key_config(
            tmp_path,
            conductor.base_url,
            monkeypatch,
            mutate=mutate,
            slots=("dev-worker-1", "dev-worker-2"),
        )
        write_installed_plugins(tmp_path / "state", {"cw.plugin.unrelated": ["unrelated_task"]})
        _use_github(monkeypatch, github)
        installed = _invoke(config_path, "plugin", "install", PLUGIN_ID, "--worker", "dev-worker-1")
        assert installed.exit_code == 0, installed.output
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        raw["workers"][1]["task_types"].append("old_task")
        raw["workers"][0]["task_types"].append("unrelated_task")
        config_path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
        github.set_version(COMMIT_B, next_files)
        updated = _invoke(config_path, "plugin", "update", PLUGIN_ID)
        assert updated.exit_code == 0, updated.output
        github_paths = list(github.request_paths)
        assert any(
            path.endswith("/metadata/taskdefs/extra_task") for path in conductor.request_paths
        )
    assert API_KEY not in updated.output
    assert "test-worker-password" not in updated.output
    data = json.loads(updated.output)["data"]
    assert data["plugin_id"] == PLUGIN_ID
    assert data["repo"] == REPO
    assert data["old_commit"] == COMMIT_A
    assert data["new_commit"] == COMMIT_B
    assert data["task_types"] == ["hello_work", "second_task", "extra_task"]
    assert data["added_task_types"] == ["second_task", "extra_task"]
    assert data["removed_task_types"] == ["old_task"]
    assert data["affected_workers"] == ["dev-worker-1", "dev-worker-2"]
    assert data["restart_state"] == "pending"
    assert data["restart_required"] is True
    assert data["restarted_workers"] == []
    config = load_config(config_path)
    by_id = {worker.id: worker for worker in config.workers}
    for worker_id in ("dev-worker-1", "dev-worker-2"):
        types = by_id[worker_id].task_types
        assert "old_task" not in types
        assert {"hello_work", "second_task", "extra_task"}.issubset(types)
        assert "unrelated_task" in types
    plugins_dir = tmp_path / "state" / "plugins"
    record = json.loads((plugins_dir / "installed.json").read_text(encoding="utf-8"))
    assert record["plugins"][PLUGIN_ID]["commit"] == COMMIT_B
    assert record["plugins"][PLUGIN_ID]["version"] == "0.2.0"
    assert record["plugins"][PLUGIN_ID]["task_types"] == [
        "hello_work",
        "second_task",
        "extra_task",
    ]
    assert f"/repos/{REPO}/commits/main" in github_paths
    assert f"/repos/{REPO}/zipball/{COMMIT_B}" in github_paths
    assert (plugins_dir / PLUGIN_ID / "hello_world.py").read_bytes() == next_files["hello_world.py"]
    assert [path.name for path in plugins_dir.iterdir() if path.name.startswith(".")] == []


def test_update_rejects_conflicting_task_type_without_changing_state(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files_other = {
        "plugin.json": _manifest(
            plugin_id="cw.plugin.other",
            repo="ComEx-dev/CW.Plugin.Other",
            task_types=["other_task"],
        ),
        "hello_world.py": _entry_source("other_task"),
    }
    next_files = _plugin_files(task_types=["hello_work", "other_task"])
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub() as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        first = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert first.exit_code == 0, first.output
        with _FakeGitHub(files_other, repo_name="CW.Plugin.Other") as other:
            _use_github(monkeypatch, other)
            second = _invoke(config_path, "plugin", "install", "ComEx-dev/CW.Plugin.Other")
            assert second.exit_code == 0, second.output
        plugins_dir = tmp_path / "state" / "plugins"
        original_record = (plugins_dir / "installed.json").read_text(encoding="utf-8")
        original_config = config_path.read_text(encoding="utf-8")
        original_entry = (plugins_dir / PLUGIN_ID / "hello_world.py").read_bytes()
        _use_github(monkeypatch, github)
        github.set_version(COMMIT_B, next_files)
        failed = _invoke(config_path, "plugin", "update", PLUGIN_ID)
    assert failed.exit_code == 5, failed.output
    payload = json.loads(failed.output)
    assert payload["error"]["code"] == "E_CONFLICT"
    assert "other_task" in payload["error"]["message"]
    assert "cw.plugin.other" in payload["error"]["message"]
    assert (plugins_dir / "installed.json").read_text(encoding="utf-8") == original_record
    assert config_path.read_text(encoding="utf-8") == original_config
    assert (plugins_dir / PLUGIN_ID / "hello_world.py").read_bytes() == original_entry
    assert [path.name for path in plugins_dir.iterdir() if path.name.startswith(".")] == []


def test_update_rolls_back_files_record_and_config_after_verification_failure(
    tmp_path: Path, monkeypatch: Any
) -> None:
    initial_files = _plugin_files(task_types=["hello_work"])
    next_files = _plugin_files(task_types=["hello_work", "second_task"])
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(initial_files) as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        first = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert first.exit_code == 0, first.output
        plugins_dir = tmp_path / "state" / "plugins"
        original_config = config_path.read_text(encoding="utf-8")
        original_record = (plugins_dir / "installed.json").read_text(encoding="utf-8")
        original_entry = (plugins_dir / PLUGIN_ID / "hello_world.py").read_bytes()
        github.set_version(COMMIT_B, next_files)
        conductor.metadata_read_status = 500
        failed = _invoke(config_path, "plugin", "update", PLUGIN_ID)
    assert failed.exit_code != 0
    assert config_path.read_text(encoding="utf-8") == original_config
    assert (plugins_dir / "installed.json").read_text(encoding="utf-8") == original_record
    assert (plugins_dir / PLUGIN_ID / "hello_world.py").read_bytes() == original_entry
    assert [path.name for path in plugins_dir.iterdir() if path.name.startswith(".")] == []
    config = load_config(config_path)
    assert "second_task" not in config.workers[0].task_types


def test_update_unknown_plugin_is_not_found(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    result = _invoke(config_path, "plugin", "update", "cw.plugin.missing")
    assert result.exit_code == 4
    assert json.loads(result.output)["error"]["code"] == "E_NOT_FOUND"


def test_update_command_accepts_only_positional_plugin_id_and_reports_contract_fields(
    tmp_path: Path, monkeypatch: Any
) -> None:
    next_files = _plugin_files(task_types=["hello_work", "second_task"])
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub() as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        installed = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert installed.exit_code == 0, installed.output
        plugins_dir = tmp_path / "state" / "plugins"
        original_config = config_path.read_text(encoding="utf-8")
        original_record = (plugins_dir / "installed.json").read_text(encoding="utf-8")
        for bad_args in (
            ("plugin", "update", PLUGIN_ID, "--worker", "dev-worker-1"),
            ("plugin", "update", PLUGIN_ID, "--force"),
            ("plugin", "update", PLUGIN_ID, "extra"),
            ("plugin", "rollback", PLUGIN_ID),
        ):
            rejected = _invoke(config_path, *bad_args)
            assert rejected.exit_code == 2, rejected.output
            payload = _cli_payload(rejected.output)
            assert payload["ok"] is False
            assert payload["error"]["code"] == "E_VALIDATION"
        assert config_path.read_text(encoding="utf-8") == original_config
        assert (plugins_dir / "installed.json").read_text(encoding="utf-8") == original_record
        github.set_version(COMMIT_B, next_files)
        updated = _invoke(config_path, "plugin", "update", PLUGIN_ID)
    assert updated.exit_code == 0, updated.output
    payload = _cli_payload(updated.output)
    assert payload["ok"] is True
    data = payload["data"]
    assert set(data) == _UPDATE_FIELDS
    assert data["plugin_id"] == PLUGIN_ID
    assert data["repo"] == REPO
    assert data["old_commit"] == COMMIT_A
    assert data["new_commit"] == COMMIT_B
    assert data["task_types"] == ["hello_work", "second_task"]
    assert data["added_task_types"] == ["second_task"]
    assert data["removed_task_types"] == []
    assert data["affected_workers"] == ["dev-worker-1"]
    assert data["entry_point"] == "hello_world.py"
    assert data["installed_path"] == str(plugins_dir / PLUGIN_ID)
    assert data["config_path"] == str(config_path)
    assert data["restart_state"] == "pending"
    assert data["restart_required"] is True
    assert data["restarted_workers"] == []


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"commit": ""}, "invalid commit"),
        ({"commit": None}, "invalid commit"),
        ({"repo": ""}, "invalid repo"),
        ({"repo": "not-a-repo"}, "invalid repo"),
        ({"task_types": []}, "invalid task_types"),
        ({"task_types": ["Bad Task"]}, "invalid task_types"),
    ],
)
def test_update_rejects_invalid_installed_record_with_config_error(
    tmp_path: Path, overrides: dict[str, Any], message: str
) -> None:
    config_path = write_project(tmp_path)
    record: dict[str, Any] = {
        "plugin_id": PLUGIN_ID,
        "repo": REPO,
        "commit": COMMIT_A,
        "task_types": ["hello_work"],
        "entry_point": "hello_world.py",
    }
    record.update(overrides)
    plugins_dir = tmp_path / "state" / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    record_path = plugins_dir / "installed.json"
    record_path.write_text(json.dumps({"plugins": {PLUGIN_ID: record}}), encoding="utf-8")
    original = record_path.read_text(encoding="utf-8")
    result = _invoke(config_path, "plugin", "update", PLUGIN_ID)
    assert result.exit_code == 2, result.output
    payload = _cli_payload(result.output)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "E_CONFIG"
    assert message in payload["error"]["message"]
    assert record_path.read_text(encoding="utf-8") == original


def test_update_rejects_unreadable_installed_record_with_config_error(tmp_path: Path) -> None:
    config_path = write_project(tmp_path)
    plugins_dir = tmp_path / "state" / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    record_path = plugins_dir / "installed.json"
    record_path.write_text("{bad json", encoding="utf-8")
    result = _invoke(config_path, "plugin", "update", PLUGIN_ID)
    assert result.exit_code == 2, result.output
    assert _cli_payload(result.output)["error"]["code"] == "E_CONFIG"
    assert record_path.read_text(encoding="utf-8") == "{bad json"


def test_update_github_failure_is_network_error_without_changes(
    tmp_path: Path, monkeypatch: Any
) -> None:
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub() as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        installed = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert installed.exit_code == 0, installed.output
        plugins_dir = tmp_path / "state" / "plugins"
        original_config = config_path.read_text(encoding="utf-8")
        original_record = (plugins_dir / "installed.json").read_text(encoding="utf-8")
        original_entry = (plugins_dir / PLUGIN_ID / "hello_world.py").read_bytes()
        github.repo_status = 500
        failed = _invoke(config_path, "plugin", "update", PLUGIN_ID)
        assert failed.exit_code == 7, failed.output
        assert _cli_payload(failed.output)["error"]["code"] == "E_NETWORK"
        github.repo_status = None
        monkeypatch.setattr(
            plugin_install_module, "GITHUB_API_URL", f"http://127.0.0.1:{free_port()}"
        )
        unreachable = _invoke(config_path, "plugin", "update", PLUGIN_ID)
        assert unreachable.exit_code == 7, unreachable.output
        assert _cli_payload(unreachable.output)["error"]["code"] == "E_NETWORK"
    assert config_path.read_text(encoding="utf-8") == original_config
    assert (plugins_dir / "installed.json").read_text(encoding="utf-8") == original_record
    assert (plugins_dir / PLUGIN_ID / "hello_world.py").read_bytes() == original_entry


def test_update_validation_failure_preserves_previous_install(
    tmp_path: Path, monkeypatch: Any
) -> None:
    initial_files = _plugin_files(task_types=["hello_work"])
    invalid_files = _plugin_files(task_types=["hello_work", "second_task"])
    invalid_files["plugin.json"] = b"{bad"
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(initial_files) as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        first = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert first.exit_code == 0, first.output
        plugins_dir = tmp_path / "state" / "plugins"
        original_config = config_path.read_text(encoding="utf-8")
        original_record = (plugins_dir / "installed.json").read_text(encoding="utf-8")
        original_entry = (plugins_dir / PLUGIN_ID / "hello_world.py").read_bytes()
        github.set_version(COMMIT_B, invalid_files)
        failed = _invoke(config_path, "plugin", "update", PLUGIN_ID)
    assert failed.exit_code == 2, failed.output
    assert _cli_payload(failed.output)["error"]["code"] == "E_VALIDATION"
    assert config_path.read_text(encoding="utf-8") == original_config
    assert (plugins_dir / "installed.json").read_text(encoding="utf-8") == original_record
    assert (plugins_dir / PLUGIN_ID / "hello_world.py").read_bytes() == original_entry
    assert [path.name for path in plugins_dir.iterdir() if path.name.startswith(".")] == []


def test_update_commit_is_reported_in_heartbeat_plugin_inventory(
    tmp_path: Path, monkeypatch: Any
) -> None:
    initial_files = _plugin_files(task_types=["hello_work"])
    next_files = _plugin_files(task_types=["hello_work", "second_task"])
    with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(initial_files) as github:
        config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch)
        _use_github(monkeypatch, github)
        installed = _invoke(config_path, "plugin", "install", PLUGIN_ID)
        assert installed.exit_code == 0, installed.output
        github.set_version(COMMIT_B, next_files)
        updated = _invoke(config_path, "plugin", "update", PLUGIN_ID)
        assert updated.exit_code == 0, updated.output
    config = load_config(config_path)
    inventory = installed_plugin_inventory(config)
    assert inventory is not None
    assert [(plugin.id, plugin.repo, plugin.commit, plugin.task_types) for plugin in inventory] == [
        (PLUGIN_ID, REPO, COMMIT_B, ["hello_work", "second_task"])
    ]


def test_update_restarts_running_plugin_runner_through_supervisor(
    tmp_path: Path, monkeypatch: Any
) -> None:
    initial_files = _plugin_files(task_types=["hello_work"])
    next_files = _plugin_files(task_types=["hello_work", "second_task"])

    async def scenario() -> None:
        with FakeConductor(api_key=API_KEY) as conductor, _FakeGitHub(initial_files) as github:
            control_port = free_port()

            def mutate(raw: dict[str, Any]) -> None:
                raw["supervisor"]["control_port"] = control_port

            config_path = _api_key_config(tmp_path, conductor.base_url, monkeypatch, mutate=mutate)
            _use_github(monkeypatch, github)
            installed = _invoke(config_path, "plugin", "install", PLUGIN_ID)
            assert installed.exit_code == 0, installed.output
            github.set_version(COMMIT_B, next_files)

            config = load_config(config_path)
            identity = load_or_create_host_identity(
                config.host.state_dir, configured_id=config.host.id
            )
            registry = Registry(config.host.state_dir / "registry.sqlite3")
            registry.ensure_worker(
                "dev-worker-1",
                worker_name=config.workers[0].name,
                host_id=identity.host_id,
                task_types=list(config.workers[0].task_types),
                concurrency=config.workers[0].concurrency,
            )
            supervisor = Supervisor(
                config,
                identity,
                config_path,
                registry=registry,
                credential_loader=lambda: None,
            )
            key = ("dev-worker-1", PLUGIN_ID)
            token = rotate_control_token(config.host.state_dir)
            server = ControlServer(supervisor, token, host="127.0.0.1", port=control_port)
            await server.start()
            try:
                await supervisor._ensure_plugin_runners()
                await wait_until(lambda: key in supervisor._plugin_processes)
                old_proc = supervisor._plugin_processes[key]
                old_pid = old_proc.pid
                updated = await asyncio.to_thread(
                    _invoke, config_path, "plugin", "update", PLUGIN_ID
                )
                assert updated.exit_code == 0, updated.output
                data = _cli_payload(updated.output)["data"]
                assert data["restart_state"] == "restarted"
                assert data["restart_required"] is False
                assert data["restarted_workers"] == ["dev-worker-1"]
                await wait_until(lambda: key in supervisor._plugin_processes)
                new_proc = supervisor._plugin_processes[key]
                assert new_proc.pid != old_pid
                await wait_until(lambda: "second_task" in conductor.task_defs)
                assert old_proc.returncode is not None
            finally:
                await supervisor._stop_all_processes()
                await server.stop()

    asyncio.run(scenario())
