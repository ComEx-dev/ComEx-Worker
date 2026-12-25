from __future__ import annotations

from datetime import UTC, date, datetime, time
from decimal import Decimal
from pathlib import Path

import pyarrow.parquet as pq
import pytest

from comex_worker.core.errors import DataProcessingError, ResourceLimitError
from comex_worker.processing.artifacts import (
    ArtifactWriter,
    coerce_value,
    iter_artifact_batches,
    json_safe,
)
from comex_worker.processing.models import (
    ArtifactManifest,
    ArtifactSchema,
    ColumnMeta,
    normalize_columns,
    validate_compression,
)


def _columns() -> list[ColumnMeta]:
    return [
        ColumnMeta(name="id", type="int64"),
        ColumnMeta(name="amount", type="decimal", precision=18, scale=4),
        ColumnMeta(name="name", type="string"),
        ColumnMeta(name="ts", type="timestamp"),
        ColumnMeta(name="d", type="date"),
        ColumnMeta(name="t", type="time"),
        ColumnMeta(name="b", type="bool"),
        ColumnMeta(name="raw", type="binary"),
        ColumnMeta(name="f", type="float64"),
    ]


def _rows() -> list[tuple[object, ...]]:
    return [
        (
            1,
            Decimal("12345678901234.5678"),
            "Hoa",
            datetime(2026, 1, 2, 3, 4, 5),
            date(2026, 1, 2),
            time(3, 4, 5),
            True,
            b"\x00\x01\xff",
            1.5,
        ),
        (
            2,
            None,
            "",
            None,
            None,
            None,
            False,
            b"",
            None,
        ),
        (
            3,
            Decimal("0.0000"),
            'null\tcomma,"quote"',
            datetime(2026, 12, 31, 23, 59, 59),
            date(1970, 1, 1),
            time(23, 59, 59),
            True,
            b"binary-data",
            -0.25,
        ),
    ]


def _manifest(fmt: str, comp: str, columns: list[ColumnMeta]) -> ArtifactManifest:
    return ArtifactManifest.model_validate(
        {
            "artifact_id": "art_test",
            "artifact_ref": "comex-artifact://dest/scope/art_test",
            "destination_id": "dest",
            "format": fmt,
            "compression": comp,
            "row_count": 3,
            "size_bytes": 10,
            "sha256": "a" * 64,
            "schema": {"columns": [column.model_dump() for column in columns]},
            "extracted_at": datetime(2026, 1, 1, tzinfo=UTC),
            "processing_duration_ms": 1.0,
            "expires_at": datetime(2026, 1, 2, tzinfo=UTC),
        }
    )


@pytest.mark.parametrize(
    ("fmt", "compression"),
    [
        ("jsonl", "gzip"),
        ("jsonl", "none"),
        ("csv", "gzip"),
        ("parquet", "zstd"),
        ("parquet", "snappy"),
    ],
)
def test_artifact_roundtrip_preserves_types(tmp_path: Path, fmt: str, compression: str) -> None:
    path = tmp_path / f"artifact.{fmt}"
    columns = _columns()
    writer = ArtifactWriter(path, fmt, compression, columns, max_rows=10, max_bytes=1_000_000)
    writer.write_rows(_rows()[:2])
    writer.write_rows(_rows()[2:])
    stats = writer.close()
    assert stats.row_count == 3
    assert stats.size_bytes == path.stat().st_size
    assert len(stats.sha256) == 64
    manifest = _manifest(fmt, compression, columns)
    rows = [row for batch in iter_artifact_batches(path, manifest, batch_size=2) for row in batch]
    assert len(rows) == 3
    assert rows[0][0] == 1
    assert rows[0][1] == Decimal("12345678901234.5678")
    assert rows[0][3] == datetime(2026, 1, 2, 3, 4, 5)
    assert rows[0][7] == b"\x00\x01\xff"
    assert rows[1][1] is None
    assert rows[1][2] == ""
    assert rows[1][7] == (None if fmt == "csv" else b"")
    assert rows[2][2] == 'null\tcomma,"quote"'
    if fmt == "parquet":
        table = pq.read_table(path)
        assert table.column("amount").to_pylist()[0] == Decimal("12345678901234.5678")
        assert str(table.schema.field("amount").type) == "decimal128(18, 4)"


