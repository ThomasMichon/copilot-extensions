"""Automatic supersession and bounded self-healing recovery for ``core_v2`` dead-letter tasks."""

from __future__ import annotations

import logging
import sqlite3
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from .admission import has_table, row_machine_matches
from .models import TaskStatusV2, build_label_filter_sql

if TYPE_CHECKING:
    from .store import TaskStoreV2

log = logging.getLogger("agent-dispatch.core-v2.dead-letter")

_ACTIVE_OR_COMPLETED_SQL = "('queued', 'claimed', 'started', 'suspended', 'submitted', 'completed')"
_SELF_HEAL_NOTE_PREFIX = "self_heal_dead_letter:"
_MAX_RECOVERY_COOLDOWN_S = 3600.0
_MAX_RECOVERIES_PER_CYCLE = 8


def bridge_is_healthy(bridge: Any) -> bool:
    """Return True when ``bridge`` passes a live health probe (or does not expose one)."""
    check_fn = getattr(bridge, "check_health", None)
    if callable(check_fn):
        return bool(check_fn())
    req_fn = getattr(bridge, "_request_json", None)
    if callable(req_fn):
        try:
            code, payload = req_fn("GET", "/health")
            return code == 200 and isinstance(payload, dict)
        except Exception:
            return False
    return True


def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    return any(str(r["name"]) == column for r in conn.execute(f"PRAGMA table_info({table})"))  # noqa: S608


def _has_retained_workspace_or_rejection(conn: sqlite3.Connection, task_id: str) -> bool:
    """Return True when ``task_id`` preserves an evaluator-rejected or retained-workspace dead-letter."""
    if has_table(conn, "task_events"):
        row = conn.execute(
            "SELECT 1 FROM task_events "
            "WHERE task_id = ? AND ("
            "  note LIKE '%retained_worktree=%' "
            "  OR note LIKE '%rejected_submission%' "
            "  OR note LIKE '%obsolete_submitted%'"
            ") LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is not None:
            return True
    if has_table(conn, "task_steer"):
        row = conn.execute(
            "SELECT 1 FROM task_steer "
            "WHERE task_id = ? AND sender = 'evaluator' "
            "  AND fields LIKE '%verification_rejection%' LIMIT 1",
            (task_id,),
        ).fetchone()
        if row is not None:
            return True
    return False


def _has_pending_cleanup(conn: sqlite3.Connection, task_id: str) -> bool:
    """Return True if any deferred session/workspace teardown row is still queued for ``task_id``."""
    for table in ("v2_session_cleanups", "v2_workspace_cleanups", "v2_workspace_key_cleanups"):
        if has_table(conn, table):
            row = conn.execute(
                f"SELECT 1 FROM {table} WHERE task_id = ? LIMIT 1",  # noqa: S608
                (task_id,),
            ).fetchone()
            if row is not None:
                return True
    return False


def _find_sibling_task(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    repo: str,
    dedup_key: str,
    newer_only: bool,
    created_at: float,
) -> str | None:
    if not dedup_key:
        return None
    if newer_only:
        row = conn.execute(
            f"SELECT id FROM tasks WHERE repo = ? AND dedup_key = ? AND id != ? "  # noqa: S608
            f"AND status IN {_ACTIVE_OR_COMPLETED_SQL} "
            "AND (created_at > ? OR (created_at = ? AND id > ?)) "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo, dedup_key, task_id, created_at, created_at, task_id),
        ).fetchone()
    else:
        row = conn.execute(
            f"SELECT id FROM tasks WHERE repo = ? AND dedup_key = ? AND id != ? "  # noqa: S608
            f"AND status IN {_ACTIVE_OR_COMPLETED_SQL} "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (repo, dedup_key, task_id),
        ).fetchone()
    return str(row["id"]) if row is not None else None


