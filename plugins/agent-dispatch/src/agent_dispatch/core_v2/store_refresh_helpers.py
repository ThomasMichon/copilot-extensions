"""Row decoding, nudge formatting, and lock-held refresh helpers for ``TaskStoreV2``."""

from __future__ import annotations

import re
import sqlite3
from typing import TYPE_CHECKING, Any

from .models import (
    CONCLUDED_STATUSES,
    LeaseOwnershipError,
    RefreshRequestV2,
    TaskRecordV2,
    TaskStatusV2,
    TaskStoreError,
)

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


def require_supervisor_refresh_support(conn: sqlite3.Connection, task: TaskRecordV2) -> None:
    """Reject refresh admission unless ``task.owner`` advertises live refresh capability."""
    owner = task.owner
    if not owner:
        raise TaskStoreError("Task has no owning supervisor; refusing cooperative refresh")
    row = conn.execute(
        "SELECT supports_cooperative_refresh, last_lease_until, updated_at "
        "FROM v2_supervisor_capabilities WHERE supervisor_id = ? LIMIT 1",
        (owner,),
    ).fetchone()
    if row is None or not int(row["supports_cooperative_refresh"] or 0):
        raise TaskStoreError(
            f"Owning supervisor {owner!r} does not advertise cooperative refresh support; "
            "upgrade the resident supervisor before requesting refresh"
        )
    # Bind capability proof to the current supervisor incarnation: if a capable supervisor
    # was rolled back to an older binary under the same supervisor_id, that older binary
    # claims/starts new rounds (advancing claimed_at/round_started_at) OR renews leases
    # on already-started tasks (advancing lease_until) without updating capabilities.
    cap_ts = float(row["updated_at"] or 0.0)
    incarnation_floor = max(
        float(task.claimed_at or 0.0),
        float(task.round_started_at or 0.0),
    )
    cap_lease_horizon = row["last_lease_until"]
    lease_exceeded = (
        cap_lease_horizon is not None
        and task.lease_until is not None
        and float(task.lease_until) > float(cap_lease_horizon)
    )
    if cap_ts < incarnation_floor or lease_exceeded:
        raise TaskStoreError(
            f"Owning supervisor {owner!r} capability advertisement is stale for the current "
            "task incarnation (possible same-ID rollback); refusing cooperative refresh"
        )


def verify_task_incarnation_locked(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    expected_owner: str | None = None,
    expected_owner_session_id: str | None = None,
    expected_generation: int | None = None,
) -> None:
    """Revalidate task-scoped ownership incarnation inside a write transaction."""
    if (
        expected_owner is None
        and expected_owner_session_id is None
        and expected_generation is None
    ):
        return
    row = conn.execute(
        "SELECT owner, owner_session_id, generation FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if (
        row is None
        or (expected_owner is not None and row["owner"] != expected_owner)
        or (
            expected_owner_session_id is not None
            and row["owner_session_id"] != expected_owner_session_id
        )
        or (
            expected_generation is not None
            and int(row["generation"] or 0) != expected_generation
        )
    ):
        raise LeaseOwnershipError(
            f"Task ownership incarnation changed for task {task_id!r}; refusing update ack"
        )


def active_attachment_matches(
    conn: sqlite3.Connection,
    task_id: str,
    req: RefreshRequestV2,
    *,
    expected_attachment_id: int | None = None,
    expected_bridge_session_id: str | None = None,
) -> bool:
    """Return True when the task's active attachment still matches ``req`` and any expectations."""
    att_row = conn.execute(
        "SELECT id, bridge_session_id FROM task_attachments "
        "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
        (task_id,),
    ).fetchone()
    return (
        att_row is not None
        and int(att_row["id"]) == req.attachment_id
        and str(att_row["bridge_session_id"]) == req.bridge_session_id
        and (expected_attachment_id is None or int(att_row["id"]) == expected_attachment_id)
        and (
            expected_bridge_session_id is None
            or str(att_row["bridge_session_id"]) == expected_bridge_session_id
        )
    )


