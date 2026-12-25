from __future__ import annotations

import base64
import csv
import gzip
import hashlib
import io
import json
import math
import os
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, BinaryIO
from uuid import UUID

import pyarrow as pa
import pyarrow.parquet as pq

from comex_worker.core.errors import DataProcessingError, ResourceLimitError, StorageError
from comex_worker.processing.models import (
    ArtifactManifest,
    ColumnMeta,
    validate_compression,
)


@dataclass(slots=True)
class ArtifactFileStats:
    row_count: int
    size_bytes: int
    sha256: str


def json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    if isinstance(value, UUID):
        return str(value)
    return str(value)


def csv_safe(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, (bytes, bytearray, memoryview)):
        return base64.b64encode(bytes(value)).decode("ascii")
    return str(value)


def coerce_value(column: ColumnMeta, value: Any) -> Any:
    """Coerce a JSON/CSV scalar back to the recorded schema type."""
    if value is None:
        return None
    try:
        kind = column.type
        if kind == "string":
            return value if isinstance(value, str) else str(value)
        if kind == "int32":
            if isinstance(value, bool):
                raise ValueError("bool for int")
            result = int(value)
            if not -(2**31) <= result < 2**31:
                raise ValueError("int32 overflow")
            return result
        if kind == "int64":
            if isinstance(value, bool):
                raise ValueError("bool for int")
            result = int(value)
            if not -(2**63) <= result < 2**63:
                raise ValueError("int64 overflow")
            return result
        if kind == "float64":
            if isinstance(value, bool):
                raise ValueError("bool for float")
            return float(value)
        if kind == "bool":
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                lowered = value.strip().lower()
                if lowered in ("true", "1"):
                    return True
                if lowered in ("false", "0"):
                    return False
            raise ValueError("invalid bool")
        if kind == "decimal":
            if isinstance(value, Decimal):
                return value
            if isinstance(value, float):
                return Decimal(str(value))
            return Decimal(str(value).strip())
        if kind == "binary":
            if isinstance(value, (bytes, bytearray, memoryview)):
                return bytes(value)
            if isinstance(value, str):
                return base64.b64decode(value.encode("ascii"), validate=True)
            raise ValueError("invalid binary")
        if kind == "date":
            if isinstance(value, datetime):
                return value.date()
            if isinstance(value, date):
                return value
            return date.fromisoformat(str(value).strip())
        if kind == "time":
            if isinstance(value, time):
                return value
            return time.fromisoformat(str(value).strip())
        if kind == "timestamp":
            if isinstance(value, datetime):
                return value
            raw = str(value).strip()
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            parsed = datetime.fromisoformat(raw)
            if parsed.tzinfo is not None:
                parsed = parsed.astimezone(UTC).replace(tzinfo=None)
            return parsed
    except (ValueError, TypeError, InvalidOperation, UnicodeDecodeError) as exc:
        raise DataProcessingError("Artifact value does not match its recorded schema") from exc
    raise DataProcessingError("Unsupported artifact column type")


def _arrow_type(column: ColumnMeta) -> pa.DataType:
    if column.type == "string":
        return pa.string()
    if column.type == "int32":
        return pa.int32()
    if column.type == "int64":
        return pa.int64()
    if column.type == "float64":
        return pa.float64()
    if column.type == "bool":
        return pa.bool_()
    if column.type == "decimal":
        assert column.precision is not None and column.scale is not None
        return pa.decimal128(column.precision, column.scale)
    if column.type == "binary":
        return pa.binary()
    if column.type == "date":
        return pa.date32()
    if column.type == "time":
        return pa.time64("us")
    if column.type == "timestamp":
        return pa.timestamp("us")
    raise DataProcessingError("Unsupported artifact column type")