def _prior_self_heal_count(conn: sqlite3.Connection, task_id: str) -> int:
    if not has_table(conn, "task_events"):
        return 0
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM task_events "
        "WHERE task_id = ? AND note LIKE ?",
        (task_id, f"{_SELF_HEAL_NOTE_PREFIX}%"),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def _list_scoped_dead_letters(
    conn: sqlite3.Connection,
    *,
    repo: str | None,
    target: str | None,
    machine: str | None,
    labels: Sequence[str] | None,
    only_v2_managed: bool,
) -> list[sqlite3.Row]:
    label_sql, label_params = build_label_filter_sql(labels, table_alias="tasks")
    v2_sql = "AND COALESCE(core_v2_managed, 0) = 1 " if only_v2_managed else ""
    rows = conn.execute(
        "SELECT id, repo, dedup_key, target_machine, hold_reason, created_at, updated_at "
        "FROM tasks "
        "WHERE status = 'dead_letter' "
        "AND (? IS NULL OR repo = ?) "
        "AND (? IS NULL OR target = ? OR target IS NULL) "
        f"{v2_sql}"
        f"{label_sql} "
        "ORDER BY updated_at ASC, id ASC",
        (repo, repo, target, target, *label_params),
    ).fetchall()
    return [r for r in rows if row_machine_matches(r["target_machine"], machine)]


def reconcile_superseded_dead_letters(
    store: TaskStoreV2,
    *,
    repo: str | None = None,
    target: str | None = None,
    machine: str | None = None,
    labels: Sequence[str] | None = None,
    only_v2_managed: bool = False,
    now: float | None = None,
) -> list[str]:
    """Transition historical ``dead_letter`` tasks superseded by a newer active/completed sibling to ``abandoned``."""
    ts = time.time() if now is None else float(now)
    superseded: list[str] = []
    with store._lock:
        candidates = _list_scoped_dead_letters(
            store._conn,
            repo=repo,
            target=target,
            machine=machine,
            labels=labels,
            only_v2_managed=only_v2_managed,
        )
        for row in candidates:
            tid = str(row["id"])
            dk = str(row["dedup_key"] or "")
            if not dk:
                continue
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = store._select_task(tid)
                if cur is None or cur.status is not TaskStatusV2.DEAD_LETTER:
                    store._conn.execute("COMMIT")
                    continue
                if _has_retained_workspace_or_rejection(store._conn, tid):
                    store._conn.execute("COMMIT")
                    continue
                newer_id = _find_sibling_task(
                    store._conn,
                    task_id=tid,
                    repo=cur.repo,
                    dedup_key=dk,
                    newer_only=True,
                    created_at=cur.created_at,
                )
                if newer_id is None:
                    store._conn.execute("COMMIT")
                    continue
                if _has_column(store._conn, "tasks", "completed_at"):
                    store._conn.execute(
                        "UPDATE tasks SET status = 'abandoned', owner = NULL, lease_until = NULL, "
                        "completed_at = COALESCE(completed_at, ?), updated_at = ? "
                        "WHERE id = ? AND status = 'dead_letter'",
                        (ts, ts, tid),
                    )
                else:
                    store._conn.execute(
                        "UPDATE tasks SET status = 'abandoned', owner = NULL, lease_until = NULL, "
                        "updated_at = ? WHERE id = ? AND status = 'dead_letter'",
                        (ts, tid),
                    )
                store._sync_legacy_task_fields_locked(
                    tid, owner_session_id=None, lease_expires_at=None
                )
                store._audit(
                    tid,
                    ts=ts,
                    from_status=TaskStatusV2.DEAD_LETTER.value,
                    to_status=TaskStatusV2.ABANDONED.value,
                    worker=None,
                    note=f"superseded_by:{newer_id}",
                )
                store._conn.execute("COMMIT")
                superseded.append(tid)
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise
    if superseded:
        log.info("Reconciled %d superseded dead_letter task(s) to abandoned", len(superseded))
    return superseded