def cancel_refresh_request_locked(
    store: TaskStoreV2,
    task_id: str,
    *,
    reason: str,
    expected_request_id: str | None = None,
    expected_attachment_id: int | None = None,
    expected_bridge_session_id: str | None = None,
    expected_attempt: int | None = None,
    only_if_binding_mismatched: bool = False,
    only_if_task_concluded: bool = False,
    ts: float,
) -> bool:
    """Cancel an active refresh request inside an active write transaction if expectations hold."""
    row = store._conn.execute(
        "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        return False
    req = _row_to_refresh(row)
    if (
        req.phase not in ACTIVE_REFRESH_PHASES
        or (expected_request_id is not None and req.request_id != expected_request_id)
        or (expected_attachment_id is not None and req.attachment_id != expected_attachment_id)
        or (
            expected_bridge_session_id is not None
            and req.bridge_session_id != expected_bridge_session_id
        )
        or (expected_attempt is not None and req.attempt != expected_attempt)
    ):
        return False
    task = store._select_task(task_id)
    if only_if_task_concluded and (
        task is not None and task.status not in CONCLUDED_STATUSES
    ):
        return False
    if only_if_binding_mismatched and task is not None:
        attempt_ok = (
            task.attempt >= req.attempt
            if req.phase == "resuming"
            else task.attempt == req.attempt
        )
        if attempt_ok and active_attachment_matches(store._conn, task_id, req):
            return False
    cur = store._conn.execute(
        "UPDATE v2_task_refresh_requests SET phase = 'cancelled', "
        "hold_detail = ?, sync_claim_owner = NULL, sync_claim_token = NULL, "
        "sync_claim_expires_at = NULL, updated_at = ? "
        "WHERE task_id = ? AND request_id = ? AND phase IN "
        "('nudge_pending', 'nudge_sent', 'awaiting_park', 'syncing_worktree', 'resuming')",
        (reason, ts, task_id, req.request_id),
    )
    return cur.rowcount > 0


def assert_not_held_or_refresh_barrier(conn: sqlite3.Connection, task: Any) -> None:
    """Reject non-terminal transitions when ``task`` is held or behind an active update-refresh barrier."""
    from ..queue_records import Status, TaskError

    if getattr(task, "hold_reason", None) is not None:
        raise TaskError(
            f"task {task.id!r} is held ({task.hold_reason!r}); "
            "clear_hold() before resuming/releasing it"
        )
    if (
        getattr(task, "status", None) == Status.SUSPENDED
        and getattr(task, "monitor_kind", None) == "update"
    ):
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v2_task_refresh_requests' LIMIT 1"
        ).fetchone()
        if has_tbl is not None:
            row = conn.execute(
                "SELECT phase FROM v2_task_refresh_requests WHERE task_id = ? LIMIT 1",
                (task.id,),
            ).fetchone()
            if row is not None and str(row["phase"] or "") in {"awaiting_park", "syncing_worktree"}:
                raise TaskError(
                    f"task {task.id!r} is suspended for an active update refresh "
                    f"(phase={row['phase']!r}); wait for refresh sync before resuming/releasing it"
                )


def hold_refresh_session_lost_locked(
    store: TaskStoreV2,
    task_id: str,
    *,
    request_id: str,
    expected_attachment_id: int,
    expected_bridge_session_id: str,
    expected_attempt: int,
    detail: str,
    ts: float,
) -> bool:
    """Hold a suspended refresh task cleanly when its Bridge session vanishes, preserving workspace."""
    task = store._select_task(task_id)
    row = store._conn.execute(
        "SELECT * FROM v2_task_refresh_requests WHERE task_id = ? AND request_id = ?",
        (task_id, request_id),
    ).fetchone()
    if task is None or row is None:
        return False
    req = _row_to_refresh(row)
    if (
        req.phase not in {"awaiting_park", "syncing_worktree"}
        or task.status is not TaskStatusV2.SUSPENDED
        or task.monitor_kind != "update"
        or task.attempt != req.attempt
        or task.attempt != expected_attempt
        or not active_attachment_matches(
            store._conn,
            task_id,
            req,
            expected_attachment_id=expected_attachment_id,
            expected_bridge_session_id=expected_bridge_session_id,
        )
    ):
        return False
    # Detach the dead Bridge session WITHOUT scheduling v2_workspace_cleanups so the
    # worktree remains intact while the task is held for operator recovery.
    store._conn.execute(
        "UPDATE task_attachments SET detached_at = ?, detach_reason = 'refresh_session_lost' "
        "WHERE id = ? AND detached_at IS NULL",
        (ts, expected_attachment_id),
    )
    store._conn.execute(
        "UPDATE tasks SET hold_reason = COALESCE(hold_reason, 'refresh-session-lost'), "
        "updated_at = ? WHERE id = ?",
        (ts, task_id),
    )
    store._conn.execute(
        "UPDATE v2_task_refresh_requests SET phase = 'cancelled', hold_detail = ?, "
        "sync_claim_owner = NULL, sync_claim_token = NULL, sync_claim_expires_at = NULL, "
        "updated_at = ? WHERE task_id = ? AND request_id = ?",
        (detail, ts, task_id, request_id),
    )
    store._audit(
        task_id,
        ts=ts,
        from_status=TaskStatusV2.SUSPENDED.value,
        to_status=TaskStatusV2.SUSPENDED.value,
        worker="agent-dispatch-refresh",
        note=f"refresh_session_lost:{request_id}:{detail}",
    )
    return True


