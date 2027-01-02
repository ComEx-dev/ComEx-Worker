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
from comex_worker.plugins import push as push_module
from tests.helpers import env_for_cli, free_port

runner = CliRunner()
OWNER = "ComEx-dev"
REPO_NAME = "CW.Plugin.HelloWorld"
REPO = f"{OWNER}/{REPO_NAME}"
PLUGIN_ID = "cw.plugin.helloworld"
ENTRY = "hello_world.py"
_ENTRY_SOURCE = (
    "from conductor.client.worker.worker_task import worker_task\n\n"
    '@worker_task(task_definition_name="hello_work", register_task_def=True)\n'
    "def greet_hello_work(name: str) -> dict:\n"
    '    return {"result": f"Hello {name}"}\n'
)


class _FakeGitHubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    @property
    def fake(self) -> _FakeGitHub:
        return self.server.fake  # type: ignore[attr-defined]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _read_body(self) -> Any:
        length = int(self.headers.get("Content-Length", "0"))
        if length == 0:
            return None
        raw = self.rfile.read(length)
        try:
            return json.loads(raw)
        except ValueError:
            return None

    def _send(self, status: int, payload: Any, *, rate_limited: bool = False) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if rate_limited:
            self.send_header("X-RateLimit-Remaining", "0")
        self.end_headers()
        self.wfile.write(body)

    def _method(self) -> str:
        return self.command

    def do_GET(self) -> None:
        fake = self.fake
        path = urlsplit(self.path).path
        fake.requests.append(("GET", path, None))
        fake.auth_headers.append(self.headers.get("Authorization"))
        if path == "/user":
            if fake.user_status is not None:
                self._send(fake.user_status, {"message": "error"})
                return
            self._send(200, {"login": fake.login})
            return
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "repos":
            if fake.repo_status is not None:
                self._send(fake.repo_status, {"message": "error"}, rate_limited=fake.rate_limited)
                return
            repo = fake.find(parts[1], parts[2])
            if repo is None:
                self._send(404, {"message": "Not Found"})
                return
            self._send(200, fake.payload(repo))
            return
        self._send(404, {"message": "Not Found"})

    def do_POST(self) -> None:
        fake = self.fake
        path = urlsplit(self.path).path
        body = self._read_body()
        fake.requests.append(("POST", path, body))
        if fake.create_status is not None:
            self._send(fake.create_status, {"message": "error"}, rate_limited=fake.rate_limited)
            return
        parts = path.strip("/").split("/")
        if path == "/user/repos":
            owner = fake.login
            name = body.get("name") if isinstance(body, dict) else None
        elif len(parts) == 3 and parts[0] == "orgs" and parts[2] == "repos":
            owner = parts[1]
            name = body.get("name") if isinstance(body, dict) else None
        else:
            self._send(404, {"message": "Not Found"})
            return
        if not isinstance(owner, str) or not isinstance(name, str):
            self._send(422, {"message": "Validation Failed"})
            return
        if fake.find(owner, name) is not None:
            self._send(
                422,
                {
                    "message": "Repository creation failed",
                    "errors": [{"field": "name", "code": "already_exists"}],
                },
            )
            return
        private = bool(body.get("private", False)) if isinstance(body, dict) else False
        default_branch = fake.created_default_branch or "main"
        repo = {
            "owner": owner,
            "name": name,
            "private": private,
            "default_branch": default_branch,
        }
        fake.repos[f"{owner}/{name}".casefold()] = repo
        if fake.remote_root is not None:
            _create_bare(fake.remote_root, owner, name, default_branch)
        created_payload = fake.payload(repo)
        if fake.created_default_branch is None:
            created_payload.pop("default_branch", None)
        self._send(201, created_payload)

    def do_PATCH(self) -> None:
        fake = self.fake
        path = urlsplit(self.path).path
        body = self._read_body()
        fake.requests.append(("PATCH", path, body))
        if fake.patch_status is not None:
            self._send(fake.patch_status, {"message": "error"}, rate_limited=fake.rate_limited)
            return
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[0] == "repos":
            repo = fake.find(parts[1], parts[2])
            if repo is None:
                self._send(404, {"message": "Not Found"})
                return
            if isinstance(body, dict):
                if isinstance(body.get("default_branch"), str):
                    repo["default_branch"] = body["default_branch"]
                if isinstance(body.get("private"), bool):
                    repo["private"] = body["private"]
            self._send(200, fake.payload(repo))
            return
        self._send(404, {"message": "Not Found"})

    def do_DELETE(self) -> None:
        fake = self.fake
        path = urlsplit(self.path).path
        fake.requests.append(("DELETE", path, None))
        self._send(405, {"message": "Method Not Allowed"})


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
        login: str = "Leonard-Data",
        repos: dict[str, dict[str, Any]] | None = None,
        created_default_branch: str | None = "main",
        remote_root: Path | None = None,
        repo_status: int | None = None,
        user_status: int | None = None,
        create_status: int | None = None,
        patch_status: int | None = None,
        rate_limited: bool = False,
    ) -> None:
        self.login = login
        self.repos: dict[str, dict[str, Any]] = {}
        for key, value in (repos or {}).items():
            owner, name = key.split("/")
            self.repos[key.casefold()] = {
                "owner": owner,
                "name": name,
                "private": bool(value.get("private", False)),
                "default_branch": str(value.get("default_branch", "main")),
            }
        self.created_default_branch = created_default_branch
        self.remote_root = remote_root
        self.repo_status = repo_status
        self.user_status = user_status
        self.create_status = create_status
        self.patch_status = patch_status
        self.rate_limited = rate_limited
        self.requests: list[tuple[str, str, Any]] = []
        self.auth_headers: list[str | None] = []
        self.url = ""

    def find(self, owner: str, name: str) -> dict[str, Any] | None:
        return self.repos.get(f"{owner}/{name}".casefold())

    def payload(self, repo: dict[str, Any]) -> dict[str, Any]:
        owner = str(repo["owner"])
        name = str(repo["name"])
        return {
            "name": name,
            "full_name": f"{owner}/{name}",
            "default_branch": repo["default_branch"],
            "private": repo["private"],
        }


