from __future__ import annotations

import os
import re
import secrets as random_secrets
import shutil
import time
from pathlib import Path
from typing import Any

from comex_worker.core.config import AppConfig, StorageDestinationConfig
from comex_worker.core.errors import ConfigError, StorageError
from comex_worker.security.secrets import SecretResolver

_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,511}$")
_SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{1,127}$")

CONTENT_TYPES = {
    "jsonl": "application/x-ndjson",
    "csv": "text/csv",
    "parquet": "application/vnd.apache.parquet",
}


def _extension(format_name: str, compression: str) -> str:
    if format_name in ("jsonl", "csv") and compression == "gzip":
        return f"{format_name}.gz"
    return format_name


class StorageManager:
    """Stages artifacts locally, then atomically commits to an approved destination.

    Local staging lives in the destination root so ``os.replace`` is atomic.
    S3 staging lives under the host state temp directory and is deleted after upload.
    """

    def __init__(self, config: AppConfig, secrets: SecretResolver | None = None) -> None:
        self._config = config
        self._secrets = secrets or SecretResolver()
        self._temp_root = config.host.state_dir / "tmp" / "artifacts"
        self._s3_clients: dict[str, Any] = {}

    def destination(self, destination_id: str) -> StorageDestinationConfig:
        return self._config.destination(destination_id)

    def is_local(self, destination_id: str) -> bool:
        return self.destination(destination_id).type == "local"

    def object_key(
        self,
        destination_id: str,
        scope: str,
        artifact_id: str,
        format_name: str,
        compression: str,
    ) -> str:
        destination = self.destination(destination_id)
        safe_scope = scope if _SAFE_ID_RE.fullmatch(scope) else "data"
        if not _SAFE_ID_RE.fullmatch(artifact_id):
            raise StorageError("Artifact identifier is invalid")
        logical = f"{safe_scope}/{artifact_id}.{_extension(format_name, compression)}"
        return f"{destination.prefix}{logical}" if destination.type == "s3" else logical

    def artifact_ref(self, destination_id: str, object_key: str) -> str:
        self._validate_key(object_key)
        return f"comex-artifact://{destination_id}/{object_key}"

    @staticmethod
    def _validate_key(object_key: str) -> None:
        if (
            not _SAFE_KEY_RE.fullmatch(object_key)
            or ".." in object_key
            or object_key.startswith("/")
            or "//" in object_key
        ):
            raise StorageError("Artifact object key is invalid")

    def staging_path(
        self,
        destination_id: str,
        artifact_id: str,
        format_name: str,
        compression: str,
    ) -> Path:
        destination = self.destination(destination_id)
        suffix = _extension(format_name, compression)
        token = random_secrets.token_hex(6)
        if destination.type == "local":
            assert destination.root is not None
            staging_dir = destination.root / ".staging"
            staging_dir.mkdir(parents=True, exist_ok=True, mode=0o750)
            return staging_dir / f"{artifact_id}-{token}.{suffix}.part"
        self._temp_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        return self._temp_root / f"{artifact_id}-{token}.{suffix}.part"

    def _check_disk(self, path: Path, required_bytes: int) -> None:
        limit = self._config.limits.min_free_disk_bytes
        probe = path.parent if path.parent.exists() else self._config.host.state_dir
        probe.mkdir(parents=True, exist_ok=True)
        try:
            free = shutil.disk_usage(probe).free
        except OSError as exc:
            raise StorageError("Cannot inspect temporary disk capacity") from exc
        if free - required_bytes < limit:
            raise StorageError("Insufficient free disk space for artifact staging")

    def prepare_staging(
        self,
        destination_id: str,
        artifact_id: str,
        format_name: str,
        compression: str,
        *,
        expected_bytes: int = 0,
    ) -> Path:
        path = self.staging_path(destination_id, artifact_id, format_name, compression)
        self._check_disk(path, expected_bytes)
        return path

    def _local_target(self, destination: StorageDestinationConfig, key: str) -> Path:
        assert destination.root is not None
        self._validate_key(key)
        root = destination.root.resolve()
        target = (root / key).resolve()
        if not target.is_relative_to(root) or target == root:
            raise StorageError("Artifact path escapes the configured storage root")
        return target

    def commit(
        self,
        staging_path: Path,
        destination_id: str,
        object_key: str,
        *,
        format_name: str,
        sha256: str | None = None,
    ) -> None:
        destination = self.destination(destination_id)
        self._validate_key(object_key)
        if not staging_path.is_file():
            raise StorageError("Artifact staging file is missing")
        content_type = CONTENT_TYPES.get(format_name, "application/octet-stream")
        if destination.type == "local":
            assert destination.root is not None
            target = self._local_target(destination, object_key)
            try:
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o750)
                with staging_path.open("r+b") as handle:
                    os.fsync(handle.fileno())
                if os.name != "nt":
                    os.chmod(staging_path, 0o640)
                os.replace(staging_path, target)
                if os.name != "nt":
                    try:
                        dir_fd = os.open(target.parent, os.O_RDONLY)
                        try:
                            os.fsync(dir_fd)
                        finally:
                            os.close(dir_fd)
                    except OSError:
                        pass
            except OSError as exc:
                raise StorageError("Failed to finalize local artifact") from exc
            return
        bucket = destination.bucket
        assert bucket is not None
        metadata = {"comex-worker": "artifact"}
        if sha256:
            metadata["sha256"] = sha256
        extra_args: dict[str, Any] = {"ContentType": content_type, "Metadata": metadata}
        if format_name in ("jsonl", "csv") and staging_path.name.endswith(".gz.part"):
            extra_args["ContentEncoding"] = "gzip"
        try:
            client = self._s3_client(destination)
            client.upload_file(str(staging_path), bucket, object_key, ExtraArgs=extra_args)
        except ConfigError:
            raise
        except Exception as exc:
            raise StorageError("Failed to upload artifact to remote storage") from exc
        finally:
            try:
                staging_path.unlink(missing_ok=True)
            except OSError:
                pass

    def _s3_client(self, destination: StorageDestinationConfig) -> Any:
        cached = self._s3_clients.get(destination.id)
        if cached is not None:
            return cached
        try:
            import boto3
            from botocore.config import Config as BotoConfig
        except ImportError as exc:
            raise StorageError("S3 storage support requires boto3") from exc
        access_key = self._secrets.resolve(
            destination.access_key_ref, label="storage access_key_ref"
        )
        secret_key = self._secrets.resolve(
            destination.secret_key_ref, label="storage secret_key_ref"
        )
        session_token = self._secrets.resolve_optional(
            destination.session_token_ref, label="storage session_token_ref"
        )
        boto_config = BotoConfig(
            retries={"max_attempts": 3, "mode": "standard"},
            s3={"addressing_style": destination.addressing_style},
            connect_timeout=self._config.conductor.connect_timeout_seconds,
            read_timeout=max(30, self._config.conductor.read_timeout_seconds),
        )
        kwargs: dict[str, Any] = {
            "aws_access_key_id": access_key,
            "aws_secret_access_key": secret_key,
            "region_name": destination.region,
            "config": boto_config,
        }
        if session_token:
            kwargs["aws_session_token"] = session_token
        if destination.endpoint_url:
            kwargs["endpoint_url"] = destination.endpoint_url
        client = boto3.client("s3", **kwargs)
        self._s3_clients[destination.id] = client
        return client

    def local_path_for_read(self, destination_id: str, object_key: str) -> Path:
        destination = self.destination(destination_id)
        if destination.type != "local":
            raise StorageError("Only artifacts in local storage can be read by transform/export")
        target = self._local_target(destination, object_key)
        if not target.is_file():
            raise StorageError("Artifact is missing from local storage")
        return target

    def read_path(self, destination_id: str, object_key: str) -> Path:
        return self.local_path_for_read(destination_id, object_key)

    def delete(self, destination_id: str, object_key: str) -> None:
        destination = self.destination(destination_id)
        self._validate_key(object_key)
        if destination.type == "local":
            target = self._local_target(destination, object_key)
            try:
                target.unlink(missing_ok=True)
            except OSError as exc:
                raise StorageError("Failed to delete local artifact") from exc
            return
        bucket = destination.bucket
        assert bucket is not None
        try:
            self._s3_client(destination).delete_object(Bucket=bucket, Key=object_key)
        except ConfigError:
            raise
        except Exception as exc:
            raise StorageError("Failed to delete remote artifact") from exc

    def abort_staging(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    def cleanup_stale_staging(self, older_than_seconds: float = 3600) -> int:
        removed = 0
        cutoff = time.time() - older_than_seconds
        directories: list[Path] = [self._temp_root]
        for destination in self._config.storage.destinations:
            if destination.type == "local" and destination.root is not None:
                directories.append(destination.root / ".staging")
        for directory in directories:
            if not directory.is_dir():
                continue
            for entry in directory.iterdir():
                if not entry.is_file() or not entry.name.endswith(".part"):
                    continue
                try:
                    if entry.stat().st_mtime < cutoff:
                        entry.unlink(missing_ok=True)
                        removed += 1
                except OSError:
                    continue
        return removed

    def check_destination(self, destination_id: str) -> str:
        """Operational connectivity check for doctor; never returns credentials."""
        destination = self.destination(destination_id)
        if destination.type == "local":
            assert destination.root is not None
            try:
                destination.root.mkdir(parents=True, exist_ok=True, mode=0o750)
                staging = destination.root / ".staging"
                staging.mkdir(parents=True, exist_ok=True, mode=0o750)
                if not os.access(staging, os.W_OK | os.X_OK):
                    raise StorageError("Local artifact directory is not writable")
                free = shutil.disk_usage(destination.root).free
                if free < self._config.limits.min_free_disk_bytes:
                    raise StorageError("Local artifact storage has insufficient free disk space")
            except OSError as exc:
                raise StorageError("Local artifact storage is unavailable") from exc
            return f"local root writable; free_bytes={free}"
        bucket = destination.bucket
        assert bucket is not None
        try:
            self._s3_client(destination).head_bucket(Bucket=bucket)
        except ConfigError:
            raise
        except Exception as exc:
            raise StorageError("Remote object storage is not reachable or not authorized") from exc
        return f"s3 bucket reachable: {bucket}"
