"""Automatic supersession and bounded self-healing recovery for ``core_v2`` dead-letter tasks."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import urllib.request
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from .admission import has_table, row_machine_matches
from .models import TaskStatusV2, build_label_filter_sql

if TYPE_CHECKING:
    from .store import TaskStoreV2

log = logging.getLogger("agent-dispatch.core-v2.dead-letter")

_SUPERSEDING_STATUSES_SQL = (
    "('proposed', 'queued', 'claimed', 'started', 'suspended', 'submitted', "
    "'completed', 'abandoned', 'dead_letter')"
)
_ACTIVE_OCCUPANT_PREDICATE_SQL = (
    "(status IN ('proposed', 'queued', 'claimed', 'started', 'suspended') "
    "OR (status = 'submitted' AND COALESCE(require_verification, 0) != 0))"
)
_SELF_HEAL_NOTE_PREFIX = "self_heal_dead_letter:"
_MAX_RECOVERY_COOLDOWN_S = 3600.0
_MAX_RECOVERIES_PER_CYCLE = 8
_MAX_SUPERSESSIONS_PER_CYCLE = 32


_HEALTH_PROBE_TIMEOUT_S = 2.0


def bridge_is_healthy(bridge: Any, *, timeout_s: float = _HEALTH_PROBE_TIMEOUT_S) -> bool:
    """Return True when ``bridge`` passes a short-budget live health probe."""
    check_fn = getattr(bridge, "check_health", None)
    if callable(check_fn):
        return bool(check_fn())
    conn_fn = getattr(bridge, "_connection", None)
    opener_fn = getattr(bridge, "_http_opener", None)
    if callable(conn_fn) and callable(opener_fn):
        from .bridge_adapter import build_authorization_header

        budget = max(0.25, float(timeout_s))
        try:
            conn = conn_fn()
            req = urllib.request.Request(f"{conn.base_url}/health", method="GET")
            req.add_header("Authorization", build_authorization_header(conn.token))
            req.add_header("Accept", "application/json")
            resp = opener_fn(req, budget)
            try:
                status = int(getattr(resp, "status", 200))
                raw = resp.read()
            finally:
                resp.close()
            return status == 200 and isinstance(json.loads(raw.decode("utf-8", errors="replace")), dict)
        except Exception:
            inv = getattr(bridge, "_invalidate_connection", None)
            if callable(inv):
                inv()
            return False
    req_fn = getattr(bridge, "_request_json", None)
    if callable(req_fn):
        try:
            code, payload = req_fn("GET", "/health", retry_on_conn_refresh=False)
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


def _find_active_occupant(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    repo: str,
    dedup_key: str | None,
) -> str | None:
    """Return any sibling currently occupying the unique ``(repo, dedup_key)`` index."""
    if dedup_key is None:
        return None
    row = conn.execute(
        "SELECT id FROM tasks WHERE repo = ? AND dedup_key = ? AND id != ? "
        f"AND {_ACTIVE_OCCUPANT_PREDICATE_SQL} "  # noqa: S608
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (repo, dedup_key, task_id),
    ).fetchone()
    return str(row["id"]) if row is not None else None


def _find_newer_superseding_sibling(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    repo: str,
    dedup_key: str | None,
    created_at: float,
) -> str | None:
    """Return a newer active or completed sibling for ``(repo, dedup_key)``, if any."""
    if dedup_key is None:
        return None
    row = conn.execute(
        f"SELECT id FROM tasks WHERE repo = ? AND dedup_key = ? AND id != ? "  # noqa: S608
        f"AND status IN {_SUPERSEDING_STATUSES_SQL} "
        "AND (created_at > ? OR (created_at = ? AND id > ?)) "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (repo, dedup_key, task_id, created_at, created_at, task_id),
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


def _retained_exclusion_sql(conn: sqlite3.Connection, alias: str = "tasks") -> str:
    clauses: list[str] = []
    if has_table(conn, "task_events"):
        clauses.append(
            "AND NOT EXISTS ("
            "  SELECT 1 FROM task_events te "
            f"  WHERE te.task_id = {alias}.id AND ("
            "    te.note LIKE '%retained_worktree=%' "
            "    OR te.note LIKE '%rejected_submission%' "
            "    OR te.note LIKE '%obsolete_submitted%'"
            "  )"
            ") "
        )
    if has_table(conn, "task_steer"):
        clauses.append(
            "AND NOT EXISTS ("
            "  SELECT 1 FROM task_steer ts "
            f"  WHERE ts.task_id = {alias}.id AND ts.sender = 'evaluator' "
            "    AND ts.fields LIKE '%verification_rejection%'"
            ") "
        )
    return "".join(clauses)


def _pending_cleanup_exclusion_sql(conn: sqlite3.Connection, alias: str = "tasks") -> str:
    clauses: list[str] = []
    for table in ("v2_session_cleanups", "v2_workspace_cleanups", "v2_workspace_key_cleanups"):
        if has_table(conn, table):
            clauses.append(
                f"AND NOT EXISTS (SELECT 1 FROM {table} c WHERE c.task_id = {alias}.id) "
            )
    return "".join(clauses)


def _list_superseded_dead_letter_candidates(
    conn: sqlite3.Connection,
    *,
    repo: str | None,
    target: str | None,
    machine: str | None,
    labels: Sequence[str] | None,
    reject_labels: Sequence[str] | None = None,
    only_v2_managed: bool,
) -> list[sqlite3.Row]:
    """Preselect eligible superseded dead_letter rows with keyset pagination past skipped rows."""
    label_sql, label_params = build_label_filter_sql(
        labels, reject_labels=reject_labels, table_alias="tasks"
    )
    v2_sql = "AND COALESCE(tasks.core_v2_managed, 0) = 1 " if only_v2_managed else ""
    retained_sql = _retained_exclusion_sql(conn, "tasks")
    page_size = _MAX_SUPERSESSIONS_PER_CYCLE * 2
    selected: list[sqlite3.Row] = []
    cursor_ts: float | None = None
    cursor_id = ""
    while len(selected) < _MAX_SUPERSESSIONS_PER_CYCLE:
        cursor_sql = (
            "AND (COALESCE(tasks.updated_at, 0.0) > ? "
            "     OR (COALESCE(tasks.updated_at, 0.0) = ? AND tasks.id > ?)) "
            if cursor_ts is not None
            else ""
        )
        cursor_params: tuple[Any, ...] = (
            (cursor_ts, cursor_ts, cursor_id) if cursor_ts is not None else ()
        )
        rows = conn.execute(
            "SELECT tasks.id, tasks.repo, tasks.dedup_key, tasks.target_machine, "
            "tasks.created_at, tasks.updated_at "
            "FROM tasks "
            "WHERE tasks.status = 'dead_letter' "
            "AND tasks.dedup_key IS NOT NULL "
            "AND (? IS NULL OR tasks.repo = ?) "
            "AND (? IS NULL OR tasks.target = ? OR tasks.target IS NULL) "
            f"{v2_sql}"
            f"{retained_sql}"
            f"{label_sql} "
            f"{cursor_sql}"
            "AND EXISTS ("
            "  SELECT 1 FROM tasks newer "
            "  WHERE newer.repo = tasks.repo "
            "    AND newer.dedup_key = tasks.dedup_key "
            "    AND newer.id != tasks.id "
            f"    AND newer.status IN {_SUPERSEDING_STATUSES_SQL} "  # noqa: S608
            "    AND (newer.created_at > tasks.created_at "
            "         OR (newer.created_at = tasks.created_at AND newer.id > tasks.id))"
            ") "
            "ORDER BY COALESCE(tasks.updated_at, 0.0) ASC, tasks.id ASC "
            "LIMIT ?",
            (repo, repo, target, target, *label_params, *cursor_params, page_size),
        ).fetchall()
        if not rows:
            break
        for row in rows:
            if row_machine_matches(row["target_machine"], machine):
                selected.append(row)
                if len(selected) >= _MAX_SUPERSESSIONS_PER_CYCLE:
                    break
        if len(rows) < page_size:
            break
        cursor_ts = float(rows[-1]["updated_at"] or 0.0)
        cursor_id = str(rows[-1]["id"])
    return selected


def _list_recoverable_dead_letter_candidates(
    conn: sqlite3.Connection,
    *,
    repo: str | None,
    target: str | None,
    machine: str | None,
    labels: Sequence[str] | None,
    reject_labels: Sequence[str] | None = None,
    only_v2_managed: bool,
    cooldown_seconds: float,
    max_recoveries: int | None,
    now: float,
) -> list[str]:
    """Preselect eligible recoverable dead_letter IDs with SQL exclusions and keyset pagination."""
    label_sql, label_params = build_label_filter_sql(
        labels, reject_labels=reject_labels, table_alias="tasks"
    )
    v2_sql = "AND COALESCE(tasks.core_v2_managed, 0) = 1 " if only_v2_managed else ""
    retained_sql = _retained_exclusion_sql(conn, "tasks")
    cleanup_sql = _pending_cleanup_exclusion_sql(conn, "tasks")
    max_rec_sql = ""
    max_rec_params: tuple[Any, ...] = ()
    if max_recoveries is not None and has_table(conn, "task_events"):
        max_rec_sql = (
            "AND (SELECT COUNT(*) FROM task_events te "
            "     WHERE te.task_id = tasks.id AND te.note LIKE ?) < ? "
        )
        max_rec_params = (f"{_SELF_HEAL_NOTE_PREFIX}%", int(max_recoveries))
    occ_sql = _ACTIVE_OCCUPANT_PREDICATE_SQL.replace("status", "sib.status").replace(
        "require_verification", "sib.require_verification"
    )
    min_updated_before = now - float(cooldown_seconds)
    page_size = _MAX_RECOVERIES_PER_CYCLE * 4
    selected: list[str] = []
    cursor_ts: float | None = None
    cursor_id = ""
    while len(selected) < _MAX_RECOVERIES_PER_CYCLE:
        cursor_sql = (
            "AND (COALESCE(tasks.updated_at, 0.0) > ? "
            "     OR (COALESCE(tasks.updated_at, 0.0) = ? AND tasks.id > ?)) "
            if cursor_ts is not None
            else ""
        )
        cursor_params: tuple[Any, ...] = (
            (cursor_ts, cursor_ts, cursor_id) if cursor_ts is not None else ()
        )
        rows = conn.execute(
            "SELECT tasks.id, tasks.target_machine, tasks.created_at, tasks.updated_at "
            "FROM tasks "
            "WHERE tasks.status = 'dead_letter' "
            "AND tasks.hold_reason IS NULL "
            "AND COALESCE(tasks.updated_at, tasks.created_at, 0.0) <= ? "
            "AND (? IS NULL OR tasks.repo = ?) "
            "AND (? IS NULL OR tasks.target = ? OR tasks.target IS NULL) "
            f"{v2_sql}"
            f"{retained_sql}"
            f"{cleanup_sql}"
            f"{max_rec_sql}"
            f"{label_sql} "
            f"{cursor_sql}"
            "AND NOT EXISTS ("
            "  SELECT 1 FROM tasks sib "
            "  WHERE tasks.dedup_key IS NOT NULL "
            "    AND sib.repo = tasks.repo "
            "    AND sib.dedup_key = tasks.dedup_key "
            "    AND sib.id != tasks.id "
            f"    AND ({occ_sql} OR ("  # noqa: S608
            f"      sib.status IN {_SUPERSEDING_STATUSES_SQL} "
            "      AND (sib.created_at > tasks.created_at "
            "           OR (sib.created_at = tasks.created_at AND sib.id > tasks.id))"
            "    ))"
            ") "
            "ORDER BY COALESCE(tasks.updated_at, 0.0) ASC, tasks.id ASC "
            "LIMIT ?",
            (
                min_updated_before,
                repo,
                repo,
                target,
                target,
                *max_rec_params,
                *label_params,
                *cursor_params,
                page_size,
            ),
        ).fetchall()
        if not rows:
            break
        for row in rows:
            if not row_machine_matches(row["target_machine"], machine):
                continue
            tid = str(row["id"])
            prior = _prior_self_heal_count(conn, tid)
            if max_recoveries is not None and prior >= max_recoveries:
                continue
            eff_cooldown = min(_MAX_RECOVERY_COOLDOWN_S, float(cooldown_seconds) * (2 ** min(prior, 4)))
            updated_at = float(row["updated_at"] or row["created_at"] or 0.0)
            if (now - updated_at) < eff_cooldown:
                continue
            selected.append(tid)
            if len(selected) >= _MAX_RECOVERIES_PER_CYCLE:
                break
        if len(rows) < page_size:
            break
        cursor_ts = float(rows[-1]["updated_at"] or 0.0)
        cursor_id = str(rows[-1]["id"])
    return selected


def reconcile_superseded_dead_letters(
    store: TaskStoreV2,
    *,
    repo: str | None = None,
    target: str | None = None,
    machine: str | None = None,
    labels: Sequence[str] | None = None,
    reject_labels: Sequence[str] | None = None,
    only_v2_managed: bool = False,
    now: float | None = None,
) -> list[str]:
    """Transition historical ``dead_letter`` tasks superseded by a newer active/completed sibling to ``abandoned``."""
    ts = time.time() if now is None else float(now)
    superseded: list[str] = []
    with store._lock:
        candidates = _list_superseded_dead_letter_candidates(
            store._conn,
            repo=repo,
            target=target,
            machine=machine,
            labels=labels,
            reject_labels=reject_labels,
            only_v2_managed=only_v2_managed,
        )
        for row in candidates:
            tid = str(row["id"])
            dk = row["dedup_key"]
            if dk is None or _has_retained_workspace_or_rejection(store._conn, tid):
                continue
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = store._select_task(tid)
                if cur is None or cur.status is not TaskStatusV2.DEAD_LETTER or cur.dedup_key is None:
                    store._conn.execute("COMMIT")
                    continue
                if _has_retained_workspace_or_rejection(store._conn, tid):
                    store._conn.execute("COMMIT")
                    continue
                newer_id = _find_newer_superseding_sibling(
                    store._conn,
                    task_id=tid,
                    repo=cur.repo,
                    dedup_key=cur.dedup_key,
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
    reject_labels: Sequence[str] | None = None,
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
    with store._lock:
        eligible = _list_recoverable_dead_letter_candidates(
            store._conn,
            repo=repo,
            target=target,
            machine=machine,
            labels=labels,
            reject_labels=reject_labels,
            only_v2_managed=only_v2_managed,
            cooldown_seconds=float(cooldown_seconds),
            max_recoveries=max_recoveries,
            now=ts,
        )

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
        for tid in eligible:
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
                eff_cooldown = min(
                    _MAX_RECOVERY_COOLDOWN_S, float(cooldown_seconds) * (2 ** min(prior, 4))
                )
                cur_updated = float(cur.updated_at or cur.created_at or 0.0)
                if (ts - cur_updated) < eff_cooldown:
                    store._conn.execute("COMMIT")
                    continue
                if cur.dedup_key is not None and (
                    _find_active_occupant(
                        store._conn, task_id=tid, repo=cur.repo, dedup_key=cur.dedup_key
                    )
                    or _find_newer_superseding_sibling(
                        store._conn,
                        task_id=tid,
                        repo=cur.repo,
                        dedup_key=cur.dedup_key,
                        created_at=cur.created_at,
                    )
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


def run_dead_letter_recovery_pass(
    supervisor: Any,
    *,
    ts: float,
    report: Any,
) -> None:
    """Run bounded dead-letter self-healing with supervisor-owned Bridge health probe backoff."""
    cooldown = supervisor._dead_letter_recovery_cooldown_seconds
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

    report.recovered_dead_letters.extend(
        recover_dead_letter_tasks(
            supervisor._store,
            supervisor_id=supervisor._supervisor_id,
            repo=supervisor._repo,
            target=supervisor._scope_target,
            machine=supervisor._machine,
            labels=supervisor._labels,
            reject_labels=supervisor._reject_labels,
            only_v2_managed=supervisor._only_v2_managed,
            cooldown_seconds=cooldown,
            max_recoveries=supervisor._max_dead_letter_recoveries,
            bridge_ready_fn=_probe_bridge_health,
            now=ts,
        )
    )