def mark_refresh_resumed_locked(
    store: TaskStoreV2, task_id: str, *, request_id: str, ts: float,
) -> RefreshRequestV2 | None:
    row = store._conn.execute(
        "SELECT * FROM v2_task_refresh_requests WHERE task_id = ? AND request_id = ?",
        (task_id, request_id),
    ).fetchone()
    if row is None:
        return None
    req = _row_to_refresh(row)
    if req.phase != "resuming":
        return req
    store._conn.execute(
        "UPDATE v2_task_refresh_requests SET phase = 'completed', updated_at = ? "
        "WHERE task_id = ? AND request_id = ?",
        (ts, task_id, request_id),
    )
    store._audit(
        task_id,
        ts=ts,
        from_status=TaskStatusV2.STARTED.value,
        to_status=TaskStatusV2.STARTED.value,
        worker="agent-dispatch-refresh",
        note=f"refresh_completed:{request_id}",
    )
    updated = store._conn.execute(
        "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    return _row_to_refresh(updated) if updated is not None else None


def expire_refresh_grace_locked(
    store: TaskStoreV2,
    task_id: str,
    *,
    request_id: str,
    detail: str,
    ts: float,
) -> RefreshRequestV2 | None:
    row = store._conn.execute(
        "SELECT * FROM v2_task_refresh_requests WHERE task_id = ? AND request_id = ?",
        (task_id, request_id),
    ).fetchone()
    if row is None:
        return None
    req = _row_to_refresh(row)
    if req.phase != "nudge_sent":
        return req
    store._conn.execute(
        "UPDATE v2_task_refresh_requests SET phase = 'expired', "
        "hold_detail = ?, updated_at = ? WHERE task_id = ? AND request_id = ?",
        (detail, ts, task_id, request_id),
    )
    store._audit(
        task_id,
        ts=ts,
        from_status=TaskStatusV2.STARTED.value,
        to_status=TaskStatusV2.STARTED.value,
        worker="agent-dispatch-refresh",
        note=f"refresh_expired:{request_id}:{detail}",
    )
    updated = store._conn.execute(
        "SELECT * FROM v2_task_refresh_requests WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    return _row_to_refresh(updated) if updated is not None else None


_SAFE_REFRESH_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def validate_refresh_request_id(request_id: str | None, *, required: bool = False) -> str | None:
    """Validate that a caller-supplied refresh request ID is shell-safe and argument-safe."""
    if request_id is None:
        if required:
            raise TaskStoreError("refresh_id is required to acknowledge suspend-for-update")
        return None
    if not _SAFE_REFRESH_ID_RE.fullmatch(request_id):
        raise TaskStoreError(
            f"Invalid refresh request_id {request_id!r}: must match ^[A-Za-z0-9._:-]{{1,128}}$"
        )
    return request_id


def format_cooperative_refresh_nudge(
    task_id: str,
    *,
    request_id: str,
    reason: str,
    grace_seconds: float,
) -> str:
    """Build the Pass-1 cooperative refresh nudge prompt delivered to a live worker."""
    safe_req_id = validate_refresh_request_id(request_id, required=True)
    assert safe_req_id is not None
    return (
        f"Runtime and guidance refresh requested for task {task_id} "
        f"(refresh_id={safe_req_id}; reason: {reason}).\n\n"
        "Please execute a cooperative pause-for-update within "
        f"{int(round(grace_seconds))}s:\n"
        "1. Reach a clean checkpoint and leave the worktree clean (commit any "
        "in-progress work or avoid leaving uncommitted edits; do not run `git stash` "
        "or rebase the branch manually — `agent-dispatch` delegates workspace sync to "
        "`agent-worktrees` once your session is parked).\n"
        "2. Explicitly acknowledge the refresh by running:\n"
        f"   `agent-dispatch suspend {task_id} --for-update --refresh-id {safe_req_id} "
        '--reason "ready for runtime/guidance refresh"`\n'
        "3. Immediately stop making tool calls and go idle so the supervisor can park "
        "this session, sync the worktree, and restart you on the updated runtime and "
        "guidance."
    )
