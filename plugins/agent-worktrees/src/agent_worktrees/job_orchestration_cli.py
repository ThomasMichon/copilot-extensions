"""``agent-worktrees job`` orchestration CLI and ``$CE_JOB_ID`` artifact hooks."""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from agent_cli_core import (
    CE_JOB_ID,
    CE_PARENT_CLAIM_REF,
    JobLedger,
    default_jobs_db_path,
    record_emergent_artifact,
    run_job_cli,
)
from agent_killswitch import tripped

from . import config as cfg
from . import tracking

JOB_ORCHESTRATION_GUID = "c3a9f418-7d2e-4b65-8e13-6a9c0f5b2d81"


def job_orchestration_enabled(*, environ: Mapping[str, str] | None = None) -> bool:
    """Return True unless ``JOB_ORCHESTRATION_GUID`` is tripped."""
    return not tripped(JOB_ORCHESTRATION_GUID, environ=environ)


def wants_structured_error(argv: Sequence[str]) -> bool:
    """Return True when ``argv`` requests JSON or JSONL output."""
    items = list(argv)
    for idx, tok in enumerate(items):
        if tok == "--":
            break
        if tok == "--json":
            return True
        if tok == "--format" and idx + 1 < len(items) and items[idx + 1] in ("json", "jsonl"):
            return True
        if tok.startswith("--format=") and tok.split("=", 1)[1] in ("json", "jsonl"):
            return True
    return False


def resolve_caller_claim_ref(cwd: Path | None = None) -> str:
    """Best-effort ``<machine>/<project>/<worktree_id>`` claim ref for the caller CWD."""
    env_ref = os.environ.get(CE_PARENT_CLAIM_REF, "").strip()
    if env_ref:
        return env_ref
    eff_cwd = (cwd or Path.cwd()).resolve()
    try:
        active = cfg.load_config()
        proj = active.repo_name or None
        wt_id = tracking.find_worktree_id_by_cwd(str(eff_cwd), project=proj)
        if not wt_id:
            return ""
        rec = tracking.load_record_by_id(wt_id, tracking_path=cfg.tracking_dir(proj))
        machine = (rec.execution_machine if rec is not None else "") or active.machine or ""
        project = (rec.repo if rec is not None and rec.repo else None) or proj or ""
        if machine and project:
            session = os.environ.get("COPILOT_AGENT_SESSION_ID", "").strip() or None
            return tracking.format_claim_ref(machine, project, wt_id, session)
        return wt_id
    except Exception:
        return ""


def cmd_job_dispatch(argv: Sequence[str], *, cwd: Path | None = None) -> int:
    """Dispatch ``agent-worktrees job <run|status|artifacts|collect|record-artifact>``."""
    if not job_orchestration_enabled():
        msg = f"agent-worktrees job is disabled by killswitch {JOB_ORCHESTRATION_GUID}"
        if wants_structured_error(argv):
            print(json.dumps({"ok": False, "error": msg}))
        else:
            print(msg, file=sys.stderr)
        return 2
    default_ref = resolve_caller_claim_ref(cwd)
    return run_job_cli(argv, prog="agent-worktrees job", default_claim_ref=default_ref)


def _record_emergent_idempotent(
    kind: str,
    ref: str,
    *,
    metadata: Mapping[str, object],
    environ: Mapping[str, str],
) -> bool:
    job_id = env_job_id = environ.get(CE_JOB_ID, "").strip()
    try:
        if env_job_id:
            existing = JobLedger(default_jobs_db_path(environ=environ)).list_artifacts(
                job_id=job_id
            )
            if any(a.kind == kind and a.ref == ref for a in existing):
                return True
        return record_emergent_artifact(kind, ref, metadata=metadata, environ=environ)
    except Exception:
        return False


def record_emergent_worktree(
    wt_payload: Mapping[str, object],
    *,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Record a newly created worktree into ``$CE_JOB_ID`` when active."""
    env = os.environ if environ is None else environ
    if not job_orchestration_enabled(environ=env):
        return False
    if not (env.get(CE_JOB_ID, "").strip() or env.get(CE_PARENT_CLAIM_REF, "").strip()):
        return False
    wt_id = str(wt_payload.get("id") or "").strip()
    if not wt_id:
        return False
    machine = str(wt_payload.get("execution_machine") or wt_payload.get("machine") or "").strip()
    repo = str(wt_payload.get("repo") or "").strip()
    ref = f"{machine}/{repo}/{wt_id}" if (machine and repo) else wt_id
    meta: dict[str, object] = {
        "worktree_id": wt_id,
        "path": str(wt_payload.get("path") or ""),
        "branch": str(wt_payload.get("branch") or ""),
    }
    return _record_emergent_idempotent("worktree", ref, metadata=meta, environ=env)


def with_emergent_worktree(wt_payload: dict[str, Any]) -> dict[str, Any]:
    """Record ``wt_payload`` into ``$CE_JOB_ID`` when active and return it unchanged."""
    record_emergent_worktree(wt_payload)
    return wt_payload


def record_emergent_worktree_ref(
    ref: str,
    *,
    worktree_id: str = "",
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Record a qualified worktree ``ref`` (such as a paired ``-k`` carve) into ``$CE_JOB_ID``."""
    env = os.environ if environ is None else environ
    if not job_orchestration_enabled(environ=env):
        return False
    if not (env.get(CE_JOB_ID, "").strip() or env.get(CE_PARENT_CLAIM_REF, "").strip()):
        return False
    clean_ref = ref.strip()
    if not clean_ref:
        return False
    return _record_emergent_idempotent(
        "worktree", clean_ref, metadata={"worktree_id": worktree_id}, environ=env
    )


def record_emergent_pr(
    pr_payload: Mapping[str, object],
    *,
    fallback_repo: str = "",
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Record a newly opened PR into ``$CE_JOB_ID`` when active."""
    env = os.environ if environ is None else environ
    if not job_orchestration_enabled(environ=env):
        return False
    if not (env.get(CE_JOB_ID, "").strip() or env.get(CE_PARENT_CLAIM_REF, "").strip()):
        return False
    num = pr_payload.get("number")
    repo = str(pr_payload.get("repo") or fallback_repo or "").strip()
    url = str(pr_payload.get("url") or "").strip()
    if isinstance(num, int) and num > 0 and repo:
        ref = f"{repo}#{num}"
    elif url:
        ref = url
    else:
        return False
    meta: dict[str, object] = {
        "number": num,
        "repo": repo,
        "url": url,
        "branch": str(pr_payload.get("branch") or pr_payload.get("head") or ""),
    }
    return _record_emergent_idempotent("pr", ref, metadata=meta, environ=env)