def _coerce_for_arrow(column: ColumnMeta, values: Sequence[Any]) -> list[Any]:
    result: list[Any] = []
    try:
        for value in values:
            if value is None:
                result.append(None)
                continue
            if column.type == "decimal":
                if isinstance(value, Decimal):
                    result.append(value)
                elif isinstance(value, (float, int, str)):
                    result.append(Decimal(str(value)))
                else:
                    result.append(Decimal(str(value)))
            elif column.type == "binary":
                result.append(bytes(value))
            elif column.type == "timestamp":
                if not isinstance(value, datetime):
                    raise TypeError("timestamp requires datetime")
                result.append(value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value)
            elif column.type == "date":
                if isinstance(value, datetime):
                    result.append(value.date())
                elif isinstance(value, date):
                    result.append(value)
                else:
                    raise TypeError("date requires date/datetime")
            elif column.type == "time":
                if not isinstance(value, time):
                    raise TypeError("time requires time")
                result.append(value)
            elif column.type == "bool":
                if not isinstance(value, bool):
                    raise TypeError("bool requires bool")
                result.append(value)
            elif column.type in ("int32", "int64"):
                if isinstance(value, bool) or not isinstance(value, int):
                    raise TypeError("integer requires int")
                result.append(value)
            elif column.type == "float64":
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise TypeError("float requires number")
                result.append(float(value))
            elif column.type == "string":
                if not isinstance(value, str):
                    raise TypeError("string requires str")
                result.append(value)
        return result
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise DataProcessingError("Row values do not match the result schema") from exc


class _BoundedWriter:
    """Incrementally enforces the artifact byte ceiling for text outputs."""

    def __init__(self, raw: BinaryIO, max_bytes: int) -> None:
        self._raw = raw
        self._max_bytes = max_bytes
        self.total = 0
        self.closed = False

    def write(self, data: bytes | bytearray | memoryview) -> int:
        chunk = bytes(data)
        if self.total + len(chunk) > self._max_bytes:
            raise ResourceLimitError("Extracted artifact exceeded the configured byte limit")
        written = self._raw.write(chunk)
        self.total += written
        return written

    def flush(self) -> None:
        self._raw.flush()

    def tell(self) -> int:
        return self.total

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    def close(self) -> None:
        self.flush()
        self.closed = True


