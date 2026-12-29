"""Lost-attachment and round-timeout reclamation mixin for ``TaskStoreV2``."""

from __future__ import annotations

from collections.abc import Sequence
import time
from typing import TYPE_CHECKING, cast

from .admission import (
    has_retained_rejection_for_session,
    no_active_legacy_reservation_sql,
    row_machine_matches,
)
from .models import HELD_STATUSES, TaskRecordV2, TaskStatusV2, build_label_filter_sql

if TYPE_CHECKING:
    from .store import TaskStoreV2


class _StoreReclaimMixin:
    """Reconciliation for gone Bridge sessions and timed-out multi-round attempts."""

    def reconcile_lost_suspended_attachment(
        self,
        task_id: str,
        *,
        expected_attachment_id: int,
        expected_bridge_session_id: str,
        detach_reason: str = "suspended_session_gone",
        now: float | None = None,
    ) -> bool:
        """Detach a permanently-gone Bridge session from a suspended task and enqueue workspace cleanup."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None or task.status is not TaskStatusV2.SUSPENDED:
                    store._conn.execute("COMMIT")
                    return False
                active = store._conn.execute(
                    "SELECT id, bridge_session_id, worktree_id FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if (
                    active is None
                    or int(active["id"]) != expected_attachment_id
                    or str(active["bridge_session_id"] or "") != expected_bridge_session_id
                ):
                    store._conn.execute("COMMIT")
                    return False
                preserved_rejection = has_retained_rejection_for_session(
                    store._conn,
                    task_id,
                    expected_bridge_session_id,
                    attachment_id=expected_attachment_id,
                )
                retained_wt = (
                    str(active["worktree_id"])
                    if active["worktree_id"] is not None
                    else task.pending_worktree_id
                )
                if active["worktree_id"] is not None and not preserved_rejection:
                    store._conn.execute(
                        "INSERT OR IGNORE INTO v2_workspace_cleanups "
                        "(worktree_id, task_id, repo, target, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (str(active["worktree_id"]), task_id, task.repo, task.target, ts),
                    )
                store._conn.execute(
                    "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                    "WHERE id = ? AND detached_at IS NULL",
                    (ts, detach_reason, expected_attachment_id),
                )
                if preserved_rejection:
                    store._conn.execute(
                        "UPDATE tasks SET status = 'dead_letter', owner = NULL, lease_until = NULL, "
                        "claimed_at = NULL, round_started_at = NULL, resume_started_at = NULL, "
                        "parked_at = NULL, pickup_confirmed_at = NULL, not_before = 0.0, "
                        "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                        "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                        "pending_launch_copilot_args = NULL, pending_launch_worktree_dir = NULL, "
                        "pending_delivery_key = NULL, pending_delivery_prompt = NULL, "
                        "pending_delivery_inbox_ids = NULL, "
                        "pending_closeout_delivery_key = NULL, pending_closeout_delivery_prompt = NULL, "
                        "pending_closeout_delivery_inbox_ids = NULL, "
                        "execution_key = NULL, updated_at = ? WHERE id = ?",
                        (ts, task_id),
                    )
                    store._sync_legacy_task_fields_locked(
                        task_id, owner_session_id=None, lease_expires_at=None
                    )
                    audit_note = (
                        f"{detach_reason}:rejected_submission_session_lost:retained_worktree={retained_wt}"
                        if retained_wt
                        else f"{detach_reason}:rejected_submission_session_lost"
                    )
                    store._audit(
                        task_id,
                        ts=ts,
                        from_status=TaskStatusV2.SUSPENDED.value,
                        to_status=TaskStatusV2.DEAD_LETTER.value,
                        worker=None,
                        note=audit_note,
                    )
                else:
                    store._conn.execute(
                        "UPDATE tasks SET parked_at = COALESCE(parked_at, ?), "
                        "pending_closeout_delivery_key = NULL, pending_closeout_delivery_prompt = NULL, "
                        "pending_closeout_delivery_inbox_ids = NULL, updated_at = ? "
                        "WHERE id = ? AND status = 'suspended'",
                        (ts, ts, task_id),
                    )
                    store._sync_legacy_task_fields_locked(
                        task_id, owner_session_id=None, lease_expires_at=None
                    )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def detach_lost_resume_attachment(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        expected_attachment_id: int,
        detach_reason: str = "resume_session_gone",
        retry_after: float = 0.0,
        now: float | None = None,
    ) -> bool:
        """Detach a missing session during resume, enqueue workspace cleanup, and requeue cleanly."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        not_before = ts + max(0.0, float(retry_after))
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if (
                    task is None
                    or task.status is not TaskStatusV2.CLAIMED
                    or task.owner != worker
                    or task.attempt != expected_attempt
                ):
                    store._conn.execute("COMMIT")
                    return False
                active = store._conn.execute(
                    "SELECT id, bridge_session_id, worktree_id FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if active is None or int(active["id"]) != expected_attachment_id:
                    store._conn.execute("COMMIT")
                    return False
                preserved_rejection = has_retained_rejection_for_session(
                    store._conn,
                    task_id,
                    str(active["bridge_session_id"] or ""),
                    attachment_id=expected_attachment_id,
                )
                retained_wt = (
                    str(active["worktree_id"])
                    if active["worktree_id"] is not None
                    else task.pending_worktree_id
                )
                if active["worktree_id"] is not None and not preserved_rejection:
                    store._conn.execute(
                        "INSERT OR IGNORE INTO v2_workspace_cleanups "
                        "(worktree_id, task_id, repo, target, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (str(active["worktree_id"]), task_id, task.repo, task.target, ts),
                    )
                store._conn.execute(
                    "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                    "WHERE id = ? AND detached_at IS NULL",
                    (ts, detach_reason, expected_attachment_id),
                )
                next_status = (
                    TaskStatusV2.DEAD_LETTER if preserved_rejection else TaskStatusV2.QUEUED
                )
                eff_not_before = 0.0 if preserved_rejection else not_before
                store._conn.execute(
                    "UPDATE tasks SET status = ?, owner = NULL, lease_until = NULL, "
                    "claimed_at = NULL, round_started_at = NULL, resume_started_at = NULL, "
                    "parked_at = NULL, not_before = ?, "
                    "prompt = CASE WHEN ? THEN prompt ELSE COALESCE(recovery_prompt, prompt) END, "
                    "recovery_prompt = NULL, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                    "pending_launch_copilot_args = NULL, pending_launch_worktree_dir = NULL, "
                    "pending_delivery_key = NULL, "
                    "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                    "pending_closeout_delivery_key = NULL, pending_closeout_delivery_prompt = NULL, "
                    "pending_closeout_delivery_inbox_ids = NULL, "
                    "execution_key = NULL, updated_at = ? WHERE id = ?",
                    (
                        next_status.value,
                        eff_not_before,
                        1 if preserved_rejection else 0,
                        ts,
                        task_id,
                    ),
                )
                store._sync_legacy_task_fields_locked(
                    task_id, owner_session_id=None, lease_expires_at=None
                )
                audit_note = (
                    (
                        f"{detach_reason}:rejected_submission_session_lost:retained_worktree={retained_wt}"
                        if retained_wt
                        else f"{detach_reason}:rejected_submission_session_lost"
                    )
                    if preserved_rejection
                    else detach_reason
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=TaskStatusV2.CLAIMED.value,
                    to_status=next_status.value,
                    worker=worker,
                    note=audit_note,
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def reclaim_timed_out_round(
        self,
        task_id: str,
        *,
        supervisor_id: str,
        expected_attachment_id: int,
        expected_bridge_session_id: str,
        expected_attempt: int,
        expected_owner: str | None,
        reason: str = "review_timeout",
        max_attempts: int | None = None,
        retry_after: float = 30.0,
        now: float | None = None,
    ) -> bool:
        """Atomically tear down a timed-out round and either requeue or dead-letter the task."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                is_queued_resume = (
                    task is not None
                    and task.status is TaskStatusV2.QUEUED
                    and expected_owner is None
                    and task.owner is None
                    and task.resume_started_at is not None
                )
                if (
                    task is None
                    or (task.status not in HELD_STATUSES and not is_queued_resume)
                    or task.attempt != expected_attempt
                    or task.owner != expected_owner
                ):
                    store._conn.execute("COMMIT")
                    return False
                if not is_queued_resume:
                    still_expired = task.lease_until is not None and task.lease_until <= ts
                    if task.owner != supervisor_id and not still_expired:
                        store._conn.execute("COMMIT")
                        return False
                active = store._conn.execute(
                    "SELECT id, bridge_session_id, worktree_id FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if (
                    active is None
                    or int(active["id"]) != expected_attachment_id
                    or str(active["bridge_session_id"] or "") != expected_bridge_session_id
                ):
                    store._conn.execute("COMMIT")
                    return False
                if expected_bridge_session_id:
                    store._conn.execute(
                        "INSERT OR IGNORE INTO v2_session_cleanups "
                        "(dedup_key, task_id, bridge_session_id, repo, target, created_at, blocks_claim) "
                        "VALUES (?, ?, ?, ?, ?, ?, 1)",
                        (
                            f"timeout-stop:{task_id}:{expected_bridge_session_id}",
                            task_id,
                            expected_bridge_session_id,
                            task.repo,
                            task.target,
                            ts,
                        ),
                    )
                preserved_rejection = has_retained_rejection_for_session(
                    store._conn,
                    task_id,
                    expected_bridge_session_id,
                    attachment_id=expected_attachment_id,
                )
                retained_wt = (
                    str(active["worktree_id"])
                    if active["worktree_id"] is not None
                    else task.pending_worktree_id
                )
                if active["worktree_id"] is not None and not preserved_rejection:
                    store._conn.execute(
                        "INSERT OR IGNORE INTO v2_workspace_cleanups "
                        "(worktree_id, task_id, repo, target, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (str(active["worktree_id"]), task_id, task.repo, task.target, ts),
                    )
                store._conn.execute(
                    "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                    "WHERE id = ? AND detached_at IS NULL",
                    (ts, reason, expected_attachment_id),
                )
                store._conn.execute(
                    "UPDATE v2_task_refresh_requests SET phase = 'cancelled', "
                    "hold_detail = ?, sync_claim_owner = NULL, sync_claim_token = NULL, "
                    "sync_claim_expires_at = NULL, updated_at = ? "
                    "WHERE task_id = ? AND phase IN ('nudge_pending','nudge_sent','awaiting_park','syncing_worktree','resuming')",
                    (reason, ts, task_id),
                )
                next_failures = (
                    task.failure_count
                    if reason == "resume_max_attempts"
                    and max_attempts is not None
                    and task.failure_count >= max_attempts
                    else (task.failure_count + 1)
                )
                exhausted = preserved_rejection or (
                    max_attempts is not None and next_failures >= max_attempts
                )
                next_status = TaskStatusV2.DEAD_LETTER if exhausted else TaskStatusV2.QUEUED
                not_before = 0.0 if exhausted else (ts + max(0.0, float(retry_after)))
                store._conn.execute(
                    "UPDATE tasks SET status = ?, owner = NULL, lease_until = NULL, "
                    "claimed_at = NULL, round_started_at = NULL, resume_started_at = NULL, "
                    "parked_at = NULL, pickup_confirmed_at = NULL, not_before = ?, failure_count = ?, "
                    "prompt = CASE WHEN ? THEN prompt ELSE COALESCE(recovery_prompt, prompt) END, "
                    "recovery_prompt = NULL, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                    "pending_launch_copilot_args = NULL, pending_launch_worktree_dir = NULL, "
                    "pending_delivery_key = NULL, "
                    "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                    "pending_closeout_delivery_key = NULL, pending_closeout_delivery_prompt = NULL, "
                    "pending_closeout_delivery_inbox_ids = NULL, "
                    "execution_key = NULL, updated_at = ? WHERE id = ?",
                    (
                        next_status.value,
                        not_before,
                        next_failures,
                        1 if preserved_rejection else 0,
                        ts,
                        task_id,
                    ),
                )
                store._sync_legacy_task_fields_locked(
                    task_id, owner_session_id=None, lease_expires_at=None
                )
                if preserved_rejection:
                    audit_note = (
                        f"{reason}:rejected_submission_preserved:retained_worktree={retained_wt}"
                        if retained_wt
                        else f"{reason}:rejected_submission_preserved"
                    )
                else:
                    audit_note = f"{reason}:max_attempts" if exhausted else reason
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=next_status.value,
                    worker=expected_owner or supervisor_id,
                    note=audit_note,
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def reconcile_lost_submitted_attachment(
        self,
        task_id: str,
        *,
        expected_attachment_id: int,
        expected_bridge_session_id: str,
        detach_reason: str = "submitted_session_gone",
        now: float | None = None,
    ) -> bool:
        """Detach a gone Bridge session from a submitted task while preserving its retained workspace."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if (
                    task is None
                    or task.status is not TaskStatusV2.SUBMITTED
                    or not task.require_verification
                ):
                    store._conn.execute("COMMIT")
                    return False
                active = store._conn.execute(
                    "SELECT id, bridge_session_id, worktree_id FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if (
                    active is None
                    or int(active["id"]) != expected_attachment_id
                    or str(active["bridge_session_id"] or "") != expected_bridge_session_id
                ):
                    store._conn.execute("COMMIT")
                    return False
                retained_wt = (
                    str(active["worktree_id"])
                    if active["worktree_id"] is not None
                    else task.pending_worktree_id
                )
                store._conn.execute(
                    "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                    "WHERE id = ? AND detached_at IS NULL",
                    (ts, detach_reason, expected_attachment_id),
                )
                # Preserve tasks.updated_at and tasks.owner_session_id so an evaluator's
                # exact-submission confirm/reject optimistic lock stays valid and rejection
                # can transition cleanly to dead_letter while keeping the retained workspace.
                store._conn.execute(
                    "UPDATE tasks SET parked_at = COALESCE(parked_at, ?), "
                    "pending_worktree_id = COALESCE(pending_worktree_id, ?), "
                    "pending_closeout_delivery_key = NULL, "
                    "pending_closeout_delivery_prompt = NULL, "
                    "pending_closeout_delivery_inbox_ids = NULL "
                    "WHERE id = ? AND status = 'submitted'",
                    (ts, retained_wt, task_id),
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def reconcile_lost_submitted_closeout(
        self,
        task_id: str,
        *,
        supervisor_id: str,
        expected_attachment_id: int | None = None,
        expected_bridge_session_id: str | None = None,
        reason: str = "obsolete_submitted_session_gone",
        now: float | None = None,
    ) -> bool:
        """Close out an obsolete submitted task whose retained session is gone or closeout is undeliverable without discarding its workspace."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if (
                    task is None
                    or task.status is not TaskStatusV2.SUBMITTED
                    or not task.require_verification
                ):
                    store._conn.execute("COMMIT")
                    return False
                active = store._conn.execute(
                    "SELECT id, bridge_session_id, worktree_id FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if expected_attachment_id is not None:
                    if (
                        active is None
                        or int(active["id"]) != expected_attachment_id
                        or (
                            expected_bridge_session_id is not None
                            and str(active["bridge_session_id"] or "") != expected_bridge_session_id
                        )
                    ):
                        store._conn.execute("COMMIT")
                        return False
                elif active is not None:
                    store._conn.execute("COMMIT")
                    return False
                retained_wt = (
                    str(active["worktree_id"])
                    if active is not None and active["worktree_id"] is not None
                    else task.pending_worktree_id
                )
                if active is not None:
                    if reason == "closeout_delivery_terminal" and active["bridge_session_id"]:
                        store._conn.execute(
                            "INSERT OR IGNORE INTO v2_session_cleanups "
                            "(dedup_key, task_id, bridge_session_id, repo, target, created_at, blocks_claim) "
                            "VALUES (?, ?, ?, ?, ?, ?, 1)",
                            (
                                f"closeout-terminal-stop:{task_id}:{active['bridge_session_id']}",
                                task_id,
                                str(active["bridge_session_id"]),
                                task.repo,
                                task.target,
                                ts,
                            ),
                        )
                    store._conn.execute(
                        "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                        "WHERE id = ? AND detached_at IS NULL",
                        (ts, reason, int(active["id"])),
                    )
                store._conn.execute(
                    "UPDATE task_inbox SET consumed_at = ?, consumed_by = ? "
                    "WHERE task_id = ? AND kind = 'closeout' AND consumed_at IS NULL",
                    (ts, supervisor_id, task_id),
                )
                # Clear pending_worktree_id BEFORE transitioning to dead_letter so the
                # terminal trigger never enqueues destructive workspace cleanup on retained work.
                store._conn.execute(
                    "UPDATE tasks SET status = 'dead_letter', owner = NULL, lease_until = NULL, "
                    "claimed_at = NULL, round_started_at = NULL, resume_started_at = NULL, "
                    "parked_at = NULL, pickup_confirmed_at = NULL, not_before = 0.0, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                    "pending_launch_copilot_args = NULL, pending_launch_worktree_dir = NULL, "
                    "pending_delivery_key = NULL, pending_delivery_prompt = NULL, "
                    "pending_delivery_inbox_ids = NULL, "
                    "pending_closeout_delivery_key = NULL, pending_closeout_delivery_prompt = NULL, "
                    "pending_closeout_delivery_inbox_ids = NULL, "
                    "execution_key = NULL, updated_at = ? WHERE id = ?",
                    (ts, task_id),
                )
                store._sync_legacy_task_fields_locked(
                    task_id, owner_session_id=None, lease_expires_at=None
                )
                note = (
                    f"{reason}:retained_worktree={retained_wt}"
                    if retained_wt
                    else reason
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=TaskStatusV2.SUBMITTED.value,
                    to_status=TaskStatusV2.DEAD_LETTER.value,
                    worker=supervisor_id,
                    note=note,
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def record_parked_delivery_failure(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        retry_after: float,
        now: float | None = None,
    ) -> bool:
        """Durably record a retryable resume/delivery failure on a parked started task."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        not_before = ts + max(0.0, float(retry_after))
        with store._lock:
            cur = store._conn.execute(
                "UPDATE tasks SET failure_count = COALESCE(failure_count, 0) + 1, "
                "not_before = ?, resume_started_at = COALESCE(resume_started_at, ?), "
                "updated_at = ? "
                "WHERE id = ? AND status = 'started' AND parked_at IS NOT NULL "
                "AND owner = ? AND attempt = ?",
                (not_before, ts, ts, task_id, worker, expected_attempt),
            )
            return cur.rowcount > 0

    def update_attachment_session_id(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        expected_attachment_id: int,
        next_bridge_session_id: str,
        now: float | None = None,
    ) -> bool:
        """Persist a successor Bridge session ID after handoff without touching pending delivery fields."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        att_machine = store._resolve_attachment_machine()
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if (
                    task is None
                    or task.status not in HELD_STATUSES
                    or task.owner != worker
                    or task.attempt != expected_attempt
                ):
                    store._conn.execute("COMMIT")
                    return False
                att_row = store._conn.execute(
                    "SELECT id, bridge_session_id, worktree_id FROM task_attachments "
                    "WHERE id = ? AND task_id = ? AND detached_at IS NULL",
                    (expected_attachment_id, task_id),
                ).fetchone()
                if att_row is None:
                    store._conn.execute("COMMIT")
                    return False
                if str(att_row["bridge_session_id"] or "") == next_bridge_session_id:
                    store._conn.execute("COMMIT")
                    return True
                store._insert_attachment_locked(
                    task_id,
                    bridge_session_id=next_bridge_session_id,
                    worktree_id=(
                        str(att_row["worktree_id"])
                        if att_row["worktree_id"] is not None
                        else None
                    ),
                    detach_reason="handoff_successor",
                    ts=ts,
                    machine=att_machine,
                )
                store._sync_legacy_task_fields_locked(
                    task_id, owner_session_id=next_bridge_session_id
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def list_unattached_obsolete_submitted(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
        machine: str | None = None,
        labels: Sequence[str] | None = None,
        reject_labels: Sequence[str] | None = None,
        allow_owner: str | None = None,
    ) -> list[TaskRecordV2]:
        """List submitted tasks with pending closeout notices whose attachment is already gone."""
        store = cast("TaskStoreV2", self)
        from .store import _TASK_SELECT_COLS

        label_sql, label_params = build_label_filter_sql(
            labels, reject_labels=reject_labels, allow_owner=allow_owner, table_alias="tasks"
        )
        with store._lock:
            legacy_res_sql = no_active_legacy_reservation_sql(store._conn, "tasks")
            rows = store._conn.execute(
                f"SELECT {_TASK_SELECT_COLS} FROM tasks "  # noqa: S608
                "WHERE core_v2_managed = 1 "
                f"{legacy_res_sql}"
                "AND status = 'submitted' AND require_verification = 1 "
                "AND (? IS NULL OR repo = ?) "
                "AND (? IS NULL OR target IS NULL OR target = ?) "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM task_attachments a "
                "  WHERE a.task_id = tasks.id AND a.detached_at IS NULL"
                ") "
                "AND ("
                "  pending_closeout_delivery_key IS NOT NULL "
                "  OR EXISTS ("
                "    SELECT 1 FROM task_inbox i "
                "    WHERE i.task_id = tasks.id AND i.kind = 'closeout' AND i.consumed_at IS NULL"
                "  )"
                ") "
                f"{label_sql} "
                "ORDER BY updated_at ASC, id ASC",
                (repo, repo, target, target, *label_params),
            ).fetchall()
            return [
                task
                for r in rows
                if row_machine_matches((task := store._row_to_task(r)).target_machine, machine)
            ]

    def list_parked_started_tasks(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
        machine: str | None = None,
        labels: Sequence[str] | None = None,
        reject_labels: Sequence[str] | None = None,
        allow_owner: str | None = None,
    ) -> list[TaskRecordV2]:
        """List capacity-gated rejected submissions (``started`` with ``parked_at IS NOT NULL``)."""
        store = cast("TaskStoreV2", self)
        from .store import _TASK_SELECT_COLS

        label_sql, label_params = build_label_filter_sql(
            labels, reject_labels=reject_labels, allow_owner=allow_owner, table_alias="tasks"
        )
        with store._lock:
            legacy_res_sql = no_active_legacy_reservation_sql(store._conn, "tasks")
            rows = store._conn.execute(
                f"SELECT {_TASK_SELECT_COLS} FROM tasks "  # noqa: S608
                "WHERE core_v2_managed = 1 "
                f"{legacy_res_sql}"
                "AND status = 'started' AND parked_at IS NOT NULL "
                "AND (? IS NULL OR repo = ?) "
                "AND (? IS NULL OR target IS NULL OR target = ?) "
                "AND EXISTS ("
                "  SELECT 1 FROM task_attachments a "
                "  WHERE a.task_id = tasks.id AND a.detached_at IS NULL"
                ") "
                f"{label_sql} "
                "ORDER BY updated_at ASC, id ASC",
                (repo, repo, target, target, *label_params),
            ).fetchall()
            return [
                task
                for r in rows
                if row_machine_matches((task := store._row_to_task(r)).target_machine, machine)
            ]
