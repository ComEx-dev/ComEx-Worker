from __future__ import annotations

from enum import StrEnum
from pathlib import Path

from comex_worker.core.paths import comex_home

VERSION = "0.4.10"


def default_config_path() -> Path:
    return comex_home() / "config.yaml"


CANONICAL_SERVER_URL = "https://worker.hecvncomex.com/api"
CANONICAL_MANAGEMENT_URL = "https://conductor.hecvncomex.com/workers"
CANONICAL_REGISTRATION_URL = "https://worker.hecvncomex.com/registration"
CANONICAL_HEARTBEAT_URL = "https://worker.hecvncomex.com/heartbeat/v1"
CONTRACT_VERSION = "1.0.0"
SUPPORTED_WORKER_VERSION_MIN = "0.2.0"
SUPPORTED_WORKER_VERSION_MAX_EXCLUSIVE: str | None = None
USER_AGENT = f"comex-worker/{VERSION} (HTTP/1.1)"
COMPATIBILITY_GUIDANCE = (
    "Upgrade comex-worker to a supported version and restart this instance; "
    "see docs/operations/runbook.md (Upgrade and rollback)."
)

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

# Contract 1.0.0 caps serialized outputData at 65536 bytes. Reserve 4096 bytes
# for result envelope fields and column metadata beyond the measured rows.
MAX_INLINE_RESULT_BYTES = 65_536
INLINE_OUTPUT_ENVELOPE_RESERVE_BYTES = 4_096
MAX_INLINE_POLICY_BYTES = MAX_INLINE_RESULT_BYTES - INLINE_OUTPUT_ENVELOPE_RESERVE_BYTES
DEFAULT_INLINE_MAX_BYTES = 32_768
INLINE_OUTPUT_GUIDANCE = "use comex.sql.extract or an artifact destination for large results"
MAX_TASK_LOGS_BYTES = 16_384
MAX_TASK_LOG_ENTRIES = 100
MAX_TASK_LOG_CHARS = 4_096
MAX_REASON_CHARS = 1_024
MAX_CALLBACK_AFTER_SECONDS = 3_600
MAX_POLL_COUNT = 10
MAX_POLL_TIMEOUT_MS = 5_000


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
