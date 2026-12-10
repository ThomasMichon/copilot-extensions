"""Inbox, attachment, workspace-cleanup, and event mixin for ``TaskStoreV2``."""

from __future__ import annotations

import sqlite3
import time
from typing import TYPE_CHECKING, cast

from .models import (
    HELD_STATUSES,
    AttachmentV2,
    InboxEntryV2,
    LeaseOwnershipError,
    TaskEventV2,
    TaskRecordV2,
    TaskStatusV2,
)

if TYPE_CHECKING:
    from .store import TaskStoreV2


class _StoreAttachmentsMixin:
    """Inbox, owner-fenced attachments, deferred workspace cleanups, and event reads."""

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
                if task.status is TaskStatusV2.CLAIMED:
                    store._conn.execute(
                        "UPDATE tasks SET status = 'started', pending_worktree_id = NULL, "
                        "updated_at = ? WHERE id = ?",
                        (ts, task_id),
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
                        "UPDATE tasks SET pending_worktree_id = NULL, updated_at = ? WHERE id = ?",
                        (ts, task_id),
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
        now: float | None = None,
    ) -> None:
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            store._conn.execute(
                "INSERT OR IGNORE INTO v2_workspace_cleanups (worktree_id, task_id, created_at) "
                "VALUES (?, ?, ?)",
                (worktree_id, task_id, ts),
            )

    def list_workspace_cleanups(self) -> list[tuple[str, str]]:
        store = cast("TaskStoreV2", self)
        with store._lock:
            rows = store._conn.execute(
                "SELECT worktree_id, task_id FROM v2_workspace_cleanups ORDER BY created_at ASC"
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

    def detach_active_attachment(
        self,
        task_id: str,
        *,
        reason: str = "concluded",
        now: float | None = None,
    ) -> bool:
        store = cast("TaskStoreV2", self)
        ts = time.time() if now is None else float(now)
        with store._lock:
            cur = store._conn.execute(
                "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
                "WHERE task_id = ? AND detached_at IS NULL",
                (ts, reason, task_id),
            )
            return cur.rowcount > 0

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

    def list_active_attachments(self) -> list[AttachmentV2]:
        store = cast("TaskStoreV2", self)
        with store._lock:
            rows = store._conn.execute(
                "SELECT id, task_id, bridge_session_id, worktree_id, attached_at, "
                "detached_at, detach_reason FROM task_attachments "
                "WHERE detached_at IS NULL ORDER BY attached_at ASC, id ASC"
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