@contextmanager
def _fake_github(fake: _FakeGitHub, monkeypatch: Any) -> Iterator[_FakeGitHub]:
    server = _FakeGitHubServer(("127.0.0.1", 0), fake)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(push_module, "GITHUB_API_URL", fake.url)
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _create_bare(remote_root: Path, owner: str, name: str, branch: str) -> Path:
    path = remote_root / owner / f"{name}.git"
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", "-b", branch, str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return path


def _configure_git(
    tmp_path: Path,
    monkeypatch: Any,
    remote_root: Path,
    *,
    identity: bool = True,
) -> Path:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    remote_url = remote_root.resolve().as_uri().rstrip("/") + "/"
    lines = [
        f'[url "{remote_url}"]',
        "\tinsteadOf = https://github.com/",
        "\tinsteadOf = git@github.com:",
        "\tinsteadOf = ssh://git@github.com/",
        "[core]",
        "\tautocrlf = false",
    ]
    if identity:
        lines.extend(["[user]", "\tname = Test User", "\temail = test@example.com"])
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(name, raising=False)
    return gitconfig


def _git(repo: Path, *args: str, identity: bool = False) -> str:
    command = ["git", "-C", str(repo)]
    if identity:
        command.extend(["-c", "user.name=Test User", "-c", "user.email=test@example.com"])
    command.extend(args)
    completed = subprocess.run(command, capture_output=True, text=True, check=True)
    return completed.stdout.strip()


def _init_repo(root: Path, *, branch: str = "main", commit: bool = True) -> None:
    _git(root, "init", "-b", branch)
    if commit:
        _git(root, "add", "-A")
        _git(root, "commit", "-m", "Fixture commit", identity=True)


