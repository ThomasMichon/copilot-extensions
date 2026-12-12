"""Shared-SQLite coordination bridge between coordinator ``TaskQueue`` and ``core_v2``.

When ``agent-dispatch`` runs ``core_v2`` supervisors alongside the existing
coordinator HTTP API on the same ``tasks.db``, external lifecycle events arrive
through coordinator routes (``POST /tasks/{id}/steer``, ``POST /tasks/{id}/relevance``,
and ``reject_submission`` from script evaluators) while ``SupervisorV2`` owns
the Bridge session and ``task_inbox`` delivery loop.

This module keeps both sides synchronized inside the caller's existing SQLite
transaction without introducing legacy ``wake_outbox`` or ``spawn_reservations``
dependencies onto ``core_v2``-managed tasks.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _column_exists(conn: sqlite3.Connection, table_name: str, col_name: str) -> bool:
    return any(
        str(row["name"]) == col_name
        for row in conn.execute(f"PRAGMA table_info({table_name})")
    )


def is_core_v2_managed_task(conn: sqlite3.Connection, task_id: str) -> bool:
    """Return ``True`` when ``task_id`` is explicitly V2-managed with a live attachment and no active legacy spawn."""
    if not _table_exists(conn, "task_inbox"):
        return False
    if not _column_exists(conn, "tasks", "core_v2_managed"):
        return False
    owner_row = conn.execute(
        "SELECT core_v2_managed FROM tasks WHERE id = ? LIMIT 1",
        (task_id,),
    ).fetchone()
    if owner_row is None or not int(owner_row["core_v2_managed"] or 0):
        return False
    if not _table_exists(conn, "task_attachments"):
        return False
    if not _column_exists(conn, "task_attachments", "bridge_session_id"):
        return False
    att = conn.execute(
        "SELECT 1 FROM task_attachments "
        "WHERE task_id = ? AND detached_at IS NULL "
        "AND bridge_session_id IS NOT NULL AND bridge_session_id != '' LIMIT 1",
        (task_id,),
    ).fetchone()
    if att is None:
        return False
    if _table_exists(conn, "spawn_reservations"):
        legacy = conn.execute(
            "SELECT 1 FROM spawn_reservations "
            "WHERE task_id = ? AND state IN ('reserving', 'spawned', 'cold', 'releasing') LIMIT 1",
            (task_id,),
        ).fetchone()
        if legacy is not None:
            return False
    return True


def format_steer_inbox_body(
    fields: Mapping[str, Any] | None,
    *,
    message: str | None = None,
) -> str:
    """Build a bounded, human- and model-readable inbox payload from a coordinator steer."""
    parts: list[str] = []
    if isinstance(message, str) and message.strip():
        parts.append(message.strip())
    if fields:
        try:
            encoded = json.dumps(dict(fields), sort_keys=True, separators=(",", ":"))
        except (TypeError, ValueError):
            encoded = str(fields)
        if not parts or encoded not in parts[0]:
            parts.append(f"Steer fields: {encoded}")
    return "\n\n".join(parts) if parts else "Task steer received."


def format_closeout_inbox_body(
    task_id: str,
    *,
    owner: str | None,
    reason: str,
    observation_ref: str,
) -> str:
    """Build the closeout wake prompt delivered to a ``core_v2`` worker when a task becomes obsolete."""
    if owner:
        cmd = f"`agent-dispatch complete {task_id} {owner}`"
    else:
        cmd = (
            f"`agent-dispatch complete {task_id} <worker_id>` "
            "(using the worker_id from your assignment prompt)"
        )
    return (
        f"Task {task_id} is now obsolete ({reason}; ref: {observation_ref}). "
        "Stop pursuing the original goal and do not post new review verdicts. "
        f"Preserve existing work and obligations, then submit the task for final "
        f"verification with {cmd} so the "
        "evaluator confirms closure and the supervisor retires this session and workspace."
    )


def enqueue_core_v2_inbox_and_wake(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    body: str,
    kind: str = "steer",
    sender: str | None = None,
    ts: float,
    wake_suspended: bool = True,
    update_recovery_prompt: bool = False,
) -> int | None:
    """Insert ``body`` into ``task_inbox`` and wake a suspended ``core_v2`` task back to ``queued``.

    Must be invoked inside the caller's open SQLite write transaction. Returns
    the inserted ``task_inbox.id`` when the task was ``core_v2``-managed and
    updated; returns ``None`` without side effects for legacy or held tasks.
    """
    if not is_core_v2_managed_task(conn, task_id):
        return None
    row = conn.execute(
        "SELECT status, hold_reason FROM tasks WHERE id = ?",
        (task_id,),
    ).fetchone()
    if row is None:
        return None
    status = str(row["status"] or "")
    held = row["hold_reason"] is not None
    if held:
        return None
    cur = conn.execute(
        "INSERT INTO task_inbox (task_id, kind, sender, body, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (task_id, kind, sender, body, ts),
    )
    inbox_id = int(cur.lastrowid or 0)
    has_recovery_prompt = _column_exists(conn, "tasks", "recovery_prompt")
    has_lease_until = _column_exists(conn, "tasks", "lease_until")
    has_not_before = _column_exists(conn, "tasks", "not_before")
    has_awaiting_steer = _column_exists(conn, "tasks", "awaiting_steer")
    has_card_draft = _column_exists(conn, "tasks", "card_draft")
    has_resume_requested = _column_exists(conn, "tasks", "resume_requested")
    has_lease_expires = _column_exists(conn, "tasks", "lease_expires_at")

    updates: list[str] = ["updated_at = ?"]
    params: list[Any] = [ts]
    if update_recovery_prompt and has_recovery_prompt:
        updates.append("recovery_prompt = ?")
        params.append(body)
    if has_awaiting_steer:
        updates.append("awaiting_steer = 0")
    if has_card_draft:
        updates.append("card_draft = NULL")
    if has_resume_requested:
        updates.append("resume_requested = 0")
    if wake_suspended and status == "suspended":
        updates.append("status = 'queued'")
        updates.append("owner = NULL")
        if has_lease_until:
            updates.append("lease_until = NULL")
        if has_lease_expires:
            updates.append("lease_expires_at = NULL")
        if has_not_before:
            updates.append("not_before = 0.0")
    params.append(task_id)
    conn.execute(f"UPDATE tasks SET {', '.join(updates)} WHERE id = ?", params)
    return inbox_id


def read_core_v2_inbox_wake_status(
    conn: sqlite3.Connection,
    task_id: str,
    inbox_id: int,
) -> tuple[str, float | None]:
    """Return ``(wake_status, consumed_at)`` for a V2 inbox entry created by a coordinator steer."""
    if not _table_exists(conn, "task_inbox"):
        return "pending", None
    row = conn.execute(
        "SELECT consumed_at FROM task_inbox WHERE task_id = ? AND id = ? LIMIT 1",
        (task_id, inbox_id),
    ).fetchone()
    if row is None:
        return "pending", None
    consumed = row["consumed_at"]
    if consumed is not None:
        return "delivered", float(consumed)
    return "pending", None
