from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from comex_worker.core.config import AppConfig, load_config
from comex_worker.registry.store import Registry
from comex_worker.security.templates import TemplateRegistry, load_templates
from comex_worker.storage.manager import StorageManager
from tests.fakes import FakeConductor
from tests.helpers import free_port, set_worker_password, write_project


@dataclass
class Project:
    root: Path
    config_path: Path
    config: AppConfig
    templates: TemplateRegistry

    @property
    def registry(self) -> Registry:
        return Registry(self.config.host.state_dir / "registry.sqlite3")

    @property
    def storage(self) -> StorageManager:
        return StorageManager(self.config)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    set_worker_password(monkeypatch)
    monkeypatch.setenv("COMEX_SQL_PASSWORD", "sql-secret")


@pytest.fixture
def no_supervisor(monkeypatch: pytest.MonkeyPatch) -> None:
    # CLI fixtures without a supervisor must not probe another instance's control port.
    def unavailable(*args: object, **kwargs: object) -> bool:
        return False

    monkeypatch.setattr("comex_worker.cli.app.supervisor_health", unavailable)
    monkeypatch.setattr("comex_worker.registration.unregister.supervisor_health", unavailable)


@pytest.fixture
def dev_project(tmp_path: Path) -> Project:
    config_path = write_project(tmp_path)
    config = load_config(config_path)
    templates = load_templates(config.host.queries_dir or tmp_path / "queries", config.sql_policies)
    return Project(root=tmp_path, config_path=config_path, config=config, templates=templates)


@pytest.fixture
def fake_conductor() -> Any:
    with FakeConductor() as server:
        yield server


@pytest.fixture
def control_port() -> int:
    return free_port()