def _write_plugin(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "id": PLUGIN_ID,
        "repo": REPO,
        "task_types": ["hello_work"],
        "entry_point": ENTRY,
        "version": "0.1.0",
        "dependencies": ["conductor-python==2.1.0"],
    }
    (root / "plugin.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    (root / ENTRY).write_text(_ENTRY_SOURCE, encoding="utf-8")
    return root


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


def _seed_remote(remote_root: Path, root: Path, branch: str) -> Path:
    bare = _create_bare(remote_root, OWNER, REPO_NAME, branch)
    _git(root, "push", str(bare), f"HEAD:{branch}")
    return bare


def _bare_at(path: Path, branch: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", "-b", branch, str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    return path


def _head_exists(root: Path) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        ).returncode
        == 0
    )


def _existing_project(
    tmp_path: Path,
    monkeypatch: Any,
    *,
    local_branch: str = "main",
    remote_branch: str = "main",
    seed_remote: bool = True,
    identity: bool = True,
) -> tuple[Path, Path, Path]:
    remote_root = tmp_path / "remotes"
    _configure_git(tmp_path, monkeypatch, remote_root, identity=identity)
    root = _write_plugin(tmp_path / "plugin")
    _git(root, "init", "-b", local_branch)
    _git(root, "add", "-A")
    _git(root, "commit", "-m", f"Initial plugin {PLUGIN_ID}", identity=True)
    bare = _create_bare(remote_root, OWNER, REPO_NAME, remote_branch)
    if seed_remote:
        _git(root, "push", str(bare), f"HEAD:{remote_branch}")
    return root, bare, remote_root


def test_plugin_push_existing_repo_commits_and_pushes_to_default_branch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    remote_root = tmp_path / "remotes"
    _configure_git(tmp_path, monkeypatch, remote_root)
    root = _write_plugin(tmp_path / "plugin")
    _git(root, "init", "-b", "dev")
    (remote_root / OWNER).mkdir(parents=True)
    bare = _create_bare(remote_root, OWNER, REPO_NAME, "main")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "Initial plugin cw.plugin.helloworld", identity=True)
    _git(root, "push", str(bare), "HEAD:main")
    (root / "README.md").write_text("# Hello\n", encoding="utf-8")
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(
            tmp_path, monkeypatch, "plugin", "push", "plugin", "--message", "Publish hello"
        )
    assert result.exit_code == 0, result.output
    head = _git(root, "rev-parse", "HEAD")
    payload = _payload(result)
    assert payload == {
        "ok": True,
        "data": {
            "repo": REPO,
            "url": f"https://github.com/{REPO}",
            "branch": "main",
            "commit": head,
            "created_remote": False,
            "committed": True,
            "pushed": True,
        },
    }
    assert _git(root, "log", "-1", "--format=%s") == "Publish hello"
    assert _git(root, "rev-parse", "--abbrev-ref", "HEAD") == "dev"
    assert _git(root, "config", "--get", "remote.origin.url") == f"https://github.com/{REPO}.git"
    assert _git(root, "ls-remote", str(bare), "refs/heads/main").split()[0] == head
    assert fake.requests == [("GET", f"/repos/{REPO}", None)]


def test_plugin_push_missing_repo_creates_public_remote_and_initializes_main(
    tmp_path: Path, monkeypatch: Any
) -> None:
    remote_root = tmp_path / "remotes"
    root = _write_plugin(tmp_path / "plugin")
    _configure_git(tmp_path, monkeypatch, remote_root)
    fake = _FakeGitHub(repos={}, remote_root=remote_root)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    assert result.exit_code == 0, result.output
    head = _git(root, "rev-parse", "HEAD")
    assert _payload(result) == {
        "ok": True,
        "data": {
            "repo": REPO,
            "url": f"https://github.com/{REPO}",
            "branch": "main",
            "commit": head,
            "created_remote": True,
            "committed": True,
            "pushed": True,
        },
    }
    assert _git(root, "symbolic-ref", "--short", "HEAD") == "main"
    assert _git(root, "log", "-1", "--format=%s") == f"Initial plugin {PLUGIN_ID}"
    assert _git(root, "config", "--get", "remote.origin.url") == f"https://github.com/{REPO}.git"
    bare = remote_root / OWNER / f"{REPO_NAME}.git"
    assert _git(root, "ls-remote", str(bare), "refs/heads/main").split()[0] == head
    tree = _git(bare, "ls-tree", "--name-only", "main").splitlines()
    assert tree == [ENTRY, "plugin.json"]
    posts = [request for request in fake.requests if request[0] == "POST"]
    assert len(posts) == 1
    assert posts[0][1] in {f"/orgs/{OWNER}/repos", "/user/repos"}
    assert posts[0][2] == {"name": REPO_NAME, "private": False, "auto_init": False}
    assert fake.repos[REPO.casefold()]["private"] is False
    assert fake.repos[REPO.casefold()]["default_branch"] == "main"
    assert [request for request in fake.requests if request[0] == "PATCH"] == []


