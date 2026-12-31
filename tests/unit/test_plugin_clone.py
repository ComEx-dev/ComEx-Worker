from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from typer.testing import CliRunner

from comex_worker.cli.app import app
from comex_worker.plugins import clone as clone_module
from comex_worker.plugins import install as plugin_install_module
from tests.helpers import env_for_cli, free_port

runner = CliRunner()
REPO = "ComEx-dev/CW.Plugin.HelloWorld"
REPO_NAME = "CW.Plugin.HelloWorld"


class _FakeGitHubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def fake(self) -> _FakeGitHub:
        return self.server.fake  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        fake = self.fake
        path = urlsplit(self.path).path
        fake.request_paths.append(path)
        parts = path.strip("/").split("/")
        if len(parts) < 3 or parts[0] != "repos":
            self._send(404, {"message": "Not Found"})
            return
        owner, repo = parts[1], parts[2]
        if owner.lower() != fake.owner.lower() or repo.lower() != fake.repo_name.lower():
            self._send(404, {"message": "Not Found"})
            return
        if len(parts) == 3:
            if fake.repo_status is not None:
                self._send(fake.repo_status, {"message": "error"})
                return
            self._send(
                200,
                {
                    "name": fake.repo_name,
                    "full_name": f"{fake.owner}/{fake.repo_name}",
                    "default_branch": fake.default_branch,
                    "private": fake.private,
                },
            )
            return
        if len(parts) == 5 and parts[3] == "commits" and parts[4] == fake.default_branch:
            if fake.commit_status is not None:
                self._send(fake.commit_status, {"message": "error"})
                return
            self._send(200, {"sha": fake.commit})
            return
        self._send(404, {"message": "Not Found"})


class _FakeGitHubServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], fake: _FakeGitHub) -> None:
        self.fake = fake
        super().__init__(address, _FakeGitHubHandler)


class _FakeGitHub:
    def __init__(
        self,
        *,
        owner: str = "ComEx-dev",
        repo_name: str = REPO_NAME,
        default_branch: str = "main",
        commit: str = "a" * 40,
        private: bool = False,
        repo_status: int | None = None,
        commit_status: int | None = None,
    ) -> None:
        self.owner = owner
        self.repo_name = repo_name
        self.default_branch = default_branch
        self.commit = commit
        self.private = private
        self.repo_status = repo_status
        self.commit_status = commit_status
        self.request_paths: list[str] = []
        self.url = ""


@contextmanager
def _fake_github(fake: _FakeGitHub, monkeypatch: Any) -> Iterator[_FakeGitHub]:
    server = _FakeGitHubServer(("127.0.0.1", 0), fake)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(plugin_install_module, "GITHUB_API_URL", fake.url)
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    )
    return completed.stdout.strip()


def _make_origin(
    root: Path,
    *,
    default_branch: str = "main",
    files: dict[str, str] | None = None,
    commits: int = 2,
) -> tuple[Path, str]:
    repo = root / "origin"
    repo.mkdir(parents=True)
    subprocess.run(["git", "init", "-b", default_branch], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    files = files or {
        "plugin.json": json.dumps(
            {
                "id": "cw.plugin.helloworld",
                "repo": REPO,
                "task_types": ["hello_work"],
                "entry_point": "hello_world.py",
                "version": "0.1.0",
                "dependencies": ["conductor-python==2.1.0"],
            }
        ),
        "hello_world.py": "print('hello')\n",
    }
    for name, text in files.items():
        (repo / name).write_text(text, encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "first commit")
    for index in range(1, commits):
        (repo / f"history-{index}.txt").write_text(f"commit {index}\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-m", f"commit {index}")
    return repo, _git(repo, "rev-parse", "HEAD")


def _use_origin_git(monkeypatch: Any, origin: Path, calls: list[tuple[str, ...]]) -> None:
    def run_git(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        assert args[0] == "clone"
        url, target = args[3], args[4]
        assert url.startswith("https://github.com/")
        return subprocess.run(
            ["git", *args[:3], str(origin), target],
            capture_output=True,
            text=True,
            check=False,
        )

    monkeypatch.setattr(clone_module, "_run_git", run_git)


def _invoke(tmp_path: Path, monkeypatch: Any, *args: str) -> Any:
    monkeypatch.chdir(tmp_path)
    return runner.invoke(app, ["--json", *args], env=env_for_cli())


def _payload(result: Any) -> dict[str, Any]:
    return json.loads(result.output)


def _assert_failure(result: Any, code: str, exit_code: int) -> dict[str, Any]:
    assert result.exit_code == exit_code, result.output
    payload = _payload(result)
    assert payload["ok"] is False
    assert payload["error"]["code"] == code
    return payload


def test_plugin_clone_default_dest_uses_https_default_branch_and_full_history(
    tmp_path: Path, monkeypatch: Any
) -> None:
    origin, head = _make_origin(tmp_path / "fixture")
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, origin, calls)
    fake = _FakeGitHub(commit=head)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO)
    assert result.exit_code == 0, result.output
    dest = tmp_path / REPO_NAME
    assert _payload(result) == {
        "ok": True,
        "data": {
            "path": str(dest),
            "repo": REPO,
            "branch": "main",
            "commit": head,
        },
    }
    assert fake.request_paths == [
        f"/repos/{REPO}",
        f"/repos/{REPO}/commits/main",
    ]
    assert calls == [
        (
            "clone",
            "--branch",
            "main",
            f"https://github.com/{REPO}.git",
            str(dest),
        )
    ]
    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(dest, "rev-list", "--count", "HEAD") == "2"
    assert (dest / "hello_world.py").read_text(encoding="utf-8") == "print('hello')\n"
    assert (dest / "history-1.txt").read_text(encoding="utf-8") == "commit 1\n"