class ArtifactWriter:
    """Streaming artifact writer with row, byte and schema enforcement."""

    def __init__(
        self,
        path: Path,
        format_name: str,
        compression: str,
        columns: list[ColumnMeta],
        *,
        max_rows: int,
        max_bytes: int,
    ) -> None:
        validate_compression(format_name, compression)
        if not columns:
            raise DataProcessingError("Cannot write an artifact without a schema")
        if max_rows < 0 or max_bytes < 1:
            raise ResourceLimitError("Configured artifact limits are invalid")
        self.path = path
        self.format_name = format_name
        self.compression = compression
        self.columns = columns
        self.max_rows = max_rows
        self.max_bytes = max_bytes
        self.row_count = 0
        self._closed = False
        self._raw: BinaryIO | None = None
        self._bounded: _BoundedWriter | None = None
        self._text: io.TextIOWrapper | None = None
        self._csv_writer: Any = None
        self._parquet_writer: pq.ParquetWriter | None = None
        try:
            if format_name == "parquet":
                arrow_schema = pa.schema(
                    [
                        pa.field(column.name, _arrow_type(column), nullable=True)
                        for column in columns
                    ]
                )
                codec = "NONE" if compression == "none" else compression.upper()
                self._parquet_writer = pq.ParquetWriter(
                    str(path), arrow_schema, compression=codec, use_dictionary=True
                )
            else:
                self._raw = path.open("wb")
                self._bounded = _BoundedWriter(self._raw, max_bytes)
                if compression == "gzip":
                    stream: Any = gzip.GzipFile(fileobj=self._bounded, mode="wb", mtime=0)
                else:
                    stream = self._bounded
                self._text = io.TextIOWrapper(stream, encoding="utf-8", newline="\n")
                if format_name == "csv":
                    self._csv_writer = csv.writer(
                        self._text,
                        delimiter=",",
                        quotechar='"',
                        quoting=csv.QUOTE_MINIMAL,
                        lineterminator="\n",
                    )
                    self._csv_writer.writerow([column.name for column in columns])
        except ResourceLimitError:
            self.abort()
            raise
        except OSError as exc:
            self.abort()
            raise StorageError("Failed to open artifact staging file") from exc
        except Exception as exc:
            self.abort()
            if isinstance(exc, DataProcessingError):
                raise
            raise DataProcessingError("Failed to initialize the artifact writer") from exc

    def write_rows(self, rows: Sequence[Sequence[Any]]) -> None:
        if self._closed:
            raise DataProcessingError("Artifact writer is already closed")
        if not rows:
            return
        if self.row_count + len(rows) > self.max_rows:
            raise ResourceLimitError("Extracted rows exceeded the configured row limit")
        for row in rows:
            if len(row) != len(self.columns):
                raise DataProcessingError("Row width does not match the result schema")
        try:
            if self.format_name == "parquet":
                assert self._parquet_writer is not None
                arrays = [
                    pa.array(
                        _coerce_for_arrow(column, [row[index] for row in rows]),
                        type=_arrow_type(column),
                    )
                    for index, column in enumerate(self.columns)
                ]
                table = pa.Table.from_arrays(arrays, schema=self._parquet_writer.schema)
                self._parquet_writer.write_table(table)
                if self.path.stat().st_size > self.max_bytes:
                    raise ResourceLimitError(
                        "Extracted artifact exceeded the configured byte limit"
                    )
            elif self.format_name == "jsonl":
                assert self._text is not None
                for row in rows:
                    payload = {
                        column.name: json_safe(row[index])
                        for index, column in enumerate(self.columns)
                    }
                    self._text.write(
                        json.dumps(
                            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False
                        )
                        + "\n"
                    )
            elif self.format_name == "csv":
                assert self._csv_writer is not None
                for row in rows:
                    self._csv_writer.writerow(
                        [csv_safe(row[index]) for index in range(len(self.columns))]
                    )
            if self.format_name in ("jsonl", "csv") and self._text is not None:
                # Flush per batch so the incremental byte ceiling can fail closed.
                self._text.flush()
            self.row_count += len(rows)
        except ResourceLimitError:
            raise
        except DataProcessingError:
            raise
        except OSError as exc:
            if getattr(exc, "errno", None) in {28, 122}:
                raise ResourceLimitError(
                    "Temporary disk space exhausted while writing artifact"
                ) from exc
            raise StorageError("Failed to write artifact") from exc
        except (TypeError, ValueError, ArithmeticError, IsADirectoryError) as exc:
            raise DataProcessingError("Failed to serialize result batch") from exc

    def close(self) -> ArtifactFileStats:
        if self._closed:
            raise DataProcessingError("Artifact writer is already closed")
        self._closed = True
        try:
            if self.format_name == "parquet":
                if self._parquet_writer is not None:
                    self._parquet_writer.close()
                    self._parquet_writer = None
            else:
                if self._text is not None:
                    self._text.close()
                    self._text = None
                if self._raw is not None:
                    self._raw.close()
                    self._raw = None
            size = self.path.stat().st_size
            if size > self.max_bytes:
                raise ResourceLimitError("Extracted artifact exceeded the configured byte limit")
            digest = _sha256_file(self.path)
            return ArtifactFileStats(row_count=self.row_count, size_bytes=size, sha256=digest)
        except ResourceLimitError:
            raise
        except OSError as exc:
            raise StorageError("Failed to finalize artifact staging file") from exc
        except Exception as exc:
            if isinstance(exc, (DataProcessingError, StorageError)):
                raise
            raise DataProcessingError("Failed to close the artifact writer") from exc
        finally:
            self._parquet_writer = None

    def abort(self) -> None:
        self._closed = True
        for closer in (self._parquet_writer, self._text, self._raw):
            if closer is not None:
                try:
                    closer.close()
                except Exception:
                    pass
        self._parquet_writer = None
        self._text = None
        self._raw = None
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            pass


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise StorageError("Failed to checksum artifact") from exc
    return digest.hexdigest()