@pytest.mark.parametrize(
    ("fmt", "compression"), [("jsonl", "none"), ("csv", "none"), ("parquet", "none")]
)
def test_empty_artifact_preserves_schema(tmp_path: Path, fmt: str, compression: str) -> None:
    path = tmp_path / f"empty.{fmt}"
    columns = _columns()
    writer = ArtifactWriter(path, fmt, compression, columns, max_rows=10, max_bytes=1_000_000)
    writer.write_rows([])
    stats = writer.close()
    assert stats.row_count == 0
    manifest = _manifest(fmt, compression, columns)
    rows = [row for batch in iter_artifact_batches(path, manifest) for row in batch]
    assert rows == []
    if fmt == "parquet":
        assert pq.read_schema(path).names == [column.name for column in columns]


def test_row_limit_fails_and_aborts(tmp_path: Path) -> None:
    path = tmp_path / "limited.jsonl"
    writer = ArtifactWriter(path, "jsonl", "none", _columns(), max_rows=2, max_bytes=1_000_000)
    with pytest.raises(ResourceLimitError):
        writer.write_rows(_rows())
    writer.abort()
    assert not path.exists()


def test_byte_limit_fails_and_aborts(tmp_path: Path) -> None:
    path = tmp_path / "small.jsonl"
    writer = ArtifactWriter(path, "jsonl", "none", _columns(), max_rows=100, max_bytes=1024)
    with pytest.raises(ResourceLimitError):
        writer.write_rows(_rows() * 10)
    writer.abort()
    assert not path.exists()


def test_parquet_byte_limit_checked_after_close(tmp_path: Path) -> None:
    path = tmp_path / "small.parquet"
    writer = ArtifactWriter(path, "parquet", "none", _columns(), max_rows=100, max_bytes=1024)
    with pytest.raises(ResourceLimitError):
        writer.write_rows(_rows())
        writer.close()
    writer.abort()
    assert not path.exists()


def test_decimal_precision_and_unsupported_compression() -> None:
    column = ColumnMeta(name="amount", type="decimal", precision=30, scale=10)
    assert coerce_value(column, "12345678901234567890.1234567890") == Decimal(
        "12345678901234567890.1234567890"
    )
    with pytest.raises(ValueError):
        validate_compression("jsonl", "zstd")
    with pytest.raises(ValueError):
        validate_compression("parquet", "bogus")
    with pytest.raises(ValueError):
        ColumnMeta(name="x", type="decimal")


def test_normalize_columns_deduplicates_and_cleans_names() -> None:
    columns = normalize_columns(
        [
            ColumnMeta(name="id", type="int64"),
            ColumnMeta(name="id", type="int64"),
            ColumnMeta(name="id_2", type="string"),
        ]
    )
    assert [column.name for column in columns] == ["id", "id_2", "id_2_2"]
    assert (
        ArtifactSchema(columns=columns).fingerprint()
        == ArtifactSchema(columns=columns).fingerprint()
    )


def test_json_safe_conversions_are_lossless_as_strings() -> None:
    assert json_safe(Decimal("1.20")) == "1.20"
    assert json_safe(datetime(2026, 1, 1, tzinfo=UTC)).startswith("2026-01-01T00:00:00")
    assert json_safe(b"\x00") == "AA=="
    assert json_safe(float("nan")) == "nan"


def test_reader_rejects_corrupt_or_mismatched_artifact(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_text('{"id": 1}\nnot-json\n', encoding="utf-8")
    manifest = _manifest("jsonl", "none", [ColumnMeta(name="id", type="int64")])
    with pytest.raises(DataProcessingError):
        list(iter_artifact_batches(path, manifest))
    path.write_text('{"other": 1}\n', encoding="utf-8")
    with pytest.raises(DataProcessingError):
        list(iter_artifact_batches(path, manifest))
    from comex_worker.core.errors import StorageError

    with pytest.raises(StorageError):
        list(iter_artifact_batches(tmp_path / "missing.jsonl", manifest))