def test_plugin_clone_default_branch_and_explicit_dest(tmp_path: Path, monkeypatch: Any) -> None:
    origin, head = _make_origin(tmp_path / "fixture", default_branch="trunk")
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, origin, calls)
    fake = _FakeGitHub(default_branch="trunk", commit=head)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO, "custom-dest")
    assert result.exit_code == 0, result.output
    dest = tmp_path / "custom-dest"
    data = _payload(result)["data"]
    assert data == {"path": str(dest), "repo": REPO, "branch": "trunk", "commit": head}
    assert calls[0][2] == "trunk"
    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "trunk"


@pytest.mark.parametrize(
    ("reference", "first_request"),
    [
        ("ComEx-dev/CW.Plugin.HelloWorld", f"/repos/{REPO}"),
        (f"https://github.com/{REPO}", f"/repos/{REPO}"),
        (f"https://github.com/{REPO}.git", f"/repos/{REPO}"),
        (f"git@github.com:{REPO}", f"/repos/{REPO}"),
        (f"git@github.com:{REPO}.git", f"/repos/{REPO}"),
        ("CW.Plugin.HelloWorld", f"/repos/{REPO}"),
        ("cw.plugin.helloworld", "/repos/ComEx-dev/cw.plugin.helloworld"),
        ("comex-dev/cw.plugin.helloworld", "/repos/comex-dev/cw.plugin.helloworld"),
    ],
)
def test_plugin_clone_accepts_reference_forms(
    tmp_path: Path, monkeypatch: Any, reference: str, first_request: str
) -> None:
    origin, head = _make_origin(tmp_path / "fixture")
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, origin, calls)
    fake = _FakeGitHub(commit=head)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", reference)
    assert result.exit_code == 0, result.output
    data = _payload(result)["data"]
    assert data["repo"] == REPO
    assert data["path"] == str(tmp_path / REPO_NAME)
    assert fake.request_paths[0] == first_request


@pytest.mark.parametrize(
    "reference",
    [
        "",
        "owner/",
        "git@github.com:",
        "owner/repo/extra",
        "https://gitlab.com/owner/repo",
        "git@gitlab.com:owner/repo",
        "../evil",
        "owner/..",
        "owner/repo with space",
        "bad name",
        "https://github.com/owner",
    ],
)
def test_plugin_clone_rejects_invalid_reference_syntax(
    tmp_path: Path, monkeypatch: Any, reference: str
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        clone_module,
        "_run_git",
        lambda *args: pytest.fail("git must not run for invalid references"),
    )
    fake = _FakeGitHub()
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", reference)
    _assert_failure(result, "E_VALIDATION", 2)
    assert fake.request_paths == []
    assert calls == []
    assert list(tmp_path.iterdir()) == []


def test_plugin_clone_reports_missing_git_as_config_error(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setattr(clone_module, "_git_available", lambda: False)
    fake = _FakeGitHub()
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO)
    _assert_failure(result, "E_CONFIG", 2)
    assert fake.request_paths == []
    assert not (tmp_path / REPO_NAME).exists()


def test_plugin_clone_rejects_invalid_syntax_before_checking_git(
    tmp_path: Path, monkeypatch: Any
) -> None:
    monkeypatch.setattr(clone_module, "_git_available", lambda: False)
    result = _invoke(tmp_path, monkeypatch, "plugin", "clone", "owner/")
    _assert_failure(result, "E_VALIDATION", 2)


def test_plugin_clone_reports_repository_not_found(tmp_path: Path, monkeypatch: Any) -> None:
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, tmp_path / "unused", calls)
    fake = _FakeGitHub(repo_status=404)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO)
    _assert_failure(result, "E_NOT_FOUND", 4)
    assert calls == []
    assert not (tmp_path / REPO_NAME).exists()


