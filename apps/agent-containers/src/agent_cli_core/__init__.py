"""Shared CLI planes, consequentiality tiers, NDJSON streams, and SQLite-WAL jobs."""

from __future__ import annotations

from .jobs import (
    CE_JOB_ID,
    CE_PARENT_CLAIM_REF,
    JobArtifact,
    JobLedger,
    JobRecord,
    default_jobs_db_path,
    record_emergent_artifact,
    run_job_cli,
)
from .planes import (
    DryRunPlan,
    Plane,
    Tier,
    check_destructive_tier,
    check_tty_plane,
)
from .streams import (
    OutputFormat,
    StreamParseError,
    emit_records,
    format_relearn_card,
    iter_ndjson_stdin,
)

__all__ = [
    "CE_JOB_ID",
    "CE_PARENT_CLAIM_REF",
    "DryRunPlan",
    "JobArtifact",
    "JobLedger",
    "JobRecord",
    "OutputFormat",
    "Plane",
    "StreamParseError",
    "Tier",
    "check_destructive_tier",
    "check_tty_plane",
    "default_jobs_db_path",
    "emit_records",
    "format_relearn_card",
    "iter_ndjson_stdin",
    "record_emergent_artifact",
    "run_job_cli",
]