def recover_dead_letter_tasks(
    store: TaskStoreV2,
    *,
    supervisor_id: str,
    repo: str | None = None,
    target: str | None = None,
    machine: str | None = None,
    labels: Sequence[str] | None = None,
    only_v2_managed: bool = False,
    cooldown_seconds: float | None = 300.0,
    max_recoveries: int | None = 5,
    bridge_ready_fn: Callable[[], bool] | None = None,
    now: float | None = None,
) -> list[str]:
    """Automatically self-heal eligible ``dead_letter`` tasks back to ``queued`` after cooldown."""
    if cooldown_seconds is None or cooldown_seconds < 0.0:
        return []
    ts = time.time() if now is None else float(now)
    eligible: list[tuple[str, int]] = []
    with store._lock:
        rows = _list_scoped_dead_letters(
            store._conn,
            repo=repo,
            target=target,
            machine=machine,
            labels=labels,
            only_v2_managed=only_v2_managed,
        )
        for row in rows:
            if row["hold_reason"] is not None:
                continue
            tid = str(row["id"])
            prior = _prior_self_heal_count(store._conn, tid)
            if max_recoveries is not None and prior >= max_recoveries:
                continue
            eff_cooldown = min(_MAX_RECOVERY_COOLDOWN_S, float(cooldown_seconds) * (2 ** min(prior, 4)))
            updated_at = float(row["updated_at"] or row["created_at"] or 0.0)
            if (ts - updated_at) < eff_cooldown:
                continue
            if _has_retained_workspace_or_rejection(store._conn, tid):
                continue
            if _has_pending_cleanup(store._conn, tid):
                continue
            dk = str(row["dedup_key"] or "")
            if dk and _find_sibling_task(
                store._conn,
                task_id=tid,
                repo=str(row["repo"] or ""),
                dedup_key=dk,
                newer_only=False,
                created_at=float(row["created_at"] or 0.0),
            ):
                continue
            eligible.append((tid, prior))
            if len(eligible) >= _MAX_RECOVERIES_PER_CYCLE:
                break

    if not eligible:
        return []
    if bridge_ready_fn is not None:
        try:
            if not bridge_ready_fn():
                return []
        except Exception as exc:
            log.debug("Deferring dead-letter self-heal; Bridge health check failed: %s", exc)
            return []

    recovered: list[str] = []
    with store._lock:
        for tid, _prior_hint in eligible:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = store._select_task(tid)
                if cur is None or cur.status is not TaskStatusV2.DEAD_LETTER or cur.hold_reason is not None:
                    store._conn.execute("COMMIT")
                    continue
                if _has_retained_workspace_or_rejection(store._conn, tid) or _has_pending_cleanup(
                    store._conn, tid
                ):
                    store._conn.execute("COMMIT")
                    continue
                prior = _prior_self_heal_count(store._conn, tid)
                if max_recoveries is not None and prior >= max_recoveries:
                    store._conn.execute("COMMIT")
                    continue
                if cur.dedup_key and _find_sibling_task(
                    store._conn,
                    task_id=tid,
                    repo=cur.repo,
                    dedup_key=cur.dedup_key,
                    newer_only=False,
                    created_at=cur.created_at,
                ):
                    store._conn.execute("COMMIT")
                    continue
                completed_clause = (
                    "completed_at = NULL, " if _has_column(store._conn, "tasks", "completed_at") else ""
                )
                store._conn.execute(
                    "UPDATE tasks SET status = 'queued', owner = NULL, lease_until = NULL, "
                    "claimed_at = NULL, round_started_at = NULL, resume_started_at = NULL, "
                    f"parked_at = NULL, pickup_confirmed_at = NULL, {completed_clause}"
                    "not_before = 0.0, failure_count = 0, "
                    "pending_dedup_key = NULL, pending_worktree_id = NULL, "
                    "pending_launch_attempted = 0, pending_launch_prompt = NULL, "
                    "pending_launch_copilot_args = NULL, pending_launch_worktree_dir = NULL, "
                    "pending_delivery_key = NULL, pending_delivery_prompt = NULL, "
                    "pending_delivery_inbox_ids = NULL, "
                    "pending_closeout_delivery_key = NULL, pending_closeout_delivery_prompt = NULL, "
                    "pending_closeout_delivery_inbox_ids = NULL, "
                    "execution_key = NULL, updated_at = ? "
                    "WHERE id = ? AND status = 'dead_letter'",
                    (ts, tid),
                )
                store._sync_legacy_task_fields_locked(
                    tid, owner_session_id=None, lease_expires_at=None
                )
                store._audit(
                    tid,
                    ts=ts,
                    from_status=TaskStatusV2.DEAD_LETTER.value,
                    to_status=TaskStatusV2.QUEUED.value,
                    worker=supervisor_id,
                    note=f"{_SELF_HEAL_NOTE_PREFIX}recovery={prior + 1}",
                )
                store._conn.execute("COMMIT")
                recovered.append(tid)
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise
    if recovered:
        log.info("Self-healed %d dead_letter task(s) back to queued", len(recovered))
    return recovered