def test_plugin_clone_rejects_private_repository(tmp_path: Path, monkeypatch: Any) -> None:
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, tmp_path / "unused", calls)
    fake = _FakeGitHub(private=True)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO)
    payload = _assert_failure(result, "E_VALIDATION", 2)
    assert "public" in payload["error"]["message"]
    assert calls == []
    assert not (tmp_path / REPO_NAME).exists()


@pytest.mark.parametrize("repo_name", ["OtherPlugin", "CW.Plugin."])
def test_plugin_clone_rejects_non_plugin_repository_name(
    tmp_path: Path, monkeypatch: Any, repo_name: str
) -> None:
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, tmp_path / "unused", calls)
    fake = _FakeGitHub(repo_name=repo_name)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", f"ComEx-dev/{repo_name}")
    payload = _assert_failure(result, "E_VALIDATION", 2)
    assert "CW.Plugin." in payload["error"]["message"]
    assert calls == []
    assert not (tmp_path / repo_name).exists()


def test_plugin_clone_maps_unreachable_github_to_network_error(
    tmp_path: Path, monkeypatch: Any
) -> None:
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, tmp_path / "unused", calls)
    monkeypatch.setattr(
        plugin_install_module,
        "GITHUB_API_URL",
        f"http://127.0.0.1:{free_port()}",
    )
    result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO)
    _assert_failure(result, "E_NETWORK", 7)
    assert calls == []
    assert not (tmp_path / REPO_NAME).exists()


def test_plugin_clone_maps_rate_limited_github_to_network_error(
    tmp_path: Path, monkeypatch: Any
) -> None:
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, tmp_path / "unused", calls)
    fake = _FakeGitHub(repo_status=403)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO)
    _assert_failure(result, "E_NETWORK", 7)
    assert calls == []
    assert not (tmp_path / REPO_NAME).exists()


def test_plugin_clone_maps_git_auth_failure_to_auth_error(tmp_path: Path, monkeypatch: Any) -> None:
    def failing_git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args,
            128,
            "",
            "fatal: Authentication failed for '"
            "https://user:secret-token@github.com/ComEx-dev/CW.Plugin.HelloWorld.git'",
        )

    monkeypatch.setattr(clone_module, "_run_git", failing_git)
    fake = _FakeGitHub()
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO)
    payload = _assert_failure(result, "E_AUTH", 6)
    assert "secret-token" not in result.output
    assert "user:" not in payload["error"]["message"]
    assert "https://" not in payload["error"]["message"]
    assert not (tmp_path / REPO_NAME).exists()


@pytest.mark.parametrize(
    "stderr",
    [
        "fatal: unable to access 'https://github.com/ComEx-dev/CW.Plugin.HelloWorld.git': "
        "Could not resolve host: github.com",
        "fatal: unable to access 'https://github.com/ComEx-dev/CW.Plugin.HelloWorld.git': "
        "Failed to connect to github.com port 443: Connection timed out",
        "error: RPC failed; curl 18 transfer closed with outstanding read data remaining",
    ],
)
def test_plugin_clone_maps_git_network_failure_to_network_error(
    tmp_path: Path, monkeypatch: Any, stderr: str
) -> None:
    def failing_git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 128, "", stderr)

    monkeypatch.setattr(clone_module, "_run_git", failing_git)
    fake = _FakeGitHub()
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO)
    payload = _assert_failure(result, "E_NETWORK", 7)
    assert stderr not in payload["error"]["message"]
    assert not (tmp_path / REPO_NAME).exists()


@pytest.mark.parametrize("mode", ["file", "directory", "default"])
def test_plugin_clone_refuses_non_empty_destination_without_overwriting(
    tmp_path: Path, monkeypatch: Any, mode: str
) -> None:
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, tmp_path / "unused", calls)
    if mode == "file":
        dest = tmp_path / "existing-file"
        dest.write_text("keep me\n", encoding="utf-8")
        args = ("plugin", "clone", REPO, "existing-file")
    elif mode == "directory":
        dest = tmp_path / "existing-dir"
        dest.mkdir()
        (dest / "keep.txt").write_text("keep me\n", encoding="utf-8")
        args = ("plugin", "clone", REPO, "existing-dir")
    else:
        dest = tmp_path / REPO_NAME
        dest.mkdir()
        (dest / "keep.txt").write_text("keep me\n", encoding="utf-8")
        args = ("plugin", "clone", REPO)
    fake = _FakeGitHub()
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, *args)
    _assert_failure(result, "E_CONFLICT", 5)
    assert calls == []
    if mode == "file":
        assert dest.read_text(encoding="utf-8") == "keep me\n"
    else:
        assert sorted(path.name for path in dest.iterdir()) == ["keep.txt"]
        assert (dest / "keep.txt").read_text(encoding="utf-8") == "keep me\n"