def test_plugin_push_created_remote_sets_default_branch_to_main(
    tmp_path: Path, monkeypatch: Any
) -> None:
    remote_root = tmp_path / "remotes"
    root = _write_plugin(tmp_path / "plugin")
    _configure_git(tmp_path, monkeypatch, remote_root)
    fake = _FakeGitHub(repos={}, created_default_branch="master", remote_root=remote_root)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    assert result.exit_code == 0, result.output
    assert fake.repos[REPO.casefold()]["default_branch"] == "main"
    patches = [request for request in fake.requests if request[0] == "PATCH"]
    assert patches == [("PATCH", f"/repos/{REPO}", {"default_branch": "main"})]
    head = _git(root, "rev-parse", "HEAD")
    bare = remote_root / OWNER / f"{REPO_NAME}.git"
    assert _git(root, "ls-remote", str(bare), "refs/heads/main").split()[0] == head


def test_plugin_push_created_remote_without_default_branch_metadata_sets_main(
    tmp_path: Path, monkeypatch: Any
) -> None:
    remote_root = tmp_path / "remotes"
    root = _write_plugin(tmp_path / "plugin")
    _configure_git(tmp_path, monkeypatch, remote_root)
    fake = _FakeGitHub(repos={}, created_default_branch=None, remote_root=remote_root)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    assert result.exit_code == 0, result.output
    assert _payload(result)["data"]["created_remote"] is True
    patches = [request for request in fake.requests if request[0] == "PATCH"]
    assert patches == [("PATCH", f"/repos/{REPO}", {"default_branch": "main"})]
    assert fake.repos[REPO.casefold()]["default_branch"] == "main"
    head = _git(root, "rev-parse", "HEAD")
    bare = remote_root / OWNER / f"{REPO_NAME}.git"
    assert _git(root, "ls-remote", str(bare), "refs/heads/main").split()[0] == head


