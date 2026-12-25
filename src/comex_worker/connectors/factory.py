from __future__ import annotations

from typing import Any

from comex_worker.connectors.base import SqlConnector
from comex_worker.connectors.mssql.connector import MSSQLConnector
from comex_worker.connectors.synthetic import SyntheticConnector
from comex_worker.core.config import ResourceConfig
from comex_worker.core.errors import ConfigError
from comex_worker.security.secrets import SecretResolver


def create_connector(
    resource_id: str,
    resource: ResourceConfig,
    secrets: SecretResolver,
    *,
    connect_factory: Any = None,
) -> SqlConnector:
    if resource.type == "mssql":
        return MSSQLConnector(resource_id, resource, secrets, connect_factory=connect_factory)
    if resource.type == "synthetic":
        assert resource.synthetic is not None
        return SyntheticConnector(resource_id, resource.synthetic)
    raise ConfigError(f"Unsupported resource connector type for {resource_id!r}")
