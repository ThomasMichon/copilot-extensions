"""Data models and path resolution for ``agent_cli_core.jobs``."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

CE_PARENT_CLAIM_REF = "CE_PARENT_CLAIM_REF"
CE_JOB_ID = "CE_JOB_ID"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def default_jobs_db_path(*, environ: Mapping[str, str] | None = None) -> Path:
    """Resolve the shared SQLite-WAL job ledger path under durable home."""
    env = os.environ if environ is None else environ
    override = env.get("CE_JOBS_DB_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    durable = env.get("COPILOT_EXTENSIONS_DURABLE_HOME", "").strip()
    if durable:
        base = Path(durable).expanduser()
    else:
        agent_home = env.get("AGENT_HOME", "").strip()
        home = Path(agent_home).expanduser() if agent_home else Path.home()
        base = home / ".copilot-extensions"
    return base / "state" / "jobs.sqlite3"


@dataclass(frozen=True)
class JobArtifact:
    """One emergent artifact produced inside an outer ``job run`` execution."""

    artifact_id: int
    job_id: str
    parent_claim_ref: str
    kind: str
    ref: str
    metadata: dict[str, object]
    created_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "artifact_id": self.artifact_id,
            "job_id": self.job_id,
            "parent_claim_ref": self.parent_claim_ref,
            "kind": self.kind,
            "ref": self.ref,
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class JobRecord:
    """Durable record of one outer-script job execution."""

    job_id: str
    name: str
    command: tuple[str, ...]
    cwd: str
    parent_claim_ref: str
    status: str
    pid: int | None
    returncode: int | None
    stdout_path: str
    stderr_path: str
    started_at: str
    ended_at: str | None
    idempotency_key: str | None = None
    owner_pid: int | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "job_id": self.job_id,
            "name": self.name,
            "command": list(self.command),
            "cwd": self.cwd,
            "parent_claim_ref": self.parent_claim_ref,
            "idempotency_key": self.idempotency_key,
            "status": self.status,
            "pid": self.pid,
            "returncode": self.returncode,
            "stdout_path": self.stdout_path,
            "stderr_path": self.stderr_path,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
        }
