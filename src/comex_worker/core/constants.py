from __future__ import annotations

from enum import StrEnum

VERSION = "0.1.0"
CONTRACT_VERSION = "1.0.0"

TASK_SQL_QUERY = "comex.sql.query"
TASK_SQL_EXTRACT = "comex.sql.extract"
TASK_SQL_PROCEDURE = "comex.sql.procedure"
TASK_SQL_HEALTHCHECK = "comex.sql.healthcheck"
TASK_DATA_TRANSFORM = "comex.data.transform"
TASK_DATA_EXPORT = "comex.data.export"
TASK_WORKER_HEALTHCHECK = "comex.worker.healthcheck"

KNOWN_TASK_TYPES: tuple[str, ...] = (
    TASK_SQL_QUERY,
    TASK_SQL_EXTRACT,
    TASK_SQL_PROCEDURE,
    TASK_SQL_HEALTHCHECK,
    TASK_DATA_TRANSFORM,
    TASK_DATA_EXPORT,
    TASK_WORKER_HEALTHCHECK,
)

ARTIFACT_FORMATS = ("jsonl", "csv", "parquet")
COMPRESSIONS = ("none", "gzip", "zstd", "snappy")
INLINE_OUTPUT_FORMAT = "json"


class WorkerState(StrEnum):
    STARTING = "STARTING"
    IDLE = "IDLE"
    BUSY = "BUSY"
    DRAINING = "DRAINING"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    DEGRADED = "DEGRADED"
    UNHEALTHY = "UNHEALTHY"
    CRASHED = "CRASHED"


READY_STATES = frozenset({WorkerState.IDLE.value, WorkerState.BUSY.value})
TERMINAL_TASK_STATUSES = frozenset(
    {"COMPLETED", "FAILED", "FAILED_WITH_TERMINAL_ERROR", "CANCELED"}
)

DEFAULT_ALLOWED_FUNCTIONS: tuple[str, ...] = (
    "abs",
    "avg",
    "cast",
    "ceil",
    "ceiling",
    "coalesce",
    "concat",
    "convert",
    "count",
    "current_date",
    "current_timestamp",
    "date_add",
    "date_diff",
    "date_part",
    "date_trunc",
    "datediff",
    "dateadd",
    "datepart",
    "day",
    "dense_rank",
    "first_value",
    "floor",
    "getdate",
    "if",
    "isnull",
    "lag",
    "last_value",
    "lead",
    "left",
    "len",
    "length",
    "lower",
    "ltrim",
    "max",
    "min",
    "month",
    "nullif",
    "rank",
    "right",
    "round",
    "row_number",
    "rtrim",
    "substring",
    "sum",
    "trim",
    "try_cast",
    "try_convert",
    "upper",
    "year",
)

HARD_DENIED_FUNCTIONS: frozenset[str] = frozenset(
    {
        "openrowset",
        "openquery",
        "opendatasource",
        "openxml",
        "xp_cmdshell",
        "xp_dirtree",
        "xp_fileexist",
        "xp_regread",
        "xp_regwrite",
        "sp_executesql",
        "sp_oacreate",
        "sp_oamethod",
        "fn_xe_file_target_read_file",
        "fn_get_audit_file",
        "bulk_insert",
    }
)

SYSTEM_SCHEMAS: frozenset[str] = frozenset({"sys", "information_schema"})
