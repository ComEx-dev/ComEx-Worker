from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any

import pytest

from comex_worker.core.errors import StorageError
from comex_worker.storage.manager import StorageManager


def test_local_stage_commit_and_read(dev_project: Any, tmp_path: Path) -> None:
    storage = dev_project.storage
    dest = dev_project.config.storage.destinations[0]
    assert dest.root is not None
    staging = storage.prepare_staging(dest.id, "art_abc123", "parquet", "zstd")
    staging.write_bytes(b"parquet-bytes")
    key = storage.object_key(dest.id, "demo-sales", "art_abc123", "parquet", "zstd")
    storage.commit(staging, dest.id, key, format_name="parquet", sha256="a" * 64)
    assert not staging.exists()
    target = dest.root / key
    assert target.read_bytes() == b"parquet-bytes"
    assert storage.local_path_for_read(dest.id, key) == target
    assert storage.artifact_ref(dest.id, key).startswith("comex-artifact://local-artifacts/")
    assert oct(target.stat().st_mode & 0o777) == "0o640" if os.name != "nt" else True
    storage.delete(dest.id, key)
    assert not target.exists()
    storage.delete(dest.id, key)


def test_path_traversal_rejected(dev_project: Any) -> None:
    storage = dev_project.storage
    dest_id = dev_project.config.storage.destinations[0].id
    for key in ("../escape", "a/../../escape", "/absolute", "a//b", "a/../b", "with space.pq"):
        with pytest.raises(StorageError):
            storage.commit(Path("/nonexistent"), dest_id, key, format_name="parquet")
        with pytest.raises(StorageError):
            storage.local_path_for_read(dest_id, key)


def test_invalid_artifact_id_rejected(dev_project: Any) -> None:
    with pytest.raises(StorageError):
        dev_project.storage.object_key("local-artifacts", "demo-sales", "../bad", "jsonl", "none")


def test_staging_cleanup(dev_project: Any) -> None:
    storage = dev_project.storage
    dest = dev_project.config.storage.destinations[0]
    assert dest.root is not None
    staging = storage.prepare_staging(dest.id, "art_old", "jsonl", "none")
    staging.write_bytes(b"partial")
    old = time.time() - 7200
    os.utime(staging, (old, old))
    removed = storage.cleanup_stale_staging(older_than_seconds=3600)
    assert removed == 1
    assert not staging.exists()


def test_storage_check(dev_project: Any) -> None:
    detail = dev_project.storage.check_destination("local-artifacts")
    assert "local root writable" in detail


def test_s3_commit_uses_client_and_removes_staging(
    dev_project: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = dev_project.config
    raw = config.model_dump(mode="json")
    raw["storage"]["destinations"].append(
        {
            "id": "s3-archive",
            "type": "s3",
            "allow_egress": True,
            "allowed_resources": ["demo-sales"],
            "allowed_formats": ["parquet"],
            "bucket": "example-bucket",
            "prefix": "comex/",
            "region": "ap-southeast-1",
        }
    )
    from comex_worker.core.config import AppConfig

    new_config = AppConfig.model_validate(raw)
    storage = StorageManager(new_config)
    calls: dict[str, Any] = {}

    class FakeS3:
        def upload_file(
            self, filename: str, bucket: str, key: str, ExtraArgs: dict[str, Any]
        ) -> None:
            calls.update(filename=filename, bucket=bucket, key=key, extra=ExtraArgs)

        def delete_object(self, Bucket: str, Key: str) -> None:
            calls.update(delete=(Bucket, Key))

    monkeypatch.setattr(storage, "_s3_client", lambda destination: FakeS3())
    staging = storage.prepare_staging("s3-archive", "art_s3", "parquet", "zstd")
    staging.write_bytes(b"data")
    key = storage.object_key("s3-archive", "demo-sales", "art_s3", "parquet", "zstd")
    assert key == "comex/demo-sales/art_s3.parquet"
    storage.commit(staging, "s3-archive", key, format_name="parquet", sha256="a" * 64)
    assert calls["bucket"] == "example-bucket"
    assert calls["key"] == key
    assert calls["extra"]["ContentType"] == "application/vnd.apache.parquet"
    assert not staging.exists()
    storage.delete("s3-archive", key)
    assert calls["delete"] == ("example-bucket", key)
    with pytest.raises(StorageError, match="Only artifacts in local storage"):
        storage.local_path_for_read("s3-archive", key)
