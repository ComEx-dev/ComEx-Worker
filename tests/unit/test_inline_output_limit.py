from __future__ import annotations

import pytest

from comex_worker.conductor.models import serialized_output_bytes
from comex_worker.core.constants import MAX_INLINE_RESULT_BYTES
from comex_worker.core.errors import ErrorCode, ResourceLimitError
from comex_worker.tasks.executor import ensure_inline_output_limit


def _output_of_size(size: int) -> dict[str, object]:
    empty = {"rows": [[""]]}
    overhead = serialized_output_bytes(empty)
    assert size >= overhead
    return {"rows": [["x" * (size - overhead)]]}


def test_serialized_inline_result_at_or_below_limit_succeeds() -> None:
    at_limit = _output_of_size(MAX_INLINE_RESULT_BYTES)
    assert serialized_output_bytes(at_limit) == MAX_INLINE_RESULT_BYTES
    ensure_inline_output_limit(at_limit)


def test_serialized_inline_result_above_limit_fails_with_artifact_guidance() -> None:
    above = _output_of_size(MAX_INLINE_RESULT_BYTES + 1)
    with pytest.raises(ResourceLimitError) as exc_info:
        ensure_inline_output_limit(above)
    assert exc_info.value.code is ErrorCode.RESOURCE_LIMIT
    assert "comex.sql.extract" in exc_info.value.message
    assert "artifact" in exc_info.value.message


def test_serialized_output_bytes_counts_multibyte_and_escaped_growth() -> None:
    assert serialized_output_bytes({"v": "中"}) == len('{"v":"中"}'.encode()) == 11
    value = '中"\\'
    raw = value.encode("utf-8")
    assert len(raw) == 5
    assert serialized_output_bytes({"v": value}) > len(raw)

    quotes = '"' * 100
    escaped = serialized_output_bytes({"rows": [[quotes]]})
    assert escaped == 215
