"""Receipt projection and idempotent replay recovery for ``agent_cli_core.jobs``."""

from __future__ import annotations

import contextlib
import sqlite3
import sys
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from ._job_models import (
    JobArtifact,
    JobRecord,
    _ActiveJobLock,
    _parse_receipt_file,
    _probe_retained_windows_job,
    _utc_now_iso,
)

if TYPE_CHECKING:
    from .jobs import JobLedger


def project_receipt_record(ledger: JobLedger, rec: JobRecord) -> JobRecord:
    """Project terminal `.outcome.json` sidecar onto a running SQLite record without writes."""
    if rec.status != "running" and rec.ended_at is not None:
        return rec
    parsed = _parse_receipt_file(ledger._outcome_receipt_path(rec.job_id))
    if parsed is None:
        return rec
    rec_status, rec_rc, rec_ended = parsed
    return JobRecord(
        job_id=rec.job_id,
        name=rec.name,
        command=rec.command,
        cwd=rec.cwd,
        parent_claim_ref=rec.parent_claim_ref,
        status=rec_status,
        pid=rec.pid,
        returncode=rec_rc,
        stdout_path=rec.stdout_path,
        stderr_path=rec.stderr_path,
        started_at=rec.started_at,
        ended_at=rec_ended,
        idempotency_key=rec.idempotency_key,
        owner_pid=rec.owner_pid,
        settling=False,
    )


def recover_from_receipt_impl(ledger: JobLedger, current: JobRecord) -> JobRecord | None:
    """Opportunistically heal SQLite from `.outcome.json` during mutating replay."""
    parsed = _parse_receipt_file(ledger._outcome_receipt_path(current.job_id))
    if parsed is None:
        return None
    rec_status, rec_rc, rec_ended = parsed
    with contextlib.suppress(OSError, sqlite3.Error):
        with ledger._connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = ?, returncode = ?, ended_at = ?, settling = 0 "
                "WHERE job_id = ? AND status = 'running'",
                (rec_status, rec_rc, rec_ended, current.job_id),
            )
    reloaded = ledger._get_raw_job(current.job_id)
    if reloaded is not None and reloaded.status != "running":
        return reloaded
    return project_receipt_record(ledger, current)


def await_existing_job_impl(
    ledger: JobLedger,
    existing_job: JobRecord,
    *,
    timeout: float | None,
    probe_scope_alive: Callable[[int, dict[int, float]], bool],
    probe_wait_pid: Callable[[int, dict[int, float]], bool],
) -> tuple[JobRecord, list[JobArtifact]]:
    """Wait for an in-flight keyed job or settle an abandoned/crashed owner cleanly."""
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    ps_alive_until: dict[int, float] = {}
    poll_sleep = 0.02
    dead_owner_since: float | None = None
    dead_owner_polls = 0
    current = existing_job
    lock_path = ledger._active_lock_path(current.job_id)
    while current.status == "running" and current.ended_at is None:
        recovered = ledger._recover_from_receipt(current)
        if recovered is not None:
            current = recovered
            break
        now = time.monotonic()
        if deadline is not None and now >= deadline:
            current = JobRecord(
                job_id=current.job_id,
                name=current.name,
                command=current.command,
                cwd=current.cwd,
                parent_claim_ref=current.parent_claim_ref,
                status="timed_out",
                pid=current.pid,
                returncode=124,
                stdout_path=current.stdout_path,
                stderr_path=current.stderr_path,
                started_at=current.started_at,
                ended_at=None,
                idempotency_key=current.idempotency_key,
                owner_pid=current.owner_pid,
                settling=current.settling,
            )
            break
        sleep_for = (
            min(poll_sleep, max(0.0, deadline - now)) if deadline is not None else poll_sleep
        )
        time.sleep(sleep_for)
        refreshed = ledger._get_raw_job(current.job_id)
        if refreshed is None:
            break
        current = refreshed
        if current.status != "running" or current.ended_at is not None:
            break
        recovered = ledger._recover_from_receipt(current)
        if recovered is not None:
            current = recovered
            break
        if sys.platform == "win32":
            retained_same = _probe_retained_windows_job(
                current.job_id, retry_terminate=True
            )
            if retained_same is True:
                dead_owner_since = None
                dead_owner_polls = 0
                poll_sleep = min(0.20, poll_sleep * 1.6)
                continue
            if retained_same is False:
                rec_after_win = ledger._recover_from_receipt(current)
                if rec_after_win is not None:
                    current = rec_after_win
                    break
        lock_state = _ActiveJobLock.probe_state(current.job_id, lock_path)
        if lock_state == "held":
            dead_owner_since = None
            dead_owner_polls = 0
            poll_sleep = min(0.20, poll_sleep * 1.6)
            continue
        refreshed_after = ledger._get_raw_job(current.job_id)
        if refreshed_after is not None:
            current = refreshed_after
        if current.status != "running" or current.ended_at is not None:
            break
        recovered_late = ledger._recover_from_receipt(current)
        if recovered_late is not None:
            current = recovered_late
            break
        retained_win = (
            _probe_retained_windows_job(current.job_id, retry_terminate=True)
            if sys.platform == "win32"
            else None
        )
        child_alive = bool(retained_win) or (
            current.pid is not None and probe_scope_alive(current.pid, ps_alive_until)
        )
        if child_alive:
            dead_owner_since = None
            dead_owner_polls = 0
            poll_sleep = min(0.20, poll_sleep * 1.6)
            continue
        if lock_state == "missing":
            owner_alive = (
                probe_wait_pid(current.owner_pid, ps_alive_until)
                if current.owner_pid is not None
                else False
            )
            if owner_alive:
                dead_owner_since = None
                dead_owner_polls = 0
                poll_sleep = min(0.20, poll_sleep * 1.6)
                continue
            poll_sleep = 0.05
            now = time.monotonic()
            if dead_owner_since is None:
                dead_owner_since = now
            dead_owner_polls += 1
            if dead_owner_polls < 2 or (now - dead_owner_since) < 0.12:
                continue
        with contextlib.suppress(OSError, sqlite3.Error):
            with ledger._connect() as conn:
                conn.execute(
                    "UPDATE jobs SET status = 'failed', ended_at = ? "
                    "WHERE job_id = ? AND status = 'running'",
                    (_utc_now_iso(), current.job_id),
                )
        with contextlib.suppress(OSError):
            lock_path.unlink(missing_ok=True)
        after = ledger.get_job(current.job_id)
        if after is not None and after.status != "running":
            current = after
        else:
            current = JobRecord(
                job_id=current.job_id,
                name=current.name,
                command=current.command,
                cwd=current.cwd,
                parent_claim_ref=current.parent_claim_ref,
                status="failed",
                pid=current.pid,
                returncode=current.returncode,
                stdout_path=current.stdout_path,
                stderr_path=current.stderr_path,
                started_at=current.started_at,
                ended_at=_utc_now_iso(),
                idempotency_key=current.idempotency_key,
                owner_pid=current.owner_pid,
            )
        break
    return current, ledger.list_artifacts(job_id=current.job_id)
