"""Bounded self-healing re-delivery for stalled ``core_v2`` relevance closeouts."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from .admission import has_table, no_active_legacy_reservation_sql, row_machine_matches
from .bridge_sync import (
    enqueue_core_v2_inbox_and_wake,
    format_closeout_inbox_body,
    is_core_v2_managed_task,
)
from .dead_letter_recovery import bridge_is_healthy
from .models import TaskRecordV2, TaskStatusV2, build_label_filter_sql

if TYPE_CHECKING:
    from .store import TaskStoreV2

log = logging.getLogger("agent-dispatch.core-v2.closeout")

_CLOSEOUT_REARM_NOTE_PREFIX = "closeout_rearmed:"
_MAX_CLOSEOUT_COOLDOWN_S = 1800.0
_MAX_CLOSEOUT_REARMS_PER_CYCLE = 8
_CLOSEOUT_SCAN_PAGE_SIZE = 64


def _is_finalize_fenced(conn: sqlite3.Connection, task_id: str, ts: float) -> bool:
    if not has_table(conn, "task_relevance_finalize_first"):
        return False
    row = conn.execute(
        "SELECT 1 FROM task_relevance_finalize_first "
        "WHERE task_id = ? AND (state = 'unknown' OR (state = 'fenced' AND expires_at > ?)) "
        "LIMIT 1",
        (task_id, ts),
    ).fetchone()
    return row is not None


def _has_pending_cleanup(conn: sqlite3.Connection, task_id: str) -> bool:
    for table in ("v2_session_cleanups", "v2_workspace_cleanups", "v2_workspace_key_cleanups"):
        if has_table(conn, table):
            if conn.execute(
                f"SELECT 1 FROM {table} WHERE task_id = ? LIMIT 1",  # noqa: S608
                (task_id,),
            ).fetchone() is not None:
                return True
    return False


def _pending_cleanup_exclusion_sql(conn: sqlite3.Connection, alias: str = "tasks") -> str:
    parts: list[str] = []
    for table in ("v2_session_cleanups", "v2_workspace_cleanups", "v2_workspace_key_cleanups"):
        if has_table(conn, table):
            parts.append(
                f"AND NOT EXISTS (SELECT 1 FROM {table} c WHERE c.task_id = {alias}.id) "
            )
    return "".join(parts)


def has_unacknowledged_closeout(conn: sqlite3.Connection, task_id: str) -> bool:
    """Return True when ``task_id`` has an unacknowledged ``task_relevance_closeouts`` row."""
    if not has_table(conn, "task_relevance_closeouts"):
        return False
    row = conn.execute(
        "SELECT 1 FROM task_relevance_closeouts "
        "WHERE task_id = ? AND acknowledgement IS NULL LIMIT 1",
        (task_id,),
    ).fetchone()
    return row is not None


def _prior_closeout_rearm_count(conn: sqlite3.Connection, task_id: str) -> int:
    """Count prior recovery redeliveries (``closeout_rearmed:%``) via ``idx_task_events_task``."""
    if not has_table(conn, "task_events"):
        return 0
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM task_events WHERE task_id = ? AND note LIKE ?",
        (task_id, f"{_CLOSEOUT_REARM_NOTE_PREFIX}%"),
    ).fetchone()
    return int(row["n"]) if row is not None else 0


def _closeout_inbox_state(conn: sqlite3.Connection, task_id: str) -> tuple[float, bool]:
    """Return ``(latest_closeout_ts, has_unconsumed)`` from ``task_inbox``."""
    if not has_table(conn, "task_inbox"):
        return 0.0, False
    row = conn.execute(
        "SELECT MAX(COALESCE(consumed_at, created_at, 0.0)) AS last_ts, "
        "SUM(CASE WHEN consumed_at IS NULL THEN 1 ELSE 0 END) AS unconsumed "
        "FROM task_inbox WHERE task_id = ? AND kind = 'closeout'",
        (task_id,),
    ).fetchone()
    if row is None:
        return 0.0, False
    return float(row["last_ts"] or 0.0), bool(row["unconsumed"] or 0)


def _extract_closeout_details(
    conn: sqlite3.Connection, task_id: str
) -> tuple[str, str, str, str | None, float] | None:
    """Return ``(reason, observation_ref, sender, owner, created_at)`` for an unacknowledged closeout."""
    if not has_table(conn, "task_relevance_closeouts"):
        return None
    has_steer = has_table(conn, "task_steer")
    if has_steer:
        row = conn.execute(
            "SELECT c.owner, c.created_at, s.sender, s.fields "
            "FROM task_relevance_closeouts c "
            "LEFT JOIN task_steer s ON s.id = c.steer_id "
            "WHERE c.task_id = ? AND c.acknowledgement IS NULL "
            "ORDER BY c.created_at DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT owner, created_at, NULL AS sender, NULL AS fields "
            "FROM task_relevance_closeouts "
            "WHERE task_id = ? AND acknowledgement IS NULL "
            "ORDER BY created_at DESC LIMIT 1",
            (task_id,),
        ).fetchone()
    if row is None:
        return None
    reason = "obsolete"
    obs_ref = "relevance-closeout"
    raw_fields = row["fields"]
    if isinstance(raw_fields, str) and raw_fields.strip():
        try:
            parsed = json.loads(raw_fields)
            if isinstance(parsed, dict):
                rel = parsed.get("task_relevance") or parsed.get("relevance")
                if isinstance(rel, dict):
                    if isinstance(rel.get("reason"), str) and rel["reason"].strip():
                        reason = rel["reason"].strip()
                    if isinstance(rel.get("observation_ref"), str) and rel["observation_ref"].strip():
                        obs_ref = rel["observation_ref"].strip()
        except ValueError:
            pass
    sender = str(row["sender"]) if row["sender"] is not None else "relevance"
    owner = str(row["owner"]) if row["owner"] is not None else None
    return reason, obs_ref, sender, owner, float(row["created_at"] or 0.0)


def _effective_closeout_cooldown(base_cooldown: float, prior_rearms: int) -> float:
    exp = min(max(int(prior_rearms), 0), 4)
    return float(min(_MAX_CLOSEOUT_COOLDOWN_S, float(base_cooldown) * float(1 << exp)))


def maybe_rearm_started_idle_closeout(
    supervisor: Any,
    task: TaskRecordV2,
    *,
    ts: float,
    report: Any,
) -> bool:
    """Handle an idle ``started`` task that has an unacknowledged relevance closeout.

    Preserves closeout delivery's exception from lane-pause and new-work admission
    gates while still honoring task holds, finalize-first fences, and governance.
    Returns ``True`` when closeout ownership holds the task out of ``idle_turn``
    auto-suspension; returns ``False`` when no unacknowledged closeout applies or
    the retry cap has been exhausted, letting normal suspension proceed.
    """
    cooldown = supervisor._closeout_retry_cooldown_seconds
    max_redeliveries = supervisor._max_closeout_redeliveries
    store: TaskStoreV2 = supervisor._store
    with store._lock:
        if not has_unacknowledged_closeout(store._conn, task.id):
            return False
        if cooldown is None or cooldown < 0.0:
            return False
        if task.hold_reason is not None or task.pending_closeout_delivery_key is not None:
            return True
        if _is_finalize_fenced(store._conn, task.id, ts):
            return True
        last_inbox_ts, has_unconsumed = _closeout_inbox_state(store._conn, task.id)
        if has_unconsumed:
            return True
        prior_rearms = _prior_closeout_rearm_count(store._conn, task.id)
        if max_redeliveries is not None and prior_rearms >= max_redeliveries:
            return False
        details = _extract_closeout_details(store._conn, task.id)
        if details is None:
            return False
        reason, obs_ref, sender, closeout_owner, closeout_created_at = details
        anchor_ts = max(last_inbox_ts, closeout_created_at, float(task.round_started_at or 0.0))
        if (ts - anchor_ts) < _effective_closeout_cooldown(cooldown, prior_rearms):
            return True

    if not supervisor._governance_ready("pre-mutation:rearm-closeout"):
        return True

    with store._lock:
        store._conn.execute("BEGIN IMMEDIATE")
        try:
            cur = store._select_task(task.id)
            if (
                cur is None
                or cur.status is not TaskStatusV2.STARTED
                or cur.attempt != task.attempt
                or cur.hold_reason is not None
                or cur.pending_closeout_delivery_key is not None
                or _is_finalize_fenced(store._conn, task.id, ts)
                or not is_core_v2_managed_task(store._conn, task.id)
            ):
                store._conn.execute("COMMIT")
                return True
            details = _extract_closeout_details(store._conn, task.id)
            if details is None:
                store._conn.execute("COMMIT")
                return False
            last_inbox_ts, has_unconsumed = _closeout_inbox_state(store._conn, task.id)
            if has_unconsumed:
                store._conn.execute("COMMIT")
                return True
            prior_rearms = _prior_closeout_rearm_count(store._conn, task.id)
            if max_redeliveries is not None and prior_rearms >= max_redeliveries:
                store._conn.execute("COMMIT")
                return False
            reason, obs_ref, sender, closeout_owner, closeout_created_at = details
            anchor_ts = max(last_inbox_ts, closeout_created_at, float(cur.round_started_at or 0.0))
            if (ts - anchor_ts) < _effective_closeout_cooldown(cooldown, prior_rearms):
                store._conn.execute("COMMIT")
                return True
            body = format_closeout_inbox_body(
                task.id,
                owner=cur.owner or closeout_owner,
                reason=reason,
                observation_ref=obs_ref,
                task_status=cur.status.value,
                cli_authority_flag=supervisor._cli_authority_flag,
            )
            inserted = enqueue_core_v2_inbox_and_wake(
                store._conn,
                task.id,
                body=body,
                kind="closeout",
                sender=sender,
                ts=ts,
                wake_suspended=False,
                update_recovery_prompt=True,
            )
            if inserted is not None:
                store._audit(
                    task.id,
                    ts=ts,
                    from_status=cur.status.value,
                    to_status=cur.status.value,
                    worker=supervisor._supervisor_id,
                    note=f"{_CLOSEOUT_REARM_NOTE_PREFIX}attempt={prior_rearms + 1}",
                )
                store._conn.execute("COMMIT")
                report.rearmed_closeouts.append(task.id)
                log.info(
                    "Re-enqueued stalled closeout for idle started task %s (redelivery %d)",
                    task.id,
                    prior_rearms + 1,
                )
                return True
            store._conn.execute("COMMIT")
            return True
        except BaseException:
            if store._conn.in_transaction:
                store._conn.execute("ROLLBACK")
            raise


def _list_stalled_suspended_closeout_candidates(
    conn: sqlite3.Connection,
    *,
    repo: str | None,
    target: str | None,
    machine: str | None,
    labels: Sequence[str] | None,
    reject_labels: Sequence[str] | None = None,
    allow_owner: str | None = None,
    only_v2_managed: bool,
    cooldown_seconds: float,
    max_redeliveries: int | None,
    now: float,
    after_task_id: str = "",
) -> tuple[list[str], str]:
    """Page raw ``task_relevance_closeouts`` PKs first so every cycle does strictly O(page) work."""
    if not has_table(conn, "task_relevance_closeouts") or not has_table(conn, "task_inbox"):
        return [], ""
    raw_rows = conn.execute(
        "SELECT task_id, created_at, acknowledgement "
        "FROM task_relevance_closeouts "
        "WHERE task_id > ? "
        "ORDER BY task_id ASC "
        "LIMIT ?",
        (after_task_id, _CLOSEOUT_SCAN_PAGE_SIZE),
    ).fetchall()
    if not raw_rows:
        return [], ""

    raw_next_cursor = (
        str(raw_rows[-1]["task_id"]) if len(raw_rows) >= _CLOSEOUT_SCAN_PAGE_SIZE else ""
    )
    unacked = {
        str(r["task_id"]): float(r["created_at"] or 0.0)
        for r in raw_rows
        if r["acknowledgement"] is None
    }
    if not unacked:
        return [], raw_next_cursor

    label_sql, label_params = build_label_filter_sql(
        labels, reject_labels=reject_labels, allow_owner=allow_owner, table_alias="tasks"
    )
    v2_sql = "AND COALESCE(tasks.core_v2_managed, 0) = 1 " if only_v2_managed else ""
    legacy_sql = no_active_legacy_reservation_sql(conn, "tasks")
    cleanup_sql = _pending_cleanup_exclusion_sql(conn, "tasks")
    fence_sql = ""
    fence_params: tuple[Any, ...] = ()
    if has_table(conn, "task_relevance_finalize_first"):
        fence_sql = (
            "AND NOT EXISTS ("
            "  SELECT 1 FROM task_relevance_finalize_first f "
            "  WHERE f.task_id = tasks.id "
            "    AND (f.state = 'unknown' OR (f.state = 'fenced' AND f.expires_at > ?))"
            ") "
        )
        fence_params = (now,)
    placeholders = ",".join("?" for _ in unacked)
    ordered_ids = sorted(unacked)
    rows = conn.execute(
        f"SELECT tasks.id, tasks.target_machine, tasks.updated_at "  # noqa: S608
        f"FROM tasks "
        f"WHERE tasks.id IN ({placeholders}) "
        "AND tasks.status = 'suspended' "
        "AND tasks.hold_reason IS NULL "
        "AND tasks.pending_closeout_delivery_key IS NULL "
        "AND COALESCE(tasks.core_v2_managed, 0) = 1 "
        "AND (? IS NULL OR tasks.repo = ?) "
        "AND (? IS NULL OR tasks.target = ? OR tasks.target IS NULL) "
        f"{v2_sql}"
        f"{legacy_sql}"
        f"{cleanup_sql}"
        f"{fence_sql}"
        f"{label_sql} "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM task_inbox ti "
        "  WHERE ti.task_id = tasks.id AND ti.kind = 'closeout' AND ti.consumed_at IS NULL"
        ") "
        "ORDER BY tasks.id ASC",
        (*ordered_ids, repo, repo, target, target, *fence_params, *label_params),
    ).fetchall()
    selected: list[str] = []
    for row in rows:
        tid = str(row["id"])
        if not row_machine_matches(row["target_machine"], machine):
            continue
        if not is_core_v2_managed_task(conn, tid):
            continue
        last_inbox_ts, has_unconsumed = _closeout_inbox_state(conn, tid)
        if has_unconsumed:
            continue
        prior_rearms = _prior_closeout_rearm_count(conn, tid)
        if max_redeliveries is not None and prior_rearms >= max_redeliveries:
            continue
        anchor_ts = max(
            last_inbox_ts,
            unacked[tid],
            float(row["updated_at"] or 0.0),
        )
        if (now - anchor_ts) < _effective_closeout_cooldown(cooldown_seconds, prior_rearms):
            continue
        selected.append(tid)
        if len(selected) >= _MAX_CLOSEOUT_REARMS_PER_CYCLE:
            return selected, tid
    return selected, raw_next_cursor


def rearm_stalled_suspended_closeouts(
    store: TaskStoreV2,
    *,
    supervisor_id: str,
    repo: str | None = None,
    target: str | None = None,
    machine: str | None = None,
    labels: Sequence[str] | None = None,
    reject_labels: Sequence[str] | None = None,
    only_v2_managed: bool = False,
    cooldown_seconds: float | None = 120.0,
    max_redeliveries: int | None = 5,
    cli_authority_flag: str | None = None,
    bridge_ready_fn: Callable[[], bool] | None = None,
    scan_cursor: list[str] | None = None,
    now: float | None = None,
) -> list[str]:
    """Wake suspended V2 tasks whose relevance closeout went unacknowledged after cooldown."""
    if cooldown_seconds is None or cooldown_seconds < 0.0:
        return []
    ts = time.time() if now is None else float(now)
    start_cursor = scan_cursor[0] if scan_cursor else ""
    with store._lock:
        eligible, next_cursor = _list_stalled_suspended_closeout_candidates(
            store._conn,
            repo=repo,
            target=target,
            machine=machine,
            labels=labels,
            reject_labels=reject_labels,
            allow_owner=supervisor_id,
            only_v2_managed=only_v2_managed,
            cooldown_seconds=float(cooldown_seconds),
            max_redeliveries=max_redeliveries,
            now=ts,
            after_task_id=start_cursor,
        )
        # Wrap back to the start only when we genuinely reached the end of the table
        # (next_cursor == ""), never when more pages remain past the current page.
        if not eligible and start_cursor and not next_cursor:
            eligible, next_cursor = _list_stalled_suspended_closeout_candidates(
                store._conn,
                repo=repo,
                target=target,
                machine=machine,
                labels=labels,
                reject_labels=reject_labels,
                allow_owner=supervisor_id,
                only_v2_managed=only_v2_managed,
                cooldown_seconds=float(cooldown_seconds),
                max_redeliveries=max_redeliveries,
                now=ts,
                after_task_id="",
            )
    if scan_cursor is not None:
        scan_cursor[0] = next_cursor
    if not eligible:
        return []
    if bridge_ready_fn is not None:
        try:
            if not bridge_ready_fn():
                return []
        except Exception as exc:
            log.debug("Deferring stalled closeout re-arm; Bridge health check failed: %s", exc)
            return []

    rearmed: list[str] = []
    with store._lock:
        for tid in eligible:
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = store._select_task(tid)
                if (
                    cur is None
                    or cur.status is not TaskStatusV2.SUSPENDED
                    or cur.hold_reason is not None
                    or cur.pending_closeout_delivery_key is not None
                    or _has_pending_cleanup(store._conn, tid)
                    or _is_finalize_fenced(store._conn, tid, ts)
                    or not is_core_v2_managed_task(store._conn, tid)
                ):
                    store._conn.execute("COMMIT")
                    continue
                details = _extract_closeout_details(store._conn, tid)
                if details is None:
                    store._conn.execute("COMMIT")
                    continue
                last_inbox_ts, has_unconsumed = _closeout_inbox_state(store._conn, tid)
                if has_unconsumed:
                    store._conn.execute("COMMIT")
                    continue
                prior_rearms = _prior_closeout_rearm_count(store._conn, tid)
                if max_redeliveries is not None and prior_rearms >= max_redeliveries:
                    store._conn.execute("COMMIT")
                    continue
                reason, obs_ref, sender, closeout_owner, closeout_created_at = details
                anchor_ts = max(last_inbox_ts, closeout_created_at, float(cur.updated_at or 0.0))
                if (ts - anchor_ts) < _effective_closeout_cooldown(float(cooldown_seconds), prior_rearms):
                    store._conn.execute("COMMIT")
                    continue
                body = format_closeout_inbox_body(
                    tid,
                    owner=cur.owner or closeout_owner,
                    reason=reason,
                    observation_ref=obs_ref,
                    task_status=cur.status.value,
                    cli_authority_flag=cli_authority_flag,
                )
                inserted = enqueue_core_v2_inbox_and_wake(
                    store._conn,
                    tid,
                    body=body,
                    kind="closeout",
                    sender=sender,
                    ts=ts,
                    wake_suspended=True,
                    update_recovery_prompt=True,
                )
                if inserted is not None:
                    store._audit(
                        tid,
                        ts=ts,
                        from_status=TaskStatusV2.SUSPENDED.value,
                        to_status=TaskStatusV2.QUEUED.value,
                        worker=supervisor_id,
                        note=f"{_CLOSEOUT_REARM_NOTE_PREFIX}attempt={prior_rearms + 1}",
                    )
                    store._conn.execute("COMMIT")
                    rearmed.append(tid)
                else:
                    store._conn.execute("COMMIT")
            except BaseException:
                if store._conn.in_transaction:
                    store._conn.execute("ROLLBACK")
                raise
    if rearmed:
        log.info("Re-armed %d stalled suspended closeout task(s) back to queued", len(rearmed))
    return rearmed


def run_closeout_recovery_pass(supervisor: Any, *, ts: float, report: Any) -> None:
    """Re-arm stalled suspended relevance closeouts using shared health-probe backoff."""
    cooldown = supervisor._closeout_retry_cooldown_seconds
    if cooldown is None or ts < supervisor._dead_letter_health_next_probe:
        return

    def _probe_bridge_health() -> bool:
        if bridge_is_healthy(supervisor._bridge):
            supervisor._dead_letter_health_failures = 0
            supervisor._dead_letter_health_next_probe = 0.0
            return True
        fails = supervisor._dead_letter_health_failures + 1
        supervisor._dead_letter_health_failures = fails
        supervisor._dead_letter_health_next_probe = ts + min(300.0, 15.0 * (2 ** min(fails - 1, 5)))
        return False

    cursor_box = [str(getattr(supervisor, "_closeout_scan_cursor", ""))]
    report.rearmed_closeouts.extend(
        rearm_stalled_suspended_closeouts(
            supervisor._store,
            supervisor_id=supervisor._supervisor_id,
            repo=supervisor._repo,
            target=supervisor._scope_target,
            machine=supervisor._machine,
            labels=supervisor._labels,
            reject_labels=supervisor._reject_labels,
            only_v2_managed=supervisor._only_v2_managed,
            cooldown_seconds=cooldown,
            max_redeliveries=supervisor._max_closeout_redeliveries,
            cli_authority_flag=supervisor._cli_authority_flag,
            bridge_ready_fn=_probe_bridge_health,
            scan_cursor=cursor_box,
            now=ts,
        )
    )
    supervisor._closeout_scan_cursor = cursor_box[0]