def _open_text_reader(path: Path, compression: str) -> io.TextIOWrapper:
    try:
        if compression == "gzip":
            return gzip.open(path, "rt", encoding="utf-8", newline="")
        if compression == "none":
            return path.open("rt", encoding="utf-8", newline="")
    except OSError as exc:
        raise StorageError("Artifact file is unavailable") from exc
    raise DataProcessingError("Unsupported compression for text artifact")


def iter_artifact_batches(
    path: Path, manifest: ArtifactManifest, batch_size: int = 5000
) -> Iterator[list[tuple[Any, ...]]]:
    """Stream typed rows from a local artifact according to its manifest."""
    if batch_size < 1:
        raise DataProcessingError("batch_size must be positive")
    columns = manifest.schema_metadata.columns
    try:
        if manifest.format == "parquet":
            parquet_file = pq.ParquetFile(path)
            names = [column.name for column in columns]
            for batch in parquet_file.iter_batches(batch_size=batch_size):
                if batch.schema.names != names:
                    raise DataProcessingError("Artifact schema does not match its manifest")
                data = batch.to_pydict()
                length = batch.num_rows
                yield [tuple(data[column.name][row] for column in columns) for row in range(length)]
        elif manifest.format == "csv":
            text = _open_text_reader(path, manifest.compression)
            try:
                reader = csv.reader(text)
                header = next(reader, None)
                if header is None:
                    return
                if header != [column.name for column in columns]:
                    raise DataProcessingError("Artifact schema does not match its manifest")
                csv_batch: list[tuple[Any, ...]] = []
                for raw_row in reader:
                    if len(raw_row) != len(columns):
                        raise DataProcessingError("CSV artifact row width is invalid")
                    values: list[Any] = []
                    for column, cell in zip(columns, raw_row, strict=True):
                        if cell == "" and column.type != "string":
                            values.append(None)
                        elif column.type == "string":
                            values.append(cell)
                        else:
                            values.append(coerce_value(column, cell))
                    csv_batch.append(tuple(values))
                    if len(csv_batch) >= batch_size:
                        yield csv_batch
                        csv_batch = []
                if csv_batch:
                    yield csv_batch
            finally:
                text.close()
        elif manifest.format == "jsonl":
            text = _open_text_reader(path, manifest.compression)
            try:
                batch = []
                for line in text:
                    if not line.strip():
                        continue
                    try:
                        obj = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise DataProcessingError("JSONL artifact contains invalid JSON") from exc
                    if not isinstance(obj, dict) or set(obj) != {column.name for column in columns}:
                        raise DataProcessingError(
                            "JSONL artifact schema does not match its manifest"
                        )
                    batch.append(
                        tuple(coerce_value(column, obj[column.name]) for column in columns)
                    )
                    if len(batch) >= batch_size:
                        yield batch
                        batch = []
                if batch:
                    yield batch
            finally:
                text.close()
        else:
            raise DataProcessingError("Unsupported artifact format")
    except (DataProcessingError, ResourceLimitError):
        raise
    except FileNotFoundError as exc:
        raise StorageError("Artifact file is missing") from exc
    except (OSError, pa.ArrowInvalid, pa.ArrowTypeError, ValueError, TypeError) as exc:
        raise DataProcessingError("Failed to read artifact") from exc


def sha256_file(path: Path) -> str:
    return _sha256_file(path)


def file_size(path: Path) -> int:
    try:
        return os.stat(path).st_size
    except OSError as exc:
        raise StorageError("Artifact file is unavailable") from exc
