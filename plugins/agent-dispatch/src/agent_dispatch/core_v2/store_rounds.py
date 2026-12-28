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

    @staticmethod
    def _check_delivery_fence(
        task: TaskRecordV2,
        worker: str,
        *,
        expected_attempt: int,
        allow_submitted_closeout: bool,
        phase: str,
    ) -> None:
        if task.attempt != expected_attempt:
            raise LeaseOwnershipError(f"Task {task.id!r} attempt changed before {phase}")
        if allow_submitted_closeout and task.status is TaskStatusV2.SUBMITTED and task.require_verification:
            return
        if task.status not in HELD_STATUSES or task.owner != worker:
            raise LeaseOwnershipError(f"Task {task.id!r} ownership changed before {phase}")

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
        expected_attachment_id: int | None = None,
        allow_submitted_closeout: bool = False,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Persist a frozen idempotent delivery key & prompt BEFORE calling Bridge."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        ids_json = json.dumps([int(eid) for eid in inbox_ids], separators=(",", ":"))
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                self._check_delivery_fence(
                    task,
                    worker,
                    expected_attempt=expected_attempt,
                    allow_submitted_closeout=allow_submitted_closeout,
                    phase="delivery persistence",
                )
                if expected_attachment_id is not None:
                    att_ok = store._conn.execute(
                        "SELECT 1 FROM task_attachments "
                        "WHERE id = ? AND task_id = ? AND detached_at IS NULL LIMIT 1",
                        (expected_attachment_id, task_id),
                    ).fetchone()
                    if att_ok is None:
                        raise LeaseOwnershipError(
                            f"Active attachment {expected_attachment_id} missing for task {task_id!r}"
                        )
                if task.pending_delivery_key is not None:
                    if mark_launch_attempted and not task.pending_launch_attempted:
                        store._conn.execute(
                            "UPDATE tasks SET pending_launch_attempted = 1, "
                            "resume_started_at = COALESCE(resume_started_at, ?), "
                            "updated_at = ? WHERE id = ?",
                            (ts, ts, task_id),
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
                    "resume_started_at = CASE WHEN ? THEN COALESCE(resume_started_at, ?) ELSE resume_started_at END, "
                    "updated_at = ? WHERE id = ?",
                    (
                        delivery_key,
                        delivery_prompt,
                        ids_json,
                        1 if mark_launch_attempted else 0,
                        1 if mark_launch_attempted else 0,
                        ts,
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
        allow_submitted_closeout: bool = False,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Atomically consume the persisted delivery's inbox IDs and transfer attachment if handed off."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        att_machine = store._resolve_attachment_machine() if next_bridge_session_id else None
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                self._check_delivery_fence(
                    task,
                    worker,
                    expected_attempt=expected_attempt,
                    allow_submitted_closeout=allow_submitted_closeout,
                    phase="completing delivery",
                )
                if task.pending_delivery_key != expected_delivery_key:
                    raise LeaseOwnershipError(
                        f"Delivery key mismatch for task {task_id!r}: "
                        f"{task.pending_delivery_key!r} != {expected_delivery_key!r}"
                    )
                effective_sid: str | None = None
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
                    effective_sid = str(att_row["bridge_session_id"] or "") or None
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
                            machine=att_machine,
                        )
                        effective_sid = next_bridge_session_id
                ids = list(task.pending_delivery_inbox_ids)
                if ids:
                    placeholders = ",".join("?" for _ in ids)
                    store._conn.execute(
                        f"UPDATE task_inbox SET consumed_at = ?, consumed_by = ? "  # noqa: S608
                        f"WHERE task_id = ? AND consumed_at IS NULL AND id IN ({placeholders})",
                        [ts, worker, task_id, *ids],
                    )
                if allow_submitted_closeout and task.status is TaskStatusV2.SUBMITTED:
                    store._conn.execute(
                        "UPDATE tasks SET pending_delivery_key = NULL, "
                        "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                        "updated_at = ? WHERE id = ?",
                        (ts, task_id),
                    )
                else:
                    store._conn.execute(
                        "UPDATE tasks SET round_started_at = ?, parked_at = NULL, "
                        "resume_started_at = NULL, not_before = 0.0, "
                        "pending_launch_attempted = 0, "
                        "pending_delivery_key = NULL, "
                        "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                        "updated_at = ? WHERE id = ?",
                        (ts, ts, task_id),
                    )
                if effective_sid:
                    store._sync_legacy_task_fields_locked(task_id, owner_session_id=effective_sid)
                updated = store._select_task(task_id)
                store._conn.execute("COMMIT")
                if updated is None:
                    raise KeyError(f"Task {task_id!r} not found")
                return updated
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def record_pending_closeout_delivery(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        delivery_key: str,
        delivery_prompt: str,
        inbox_ids: Sequence[int] = (),
        expected_attachment_id: int | None = None,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Persist a closeout-only delivery key/prompt independently of ordinary ``pending_delivery_*``."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        ids_json = json.dumps([int(eid) for eid in inbox_ids], separators=(",", ":"))
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                self._check_delivery_fence(
                    task,
                    worker,
                    expected_attempt=expected_attempt,
                    allow_submitted_closeout=True,
                    phase="closeout delivery persistence",
                )
                if expected_attachment_id is not None:
                    att_ok = store._conn.execute(
                        "SELECT 1 FROM task_attachments "
                        "WHERE id = ? AND task_id = ? AND detached_at IS NULL LIMIT 1",
                        (expected_attachment_id, task_id),
                    ).fetchone()
                    if att_ok is None:
                        raise LeaseOwnershipError(
                            f"Active attachment {expected_attachment_id} missing for task {task_id!r}"
                        )
                if task.pending_closeout_delivery_key is not None:
                    store._conn.execute("COMMIT")
                    return task
                store._conn.execute(
                    "UPDATE tasks SET pending_closeout_delivery_key = ?, "
                    "pending_closeout_delivery_prompt = ?, "
                    "pending_closeout_delivery_inbox_ids = ?, updated_at = ? WHERE id = ?",
                    (delivery_key, delivery_prompt, ids_json, ts, task_id),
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

    def complete_pending_closeout_delivery(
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
        """Consume only the persisted closeout inbox IDs without disturbing ordinary ``pending_delivery_*``."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        att_machine = store._resolve_attachment_machine() if next_bridge_session_id else None
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                self._check_delivery_fence(
                    task,
                    worker,
                    expected_attempt=expected_attempt,
                    allow_submitted_closeout=True,
                    phase="completing closeout delivery",
                )
                if task.pending_closeout_delivery_key != expected_delivery_key:
                    raise LeaseOwnershipError(
                        f"Closeout delivery key mismatch for task {task_id!r}: "
                        f"{task.pending_closeout_delivery_key!r} != {expected_delivery_key!r}"
                    )
                effective_sid: str | None = None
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
                    effective_sid = str(att_row["bridge_session_id"] or "") or None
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
                            machine=att_machine,
                        )
                        effective_sid = next_bridge_session_id
                ids = list(task.pending_closeout_delivery_inbox_ids)
                if ids:
                    placeholders = ",".join("?" for _ in ids)
                    store._conn.execute(
                        f"UPDATE task_inbox SET consumed_at = ?, consumed_by = ? "  # noqa: S608
                        f"WHERE task_id = ? AND kind = 'closeout' AND consumed_at IS NULL "
                        f"AND id IN ({placeholders})",
                        [ts, worker, task_id, *ids],
                    )
                store._conn.execute(
                    "UPDATE tasks SET parked_at = NULL, pending_closeout_delivery_key = NULL, "
                    "pending_closeout_delivery_prompt = NULL, "
                    "pending_closeout_delivery_inbox_ids = NULL, updated_at = ? WHERE id = ?",
                    (ts, task_id),
                )
                if effective_sid:
                    store._sync_legacy_task_fields_locked(task_id, owner_session_id=effective_sid)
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
        att_machine = store._resolve_attachment_machine() if next_bridge_session_id else None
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
                        machine=att_machine,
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
                    "pickup_confirmed_at = NULL, "
                    "prompt = COALESCE(recovery_prompt, prompt), recovery_prompt = NULL, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                    "pending_launch_copilot_args = NULL, pending_launch_worktree_dir = NULL, "
                    "pending_delivery_key = NULL, "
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
                # Atomically settle any matching cooperative refresh awaiting this resume so
                # a crash right after start_resumed_task() commits cannot strand or cancel it.
                rr = store._conn.execute(
                    "SELECT request_id, resume_inbox_id FROM v2_task_refresh_requests "
                    "WHERE task_id = ? AND phase = 'resuming'",
                    (task_id,),
                ).fetchone()
                if rr is not None and (
                    rr["resume_inbox_id"] is None or int(rr["resume_inbox_id"]) in ids
                ):
                    store._conn.execute(
                        "UPDATE v2_task_refresh_requests SET phase = 'completed', "
                        "attempt = ?, updated_at = ? WHERE task_id = ? AND request_id = ?",
                        (task.attempt, ts, task_id, str(rr["request_id"])),
                    )
                    store._audit(
                        task_id,
                        ts=ts,
                        from_status=TaskStatusV2.STARTED.value,
                        to_status=TaskStatusV2.STARTED.value,
                        worker="agent-dispatch-refresh",
                        note=f"refresh_completed:{rr['request_id']}",
                    )
                store._sync_legacy_task_fields_locked(
                    task_id,
                    owner_session_id=att.bridge_session_id,
                    lease_expires_at=task.lease_until,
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
                restricted = in_flight_active or has_pending_cleanup or unparked_suspended
                if exclusive_key is not None and exclusive_key != task.exclusive_key and restricted:
                    raise TaskStoreError(
                        f"Cannot change exclusive_key on active, unparked, or teardown-pending task {task.id!r}"
                    )
                if labels is not None and normalize_labels(labels) != task.labels and restricted:
                    raise TaskStoreError(
                        f"Cannot change labels on active, unparked, or teardown-pending task {task.id!r}"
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
                if (
                    preserve_creation_prompt
                    and payload is not None
                    and payload.get("target_dir") != task.payload.get("target_dir")
                ):
                    raise TaskStoreError(
                        f"Cannot change payload target_dir on task {task.id!r} while keyed launch is pending"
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
                        "pending_worktree_id = NULL, pending_launch_attempted = 0, "
                        "pending_launch_prompt = NULL, pending_launch_copilot_args = NULL, "
                        "pending_launch_worktree_dir = NULL, prompt = ?, "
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
                    elif task.pending_dedup_key:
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
                        "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                        "pending_launch_copilot_args = NULL, pending_launch_worktree_dir = NULL, "
                        "updated_at = ? WHERE id = ?",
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
                        "pending_worktree_id = NULL, pending_launch_attempted = 0, "
                        "pending_launch_prompt = NULL, pending_launch_copilot_args = NULL, "
                        "pending_launch_worktree_dir = NULL, prompt = ?, "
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