def test_plugin_clone_allows_pre_existing_empty_destination(
    tmp_path: Path, monkeypatch: Any
) -> None:
    origin, head = _make_origin(tmp_path / "fixture")
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, origin, calls)
    dest = tmp_path / "empty-dest"
    dest.mkdir()
    fake = _FakeGitHub(commit=head)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO, "empty-dest")
    assert result.exit_code == 0, result.output
    assert _payload(result)["data"]["path"] == str(dest)
    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "main"


@pytest.mark.parametrize("pre_existing_empty", [False, True])
def test_plugin_clone_failure_cleans_up_destination(
    tmp_path: Path, monkeypatch: Any, pre_existing_empty: bool
) -> None:
    dest_name = "plugin-dest"
    dest = tmp_path / dest_name
    if pre_existing_empty:
        dest.mkdir()

    def failing_git(*args: str) -> subprocess.CompletedProcess[str]:
        target = Path(args[4])
        (target / ".git").mkdir(parents=True, exist_ok=True)
        (target / "partial.txt").write_text("partial\n", encoding="utf-8")
        return subprocess.CompletedProcess(
            args, 128, "", "fatal: unable to access: Could not resolve host: github.com"
        )

    monkeypatch.setattr(clone_module, "_run_git", failing_git)
    fake = _FakeGitHub()
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO, dest_name)
    _assert_failure(result, "E_NETWORK", 7)
    if pre_existing_empty:
        assert dest.is_dir()
        assert list(dest.iterdir()) == []
    else:
        assert not dest.exists()


def test_plugin_clone_auth_failure_cleans_up_destination(tmp_path: Path, monkeypatch: Any) -> None:
    dest = tmp_path / REPO_NAME

    def failing_git(*args: str) -> subprocess.CompletedProcess[str]:
        target = Path(args[4])
        target.mkdir(parents=True, exist_ok=True)
        (target / ".git").mkdir()
        return subprocess.CompletedProcess(args, 128, "", "fatal: Authentication failed")

    monkeypatch.setattr(clone_module, "_run_git", failing_git)
    fake = _FakeGitHub()
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO)
    _assert_failure(result, "E_AUTH", 6)
    assert not dest.exists()


def test_plugin_clone_does_not_validate_manifest_or_create_scaffold_files(
    tmp_path: Path, monkeypatch: Any
) -> None:
    files = {
        "plugin.json": "not valid json\n",
        "hello_world.py": "raise RuntimeError('broken plugin')\n",
    }
    origin, head = _make_origin(tmp_path / "fixture", files=files)
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, origin, calls)

    def forbidden(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("clone must not validate or scaffold")

    monkeypatch.setattr("comex_worker.cli.app.validate_plugin_project", forbidden)
    monkeypatch.setattr("comex_worker.cli.app.scaffold_plugin", forbidden)
    monkeypatch.setattr("comex_worker.plugins.validation.validate_plugin_project", forbidden)
    monkeypatch.setattr("comex_worker.plugins.scaffold.scaffold_plugin", forbidden)
    fake = _FakeGitHub(commit=head)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO)
    assert result.exit_code == 0, result.output
    dest = tmp_path / REPO_NAME
    names = sorted(path.name for path in dest.iterdir() if path.name != ".git")
    assert names == ["hello_world.py", "history-1.txt", "plugin.json"]
    assert (dest / "plugin.json").read_text(encoding="utf-8") == "not valid json\n"
    assert not (dest / "pyproject.toml").exists()
    assert not (dest / "README.md").exists()


def test_plugin_clone_human_output(tmp_path: Path, monkeypatch: Any) -> None:
    origin, head = _make_origin(tmp_path / "fixture")
    calls: list[tuple[str, ...]] = []
    _use_origin_git(monkeypatch, origin, calls)
    fake = _FakeGitHub(commit=head)
    monkeypatch.chdir(tmp_path)
    with _fake_github(fake, monkeypatch):
        result = runner.invoke(app, ["plugin", "clone", REPO], env=env_for_cli())
    assert result.exit_code == 0, result.output
    assert f"Cloned plugin {REPO}" in result.output
    assert str(tmp_path / REPO_NAME) in "".join(result.output.split())
    assert head in result.output


def test_plugin_clone_has_no_command_specific_flags(tmp_path: Path, monkeypatch: Any) -> None:
    result = _invoke(tmp_path, monkeypatch, "plugin", "clone", REPO, "--force")
    _assert_failure(result, "E_VALIDATION", 2)
