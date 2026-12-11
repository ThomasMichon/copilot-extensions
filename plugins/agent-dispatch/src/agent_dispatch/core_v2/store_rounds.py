"""Multi-round inbox steer, resume, wake, closeout, and timeout mixin for ``TaskStoreV2``."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, cast

from .models import (
    CONCLUDED_STATUSES,
    HELD_STATUSES,
    AttachmentV2,
    CloseoutOutcome,
    InboxEntryV2,
    LeaseOwnershipError,
    TaskRecordV2,
    TaskStatusV2,
    TaskStoreError,
    WakeOrUpdateOutcome,
    normalize_labels,
)

if TYPE_CHECKING:
    from .store import TaskStoreV2


def _row_to_inbox(row: sqlite3.Row) -> InboxEntryV2:
    return InboxEntryV2(
        id=int(row["id"]),
        task_id=str(row["task_id"]),
        kind=str(row["kind"]),
        sender=str(row["sender"]) if row["sender"] is not None else None,
        body=str(row["body"]),
        created_at=float(row["created_at"]),
        consumed_at=float(row["consumed_at"]) if row["consumed_at"] is not None else None,
        consumed_by=str(row["consumed_by"]) if row["consumed_by"] is not None else None,
    )


class _StoreRoundsMixin:
    """Multi-round wake/steer, resume start, obsolete closeout, and timeout reclamation."""

    def peek_unconsumed_inbox(self, task_id: str) -> list[InboxEntryV2]:
        """Read unconsumed inbox messages for ``task_id`` without consuming them."""
        store = cast("TaskStoreV2", self)
        with store._lock:
            rows = store._conn.execute(
                "SELECT id, task_id, kind, sender, body, created_at, consumed_at, consumed_by "
                "FROM task_inbox WHERE task_id = ? AND consumed_at IS NULL ORDER BY id ASC",
                (task_id,),
            ).fetchall()
            return [_row_to_inbox(r) for r in rows]

    def mark_inbox_consumed(
        self,
        task_id: str,
        worker: str,
        *,
        entry_ids: Sequence[int],
        expected_attempt: int | None = None,
        now: float | None = None,
    ) -> int:
        """Atomically mark specific inbox entry IDs consumed by the current task owner."""
        store = cast("TaskStoreV2", self)
        ids = [int(eid) for eid in entry_ids]
        if not ids:
            return 0
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if task.status not in HELD_STATUSES or task.owner != worker:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} is owned by {task.owner!r}, not {worker!r}"
                    )
                if expected_attempt is not None and task.attempt != expected_attempt:
                    raise LeaseOwnershipError(
                        f"Stale attempt {expected_attempt} for task {task_id!r} "
                        f"(current {task.attempt})"
                    )
                placeholders = ",".join("?" for _ in ids)
                cur = store._conn.execute(
                    f"UPDATE task_inbox SET consumed_at = ?, consumed_by = ? "  # noqa: S608
                    f"WHERE task_id = ? AND consumed_at IS NULL AND id IN ({placeholders})",
                    [ts, worker, task_id, *ids],
                )
                store._conn.execute("COMMIT")
                return int(cur.rowcount)
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def record_pending_delivery(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        delivery_key: str,
        delivery_prompt: str,
        inbox_ids: Sequence[int] = (),
        mark_launch_attempted: bool = False,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Persist a frozen idempotent delivery key & prompt BEFORE calling Bridge.

        If a delivery key is already persisted on ``task_id``, preserves it intact so
        retries after a lost HTTP response replay the exact same key and payload.
        """
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        ids_json = json.dumps([int(eid) for eid in inbox_ids], separators=(",", ":"))
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if (
                    task.status not in HELD_STATUSES
                    or task.owner != worker
                    or task.attempt != expected_attempt
                ):
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} ownership changed before delivery persistence"
                    )
                if task.pending_delivery_key is not None:
                    if mark_launch_attempted and not task.pending_launch_attempted:
                        store._conn.execute(
                            "UPDATE tasks SET pending_launch_attempted = 1, updated_at = ? WHERE id = ?",
                            (ts, task_id),
                        )
                        task = store._select_task(task_id)
                        if task is None:
                            raise KeyError(f"Task {task_id!r} not found")
                    store._conn.execute("COMMIT")
                    return task
                store._conn.execute(
                    "UPDATE tasks SET pending_delivery_key = ?, pending_delivery_prompt = ?, "
                    "pending_delivery_inbox_ids = ?, "
                    "pending_launch_attempted = CASE WHEN ? THEN 1 ELSE pending_launch_attempted END, "
                    "updated_at = ? WHERE id = ?",
                    (
                        delivery_key,
                        delivery_prompt,
                        ids_json,
                        1 if mark_launch_attempted else 0,
                        ts,
                        task_id,
                    ),
                )
                updated = store._select_task(task_id)
                store._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return updated
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def complete_pending_delivery(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        expected_delivery_key: str,
        expected_attachment_id: int | None = None,
        next_bridge_session_id: str | None = None,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Atomically consume the persisted delivery's inbox IDs and transfer attachment if handed off."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if (
                    task.status not in HELD_STATUSES
                    or task.owner != worker
                    or task.attempt != expected_attempt
                ):
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} ownership changed before completing delivery"
                    )
                if task.pending_delivery_key != expected_delivery_key:
                    raise LeaseOwnershipError(
                        f"Delivery key mismatch for task {task_id!r}: "
                        f"{task.pending_delivery_key!r} != {expected_delivery_key!r}"
                    )
                if expected_attachment_id is not None:
                    att_row = store._conn.execute(
                        "SELECT id, bridge_session_id, worktree_id FROM task_attachments "
                        "WHERE id = ? AND task_id = ? AND detached_at IS NULL",
                        (expected_attachment_id, task_id),
                    ).fetchone()
                    if att_row is None:
                        raise LeaseOwnershipError(
                            f"Active attachment {expected_attachment_id} missing for task {task_id!r}"
                        )
                    if (
                        next_bridge_session_id
                        and next_bridge_session_id != str(att_row["bridge_session_id"] or "")
                    ):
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
                        )
                ids = list(task.pending_delivery_inbox_ids)
                if ids:
                    placeholders = ",".join("?" for _ in ids)
                    store._conn.execute(
                        f"UPDATE task_inbox SET consumed_at = ?, consumed_by = ? "  # noqa: S608
                        f"WHERE task_id = ? AND consumed_at IS NULL AND id IN ({placeholders})",
                        [ts, worker, task_id, *ids],
                    )
                store._conn.execute(
                    "UPDATE tasks SET round_started_at = ?, pending_delivery_key = NULL, "
                    "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (ts, ts, task_id),
                )
                updated = store._select_task(task_id)
                store._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return updated
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def start_resumed_task(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        expected_attachment_id: int,
        consumed_inbox_ids: Sequence[int] = (),
        next_bridge_session_id: str | None = None,
        now: float | None = None,
    ) -> tuple[TaskRecordV2, AttachmentV2]:
        """Atomically start a claimed task on its existing attachment and consume delivered inbox items."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        ids = [int(eid) for eid in consumed_inbox_ids]
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if (
                    task.status not in HELD_STATUSES
                    or task.owner != worker
                    or task.attempt != expected_attempt
                ):
                    raise LeaseOwnershipError(
                        f"Stale resume rejected for task {task_id!r}: "
                        f"owner={task.owner!r} attempt={task.attempt}"
                    )
                att_row = store._conn.execute(
                    "SELECT id, task_id, bridge_session_id, worktree_id, attached_at, "
                    "detached_at, detach_reason FROM task_attachments "
                    "WHERE id = ? AND task_id = ? AND detached_at IS NULL",
                    (expected_attachment_id, task_id),
                ).fetchone()
                if att_row is None:
                    raise LeaseOwnershipError(
                        f"Active attachment {expected_attachment_id} missing for task {task_id!r}"
                    )
                if (
                    next_bridge_session_id
                    and next_bridge_session_id != str(att_row["bridge_session_id"] or "")
                ):
                    att = store._insert_attachment_locked(
                        task_id,
                        bridge_session_id=next_bridge_session_id,
                        worktree_id=(
                            str(att_row["worktree_id"])
                            if att_row["worktree_id"] is not None
                            else None
                        ),
                        detach_reason="handoff_successor",
                        ts=ts,
                    )
                else:
                    att = store._row_to_attachment(att_row)
                if ids:
                    placeholders = ",".join("?" for _ in ids)
                    store._conn.execute(
                        f"UPDATE task_inbox SET consumed_at = ?, consumed_by = ? "  # noqa: S608
                        f"WHERE task_id = ? AND consumed_at IS NULL AND id IN ({placeholders})",
                        [ts, worker, task_id, *ids],
                    )
                from_status = task.status.value
                store._conn.execute(
                    "UPDATE tasks SET status = 'started', claimed_at = NULL, "
                    "round_started_at = ?, resume_started_at = NULL, parked_at = NULL, "
                    "prompt = COALESCE(recovery_prompt, prompt), recovery_prompt = NULL, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_delivery_key = NULL, "
                    "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                    "updated_at = ? WHERE id = ?",
                    (ts, ts, task_id),
                )
                if from_status == TaskStatusV2.CLAIMED.value:
                    store._audit(
                        task_id,
                        ts=ts,
                        from_status=from_status,
                        to_status=TaskStatusV2.STARTED.value,
                        worker=worker,
                        note="resume_start",
                    )
                updated = store._select_task(task_id)
                store._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return updated, att
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def update_or_wake_task(
        self,
        *,
        repo: str,
        dedup_key: str,
        prompt: str | None = None,
        payload: Mapping[str, Any] | None = None,
        steer_body: str | None = None,
        sender: str | None = None,
        title: str | None = None,
        labels: Sequence[str] | None = None,
        evaluator_ref: str | None = None,
        exclusive_key: str | None = None,
        now: float | None = None,
    ) -> WakeOrUpdateOutcome | None:
        """Update a queued task in place, wake a suspended task, or steer an active task.

        Returns ``None`` when no active task currently occupies ``(repo, dedup_key)``.
        """
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._find_active_dedup_occupant(repo, dedup_key)
                if task is None:
                    store._conn.execute("COMMIT")
                    return None
                if task.status is TaskStatusV2.SUBMITTED:
                    store._conn.execute("COMMIT")
                    return WakeOrUpdateOutcome(task=task, action="unchanged")

                in_flight_active = task.status in HELD_STATUSES or (
                    task.status is TaskStatusV2.QUEUED
                    and task.pending_dedup_key is not None
                    and task.pending_launch_attempted
                )
                has_pending_cleanup = (
                    store._conn.execute(
                        "SELECT 1 FROM v2_session_cleanups "
                        "WHERE task_id = ? AND blocks_claim = 1 LIMIT 1",
                        (task.id,),
                    ).fetchone()
                    is not None
                )
                active_att = store._conn.execute(
                    "SELECT bridge_session_id FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                    (task.id,),
                ).fetchone()
                att_sid = (
                    str(active_att["bridge_session_id"])
                    if active_att is not None and active_att["bridge_session_id"]
                    else None
                )
                unparked_suspended = (
                    task.status in (TaskStatusV2.SUSPENDED, TaskStatusV2.QUEUED)
                    and task.parked_at is None
                    and att_sid is not None
                )
                if (
                    exclusive_key is not None
                    and exclusive_key != task.exclusive_key
                    and (in_flight_active or has_pending_cleanup or unparked_suspended)
                ):
                    raise TaskStoreError(
                        f"Cannot change exclusive_key on active, unparked, or teardown-pending task {task.id!r}"
                    )

                # Preserve the immutable creation_prompt while an unattached keyed
                # launch is in flight or backing off for replay, persisting the newer
                # prompt separately in recovery_prompt and queueing the update in
                # task_inbox so neither replay nor post-consumption recovery loses it.
                preserve_creation_prompt = (
                    att_sid is None
                    and task.pending_dedup_key is not None
                    and (task.status in HELD_STATUSES or task.pending_launch_attempted)
                )
                next_prompt = (
                    task.prompt
                    if preserve_creation_prompt
                    else (prompt if prompt is not None else task.prompt)
                )
                next_recovery_prompt = (
                    (prompt if prompt is not None else task.recovery_prompt)
                    if preserve_creation_prompt
                    else (None if prompt is not None else task.recovery_prompt)
                )
                next_payload = dict(payload) if payload is not None else dict(task.payload)
                next_title = title if title is not None else task.title
                next_labels = normalize_labels(labels) if labels is not None else task.labels
                next_evaluator = evaluator_ref if evaluator_ref is not None else task.evaluator_ref
                next_exclusive = exclusive_key if exclusive_key is not None else task.exclusive_key
                payload_json = json.dumps(next_payload, sort_keys=True, separators=(",", ":"))
                labels_json = json.dumps(list(next_labels), separators=(",", ":"))

                inbox_entry: InboxEntryV2 | None = None
                effective_steer = steer_body if steer_body is not None else prompt

                if task.status in (TaskStatusV2.PROPOSED, TaskStatusV2.QUEUED):
                    store._conn.execute(
                        "UPDATE tasks SET prompt = ?, recovery_prompt = ?, payload = ?, "
                        "title = ?, labels = ?, evaluator_ref = ?, exclusive_key = ?, "
                        "updated_at = ? WHERE id = ?",
                        (
                            next_prompt,
                            next_recovery_prompt,
                            payload_json,
                            next_title,
                            labels_json,
                            next_evaluator,
                            next_exclusive,
                            ts,
                            task.id,
                        ),
                    )
                    if (att_sid is not None or preserve_creation_prompt) and effective_steer:
                        cur = store._conn.execute(
                            "INSERT INTO task_inbox (task_id, kind, sender, body, created_at) "
                            "VALUES (?, 'head_update', ?, ?, ?)",
                            (task.id, sender, effective_steer, ts),
                        )
                        inbox_entry = InboxEntryV2(
                            id=int(cur.lastrowid or 0),
                            task_id=task.id,
                            kind="head_update",
                            sender=sender,
                            body=effective_steer,
                            created_at=ts,
                            consumed_at=None,
                            consumed_by=None,
                        )
                    store._audit(
                        task.id,
                        ts=ts,
                        from_status=task.status.value,
                        to_status=task.status.value,
                        worker=sender,
                        note="emitter_update_queued",
                    )
                    action = "updated_queued"
                elif task.status is TaskStatusV2.SUSPENDED:
                    body_text = effective_steer or next_prompt or "head_update"
                    cur = store._conn.execute(
                        "INSERT INTO task_inbox (task_id, kind, sender, body, created_at) "
                        "VALUES (?, 'head_update', ?, ?, ?)",
                        (task.id, sender, body_text, ts),
                    )
                    inbox_entry = InboxEntryV2(
                        id=int(cur.lastrowid or 0),
                        task_id=task.id,
                        kind="head_update",
                        sender=sender,
                        body=body_text,
                        created_at=ts,
                        consumed_at=None,
                        consumed_by=None,
                    )
                    store._conn.execute(
                        "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                        "suspended_at = NULL, resume_started_at = NULL, "
                        "suspend_reason = NULL, not_before = 0.0, pending_dedup_key = NULL, "
                        "pending_worktree_id = NULL, pending_launch_attempted = 0, prompt = ?, "
                        "recovery_prompt = NULL, payload = ?, title = ?, labels = ?, "
                        "evaluator_ref = ?, exclusive_key = ?, updated_at = ? WHERE id = ?",
                        (
                            next_prompt,
                            payload_json,
                            next_title,
                            labels_json,
                            next_evaluator,
                            next_exclusive,
                            ts,
                            task.id,
                        ),
                    )
                    store._audit(
                        task.id,
                        ts=ts,
                        from_status=TaskStatusV2.SUSPENDED.value,
                        to_status=TaskStatusV2.QUEUED.value,
                        worker=sender,
                        note="wake_head_update",
                    )
                    action = "woke_suspended"
                else:
                    # CLAIMED or STARTED
                    body_text = effective_steer or next_prompt or "head_update"
                    cur = store._conn.execute(
                        "INSERT INTO task_inbox (task_id, kind, sender, body, created_at) "
                        "VALUES (?, 'head_update', ?, ?, ?)",
                        (task.id, sender, body_text, ts),
                    )
                    inbox_entry = InboxEntryV2(
                        id=int(cur.lastrowid or 0),
                        task_id=task.id,
                        kind="head_update",
                        sender=sender,
                        body=body_text,
                        created_at=ts,
                        consumed_at=None,
                        consumed_by=None,
                    )
                    store._conn.execute(
                        "UPDATE tasks SET prompt = ?, recovery_prompt = ?, payload = ?, "
                        "title = ?, labels = ?, evaluator_ref = ?, exclusive_key = ?, "
                        "updated_at = ? WHERE id = ?",
                        (
                            next_prompt,
                            next_recovery_prompt,
                            payload_json,
                            next_title,
                            labels_json,
                            next_evaluator,
                            next_exclusive,
                            ts,
                            task.id,
                        ),
                    )
                    store._audit(
                        task.id,
                        ts=ts,
                        from_status=task.status.value,
                        to_status=task.status.value,
                        worker=sender,
                        note="steer_head_update",
                    )
                    action = "steered_active"

                updated = store._select_task(task.id)
                store._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task.id!r} not found")
                return WakeOrUpdateOutcome(
                    task=updated,
                    action=action,
                    inbox_entry=inbox_entry,
                    bridge_session_id=att_sid,
                )
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def wake_or_abandon_obsolete(
        self,
        task_id: str,
        *,
        reason: str = "obsolete",
        closeout_prompt: str | None = None,
        sender: str | None = None,
        now: float | None = None,
    ) -> CloseoutOutcome:
        """Abandon an untouched obsolete task, or wake/steer its attached session to close out."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if task.status in CONCLUDED_STATUSES:
                    store._conn.execute("COMMIT")
                    return CloseoutOutcome(task=task, action="already_concluded")

                active_att = store._conn.execute(
                    "SELECT bridge_session_id FROM task_attachments "
                    "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                    (task_id,),
                ).fetchone()
                att_sid = (
                    str(active_att["bridge_session_id"])
                    if active_att is not None and active_att["bridge_session_id"]
                    else None
                )

                uncertain_launch = bool(
                    task.pending_launch_attempted and task.pending_dedup_key is not None
                )
                if (
                    att_sid is None
                    and not uncertain_launch
                    and task.status
                    in (
                        TaskStatusV2.PROPOSED,
                        TaskStatusV2.QUEUED,
                        TaskStatusV2.SUSPENDED,
                    )
                ):
                    if task.pending_worktree_id:
                        store._conn.execute(
                            "INSERT OR IGNORE INTO v2_workspace_cleanups "
                            "(worktree_id, task_id, repo, target, created_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (task.pending_worktree_id, task_id, task.repo, task.target, ts),
                        )
                    if task.pending_dedup_key:
                        store._conn.execute(
                            "INSERT OR IGNORE INTO v2_session_cleanups "
                            "(dedup_key, task_id, bridge_session_id, repo, target, created_at) "
                            "VALUES (?, ?, NULL, ?, ?, ?)",
                            (task.pending_dedup_key, task_id, task.repo, task.target, ts),
                        )
                        if not task.pending_worktree_id:
                            store._conn.execute(
                                "INSERT OR IGNORE INTO v2_workspace_key_cleanups "
                                "(dedup_key, task_id, repo, target, created_at) "
                                "VALUES (?, ?, ?, ?, ?)",
                                (task.pending_dedup_key, task_id, task.repo, task.target, ts),
                            )
                    store._conn.execute(
                        "UPDATE tasks SET status = 'abandoned', owner = NULL, lease_until = NULL, "
                        "round_started_at = NULL, suspended_at = NULL, suspend_reason = NULL, "
                        "not_before = 0.0, pending_dedup_key = NULL, pending_worktree_id = NULL, "
                        "pending_launch_attempted = 0, updated_at = ? WHERE id = ?",
                        (ts, task_id),
                    )
                    store._audit(
                        task_id,
                        ts=ts,
                        from_status=task.status.value,
                        to_status=TaskStatusV2.ABANDONED.value,
                        worker=sender,
                        note=f"obsolete:{reason}",
                    )
                    updated = store._select_task(task_id)
                    store._conn.execute("COMMIT")
                    if updated is None:
                        raise KeyError(f"Task {task_id!r} not found")
                    return CloseoutOutcome(task=updated, action="abandoned_untouched")

                merged_payload = dict(task.payload)
                merged_payload["obsolete"] = True
                merged_payload["obsolete_reason"] = reason
                payload_json = json.dumps(merged_payload, sort_keys=True, separators=(",", ":"))
                prompt_text = (
                    closeout_prompt
                    or f"Task is obsolete ({reason}). Clean up any disposable workspace and submit."
                )
                cur = store._conn.execute(
                    "INSERT INTO task_inbox (task_id, kind, sender, body, created_at) "
                    "VALUES (?, 'closeout', ?, ?, ?)",
                    (task_id, sender, prompt_text, ts),
                )
                entry = InboxEntryV2(
                    id=int(cur.lastrowid or 0),
                    task_id=task_id,
                    kind="closeout",
                    sender=sender,
                    body=prompt_text,
                    created_at=ts,
                    consumed_at=None,
                    consumed_by=None,
                )
                if task.status is TaskStatusV2.SUSPENDED:
                    store._conn.execute(
                        "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                        "suspended_at = NULL, resume_started_at = NULL, "
                        "suspend_reason = NULL, not_before = 0.0, pending_dedup_key = NULL, "
                        "pending_worktree_id = NULL, pending_launch_attempted = 0, prompt = ?, "
                        "recovery_prompt = NULL, payload = ?, updated_at = ? WHERE id = ?",
                        (prompt_text, payload_json, ts, task_id),
                    )
                    store._audit(
                        task_id,
                        ts=ts,
                        from_status=TaskStatusV2.SUSPENDED.value,
                        to_status=TaskStatusV2.QUEUED.value,
                        worker=sender,
                        note=f"wake_closeout:{reason}",
                    )
                    action = "woke_for_closeout"
                else:
                    store._conn.execute(
                        "UPDATE tasks SET payload = ?, recovery_prompt = ?, updated_at = ? WHERE id = ?",
                        (payload_json, prompt_text, ts, task_id),
                    )
                    store._audit(
                        task_id,
                        ts=ts,
                        from_status=task.status.value,
                        to_status=task.status.value,
                        worker=sender,
                        note=f"steer_closeout:{reason}",
                    )
                    action = "steered_for_closeout"

                updated = store._select_task(task_id)
                store._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return CloseoutOutcome(
                    task=updated,
                    action=action,
                    inbox_entry=entry,
                    bridge_session_id=att_sid,
                )
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def mark_suspended_parked(
        self,
        task_id: str,
        *,
        expected_attempt: int,
        now: float | None = None,
    ) -> bool:
        """Record that a suspended task's Bridge session is parked, freeing its slot and exclusive_key."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            cur = store._conn.execute(
                "UPDATE tasks SET parked_at = COALESCE(parked_at, ?), updated_at = ? "
                "WHERE id = ? AND status = 'suspended' AND attempt = ? AND parked_at IS NULL",
                (ts, ts, task_id, expected_attempt),
            )
            return cur.rowcount > 0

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
                    "UPDATE tasks SET parked_at = COALESCE(parked_at, ?), updated_at = ? "
                    "WHERE id = ? AND status = 'suspended'",
                    (ts, ts, task_id),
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
                    "pending_launch_attempted = 0, pending_delivery_key = NULL, "
                    "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                    "execution_key = NULL, updated_at = ? WHERE id = ?",
                    (not_before, ts, task_id),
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
                    "parked_at = NULL, not_before = ?, "
                    "prompt = COALESCE(recovery_prompt, prompt), recovery_prompt = NULL, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_delivery_key = NULL, "
                    "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                    "execution_key = NULL, updated_at = ? WHERE id = ?",
                    (next_status.value, not_before, ts, task_id),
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

