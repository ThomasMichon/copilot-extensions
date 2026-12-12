"""Inbox, attachment, workspace-cleanup, and event mixin for ``TaskStoreV2``."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

from .models import (
    HELD_STATUSES,
    AttachmentV2,
    InboxEntryV2,
    LeaseOwnershipError,
    TaskEventV2,
    TaskRecordV2,
    TaskStatusV2,
    build_label_filter_sql,
)

if TYPE_CHECKING:
    from .store import TaskStoreV2


class _StoreAttachmentsMixin:
    """Inbox, owner-fenced attachments, deferred workspace cleanups, and event reads."""

    def record_pending_workspace(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        worktree_id: str,
        now: float | None = None,
    ) -> TaskRecordV2:
        """Durably record an allocated workspace before invoking ``bridge.ensure_session()``."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if task.status not in HELD_STATUSES or task.owner != worker or task.attempt != expected_attempt:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} ownership changed before workspace persistence"
                    )
                store._conn.execute(
                    "UPDATE tasks SET pending_worktree_id = ?, updated_at = ? WHERE id = ?",
                    (worktree_id, ts, task_id),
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

    def record_pending_launch_attempted(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        included_inbox_ids: Sequence[int] = (),
        now: float | None = None,
    ) -> TaskRecordV2:
        """Durably mark that ``bridge.ensure_session()`` is about to be invoked for this attempt."""
        import json

        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if task.status not in HELD_STATUSES or task.owner != worker or task.attempt != expected_attempt:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} ownership changed before launch persistence"
                    )
                if not task.pending_launch_attempted:
                    ids_json = (
                        json.dumps([int(eid) for eid in included_inbox_ids], separators=(",", ":"))
                        if included_inbox_ids
                        else None
                    )
                    store._conn.execute(
                        "UPDATE tasks SET pending_launch_attempted = 1, "
                        "pending_delivery_inbox_ids = COALESCE(pending_delivery_inbox_ids, ?), "
                        "updated_at = ? WHERE id = ?",
                        (ids_json, ts, task_id),
                    )
                else:
                    store._conn.execute(
                        "UPDATE tasks SET pending_launch_attempted = 1, updated_at = ? WHERE id = ?",
                        (ts, task_id),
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

    def count_active_slots(
        self,
        *,
        owner: str,
        repo: str | None = None,
        target: str | None = None,
        labels: Sequence[str] | None = None,
    ) -> int:
        """Exact SQL count of held tasks, unresolved queued launches, and pending session teardowns."""
        store = cast("TaskStoreV2", self)
        label_sql, label_params = build_label_filter_sql(labels, table_alias="tasks")
        cleanup_label_sql, cleanup_label_params = build_label_filter_sql(
            labels, table_alias="t", require_task_row=True
        )
        with store._lock:
            row = store._conn.execute(
                "SELECT COUNT(*) AS cnt FROM tasks "
                "WHERE (? IS NULL OR repo = ?) "
                "AND (? IS NULL OR target IS NULL OR target = ?) "
                "AND ("
                "  (status IN ('claimed', 'started') AND owner = ?) "
                "  OR (status = 'queued' AND pending_dedup_key IS NOT NULL AND pending_launch_attempted = 1) "
                "  OR (status IN ('suspended', 'queued') AND parked_at IS NULL "
                "      AND EXISTS ("
                "        SELECT 1 FROM task_attachments a "
                "        WHERE a.task_id = tasks.id AND a.detached_at IS NULL"
                "      ))"
                ")"
                f"{label_sql}",
                (repo, repo, target, target, owner, *label_params),
            ).fetchone()
            task_slots = int(row["cnt"]) if row is not None else 0
            cleanup_row = store._conn.execute(
                "SELECT COUNT(*) AS cnt FROM v2_session_cleanups sc "
                "LEFT JOIN tasks t ON t.id = sc.task_id "
                "WHERE sc.blocks_claim = 1 "
                "AND (? IS NULL OR COALESCE(sc.repo, t.repo) = ?) "
                "AND (? IS NULL OR COALESCE(sc.target, t.target) IS NULL "
                "     OR COALESCE(sc.target, t.target) = ?) "
                "AND ("
                "  t.id IS NULL OR NOT ("
                "    (t.status IN ('claimed', 'started') AND t.owner = ?) "
                "    OR (t.status = 'queued' AND t.pending_dedup_key IS NOT NULL "
                "        AND t.pending_launch_attempted = 1) "
                "    OR (t.status IN ('suspended', 'queued') AND t.parked_at IS NULL "
                "        AND EXISTS ("
                "          SELECT 1 FROM task_attachments a "
                "          WHERE a.task_id = t.id AND a.detached_at IS NULL"
                "        ))"
                "  )"
                ")"
                f"{cleanup_label_sql}",
                (repo, repo, target, target, owner, *cleanup_label_params),
            ).fetchone()
            cleanup_slots = int(cleanup_row["cnt"]) if cleanup_row is not None else 0
            return task_slots + cleanup_slots

    def yield_claimed_attempt(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        note: str,
        retry_after: float,
        preserve_pending: bool,
        launch_attempted: bool = True,
        clear_launch_attempted: bool = False,
        now: float | None = None,
    ) -> bool:
        """Atomically requeue ONLY if ``task_id`` is still CLAIMED by ``worker`` on ``expected_attempt``."""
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
                if preserve_pending:
                    if clear_launch_attempted and not launch_attempted:
                        store._conn.execute(
                            "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                            "claimed_at = NULL, not_before = ?, "
                            "pending_launch_attempted = 0, pending_delivery_inbox_ids = NULL, "
                            "updated_at = ? WHERE id = ?",
                            (not_before, ts, task_id),
                        )
                    else:
                        store._conn.execute(
                            "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                            "claimed_at = NULL, not_before = ?, "
                            "pending_launch_attempted = CASE WHEN ? THEN 1 ELSE pending_launch_attempted END, "
                            "updated_at = ? WHERE id = ?",
                            (not_before, 1 if launch_attempted else 0, ts, task_id),
                        )
                else:
                    store._conn.execute(
                        "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                        "claimed_at = NULL, not_before = ?, "
                        "prompt = COALESCE(recovery_prompt, prompt), recovery_prompt = NULL, "
                        "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                        "pending_launch_attempted = 0, pending_delivery_key = NULL, "
                        "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                        "execution_key = NULL, updated_at = ? WHERE id = ?",
                        (not_before, ts, task_id),
                    )
                store._sync_legacy_task_fields_locked(task_id, lease_expires_at=None)
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=TaskStatusV2.CLAIMED.value,
                    to_status=TaskStatusV2.QUEUED.value,
                    worker=worker,
                    note=note,
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def post_inbox(
        self,
        task_id: str,
        *,
        body: str,
        kind: str = "steer",
        sender: str | None = None,
        now: float | None = None,
    ) -> InboxEntryV2:
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                if store._select_task(task_id) is None:
                    raise KeyError(f"Task {task_id!r} not found")
                cur = store._conn.execute(
                    "INSERT INTO task_inbox (task_id, kind, sender, body, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (task_id, kind, sender, body, ts),
                )
                entry_id = int(cur.lastrowid or 0)
                store._conn.execute("COMMIT")
                return InboxEntryV2(
                    id=entry_id,
                    task_id=task_id,
                    kind=kind,
                    sender=sender,
                    body=body,
                    created_at=ts,
                    consumed_at=None,
                    consumed_by=None,
                )
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def take_inbox(
        self,
        task_id: str,
        worker: str,
        *,
        now: float | None = None,
    ) -> list[InboxEntryV2]:
        """Atomically consume pending inbox items only if ``worker`` currently owns ``task_id``."""
        store = cast("TaskStoreV2", self)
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
                rows = store._conn.execute(
                    "SELECT id, task_id, kind, sender, body, created_at "
                    "FROM task_inbox WHERE task_id = ? AND consumed_at IS NULL "
                    "ORDER BY id ASC",
                    (task_id,),
                ).fetchall()
                entries: list[InboxEntryV2] = []
                for r in rows:
                    store._conn.execute(
                        "UPDATE task_inbox SET consumed_at = ?, consumed_by = ? WHERE id = ?",
                        (ts, worker, int(r["id"])),
                    )
                    entries.append(
                        InboxEntryV2(
                            id=int(r["id"]),
                            task_id=str(r["task_id"]),
                            kind=str(r["kind"]),
                            sender=str(r["sender"]) if r["sender"] is not None else None,
                            body=str(r["body"]),
                            created_at=float(r["created_at"]),
                            consumed_at=ts,
                            consumed_by=worker,
                        )
                    )
                store._conn.execute("COMMIT")
                return entries
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def _insert_attachment_locked(
        self,
        task_id: str,
        *,
        bridge_session_id: str,
        worktree_id: str | None,
        detach_reason: str,
        ts: float,
    ) -> AttachmentV2:
        store = cast("TaskStoreV2", self)
        active = store._conn.execute(
            "SELECT id, task_id, bridge_session_id, worktree_id, attached_at, "
            "detached_at, detach_reason FROM task_attachments "
            "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if (
            active is not None
            and str(active["bridge_session_id"] or "") == bridge_session_id
            and (
                (str(active["worktree_id"]) if active["worktree_id"] is not None else None)
                == worktree_id
            )
        ):
            return self._row_to_attachment(active)
        if active is not None:
            store._conn.execute(
                "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                "WHERE task_id = ? AND detached_at IS NULL",
                (ts, detach_reason, task_id),
            )
        if store._attachments_has_legacy_session_id:
            cur = store._conn.execute(
                "INSERT INTO task_attachments "
                "(task_id, session_id, bridge_session_id, worktree_id, attached_at, detached_at, detach_reason) "
                "VALUES (?, ?, ?, ?, ?, NULL, NULL)",
                (task_id, bridge_session_id, bridge_session_id, worktree_id, ts),
            )
        else:
            cur = store._conn.execute(
                "INSERT INTO task_attachments "
                "(task_id, bridge_session_id, worktree_id, attached_at, detached_at, detach_reason) "
                "VALUES (?, ?, ?, ?, NULL, NULL)",
                (task_id, bridge_session_id, worktree_id, ts),
            )
        att_id = int(cur.lastrowid or 0)
        return AttachmentV2(
            id=att_id,
            task_id=task_id,
            bridge_session_id=bridge_session_id,
            worktree_id=worktree_id,
            attached_at=ts,
            detached_at=None,
            detach_reason=None,
        )

    def attach_session(
        self,
        task_id: str,
        *,
        bridge_session_id: str,
        worktree_id: str | None = None,
        detach_reason: str = "replaced",
        expected_owner: str | None = None,
        expected_attempt: int | None = None,
        now: float | None = None,
    ) -> AttachmentV2:
        """Idempotently attach ``(bridge_session_id, worktree_id)`` with optional owner/attempt fence."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if task is None:
                    raise KeyError(f"Task {task_id!r} not found")
                if expected_owner is not None and task.owner != expected_owner:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} is owned by {task.owner!r}, not {expected_owner!r}"
                    )
                if expected_attempt is not None and task.attempt != expected_attempt:
                    raise LeaseOwnershipError(
                        f"Task {task_id!r} attempt is {task.attempt}, expected {expected_attempt}"
                    )
                att = self._insert_attachment_locked(
                    task_id,
                    bridge_session_id=bridge_session_id,
                    worktree_id=worktree_id,
                    detach_reason=detach_reason,
                    ts=ts,
                )
                store._conn.execute("COMMIT")
                return att
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def bind_attachment_and_start(
        self,
        task_id: str,
        worker: str,
        *,
        expected_attempt: int,
        bridge_session_id: str,
        worktree_id: str | None = None,
        now: float | None = None,
    ) -> tuple[TaskRecordV2, AttachmentV2]:
        """Atomically verify owner+attempt, attach session, and transition to ``started``."""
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
                        f"Stale launch rejected for task {task_id!r}: "
                        f"owner={task.owner!r} attempt={task.attempt}"
                    )
                att = self._insert_attachment_locked(
                    task_id,
                    bridge_session_id=bridge_session_id,
                    worktree_id=worktree_id,
                    detach_reason="replaced",
                    ts=ts,
                )
                if task.pending_delivery_inbox_ids:
                    placeholders = ",".join("?" for _ in task.pending_delivery_inbox_ids)
                    store._conn.execute(
                        f"UPDATE task_inbox SET consumed_at = ?, consumed_by = ? "  # noqa: S608
                        f"WHERE task_id = ? AND consumed_at IS NULL AND id IN ({placeholders})",
                        [ts, worker, task_id, *task.pending_delivery_inbox_ids],
                    )
                if task.status is TaskStatusV2.CLAIMED:
                    store._conn.execute(
                        "UPDATE tasks SET status = 'started', claimed_at = NULL, "
                        "round_started_at = ?, resume_started_at = NULL, parked_at = NULL, "
                        "pickup_confirmed_at = NULL, "
                        "prompt = COALESCE(recovery_prompt, prompt), recovery_prompt = NULL, "
                        "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                        "pending_launch_attempted = 0, pending_delivery_inbox_ids = NULL, "
                        "updated_at = ? WHERE id = ?",
                        (ts, ts, task_id),
                    )
                    store._audit(
                        task_id,
                        ts=ts,
                        from_status=TaskStatusV2.CLAIMED.value,
                        to_status=TaskStatusV2.STARTED.value,
                        worker=worker,
                        note="start",
                    )
                else:
                    store._conn.execute(
                        "UPDATE tasks SET prompt = COALESCE(recovery_prompt, prompt), "
                        "recovery_prompt = NULL, pending_dedup_key = NULL, "
                        "pending_worktree_id = NULL, pending_launch_attempted = 0, "
                        "pending_delivery_inbox_ids = NULL, updated_at = ? WHERE id = ?",
                        (ts, task_id),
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

    def enqueue_workspace_cleanup(
        self,
        worktree_id: str,
        *,
        task_id: str,
        repo: str | None = None,
        target: str | None = None,
        now: float | None = None,
    ) -> None:
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute(
                "INSERT OR IGNORE INTO v2_workspace_cleanups "
                "(worktree_id, task_id, repo, target, created_at) VALUES (?, ?, ?, ?, ?)",
                (worktree_id, task_id, repo, target, ts),
            )

    def enqueue_unadopted_workspace_cleanup(
        self,
        worktree_id: str,
        *,
        task_id: str,
        repo: str | None = None,
        target: str | None = None,
        now: float | None = None,
    ) -> bool:
        """Atomically enqueue a rejected workspace allocation ONLY if unadopted by any active row."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                in_att = store._conn.execute(
                    "SELECT 1 FROM task_attachments "
                    "WHERE worktree_id = ? AND detached_at IS NULL LIMIT 1",
                    (worktree_id,),
                ).fetchone()
                in_pending = store._conn.execute(
                    "SELECT 1 FROM tasks WHERE pending_worktree_id = ? LIMIT 1",
                    (worktree_id,),
                ).fetchone()
                if in_att is not None or in_pending is not None:
                    store._conn.execute("COMMIT")
                    return False
                store._conn.execute(
                    "INSERT OR IGNORE INTO v2_workspace_cleanups "
                    "(worktree_id, task_id, repo, target, created_at) VALUES (?, ?, ?, ?, ?)",
                    (worktree_id, task_id, repo, target, ts),
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def list_workspace_cleanups_with_repo(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
        labels: Sequence[str] | None = None,
    ) -> list[tuple[str, str, str | None]]:
        store = cast("TaskStoreV2", self)
        label_sql, label_params = build_label_filter_sql(
            labels, table_alias="t", require_task_row=True
        )
        with store._lock:
            rows = store._conn.execute(
                "SELECT wc.worktree_id, wc.task_id, COALESCE(wc.repo, t.repo) AS eff_repo "
                "FROM v2_workspace_cleanups wc "
                "LEFT JOIN tasks t ON t.id = wc.task_id "
                "WHERE (? IS NULL OR COALESCE(wc.repo, t.repo) = ?) "
                "AND (? IS NULL OR COALESCE(wc.target, t.target) IS NULL "
                "     OR COALESCE(wc.target, t.target) = ?) "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM v2_session_cleanups sc "
                "  WHERE sc.task_id = wc.task_id AND sc.blocks_claim = 1"
                ") "
                f"{label_sql} "
                "ORDER BY wc.created_at ASC",
                (repo, repo, target, target, *label_params),
            ).fetchall()
            return [
                (
                    str(r["worktree_id"]),
                    str(r["task_id"]),
                    str(r["eff_repo"]) if r["eff_repo"] is not None else None,
                )
                for r in rows
            ]

    def list_workspace_key_cleanups_with_repo(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
        labels: Sequence[str] | None = None,
    ) -> list[tuple[str, str, str | None]]:
        store = cast("TaskStoreV2", self)
        label_sql, label_params = build_label_filter_sql(
            labels, table_alias="t", require_task_row=True
        )
        with store._lock:
            rows = store._conn.execute(
                "SELECT wc.dedup_key, wc.task_id, COALESCE(wc.repo, t.repo) AS eff_repo "
                "FROM v2_workspace_key_cleanups wc "
                "LEFT JOIN tasks t ON t.id = wc.task_id "
                "WHERE (? IS NULL OR COALESCE(wc.repo, t.repo) = ?) "
                "AND (? IS NULL OR COALESCE(wc.target, t.target) IS NULL "
                "     OR COALESCE(wc.target, t.target) = ?) "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM v2_session_cleanups sc "
                "  WHERE sc.task_id = wc.task_id AND sc.blocks_claim = 1"
                ") "
                f"{label_sql} "
                "ORDER BY wc.created_at ASC",
                (repo, repo, target, target, *label_params),
            ).fetchall()
            return [
                (
                    str(r["dedup_key"]),
                    str(r["task_id"]),
                    str(r["eff_repo"]) if r["eff_repo"] is not None else None,
                )
                for r in rows
            ]

    def list_workspace_cleanups(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
    ) -> list[tuple[str, str]]:
        store = cast("TaskStoreV2", self)
        with store._lock:
            rows = store._conn.execute(
                "SELECT wc.worktree_id, wc.task_id "
                "FROM v2_workspace_cleanups wc "
                "LEFT JOIN tasks t ON t.id = wc.task_id "
                "WHERE (? IS NULL OR COALESCE(wc.repo, t.repo) = ?) "
                "AND (? IS NULL OR COALESCE(wc.target, t.target) IS NULL "
                "     OR COALESCE(wc.target, t.target) = ?) "
                "ORDER BY wc.created_at ASC",
                (repo, repo, target, target),
            ).fetchall()
            return [(str(r["worktree_id"]), str(r["task_id"])) for r in rows]

    def complete_workspace_cleanup(self, worktree_id: str) -> bool:
        store = cast("TaskStoreV2", self)
        with store._lock:
            cur = store._conn.execute(
                "DELETE FROM v2_workspace_cleanups WHERE worktree_id = ?",
                (worktree_id,),
            )
            return cur.rowcount > 0

    def enqueue_session_cleanup(
        self,
        dedup_key: str,
        *,
        task_id: str,
        bridge_session_id: str | None = None,
        repo: str | None = None,
        target: str | None = None,
        now: float | None = None,
    ) -> None:
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute(
                "INSERT OR IGNORE INTO v2_session_cleanups "
                "(dedup_key, task_id, bridge_session_id, repo, target, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (dedup_key, task_id, bridge_session_id, repo, target, ts),
            )

    def list_session_cleanups(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
        labels: Sequence[str] | None = None,
    ) -> list[tuple[str, str, str | None]]:
        store = cast("TaskStoreV2", self)
        label_sql, label_params = build_label_filter_sql(
            labels, table_alias="t", require_task_row=True
        )
        with store._lock:
            rows = store._conn.execute(
                "SELECT sc.dedup_key, sc.task_id, sc.bridge_session_id "
                "FROM v2_session_cleanups sc "
                "LEFT JOIN tasks t ON t.id = sc.task_id "
                "WHERE (? IS NULL OR COALESCE(sc.repo, t.repo) = ?) "
                "AND (? IS NULL OR COALESCE(sc.target, t.target) IS NULL "
                "     OR COALESCE(sc.target, t.target) = ?) "
                f"{label_sql} "
                "ORDER BY sc.created_at ASC",
                (repo, repo, target, target, *label_params),
            ).fetchall()
            return [
                (
                    str(r["dedup_key"]),
                    str(r["task_id"]),
                    str(r["bridge_session_id"]) if r["bridge_session_id"] is not None else None,
                )
                for r in rows
            ]

    def complete_session_cleanup(self, dedup_key: str) -> bool:
        store = cast("TaskStoreV2", self)
        with store._lock:
            cur = store._conn.execute(
                "DELETE FROM v2_session_cleanups WHERE dedup_key = ?",
                (dedup_key,),
            )
            return cur.rowcount > 0

    def complete_session_cleanup_for_session(self, task_id: str, bridge_session_id: str) -> int:
        """Delete any pending session-cleanup obligations resolved for ``(task_id, bridge_session_id)``."""
        store = cast("TaskStoreV2", self)
        with store._lock:
            cur = store._conn.execute(
                "DELETE FROM v2_session_cleanups WHERE task_id = ? AND bridge_session_id = ?",
                (task_id, bridge_session_id),
            )
            return int(cur.rowcount)

    def get_session_cleanup_request(self, dedup_key: str) -> dict[str, Any] | None:
        """Return retained creation-request metadata for a keyed session cleanup, if recorded."""
        import json

        store = cast("TaskStoreV2", self)
        with store._lock:
            row = store._conn.execute(
                "SELECT request_json, repo, created_at FROM v2_session_cleanups WHERE dedup_key = ?",
                (dedup_key,),
            ).fetchone()
            if row is None:
                return None
            parsed: dict[str, Any] = {}
            if row["request_json"]:
                try:
                    loaded = json.loads(str(row["request_json"]))
                    if isinstance(loaded, dict):
                        parsed = loaded
                except ValueError:
                    parsed = {}
            if row["repo"] and "repo" not in parsed:
                parsed["repo"] = str(row["repo"])
            parsed["_created_at"] = float(row["created_at"] or 0.0)
            return parsed

    def list_workspace_key_cleanups(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
    ) -> list[tuple[str, str]]:
        store = cast("TaskStoreV2", self)
        with store._lock:
            rows = store._conn.execute(
                "SELECT wc.dedup_key, wc.task_id "
                "FROM v2_workspace_key_cleanups wc "
                "LEFT JOIN tasks t ON t.id = wc.task_id "
                "WHERE (? IS NULL OR COALESCE(wc.repo, t.repo) = ?) "
                "AND (? IS NULL OR COALESCE(wc.target, t.target) IS NULL "
                "     OR COALESCE(wc.target, t.target) = ?) "
                "ORDER BY wc.created_at ASC",
                (repo, repo, target, target),
            ).fetchall()
            return [(str(r["dedup_key"]), str(r["task_id"])) for r in rows]

    def complete_workspace_key_cleanup(self, dedup_key: str) -> bool:
        store = cast("TaskStoreV2", self)
        with store._lock:
            cur = store._conn.execute(
                "DELETE FROM v2_workspace_key_cleanups WHERE dedup_key = ?",
                (dedup_key,),
            )
            return cur.rowcount > 0

    def detach_active_attachment(
        self,
        task_id: str,
        *,
        reason: str = "concluded",
        expected_attachment_id: int | None = None,
        now: float | None = None,
    ) -> bool:
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            if expected_attachment_id is not None:
                cur = store._conn.execute(
                    "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                    "WHERE id = ? AND task_id = ? AND detached_at IS NULL",
                    (ts, reason, expected_attachment_id, task_id),
                )
            else:
                cur = store._conn.execute(
                    "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                    "WHERE task_id = ? AND detached_at IS NULL",
                    (ts, reason, task_id),
                )
            return cur.rowcount > 0

    def reconcile_lost_attachment(
        self,
        task_id: str,
        *,
        supervisor_id: str,
        expected_attachment_id: int,
        expected_bridge_session_id: str,
        expected_attempt: int,
        expected_owner: str | None,
        detach_reason: str = "session_gone",
        note: str = "bridge_session_gone",
        now: float | None = None,
    ) -> bool:
        """Atomically enqueue cleanup, detach, and requeue ONLY if snapshot is unchanged."""
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                task = store._select_task(task_id)
                if (
                    task is None
                    or task.status not in HELD_STATUSES
                    or task.attempt != expected_attempt
                    or task.owner != expected_owner
                ):
                    store._conn.execute("COMMIT")
                    return False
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
                    "parked_at = NULL, pickup_confirmed_at = NULL, not_before = 0.0, "
                    "prompt = COALESCE(recovery_prompt, prompt), recovery_prompt = NULL, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_delivery_key = NULL, "
                    "pending_delivery_prompt = NULL, pending_delivery_inbox_ids = NULL, "
                    "execution_key = NULL, updated_at = ? WHERE id = ?",
                    (ts, task_id),
                )
                store._audit(
                    task_id,
                    ts=ts,
                    from_status=task.status.value,
                    to_status=TaskStatusV2.QUEUED.value,
                    worker=expected_owner or supervisor_id,
                    note=note,
                )
                store._conn.execute("COMMIT")
                return True
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise

    def _row_to_attachment(self, row: sqlite3.Row) -> AttachmentV2:
        return AttachmentV2(
            id=int(row["id"]),
            task_id=str(row["task_id"]),
            bridge_session_id=str(row["bridge_session_id"] or ""),
            worktree_id=str(row["worktree_id"]) if row["worktree_id"] is not None else None,
            attached_at=float(row["attached_at"]),
            detached_at=float(row["detached_at"]) if row["detached_at"] is not None else None,
            detach_reason=str(row["detach_reason"]) if row["detach_reason"] is not None else None,
        )

    def active_attachment(self, task_id: str) -> AttachmentV2 | None:
        store = cast("TaskStoreV2", self)
        with store._lock:
            row = store._conn.execute(
                "SELECT id, task_id, bridge_session_id, worktree_id, attached_at, "
                "detached_at, detach_reason FROM task_attachments "
                "WHERE task_id = ? AND detached_at IS NULL ORDER BY id DESC LIMIT 1",
                (task_id,),
            ).fetchone()
            return self._row_to_attachment(row) if row is not None else None

    def list_active_attachments(
        self,
        *,
        repo: str | None = None,
        target: str | None = None,
        labels: Sequence[str] | None = None,
    ) -> list[AttachmentV2]:
        store = cast("TaskStoreV2", self)
        label_sql, label_params = build_label_filter_sql(
            labels, table_alias="t", require_task_row=True
        )
        with store._lock:
            rows = store._conn.execute(
                "SELECT a.id, a.task_id, a.bridge_session_id, a.worktree_id, a.attached_at, "
                "a.detached_at, a.detach_reason "
                "FROM task_attachments a "
                "LEFT JOIN tasks t ON t.id = a.task_id "
                "WHERE a.detached_at IS NULL "
                "AND (? IS NULL OR t.repo = ?) "
                "AND (? IS NULL OR (t.id IS NOT NULL AND (t.target IS NULL OR t.target = ?))) "
                f"{label_sql} "
                "ORDER BY a.attached_at ASC, a.id ASC",
                (repo, repo, target, target, *label_params),
            ).fetchall()
            return [self._row_to_attachment(r) for r in rows]

    def list_attachments(self, task_id: str) -> list[AttachmentV2]:
        store = cast("TaskStoreV2", self)
        with store._lock:
            rows = store._conn.execute(
                "SELECT id, task_id, bridge_session_id, worktree_id, attached_at, "
                "detached_at, detach_reason FROM task_attachments "
                "WHERE task_id = ? ORDER BY attached_at DESC, id DESC",
                (task_id,),
            ).fetchall()
            return [self._row_to_attachment(r) for r in rows]

    def list_events(self, task_id: str) -> list[TaskEventV2]:
        store = cast("TaskStoreV2", self)
        with store._lock:
            rows = store._conn.execute(
                "SELECT id, task_id, ts, from_status, to_status, worker, note "
                "FROM task_events WHERE task_id = ? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
            return [
                TaskEventV2(
                    id=int(r["id"]),
                    task_id=str(r["task_id"]),
                    ts=float(r["ts"]),
                    from_status=str(r["from_status"]) if r["from_status"] is not None else None,
                    to_status=str(r["to_status"]),
                    worker=str(r["worker"]) if r["worker"] is not None else None,
                    note=str(r["note"]) if r["note"] is not None else None,
                )
                for r in rows
            ]
