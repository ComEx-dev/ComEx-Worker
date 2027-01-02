from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from comex_worker.processing.models import ColumnMeta

# ODBC SQL type codes (stable across ODBC Driver 18 and pyodbc)
SQL_CHAR = 1
SQL_VARCHAR = 12
SQL_LONGVARCHAR = -1
SQL_DECIMAL = 3
SQL_NUMERIC = 2
SQL_SMALLINT = 5
SQL_INTEGER = 4
SQL_REAL = 7
SQL_FLOAT = 6
SQL_DOUBLE = 8
SQL_BIT = -7
SQL_TINYINT = -6
SQL_BIGINT = -5
SQL_BINARY = -2
SQL_VARBINARY = -3
SQL_LONGVARBINARY = -4
SQL_WCHAR = -8
SQL_WVARCHAR = -9
SQL_WLONGVARCHAR = -10
SQL_GUID = -11
SQL_TYPE_DATE = 91
SQL_TYPE_TIME = 92
SQL_TYPE_TIMESTAMP = 93
SQL_SS_TIME2 = -154
SQL_SS_TIMESTAMPOFFSET = -155
SQL_SS_VARIANT = -150
SQL_SS_XML = -152

_STRING_TYPES = {
    SQL_CHAR,
    SQL_VARCHAR,
    SQL_LONGVARCHAR,
    SQL_WCHAR,
    SQL_WVARCHAR,
    SQL_WLONGVARCHAR,
    SQL_GUID,
    SQL_SS_TIMESTAMPOFFSET,
    SQL_SS_VARIANT,
    SQL_SS_XML,
}
_INT32_TYPES = {SQL_SMALLINT, SQL_INTEGER, SQL_TINYINT}
_INT64_TYPES = {SQL_BIGINT}
_FLOAT_TYPES = {SQL_REAL, SQL_FLOAT, SQL_DOUBLE}
_BINARY_TYPES = {SQL_BINARY, SQL_VARBINARY, SQL_LONGVARBINARY}
_DECIMAL_TYPES = {SQL_DECIMAL, SQL_NUMERIC}
_DATE_TYPES = {SQL_TYPE_DATE}
_TIME_TYPES = {SQL_TYPE_TIME, SQL_SS_TIME2}
_TIMESTAMP_TYPES = {SQL_TYPE_TIMESTAMP}


_PYODBC_TYPE_CODES = {
    str: SQL_WVARCHAR,
    int: SQL_BIGINT,
    float: SQL_DOUBLE,
    bool: SQL_BIT,
    bytes: SQL_VARBINARY,
    bytearray: SQL_VARBINARY,
    Decimal: SQL_DECIMAL,
    date: SQL_TYPE_DATE,
    time: SQL_TYPE_TIME,
    datetime: SQL_TYPE_TIMESTAMP,
}


def _type_code(value: Any) -> int:
    if isinstance(value, type):
        return _PYODBC_TYPE_CODES.get(value, SQL_VARCHAR)
    return int(value) if value is not None else SQL_VARCHAR


def map_description(description: Sequence[Sequence[Any]]) -> list[ColumnMeta]:
    columns: list[ColumnMeta] = []
    for index, item in enumerate(description):
        raw_name = str(item[0]) if item and item[0] is not None else f"column_{index + 1}"
        type_code = _type_code(item[1] if len(item) > 1 else None)
        precision = int(item[4]) if len(item) > 4 and item[4] is not None else None
        scale = int(item[5]) if len(item) > 5 and item[5] is not None else None
        nullable = bool(item[6]) if len(item) > 6 and item[6] is not None else True
        if type_code in _STRING_TYPES:
            kind = "string"
            precision = scale = None
        elif type_code in _INT32_TYPES:
            kind = "int32"
            precision = scale = None
        elif type_code in _INT64_TYPES:
            kind = "int64"
            precision = scale = None
        elif type_code in _FLOAT_TYPES:
            kind = "float64"
            precision = scale = None
        elif type_code == SQL_BIT:
            kind = "bool"
            precision = scale = None
        elif type_code in _BINARY_TYPES:
            kind = "binary"
            precision = scale = None
        elif type_code in _DATE_TYPES:
            kind = "date"
            precision = scale = None
        elif type_code in _TIME_TYPES:
            kind = "time"
            precision = scale = None
        elif type_code in _TIMESTAMP_TYPES:
            kind = "timestamp"
            precision = scale = None
        elif type_code in _DECIMAL_TYPES:
            if (
                precision is not None
                and scale is not None
                and 1 <= precision <= 38
                and 0 <= scale <= precision
            ):
                kind = "decimal"
            else:
                kind = "string"
                precision = scale = None
        else:
            kind = "string"
            precision = scale = None
        columns.append(
            ColumnMeta(
                name=raw_name,
                type=kind,  # type: ignore[arg-type]
                nullable=nullable,
                precision=precision if kind == "decimal" else None,
                scale=scale if kind == "decimal" else None,
            )
        )
    return columns
