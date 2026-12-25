"""Capture the allocation's workspace identity at the time of a native attachment."""

from __future__ import annotations

import sqlite3

from .bridge_remote import normalize_host
from .ordinary_native_bindings import reservation_native_identity
from .queue_common import AttachmentRecord, TaskAttachmentEntry
from .queue_records import TaskError


def install(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS attachment_workspaces ("
        "attachment_id INTEGER PRIMARY KEY REFERENCES task_attachments(id) ON DELETE CASCADE,"
        "reservation_key TEXT NOT NULL, allocation_project TEXT NOT NULL, worktree_path TEXT NOT NULL)"
    )


def capture(
    conn: sqlite3.Connection, attachment_id: int | None, task_id: str, native: str,
    tree: str | None, machine: str | None,
) -> None:
    if attachment_id is None or not tree or not machine or not machine.strip():
        return
    rows = conn.execute(
        "SELECT * FROM spawn_reservations WHERE task_id=? "
        "AND state IN ('reserving','spawned','cold','releasing') LIMIT 2", (task_id,),
    ).fetchall()
    if len(rows) != 1:
        return
    row = rows[0]
    project, path, host = row["allocation_project"], row["worktree_path"], row["execution_machine"]
    if (row["worktree"] != tree or row["release_requested"] or row["conversation_retired"]
            or row["state"] == "releasing"
            or not all(isinstance(s, str) and s.strip() for s in (project, path, host))
            or normalize_host(host) != normalize_host(machine)):
        return
    try:
        bound = reservation_native_identity(conn, row)
    except (TaskError, TypeError, ValueError, KeyError):
        return  # Unusable optional provenance must not qualify or reject the attachment.
    if bound == native:
        conn.execute(
            "INSERT INTO attachment_workspaces(attachment_id,reservation_key,allocation_project,worktree_path) "
            "VALUES (?,?,?,?)", (attachment_id, row["key"], project, path),
        )


def record_attachment(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    ts: float,
    old_session_id: str | None,
    new_session_id: str | None,
    worktree_id: str | None,
    machine: str | None,
    detach_reason: str,
) -> None:
    """Append to the task's durable attachment history when the owner session changes."""
    if old_session_id == new_session_id:
        return
    if old_session_id is not None:
        conn.execute(
            "UPDATE task_attachments SET detached_at = ?, detach_reason = ? "
            "WHERE task_id = ? AND session_id = ? AND detached_at IS NULL",
            (ts, detach_reason, task_id, old_session_id),
        )
    if new_session_id is not None:
        attached = conn.execute(
            "INSERT INTO task_attachments "
            "(task_id, session_id, worktree_id, machine, attached_at, detached_at) "
            "VALUES (?, ?, ?, ?, ?, NULL)",
            (task_id, new_session_id, worktree_id, machine, ts),
        )
        capture(conn, attached.lastrowid, task_id, new_session_id, worktree_id, machine)


def fetch_attachment_history(conn: sqlite3.Connection, task_id: str) -> list[AttachmentRecord]:
    rows = conn.execute(
        "SELECT session_id, worktree_id, machine, attached_at, detached_at, "
        "detach_reason FROM task_attachments WHERE task_id = ? "
        "ORDER BY attached_at DESC",
        (task_id,),
    ).fetchall()
    return [
        AttachmentRecord(
            session_id=row["session_id"],
            worktree_id=row["worktree_id"],
            machine=row["machine"],
            attached_at=row["attached_at"],
            detached_at=row["detached_at"],
            detach_reason=row["detach_reason"],
        )
        for row in rows
    ]


def fetch_tasks_for_session(conn: sqlite3.Connection, session_id: str) -> list[TaskAttachmentEntry]:
    rows = conn.execute(
        "SELECT task_id, worktree_id, machine, attached_at, detached_at, "
        "detach_reason FROM task_attachments WHERE session_id = ? "
        "ORDER BY attached_at DESC",
        (session_id,),
    ).fetchall()
    return [
        TaskAttachmentEntry(
            task_id=row["task_id"],
            worktree_id=row["worktree_id"],
            machine=row["machine"],
            attached_at=row["attached_at"],
            detached_at=row["detached_at"],
            detach_reason=row["detach_reason"],
        )
        for row in rows
    ]

