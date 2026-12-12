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
import os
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
    """Return ``True`` when ``task_id`` is V2-owned without an active legacy spawn reservation.

    Engine ownership (``core_v2_managed = 1``) is distinct from whether a Bridge
    attachment is currently present: a V2-owned task whose suspended Bridge session
    was detached by ``reconcile_lost_suspended_attachment()`` remains V2-managed so
    the next steer or resume routes through queued V2 recovery rather than legacy
    owner-less ``started`` writes.
    """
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
    if _table_exists(conn, "spawn_reservations"):
        legacy = conn.execute(
            "SELECT 1 FROM spawn_reservations "
            "WHERE task_id = ? AND state IN ('reserving', 'spawned', 'cold', 'releasing') LIMIT 1",
            (task_id,),
        ).fetchone()
        if legacy is not None:
            return False
    return True


def has_retained_core_v2_resources(conn: sqlite3.Connection, task_id: str) -> bool:
    """Return ``True`` when a V2-managed task still retains a live session, launch, or blocking cleanup."""
    if not is_core_v2_managed_task(conn, task_id):
        return False
    if _table_exists(conn, "task_attachments"):
        att = conn.execute(
            "SELECT 1 FROM task_attachments "
            "WHERE task_id = ? AND detached_at IS NULL LIMIT 1",
            (task_id,),
        ).fetchone()
        if att is not None:
            return True
    if _table_exists(conn, "v2_session_cleanups"):
        sc = conn.execute(
            "SELECT 1 FROM v2_session_cleanups "
            "WHERE task_id = ? AND blocks_claim = 1 LIMIT 1",
            (task_id,),
        ).fetchone()
        if sc is not None:
            return True
    if _column_exists(conn, "tasks", "pending_launch_attempted"):
        row = conn.execute(
            "SELECT pending_dedup_key, pending_launch_attempted, pending_worktree_id "
            "FROM tasks WHERE id = ? LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is not None and (
            (row["pending_dedup_key"] is not None and int(row["pending_launch_attempted"] or 0))
            or row["pending_worktree_id"] is not None
        ):
            return True
    return False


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
    task_status: str | None = None,
    cli_authority_flag: str | None = None,
) -> str:
    """Build a state-valid closeout prompt delivered to a ``core_v2`` worker when a task is obsolete."""
    if cli_authority_flag is None:
        raw_auth = os.environ.get("AGENT_DISPATCH_TASK_AUTHORITY", "").strip().lower()
        eff_flag = "--local" if raw_auth in {"local", "central"} else None
    else:
        eff_flag = cli_authority_flag.strip() or None
    cli_prefix = f"agent-dispatch {eff_flag}" if eff_flag else "agent-dispatch"
    if task_status == "submitted":
        worker_flag = f" --worker-id {owner}" if owner else ""
        safe_reason = f"obsolete: {reason}".replace('"', "'")
        cmd = f'`{cli_prefix} abandon {task_id} --permit{worker_flag} --reason "{safe_reason}"`'
        return (
            f"Task {task_id} is now obsolete ({reason}; ref: {observation_ref}) while "
            "awaiting verification. Stop pursuing the original goal and do not post new "
            f"review verdicts. Preserve existing work and obligations, then close the "
            f"submitted task with {cmd} so the supervisor retires this session and workspace."
        )
    if owner:
        cmd = f"`{cli_prefix} complete {task_id} {owner}`"
    else:
        cmd = (
            f"`{cli_prefix} complete {task_id} <worker_id>` "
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
    task_cols = {str(r["name"]) for r in conn.execute("PRAGMA table_info(tasks)")}

    updates: list[str] = ["updated_at = ?"]
    params: list[Any] = [ts]
    if update_recovery_prompt and "recovery_prompt" in task_cols:
        updates.append("recovery_prompt = ?")
        params.append(body)
    if "awaiting_steer" in task_cols:
        updates.append("awaiting_steer = 0")
    if "card_draft" in task_cols:
        updates.append("card_draft = NULL")
    if "resume_requested" in task_cols:
        updates.append("resume_requested = 0")
    if wake_suspended and status == "suspended":
        updates.append("status = 'queued'")
        updates.append("owner = NULL")
        # Deliberately preserve ``parked_at`` until ``start_resumed_task()`` clears it
        # after capacity-gated admission, so parked tasks cannot enter the pending-retry
        # fast path and exceed ``max_concurrent``.
        for col in (
            "lease_until",
            "lease_expires_at",
            "suspended_at",
            "suspend_reason",
            "round_started_at",
            "claimed_at",
            "resume_started_at",
            "pickup_confirmed_at",
            "monitor_kind",
            "monitor_not_before",
        ):
            if col in task_cols:
                updates.append(f"{col} = NULL")
        if "not_before" in task_cols:
            updates.append("not_before = 0.0")
    elif wake_suspended and status == "queued" and "not_before" in task_cols:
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