def test_plugin_push_existing_repo_uses_remote_default_branch(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root, bare, _ = _existing_project(tmp_path, monkeypatch, remote_branch="trunk")
    (root / "README.md").write_text("# Hello\n", encoding="utf-8")
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "trunk"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    assert result.exit_code == 0, result.output
    head = _git(root, "rev-parse", "HEAD")
    data = _payload(result)["data"]
    assert data["branch"] == "trunk"
    assert data["pushed"] is True
    assert data["committed"] is True
    assert _git(root, "log", "-1", "--format=%s") == f"Update plugin {PLUGIN_ID}"
    assert _git(root, "rev-parse", "--abbrev-ref", "HEAD") == "main"
    assert _git(root, "ls-remote", str(bare), "refs/heads/trunk").split()[0] == head


def test_plugin_push_defaults_to_current_directory_and_human_output(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root, _, _ = _existing_project(tmp_path, monkeypatch, seed_remote=False)
    (root / "README.md").write_text("# Hello\n", encoding="utf-8")
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    monkeypatch.chdir(root)
    with _fake_github(fake, monkeypatch):
        result = runner.invoke(app, ["plugin", "push"], env=env_for_cli())
    assert result.exit_code == 0, result.output
    head = _git(root, "rev-parse", "HEAD")
    assert f"Pushed plugin {REPO}" in result.output
    assert "main" in result.output
    assert head[:7] in result.output
    assert head not in result.output


@pytest.mark.parametrize(
    "origin_url",
    [
        f"https://github.com/{REPO}.git",
        f"https://github.com/{REPO}",
        "https://github.com/comex-dev/cw.plugin.helloworld.git",
        f"git@github.com:{REPO}.git",
        "git@github.com:Comex-Dev/CW.Plugin.HelloWorld",
        "ssh://git@github.com/ComEx-dev/CW.Plugin.HelloWorld.git",
    ],
)
def test_plugin_push_accepts_matching_origin_forms(
    tmp_path: Path, monkeypatch: Any, origin_url: str
) -> None:
    root, _, remote_root = _existing_project(
        tmp_path, monkeypatch, seed_remote=False, remote_branch="main"
    )
    _git(root, "remote", "add", "origin", origin_url)
    prefix = next(
        prefix
        for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/")
        if origin_url.startswith(prefix)
    )
    bare_path = remote_root / origin_url[len(prefix) :]
    if not bare_path.exists():
        _bare_at(bare_path, "main")
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    assert result.exit_code == 0, result.output
    head = _git(root, "rev-parse", "HEAD")
    assert _payload(result)["data"]["pushed"] is True
    assert _git(root, "config", "--get", "remote.origin.url") == origin_url
    assert _git(root, "ls-remote", str(bare_path), "refs/heads/main").split()[0] == head


@pytest.mark.parametrize(
    "origin_url",
    [
        "https://github.com/Other/CW.Plugin.HelloWorld.git",
        "git@github.com:Someone/CW.Plugin.HelloWorld.git",
        "https://gitlab.com/ComEx-dev/CW.Plugin.HelloWorld.git",
    ],
)
def test_plugin_push_rejects_mismatched_origin_without_changing_it(
    tmp_path: Path, monkeypatch: Any, origin_url: str
) -> None:
    root, _, _ = _existing_project(tmp_path, monkeypatch)
    _git(root, "remote", "add", "origin", origin_url)
    head = _git(root, "rev-parse", "HEAD")
    (root / "README.md").write_text("# Hello\n", encoding="utf-8")
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    payload = _assert_failure(result, "E_CONFLICT", 5)
    assert "origin" in payload["error"]["message"]
    assert _git(root, "config", "--get", "remote.origin.url") == origin_url
    assert _git(root, "rev-parse", "HEAD") == head
    assert [request[0] for request in fake.requests] == ["GET"]


def test_plugin_push_refuses_path_nested_inside_another_git_work_tree(
    tmp_path: Path, monkeypatch: Any
) -> None:
    outer = tmp_path / "outer"
    outer.mkdir()
    _git(outer, "init", "-b", "main")
    (outer / "keep.txt").write_text("keep\n", encoding="utf-8")
    _git(outer, "add", "-A")
    _git(outer, "commit", "-m", "outer", identity=True)
    root = _write_plugin(outer / "nested")
    outer_head = _git(outer, "rev-parse", "HEAD")
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", str(root))
    payload = _assert_failure(result, "E_CONFLICT", 5)
    assert "work tree" in payload["error"]["message"]
    assert fake.requests == []
    assert not (root / ".git").exists()
    assert _git(outer, "rev-parse", "HEAD") == outer_head
    assert _git(outer, "status", "--porcelain") == "?? nested/"


def test_plugin_push_validation_failure_makes_no_git_or_remote_changes(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _write_plugin(tmp_path / "plugin")
    manifest = json.loads((root / "plugin.json").read_text(encoding="utf-8"))
    manifest["repo"] = "Other/NotAPlugin"
    (root / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    monkeypatch.setattr(push_module, "_git_available", lambda: False)
    monkeypatch.chdir(tmp_path)
    validate_result = runner.invoke(
        app, ["--json", "plugin", "validate", "plugin"], env=env_for_cli()
    )
    assert validate_result.exit_code == 2
    fake = _FakeGitHub(repos={})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    assert result.exit_code == validate_result.exit_code
    push_error = _payload(result)["error"]
    validate_error = _payload(validate_result)["error"]
    assert push_error["code"] == validate_error["code"]
    assert push_error["message"] == validate_error["message"]
    assert fake.requests == []
    assert not (root / ".git").exists()


def test_plugin_push_rejects_private_remote_before_local_mutations(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root, _, _ = _existing_project(tmp_path, monkeypatch)
    head = _git(root, "rev-parse", "HEAD")
    (root / "README.md").write_text("# Hello\n", encoding="utf-8")
    fake = _FakeGitHub(repos={REPO: {"private": True, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    payload = _assert_failure(result, "E_VALIDATION", 2)
    assert "public" in payload["error"]["message"]
    assert _git(root, "rev-parse", "HEAD") == head
    assert (
        subprocess.run(
            ["git", "-C", str(root), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            check=False,
        ).returncode
        != 0
    )
    assert [request[0] for request in fake.requests] == ["GET"]


def test_plugin_push_reports_missing_git_as_config_error(tmp_path: Path, monkeypatch: Any) -> None:
    root = _write_plugin(tmp_path / "plugin")
    monkeypatch.setattr(push_module, "_git_available", lambda: False)
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    _assert_failure(result, "E_CONFIG", 2)
    assert fake.requests == []
    assert not (root / ".git").exists()


def test_plugin_push_reports_missing_commit_identity_as_config_error(
    tmp_path: Path, monkeypatch: Any
) -> None:
    remote_root = tmp_path / "remotes"
    root = _write_plugin(tmp_path / "plugin")
    _git(root, "init", "-b", "main")
    _configure_git(tmp_path, monkeypatch, remote_root, identity=False)
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    payload = _assert_failure(result, "E_CONFIG", 2)
    assert "identity" in payload["error"]["message"]
    assert not _head_exists(root)
    assert [request[0] for request in fake.requests] == ["GET"]


def test_plugin_push_no_commit_needed_does_not_require_identity(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _existing_project(tmp_path, monkeypatch, identity=False)
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    assert result.exit_code == 0, result.output
    data = _payload(result)["data"]
    assert data["committed"] is False
    assert data["pushed"] is False


def test_plugin_push_no_staged_changes_skips_commit_and_pushes_existing_head(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root, bare, _ = _existing_project(tmp_path, monkeypatch, seed_remote=False)
    head = _git(root, "rev-parse", "HEAD")
    count = _git(root, "rev-list", "--count", "HEAD")
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    assert result.exit_code == 0, result.output
    data = _payload(result)["data"]
    assert data["committed"] is False
    assert data["pushed"] is True
    assert data["commit"] == head
    assert _git(root, "rev-list", "--count", "HEAD") == count
    assert _git(root, "ls-remote", str(bare), "refs/heads/main").split()[0] == head


def test_plugin_push_already_up_to_date_is_noop_without_push(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root, _, _ = _existing_project(tmp_path, monkeypatch)
    head = _git(root, "rev-parse", "HEAD")
    calls: list[tuple[str, ...]] = []
    real = push_module._run_git

    def spy(*args: str) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        return real(*args)

    monkeypatch.setattr(push_module, "_run_git", spy)
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    assert result.exit_code == 0, result.output
    assert _payload(result)["data"] == {
        "repo": REPO,
        "url": f"https://github.com/{REPO}",
        "branch": "main",
        "commit": head,
        "created_remote": False,
        "committed": False,
        "pushed": False,
    }
    assert not any("push" in args for args in calls)
    assert any("ls-remote" in args for args in calls)
    assert [request[0] for request in fake.requests] == ["GET"]


def test_plugin_push_fails_with_conflict_when_nothing_to_publish(
    tmp_path: Path, monkeypatch: Any
) -> None:
    remote_root = tmp_path / "remotes"
    root = _write_plugin(tmp_path / "plugin")
    (root / ".gitignore").write_text("*\n", encoding="utf-8")
    _git(root, "init", "-b", "main")
    _configure_git(tmp_path, monkeypatch, remote_root)
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    payload = _assert_failure(result, "E_CONFLICT", 5)
    assert "commit" in payload["error"]["message"]
    assert not _head_exists(root)


def test_plugin_push_diverged_history_conflicts_without_rewriting(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root, bare, _ = _existing_project(tmp_path, monkeypatch)
    other = tmp_path / "other"
    subprocess.run(["git", "clone", str(bare), str(other)], check=True, capture_output=True)
    (other / "remote.txt").write_text("remote\n", encoding="utf-8")
    _git(other, "add", "-A")
    _git(other, "commit", "-m", "remote diverged", identity=True)
    _git(other, "push", "origin", "HEAD:main")
    remote_head = _git(bare, "rev-parse", "refs/heads/main")
    (root / "README.md").write_text("# Hello\n", encoding="utf-8")
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    payload = _assert_failure(result, "E_CONFLICT", 5)
    assert "diverge" in payload["error"]["message"] or "history" in payload["error"]["message"]
    local_head = _git(root, "rev-parse", "HEAD")
    assert local_head != remote_head
    assert _git(root, "log", "-1", "--format=%s") == f"Update plugin {PLUGIN_ID}"
    assert _git(bare, "rev-parse", "refs/heads/main") == remote_head
    assert _git(root, "rev-list", "--count", "HEAD") == "2"
    assert (root / ".git" / "MERGE_HEAD").exists() is False
    assert (root / ".git" / "rebase-merge").exists() is False


def test_plugin_push_failed_push_leaves_commits_and_new_remote_then_rerun_succeeds(
    tmp_path: Path, monkeypatch: Any
) -> None:
    remote_root = tmp_path / "remotes"
    root = _write_plugin(tmp_path / "plugin")
    _configure_git(tmp_path, monkeypatch, remote_root)
    fake = _FakeGitHub(repos={}, remote_root=remote_root)
    real = push_module._run_git
    fail_push = {"armed": True}

    def flaky(*args: str) -> subprocess.CompletedProcess[str]:
        if fail_push["armed"] and "push" in args:
            fail_push["armed"] = False
            return subprocess.CompletedProcess(
                args,
                128,
                "",
                "fatal: unable to access 'https://github.com/ComEx-dev/CW.Plugin.HelloWorld.git': "
                "Could not resolve host: github.com",
            )
        return real(*args)

    monkeypatch.setattr(push_module, "_run_git", flaky)
    with _fake_github(fake, monkeypatch):
        first = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
        _assert_failure(first, "E_NETWORK", 7)
        head = _git(root, "rev-parse", "HEAD")
        assert _git(root, "log", "-1", "--format=%s") == f"Initial plugin {PLUGIN_ID}"
        bare = remote_root / OWNER / f"{REPO_NAME}.git"
        assert bare.exists()
        assert _git(root, "ls-remote", str(bare), "refs/heads/main") == ""
        assert fake.repos[REPO.casefold()]["private"] is False
        second = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    assert second.exit_code == 0, second.output
    data = _payload(second)["data"]
    assert data["created_remote"] is False
    assert data["committed"] is False
    assert data["pushed"] is True
    assert data["commit"] == head
    assert _git(root, "ls-remote", str(bare), "refs/heads/main").split()[0] == head
    assert fake.repos[REPO.casefold()]["private"] is False
    assert fake.repos[REPO.casefold()]["default_branch"] == "main"
    assert not any(request[0] == "DELETE" for request in fake.requests)
    assert not any(
        isinstance(request[2], dict) and request[2].get("private") is True
        for request in fake.requests
    )


def test_plugin_push_creation_race_is_conflict(tmp_path: Path, monkeypatch: Any) -> None:
    remote_root = tmp_path / "remotes"
    root = _write_plugin(tmp_path / "plugin")
    _configure_git(tmp_path, monkeypatch, remote_root)
    fake = _FakeGitHub(repos={}, create_status=422)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    _assert_failure(result, "E_CONFLICT", 5)
    assert _head_exists(root)


@pytest.mark.parametrize(
    ("status", "rate_limited", "code", "exit_code"),
    [
        (401, False, "E_AUTH", 6),
        (403, False, "E_AUTH", 6),
        (403, True, "E_NETWORK", 7),
        (429, False, "E_NETWORK", 7),
        (500, False, "E_NETWORK", 7),
    ],
)
def test_plugin_push_classifies_github_api_failures(
    tmp_path: Path,
    monkeypatch: Any,
    status: int,
    rate_limited: bool,
    code: str,
    exit_code: int,
) -> None:
    root = _write_plugin(tmp_path / "plugin")
    _configure_git(tmp_path, monkeypatch, tmp_path / "remotes")
    fake = _FakeGitHub(
        repos={REPO: {"private": False, "default_branch": "main"}},
        repo_status=status,
        rate_limited=rate_limited,
    )
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    _assert_failure(result, code, exit_code)
    assert not _head_exists(root)
    assert [request[0] for request in fake.requests] == ["GET"]


def test_plugin_push_maps_unreachable_github_to_network_error(
    tmp_path: Path, monkeypatch: Any
) -> None:
    root = _write_plugin(tmp_path / "plugin")
    _configure_git(tmp_path, monkeypatch, tmp_path / "remotes")
    monkeypatch.setattr(push_module, "GITHUB_API_URL", f"http://127.0.0.1:{free_port()}")
    result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    _assert_failure(result, "E_NETWORK", 7)
    assert not _head_exists(root)


def test_plugin_push_maps_git_auth_failure_without_leaking_credentials(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _existing_project(tmp_path, monkeypatch, seed_remote=False)
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    real = push_module._run_git

    def failing(*args: str) -> subprocess.CompletedProcess[str]:
        if "push" in args:
            return subprocess.CompletedProcess(
                args,
                128,
                "",
                "fatal: Authentication failed for "
                "'https://user:secret-token@github.com/ComEx-dev/CW.Plugin.HelloWorld.git'",
            )
        return real(*args)

    monkeypatch.setattr(push_module, "_run_git", failing)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    payload = _assert_failure(result, "E_AUTH", 6)
    assert "secret-token" not in result.output
    assert "user:" not in payload["error"]["message"]
    assert "https://" not in payload["error"]["message"]


def test_plugin_push_maps_git_network_failure_to_network_error(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _existing_project(tmp_path, monkeypatch, seed_remote=False)
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    real = push_module._run_git
    stderr = (
        "fatal: unable to access 'https://github.com/ComEx-dev/CW.Plugin.HelloWorld.git': "
        "Could not resolve host: github.com"
    )

    def failing(*args: str) -> subprocess.CompletedProcess[str]:
        if "push" in args:
            return subprocess.CompletedProcess(args, 128, "", stderr)
        return real(*args)

    monkeypatch.setattr(push_module, "_run_git", failing)
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    payload = _assert_failure(result, "E_NETWORK", 7)
    assert stderr not in payload["error"]["message"]


def test_plugin_push_rejects_unknown_flags(tmp_path: Path, monkeypatch: Any) -> None:
    _write_plugin(tmp_path / "plugin")
    result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin", "--force")
    _assert_failure(result, "E_VALIDATION", 2)


def test_plugin_push_sends_github_token_without_leaking_it(
    tmp_path: Path, monkeypatch: Any
) -> None:
    _existing_project(tmp_path, monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_token_value")
    fake = _FakeGitHub(repos={REPO: {"private": False, "default_branch": "main"}})
    with _fake_github(fake, monkeypatch):
        result = _invoke(tmp_path, monkeypatch, "plugin", "push", "plugin")
    assert result.exit_code == 0, result.output
    assert "ghp_secret_token_value" not in result.output
    assert fake.auth_headers == ["Bearer ghp_secret_token_value"]
