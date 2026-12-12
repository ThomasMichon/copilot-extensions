"""Lost-attachment and round-timeout reclamation mixin for ``TaskStoreV2``."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, cast

from .models import HELD_STATUSES, TaskStatusV2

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
                if active["worktree_id"] is not None:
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
                    "SELECT id, worktree_id FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                if active is None or int(active["id"]) != expected_attachment_id:
                    store._conn.execute("COMMIT")
                    return False
                if active["worktree_id"] is not None:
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
                store._conn.execute(
                    "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                    "claimed_at = NULL, round_started_at = NULL, resume_started_at = NULL, "
                    "parked_at = NULL, not_before = ?, "
                    "prompt = COALESCE(recovery_prompt, prompt), recovery_prompt = NULL, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                    "pending_delivery_key = NULL, "
                    "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                    "pending_closeout_delivery_key = NULL, pending_closeout_delivery_prompt = NULL, "
                    "pending_closeout_delivery_inbox_ids = NULL, "
                    "execution_key = NULL, updated_at = ? WHERE id = ?",
                    (not_before, ts, task_id),
                )
                store._sync_legacy_task_fields_locked(
                    task_id, owner_session_id=None, lease_expires_at=None
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=TaskStatusV2.CLAIMED.value,
                    to_status=TaskStatusV2.QUEUED.value,
                    worker=worker,
                    note=detach_reason,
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
                if active["worktree_id"] is not None:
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
                exhausted = max_attempts is not None and task.attempt >= max_attempts
                next_status = TaskStatusV2.DEAD_LETTER if exhausted else TaskStatusV2.QUEUED
                not_before = 0.0 if exhausted else (ts + max(0.0, float(retry_after)))
                store._conn.execute(
                    "UPDATE tasks SET status = ?, owner = NULL, lease_until = NULL, "
                    "claimed_at = NULL, round_started_at = NULL, resume_started_at = NULL, "
                    "parked_at = NULL, pickup_confirmed_at = NULL, not_before = ?, "
                    "prompt = COALESCE(recovery_prompt, prompt), recovery_prompt = NULL, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                    "pending_delivery_key = NULL, "
                    "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                    "pending_closeout_delivery_key = NULL, pending_closeout_delivery_prompt = NULL, "
                    "pending_closeout_delivery_inbox_ids = NULL, "
                    "execution_key = NULL, updated_at = ? WHERE id = ?",
                    (next_status.value, not_before, ts, task_id),
                )
                store._sync_legacy_task_fields_locked(
                    task_id, owner_session_id=None, lease_expires_at=None
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=next_status.value,
                    worker=expected_owner or supervisor_id,
                    note=f"{reason}:max_attempts" if exhausted else reason,
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise
