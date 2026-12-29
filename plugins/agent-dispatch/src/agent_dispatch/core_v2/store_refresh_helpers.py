"""Row decoding, nudge formatting, and lock-held refresh helpers for ``TaskStoreV2``."""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING

from .models import RefreshRequestV2, TaskRecordV2, TaskStatusV2

if TYPE_CHECKING:
    from .store import TaskStoreV2

ACTIVE_REFRESH_PHASES: frozenset[str] = frozenset(
    {"nudge_pending", "nudge_sent", "awaiting_park", "syncing_worktree", "resuming"}
)
DEFAULT_REFRESH_GRACE_SECONDS: float = 300.0


def _row_to_refresh(row: sqlite3.Row) -> RefreshRequestV2:
    return RefreshRequestV2(
        task_id=str(row["task_id"]),
        request_id=str(row["request_id"]),
        attachment_id=int(row["attachment_id"]),
        bridge_session_id=str(row["bridge_session_id"]),
        worktree_id=str(row["worktree_id"]) if row["worktree_id"] is not None else None,
        attempt=int(row["attempt"]),
        pass_num=int(row["pass_num"]),
        phase=str(row["phase"]),
        reason=str(row["reason"] or ""),
        requested_at=float(row["requested_at"]),
        grace_seconds=float(row["grace_seconds"]),
        grace_deadline_at=(
            float(row["grace_deadline_at"]) if row["grace_deadline_at"] is not None else None
        ),
        nudge_inbox_id=int(row["nudge_inbox_id"]) if row["nudge_inbox_id"] is not None else None,
        nudge_delivered_at=(
            float(row["nudge_delivered_at"]) if row["nudge_delivered_at"] is not None else None
        ),
        acked_at=float(row["acked_at"]) if row["acked_at"] is not None else None,
        parked_at=float(row["parked_at"]) if row["parked_at"] is not None else None,
        sync_result_json=(
            str(row["sync_result_json"]) if row["sync_result_json"] is not None else None
        ),
        resume_inbox_id=(
            int(row["resume_inbox_id"]) if row["resume_inbox_id"] is not None else None
        ),
        hold_detail=str(row["hold_detail"]) if row["hold_detail"] is not None else None,
        updated_at=float(row["updated_at"]),
    )


def has_update_refresh_barrier(conn: sqlite3.Connection, task: TaskRecordV2) -> bool:
    """Return True when ``task`` is suspended on an active update-refresh sync barrier."""
    if task.status is not TaskStatusV2.SUSPENDED or task.monitor_kind != "update":
        return False
    row = conn.execute(
        "SELECT phase FROM v2_task_refresh_requests WHERE task_id = ? LIMIT 1",
        (task.id,),
    ).fetchone()
    return row is not None and str(row["phase"] or "") in {"awaiting_park", "syncing_worktree"}


def settle_refresh_on_resume_locked(
    store: TaskStoreV2, task: TaskRecordV2, consumed_ids: list[int], ts: float,
) -> None:
    """Atomically settle any matching cooperative refresh awaiting ``start_resumed_task()``."""
    rr = store._conn.execute(
        "SELECT request_id, resume_inbox_id FROM v2_task_refresh_requests "
        "WHERE task_id = ? AND phase = 'resuming'",
        (task.id,),
    ).fetchone()
    if rr is not None and (
        rr["resume_inbox_id"] is None or int(rr["resume_inbox_id"]) in consumed_ids
    ):
        store._conn.execute(
            "UPDATE v2_task_refresh_requests SET phase = 'completed', "
            "attempt = ?, updated_at = ? WHERE task_id = ? AND request_id = ?",
            (task.attempt, ts, task.id, str(rr["request_id"])),
        )
        store._audit(
            task.id,
            ts=ts,
            from_status=TaskStatusV2.STARTED.value,
            to_status=TaskStatusV2.STARTED.value,
            worker="agent-dispatch-refresh",
            note=f"refresh_completed:{rr['request_id']}",
        )


def format_cooperative_refresh_nudge(
    task_id: str,
    *,
    request_id: str,
    reason: str,
    grace_seconds: float,
) -> str:
    """Build the Pass-1 cooperative refresh nudge prompt delivered to a live worker."""
    return (
        f"Runtime and guidance refresh requested for task {task_id} "
        f"(refresh_id={request_id}; reason: {reason}).\n\n"
        "Please execute a cooperative pause-for-update within "
        f"{int(round(grace_seconds))}s:\n"
        "1. Reach a clean checkpoint and leave the worktree clean (commit any "
        "in-progress work or avoid leaving uncommitted edits; do not run `git stash` "
        "or rebase the branch manually — `agent-dispatch` delegates workspace sync to "
        "`agent-worktrees` once your session is parked).\n"
        "2. Explicitly acknowledge the refresh by running:\n"
        f"   `agent-dispatch suspend {task_id} --for-update --refresh-id {request_id} "
        '--reason "ready for runtime/guidance refresh"`\n'
        "3. Immediately stop making tool calls and go idle so the supervisor can park "
        "this session, sync the worktree, and restart you on the updated runtime and "
        "guidance."
    )
