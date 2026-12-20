"""Live-session alias helpers."""

from __future__ import annotations

#: SQL resolving a (possibly retired) live-session id to its current id inside
#: the same statement as a read or write, so a concurrent rename can't slip in
#: between lookup and write. Aliases are kept one hop deep: each rename
#: re-points existing aliases at the newest id. Binds the id twice.
CANONICAL_SESSION_SQL = (
    "COALESCE((SELECT target_session_id FROM live_session_aliases "
    "WHERE alias_session_id = ?), ?)"
)

# Retained rows name their original native context; only legacy rows follow
# routing aliases. Binds the requested id three times.
MESSAGE_TARGET_SQL = (
    "(CASE WHEN exact_session=1 OR producer_target_json IS NOT NULL "
    "OR runtime_custody_json IS NOT NULL OR handoff_json IS NOT NULL "
    "OR disposition_json IS NOT NULL "
    f"THEN ? ELSE {CANONICAL_SESSION_SQL} END)"
)

import json
import logging
import time
from typing import Any, cast

from .db_core import LIVE_SESSION_STALE_SECONDS, local_pid_alive
from .owner_membership_signal import commit

log = logging.getLogger("agent-bridge")


def _has_table(conn: Any, table_name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone() is not None


def _clear_orphaned_ordinary_resume_gate(
    conn: Any,
    worktree_id: str,
    cur_sid: str,
    now: float,
    *,
    expected_head_session_id: str | None = None,
) -> None:
    """Clear a proven-obsolete ``ordinary-resume:*:cli`` launch gate in-tx.

    Ordinary CLI resume retains its gate if its 30s confirmation loop times out,
    so a late-arriving target session can still register. Once that target
    session has already claimed the reservation and exited, or the workspace's
    authoritative head has moved on with no active reservation or acquisition
    attempt, keeping the old gate would permanently block successor sessions.
    """
    if not _has_table(conn, "acquisition_launch_gates"):
        return
    gate = conn.execute(
        "SELECT delivery_id, mode, native_session_id FROM acquisition_launch_gates "
        "WHERE worktree_id=?",
        (worktree_id,),
    ).fetchone()
    if gate is None or gate["mode"] != "cli":
        return
    delivery_id = gate["delivery_id"]
    gated_native = gate["native_session_id"]
    if (
        not isinstance(delivery_id, str)
        or not delivery_id.startswith("ordinary-resume:")
        or not isinstance(gated_native, str)
        or not gated_native
        or gated_native == cur_sid
    ):
        return
    fresh_gated = conn.execute(
        "SELECT 1 FROM live_sessions WHERE session_id=? AND status='live' AND updated_at>=?",
        (gated_native, now - LIVE_SESSION_STALE_SECONDS),
    ).fetchone()
    if fresh_gated is not None:
        return
    res_row = conn.execute(
        "SELECT claimed_by_session_id, expires_at FROM cli_mode_reservations "
        "WHERE worktree_id=?",
        (worktree_id,),
    ).fetchone()
    claimed_by_gated = (
        res_row is not None and res_row["claimed_by_session_id"] == gated_native
    )
    unclaimed_active = (
        res_row is not None
        and res_row["claimed_by_session_id"] is None
        and (res_row["expires_at"] or 0.0) > now
    )
    active_attempt = False
    if _has_table(conn, "acquisition_attempts"):
        active_attempt = conn.execute(
            "SELECT 1 FROM acquisition_attempts WHERE delivery_id=? "
            "AND state NOT IN ('completed', 'refused', 'failed', 'cancelled')",
            (delivery_id,),
        ).fetchone() is not None
    superseded_by_owner = (
        isinstance(expected_head_session_id, str)
        and expected_head_session_id == cur_sid
        and not unclaimed_active
        and not active_attempt
    )
    if not (claimed_by_gated or superseded_by_owner):
        return
    conn.execute(
        "DELETE FROM acquisition_launch_gates WHERE worktree_id=? AND delivery_id=?",
        (worktree_id, delivery_id),
    )
    conn.execute(
        "DELETE FROM cli_mode_reservations WHERE worktree_id=? AND claimed_by_session_id=?",
        (worktree_id, gated_native),
    )
    log.warning(
        "Cleared orphaned ordinary-resume CLI launch gate on %s (prior=%s, successor=%s, reason=%s)",
        worktree_id,
        gated_native,
        cur_sid,
        "reservation_already_claimed" if claimed_by_gated else "owner_head_superseded",
    )


def _release_satisfied_ordinary_resume_gate(
    conn: Any,
    worktree_id: str,
    cur_sid: str,
    now: float,
) -> None:
    """Release an ``ordinary-resume:*:cli`` gate once its exact native registers fresh."""
    if abs(time.time() - now) >= LIVE_SESSION_STALE_SECONDS:
        return
    if not _has_table(conn, "acquisition_launch_gates"):
        return
    deleted = conn.execute(
        "DELETE FROM acquisition_launch_gates "
        "WHERE worktree_id=? AND mode='cli' "
        "AND delivery_id LIKE 'ordinary-resume:%' AND native_session_id=?",
        (worktree_id, cur_sid),
    ).rowcount
    if deleted:
        conn.execute(
            "DELETE FROM cli_mode_reservations WHERE worktree_id=? AND claimed_by_session_id=?",
            (worktree_id, cur_sid),
        )

#: How far two reports of one process's start time may differ: only float
#: round-tripping (JSON, SQLite REAL). The extension pins the value on its
#: process object, so the same process -- across extension reloads too --
#: reports it bit-identically, and no lifetime assumption is needed: a process
#: that reused the pid started at another instant, however short-lived the
#: original was.
PROCESS_START_TOLERANCE_SECONDS = 1e-6


def _newer_turn(predecessor: Any, successor: Any) -> tuple[Any, Any]:
    """The (turn_state, last_activity_at) pair with the latest activity; the
    successor's when only it has one, the predecessor's when only it does."""
    pred_at, succ_at = predecessor["last_activity_at"], successor["last_activity_at"]
    if succ_at is None or (pred_at is not None and pred_at > succ_at):
        if pred_at is not None or successor["turn_state"] is None:
            return predecessor["turn_state"], pred_at
    return successor["turn_state"], succ_at


def _progress_ts(raw: Any) -> float | None:
    try:
        ts = json.loads(raw).get("ts") if raw else None
    except (TypeError, ValueError, AttributeError):
        return None
    return float(ts) if isinstance(ts, (int, float)) else None


def _newer_progress(predecessor: Any, successor: Any) -> Any:
    """The successor's latest_progress unless it has none or the
    predecessor's is provably newer."""
    pred, succ = predecessor["latest_progress"], successor["latest_progress"]
    if succ is None:
        return pred
    pred_ts, succ_ts = _progress_ts(pred), _progress_ts(succ)
    if pred_ts is not None and (succ_ts is None or pred_ts > succ_ts):
        return pred
    return succ


_REGISTER_SQL = (
    "INSERT INTO live_sessions (session_id, machine, cwd, canonical_cwd, worktree_id, repo, branch, "
    "pid, role, driven_by, venue, process_started_at, dispatch_origin_json, status, registered_at, updated_at) "
    f"SELECT {CANONICAL_SESSION_SQL}, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'live', ?, ? "
    "WHERE NOT EXISTS ("
    "  SELECT 1 FROM worktree_ownership wo "
    "  JOIN sessions s ON s.id = wo.session_id "
    "  WHERE ("
    "    (COALESCE(json_valid(s.config_json) = 1 AND json_extract(s.config_json, '$.placement_assigned') = 1, 0) = 1 "
    "     AND wo.worktree_id = ? AND ? IS NOT NULL) "
    "    OR (COALESCE(json_valid(s.config_json) = 1 AND json_extract(s.config_json, '$.placement_assigned') = 1, 0) = 0 "
    "        AND wo.worktree_id = ? AND ? IS NOT NULL) "
    "    OR (wo.worktree_id = ? AND ? IS NOT NULL)"
    "  ) "
    "    AND s.status IN ('created', 'starting', 'running', 'idle')"
    ") "
    "AND NOT EXISTS ("
    "  SELECT 1 FROM sessions s "
    "  WHERE s.target_type = 'local' "
    "    AND s.status IN ('created', 'starting', 'running', 'idle') "
    "    AND json_valid(s.config_json) = 1 "
    "    AND ("
    "      (json_extract(s.config_json, '$.placement_replaces') IS NOT NULL "
    "       AND COALESCE(json_extract(s.config_json, '$.allow_additional_anchor'), 0) = 0) "
    "      OR (json_extract(s.config_json, '$.allow_additional_anchor') = 1 "
    "          AND json_extract(s.config_json, '$.placement_assigned') = 1 "
    "          AND NOT EXISTS ("
    "            SELECT 1 FROM live_sessions ls "
    "            WHERE ls.session_id = " + CANONICAL_SESSION_SQL + " "
    "              AND ls.status != 'taken-over' AND ls.registered_at <= s.created_at "
    "              AND ("
    "                (json_valid(s.target_json) = 1 AND json_extract(s.target_json, '$.worktree_id') IS NOT NULL "
    "                 AND ls.worktree_id = json_extract(s.target_json, '$.worktree_id')) "
    "                OR (json_extract(s.config_json, '$.placement_dir') IS NOT NULL "
    "                    AND (COALESCE(ls.canonical_cwd, ls.cwd) = json_extract(s.config_json, '$.placement_dir') "
    "                         OR ls.cwd = json_extract(s.config_json, '$.placement_dir')))"
    "              )"
    "          ) "
    "          AND NOT EXISTS ("
    "            SELECT 1 FROM cli_placement_assignments cpa "
    "            WHERE cpa.session_id = " + CANONICAL_SESSION_SQL + " "
    "              AND COALESCE(cpa.registered_at, cpa.updated_at) <= s.created_at "
    "              AND ("
    "                (json_valid(s.target_json) = 1 AND json_extract(s.target_json, '$.worktree_id') IS NOT NULL "
    "                 AND cpa.worktree_id = json_extract(s.target_json, '$.worktree_id')) "
    "                OR (json_extract(s.config_json, '$.placement_dir') IS NOT NULL "
    "                    AND (COALESCE(cpa.canonical_cwd, cpa.cwd) = json_extract(s.config_json, '$.placement_dir') "
    "                         OR cpa.cwd = json_extract(s.config_json, '$.placement_dir')))"
    "              )"
    "          ))"
    "    ) "
    "    AND ("
    "      (json_valid(s.target_json) = 1 AND json_extract(s.target_json, '$.worktree_id') = ? AND ? IS NOT NULL) "
    "      OR ('dir:' || json_extract(s.config_json, '$.placement_dir') = ? AND ? IS NOT NULL)"
    "    )"
    ") "
    "ON CONFLICT(session_id) DO UPDATE SET "
    # A heartbeat that omits metadata (only the id, while the extension's own
    # metadata resolves) keeps what's known, like pid: never erase targeting.
    "machine=COALESCE(excluded.machine, live_sessions.machine), cwd=COALESCE(excluded.cwd, live_sessions.cwd), "
    "canonical_cwd=COALESCE(excluded.canonical_cwd, live_sessions.canonical_cwd), "
    "worktree_id=COALESCE(excluded.worktree_id, live_sessions.worktree_id), "
    "repo=COALESCE(excluded.repo, live_sessions.repo), "
    "branch=COALESCE(excluded.branch, live_sessions.branch), pid=COALESCE(excluded.pid, live_sessions.pid), "
    "role=COALESCE(excluded.role, live_sessions.role), "
    "driven_by=COALESCE(excluded.driven_by, live_sessions.driven_by), "
    "venue=COALESCE(excluded.venue, live_sessions.venue), process_started_at="
    "COALESCE(excluded.process_started_at, live_sessions.process_started_at), "
    # A new process reviving the row (a resumed conversation; ``_incarnation_mismatch``
    # admitted it) is the worktree's newest incarnation: its ``registered_at`` is
    # now, so a throwaway session the same launch registered moments earlier (a
    # resume first starts a provisional session) can't outrank it. The same
    # process heartbeating keeps its original time.
    "registered_at=CASE WHEN (excluded.pid IS NOT NULL AND live_sessions.pid IS NOT NULL "
    "AND excluded.pid != live_sessions.pid) OR (excluded.process_started_at IS NOT NULL "
    "AND live_sessions.process_started_at IS NOT NULL AND ABS(excluded.process_started_at "
    f"- live_sessions.process_started_at) >= {PROCESS_START_TOLERANCE_SECONDS}) "
    "THEN excluded.registered_at ELSE live_sessions.registered_at END, "
    "status='live', updated_at=excluded.updated_at "
    "WHERE live_sessions.status != 'taken-over' "
    # An id-only heartbeat skips the insert guard above but keeps the row's
    # worktree: the same ownership rule applies to that retained worktree.
    "AND NOT EXISTS ("
    "  SELECT 1 FROM worktree_ownership wo "
    "  JOIN sessions s ON s.id = wo.session_id "
    "  WHERE ("
    "    (COALESCE(json_valid(s.config_json) = 1 AND json_extract(s.config_json, '$.placement_assigned') = 1, 0) = 1 "
    "     AND wo.worktree_id = ? AND ? IS NOT NULL) "
    "    OR (COALESCE(json_valid(s.config_json) = 1 AND json_extract(s.config_json, '$.placement_assigned') = 1, 0) = 0 "
    "        AND wo.worktree_id = ? AND ? IS NOT NULL) "
    "    OR (wo.worktree_id = ? AND ? IS NOT NULL)"
    "  ) "
    "    AND s.status IN ('created', 'starting', 'running', 'idle')"
    ") "
    "AND NOT EXISTS ("
    "  SELECT 1 FROM sessions s "
    "  WHERE s.target_type = 'local' "
    "    AND s.status IN ('created', 'starting', 'running', 'idle') "
    "    AND json_valid(s.config_json) = 1 "
    "    AND ("
    "      (json_extract(s.config_json, '$.placement_replaces') IS NOT NULL "
    "       AND COALESCE(json_extract(s.config_json, '$.allow_additional_anchor'), 0) = 0) "
    "      OR (json_extract(s.config_json, '$.allow_additional_anchor') = 1 "
    "          AND json_extract(s.config_json, '$.placement_assigned') = 1 "
    "          AND NOT ("
    "            live_sessions.status != 'taken-over' AND ("
    "              (live_sessions.registered_at <= s.created_at "
    "               AND ("
    "                 (json_valid(s.target_json) = 1 AND json_extract(s.target_json, '$.worktree_id') IS NOT NULL "
    "                  AND live_sessions.worktree_id = json_extract(s.target_json, '$.worktree_id')) "
    "                 OR (json_extract(s.config_json, '$.placement_dir') IS NOT NULL "
    "                     AND (COALESCE(live_sessions.canonical_cwd, live_sessions.cwd) = json_extract(s.config_json, '$.placement_dir') "
    "                          OR live_sessions.cwd = json_extract(s.config_json, '$.placement_dir')))"
    "               )) "
    "              OR EXISTS ("
    "                SELECT 1 FROM cli_placement_assignments cpa "
    "                WHERE cpa.session_id = live_sessions.session_id "
    "                  AND COALESCE(cpa.registered_at, cpa.updated_at) <= s.created_at "
    "                  AND ("
    "                    (json_valid(s.target_json) = 1 AND json_extract(s.target_json, '$.worktree_id') IS NOT NULL "
    "                     AND cpa.worktree_id = json_extract(s.target_json, '$.worktree_id')) "
    "                    OR (json_extract(s.config_json, '$.placement_dir') IS NOT NULL "
    "                        AND (COALESCE(cpa.canonical_cwd, cpa.cwd) = json_extract(s.config_json, '$.placement_dir') "
    "                             OR cpa.cwd = json_extract(s.config_json, '$.placement_dir')))"
    "                  )"
    "              )"
    "            )"
    "          ))"
    "    ) "
    "    AND ("
    "      (json_valid(s.target_json) = 1 AND json_extract(s.target_json, '$.worktree_id') = ? AND ? IS NOT NULL) "
    "      OR ('dir:' || json_extract(s.config_json, '$.placement_dir') = ? AND ? IS NOT NULL)"
    "    )"
    ")"
)


def _incarnation_mismatch(
    row: Any, *, machine: str | None, pid: int | None,
    process_started_at: float | None, aliased: bool, now: float,
) -> bool:
    """Keep retired aliases from updating a different live native destination.

    An exact native registration can refresh its process observations after an
    extension reload. They are metadata, not ordinary messaging admission.
    Alias forwarding retains its machine/process fence; late DELETE requests
    independently retain their original process checks.
    """
    if row is None:
        return False
    status = row["status"] or "live"
    if status in ("taken-over", "expired"):
        return False
    if (status == "live" and (row["updated_at"] or 0) < now - LIVE_SESSION_STALE_SECONDS
            and (row["venue"] or local_pid_alive(row["pid"]) is not True)):
        return False
    if status == "wedged" and not row["venue"] and local_pid_alive(row["pid"]) is False:
        return False  # its process was alive when the sweep looked, and is provably gone now
    if (aliased and machine and row["machine"]
            and machine.casefold() != str(row["machine"]).casefold()):
        return True
    if not aliased:
        return False
    if pid is not None and row["pid"] is not None and int(pid) != int(row["pid"]):
        return True
    known = row["process_started_at"]
    return (process_started_at is not None and known is not None
            and abs(float(process_started_at) - float(known)) >= PROCESS_START_TOLERANCE_SECONDS)


def register_live_session_atomic(
    db: Any, session_id: str, *, machine: str | None, cwd: str | None,
    worktree_id: str | None, repo: str | None, branch: str | None, pid: int | None,
    role: str | None, now: float, driven_by: str | None, venue: str | None,
    process_started_at: float | None,
    clear_targeting_metadata: bool = False,
    local_machine: str | None = None,
    expected_head_session_id: str | None = None,
) -> str:
    """Upsert a registration, claim a pending CLI-mode reservation and fold in a
    same-process predecessor in **one** write transaction, so a concurrent
    deregistration (another connection) can't land between them and strand the
    successor without its claim, venue or the predecessor's handle. Returns
    ``'live'``, ``'taken-over'`` or ``'reserved'``
    (see ``register_live_session``)."""
    if clear_targeting_metadata:
        machine = worktree_id = repo = None
    from .placement_admission import (
        canonical_placement_dir, dir_ownership_key, is_local_machine_name, lexical_path_key, local_machine_key,
    )

    local_host = (
        local_machine
        if isinstance(local_machine, str) and local_machine.strip()
        else local_machine_key(fallback_machine=getattr(db, "_local_machine", None))
    )
    foreign_hosts = frozenset(getattr(db, "_foreign_machine_keys", frozenset()))
    from .placement_locality import is_explicitly_foreign_machine
    from .placement_resume import find_descendant_active_managed_overlaps

    def _resolve_canon_outside_lock(raw_cwd: str | None) -> str | None:
        if not raw_cwd:
            return None
        cache: dict[str, tuple[float, str]] = getattr(db, "_heartbeat_canon_cache", None) or {}
        db._heartbeat_canon_cache = cache
        cached_entry = cache.get(raw_cwd)
        if cached_entry is not None and (now - cached_entry[0]) < 60.0:
            return cached_entry[1]
        resolved = canonical_placement_dir(raw_cwd)
        if resolved:
            if len(cache) >= 256:
                cache.clear()
            cache[raw_cwd] = (now, resolved)
        return resolved

    prior_row: Any = None
    try:
        prior_rows = db.execute_read(
            "SELECT cwd, canonical_cwd, machine, venue FROM live_sessions WHERE session_id=?",
            (db.resolve_live_session_id(session_id),),
        )
        if prior_rows:
            prior_row = prior_rows[0]
    except Exception:
        prior_row = None
    pre_venue = venue if venue is not None else (prior_row["venue"] if prior_row is not None else None)
    pre_machine = machine if machine is not None else (prior_row["machine"] if prior_row is not None else None)
    pre_is_local = pre_venue is None and is_local_machine_name(
        str(pre_machine) if pre_machine is not None else None,
        local_host,
        foreign_machines=foreign_hosts,
    )
    resolved_for_cwd: str | None = None
    canonical_cwd: str | None = None
    if pre_is_local:
        eff_raw_cwd = cwd if cwd is not None else (prior_row["cwd"] if prior_row is not None else None)
        if eff_raw_cwd:
            canonical_cwd = _resolve_canon_outside_lock(str(eff_raw_cwd))
            resolved_for_cwd = str(eff_raw_cwd)
    descendant_managed_overlaps = (
        find_descendant_active_managed_overlaps(db, canonical_cwd, now=now)
        if pre_is_local and canonical_cwd
        else []
    )
    overlaps_for_canon = canonical_cwd if pre_is_local and canonical_cwd else None

    conn = db._get_conn()
    requested = session_id
    for _attempt in range(3):
        retry_cwd: str | None = None
        with db._write_lock:
            conn.execute("BEGIN IMMEDIATE")
            try:
                cur_sid = db.resolve_live_session_id(requested)
                metadata = {
                    "machine": machine, "cwd": cwd, "worktree_id": worktree_id,
                    "repo": repo, "branch": branch, "pid": pid, "role": role,
                    "driven_by": driven_by, "venue": venue,
                    "process_started_at": process_started_at,
                }
                existing = conn.execute(
                    "SELECT session_id, machine, cwd, canonical_cwd, worktree_id, repo, branch, pid, role, driven_by, "
                    "venue, process_started_at, status, registered_at, updated_at "
                    "FROM live_sessions WHERE session_id=?", (cur_sid,),
                ).fetchone()
                rollover_predecessor = None
                if existing is None and worktree_id is not None and pid is not None and machine:
                    rollover_predecessor = conn.execute(
                        "SELECT session_id, machine, cwd, canonical_cwd, worktree_id, repo, branch, pid, role, driven_by, "
                        "venue, process_started_at, status, registered_at, updated_at "
                        "FROM live_sessions WHERE worktree_id=? "
                        "AND session_id != ? AND cli_mode=1 AND pid IS NOT NULL AND status != 'taken-over' "
                        "AND session_id NOT IN (SELECT target_session_id FROM live_session_aliases "
                        "WHERE alias_session_id=?) "
                        "AND pid=? AND machine = ? COLLATE NOCASE AND CASE "
                        "WHEN ? IS NOT NULL AND process_started_at IS NOT NULL "
                        "THEN ABS(process_started_at - ?) < ? "
                        "WHEN ? IS NOT NULL OR process_started_at IS NOT NULL THEN 0 "
                        "ELSE status='wedged' OR (status='live' AND updated_at >= ?) END "
                        "ORDER BY updated_at DESC LIMIT 1",
                        (
                            worktree_id, cur_sid, cur_sid, pid, machine,
                            process_started_at, process_started_at, PROCESS_START_TOLERANCE_SECONDS,
                            process_started_at, now - LIVE_SESSION_STALE_SECONDS,
                        ),
                    ).fetchone()
                incumbent_row = existing if existing is not None else rollover_predecessor
                incumbent_sid = (
                    rollover_predecessor["session_id"]
                    if (existing is None and rollover_predecessor is not None)
                    else cur_sid
                )
                ensure_cli_placement_assignments_table(conn)
                durable_incumbent = conn.execute(
                    "SELECT session_id, worktree_id, cwd, canonical_cwd, registered_at, updated_at "
                    "FROM cli_placement_assignments WHERE session_id=?",
                    (incumbent_sid,),
                ).fetchone()
                mismatch = _incarnation_mismatch(
                    existing, machine=machine, pid=pid, process_started_at=process_started_at,
                    aliased=cur_sid != requested, now=now)
                if mismatch:
                    conn.rollback()
                    return "incarnation_mismatch"
                eff_venue = venue if venue is not None else (existing["venue"] if existing is not None else None)
                eff_machine = machine if machine is not None else (existing["machine"] if existing is not None else None)
                eff_machine_str = str(eff_machine) if eff_machine is not None else None
                is_local_eff = eff_venue is None and is_local_machine_name(
                    eff_machine_str,
                    local_host,
                    foreign_machines=foreign_hosts,
                )
                eff_cwd_in_tx = cwd if cwd is not None else (existing["cwd"] if existing is not None else None)
                eff_cwd_str = str(eff_cwd_in_tx) if eff_cwd_in_tx is not None else None
                persisted_canon: str | None = None
                if is_local_eff and eff_cwd_str:
                    if resolved_for_cwd == eff_cwd_str:
                        persisted_canon = canonical_cwd
                    elif _attempt < 2:
                        # Concurrent update changed cwd or locality between pre-read and lock; retry outside lock.
                        conn.rollback()
                        retry_cwd = eff_cwd_str
                    elif existing is not None and existing["canonical_cwd"] and eff_cwd_str == existing["cwd"]:
                        persisted_canon = str(existing["canonical_cwd"])
                    else:
                        persisted_canon = lexical_path_key(eff_cwd_str)
                if retry_cwd is None and is_local_eff and persisted_canon and overlaps_for_canon != persisted_canon and _attempt < 2:
                    conn.rollback()
                    retry_cwd = eff_cwd_str
                if retry_cwd is not None:
                    pass
                else:
                    if is_local_eff and persisted_canon and descendant_managed_overlaps:
                        import json as _json

                        for msid, expected_dir in descendant_managed_overlaps:
                            still_active = conn.execute(
                                "SELECT config_json, target_json, created_at FROM sessions "
                                "WHERE id=? AND target_type='local' "
                                "AND target_dir=? AND status IN ('created', 'starting', 'running', 'idle')",
                                (msid, expected_dir),
                            ).fetchone()
                            if still_active is not None:
                                exempt = False
                                not_taken_over = existing is None or (existing["status"] or "live") != "taken-over"
                                candidates_inc: list[Any] = []
                                if incumbent_row is not None and (incumbent_row["status"] or "live") != "taken-over":
                                    candidates_inc.append(incumbent_row)
                                if durable_incumbent is not None and not_taken_over:
                                    candidates_inc.append(durable_incumbent)
                                if candidates_inc:
                                    raw_cfg = still_active["config_json"]
                                    if isinstance(raw_cfg, str) and "allow_additional_anchor" in raw_cfg:
                                        try:
                                            cfg_obj = _json.loads(raw_cfg)
                                        except ValueError:
                                            cfg_obj = None
                                        if (
                                            isinstance(cfg_obj, dict)
                                            and cfg_obj.get("allow_additional_anchor") is True
                                            and cfg_obj.get("placement_assigned") is True
                                        ):
                                            pdir_val = cfg_obj.get("placement_dir")
                                            wt_val = None
                                            raw_tgt = still_active["target_json"]
                                            if isinstance(raw_tgt, str):
                                                try:
                                                    tgt_obj = _json.loads(raw_tgt)
                                                    if isinstance(tgt_obj, dict):
                                                        wt_val = tgt_obj.get("worktree_id")
                                                except ValueError:
                                                    pass
                                            created_at = still_active["created_at"] or 0.0
                                            for cand in candidates_inc:
                                                cand_reg = cand["registered_at"]
                                                if cand_reg is None:
                                                    cand_reg = cand["updated_at"]
                                                if (cand_reg or 0.0) > created_at:
                                                    continue
                                                ex_canon = cand["canonical_cwd"] or cand["cwd"]
                                                if (
                                                    (wt_val is not None and cand["worktree_id"] == wt_val)
                                                    or (pdir_val is not None and (ex_canon == pdir_val or cand["cwd"] == pdir_val))
                                                ):
                                                    exempt = True
                                                    break
                                if not exempt:
                                    conn.rollback()
                                    return "reserved"
                    from .dispatch_cli_origin import first_save

                    origin = first_save(
                        conn, worktree_id=worktree_id, driven_by=driven_by,
                    ) if existing is None else None
                    membership_changed = (
                        existing is None
                        or existing["status"] != "live"
                        or any(value is not None and value != existing[key]
                               for key, value in metadata.items())
                        or clear_targeting_metadata
                        and any(existing[key] is not None for key in ("machine", "worktree_id", "repo"))
                    )
                    is_explicit_foreign = eff_venue is not None or is_explicitly_foreign_machine(
                        eff_machine_str,
                        local_host,
                        foreign_machines=foreign_hosts,
                    )
                    eff_wt = (
                        worktree_id
                        if worktree_id is not None
                        else (existing["worktree_id"] if existing is not None else None)
                    )
                    guarded_wt_insert = worktree_id if is_local_eff else None
                    legacy_wt_insert = None if is_explicit_foreign else worktree_id
                    guarded_wt_update = eff_wt if is_local_eff else None
                    legacy_wt_update = None if is_explicit_foreign else eff_wt
                    existing_canon = (
                        existing["canonical_cwd"] or lexical_path_key(existing["cwd"])
                        if existing is not None
                        else None
                    )
                    eff_dir_key = (
                        (
                            dir_ownership_key(persisted_canon)
                            if persisted_canon is not None
                            else (dir_ownership_key(existing_canon) if existing_canon else None)
                        )
                        if is_local_eff
                        else None
                    )
                    if eff_wt is not None:
                        _clear_orphaned_ordinary_resume_gate(
                            conn,
                            eff_wt,
                            cur_sid,
                            now,
                            expected_head_session_id=expected_head_session_id,
                        )
                    cur = conn.execute(
                        _REGISTER_SQL,
                        (cur_sid, cur_sid, machine, cwd, persisted_canon, worktree_id, repo, branch, pid,
                         role, driven_by, venue, process_started_at, origin, now, now,
                         guarded_wt_insert, guarded_wt_insert, legacy_wt_insert, legacy_wt_insert,
                         eff_dir_key, eff_dir_key,
                         incumbent_sid, incumbent_sid,
                         incumbent_sid, incumbent_sid,
                         guarded_wt_insert, guarded_wt_insert, eff_dir_key, eff_dir_key,
                         guarded_wt_update, guarded_wt_update, legacy_wt_update, legacy_wt_update,
                         eff_dir_key, eff_dir_key,
                         guarded_wt_update, guarded_wt_update, eff_dir_key, eff_dir_key),
                    )
                    cur_sid = db.resolve_live_session_id(cur_sid)  # the id actually written
                    if cur.rowcount != 1:
                        # The 0-row write was the authoritative rejection; derive why.
                        existing = conn.execute(
                            "SELECT status FROM live_sessions WHERE session_id=?", (cur_sid,)
                        ).fetchone()
                        conn.rollback()
                        taken = existing is not None and (existing["status"] or "live") == "taken-over"
                        return "taken-over" if taken else "reserved"
                    if clear_targeting_metadata:
                        # Admission still checks the retained worktree before clearing;
                        # the transaction exposes no stale or partially cleared lineage.
                        conn.execute(
                            "UPDATE live_sessions SET machine=NULL, worktree_id=NULL, repo=NULL "
                            "WHERE session_id=?", (cur_sid,),
                        )
                    predecessor: str | None = None
                    if worktree_id is not None:
                        # Bookkeeping, never an admission gate: claim a pending CLI-mode
                        # reservation (its trusted venue too), then fold in a same-process
                        # predecessor (a resume may rename mid-rejoin).
                        if conn.execute(
                            "UPDATE cli_mode_reservations SET claimed_by_session_id=? "
                            "WHERE worktree_id=? AND claimed_by_session_id IS NULL AND expires_at > ?",
                            (cur_sid, worktree_id, now),
                        ).rowcount == 1:
                            membership_changed = True
                            conn.execute(
                                "UPDATE live_sessions SET cli_mode=1, venue=COALESCE("
                                "(SELECT venue FROM cli_mode_reservations "
                                " WHERE worktree_id=? AND claimed_by_session_id=?), venue) "
                                "WHERE session_id=?",
                                (worktree_id, cur_sid, cur_sid),
                            )
                        predecessor = _fold_in_predecessor(
                            conn, worktree_id, cur_sid, now=now, existing_conversation=existing is not None,
                        )
                        membership_changed = membership_changed or predecessor is not None
                        _release_satisfied_ordinary_resume_gate(conn, worktree_id, cur_sid, now)
                    sync_cli_placement_assignment_in_tx(conn, cur_sid, retired_session_id=predecessor)
                    commit(conn, membership=membership_changed)
                    return "live"
            except Exception:
                conn.rollback()
                raise
        if retry_cwd is not None:
            canonical_cwd = _resolve_canon_outside_lock(retry_cwd)
            resolved_for_cwd = retry_cwd
            descendant_managed_overlaps = find_descendant_active_managed_overlaps(
                db, canonical_cwd, now=now,
            )
            overlaps_for_canon = canonical_cwd
    return "reserved"


def _report_unprovable_legacy_predecessor(conn: Any, worktree_id: str, session_id: str, successor: Any) -> None:
    """Say so when a legacy registration (no start time) with the same pid and
    machine might be this process's predecessor: its handle and claim stay put,
    since without a start time on both sides only clocks could tell."""
    legacy = conn.execute(
        "SELECT session_id FROM live_sessions WHERE worktree_id=? AND session_id != ? AND cli_mode=1 "
        "AND pid=? AND machine = ? COLLATE NOCASE AND process_started_at IS NULL "
        "AND status IN ('live', 'wedged') LIMIT 1",
        (worktree_id, session_id, successor["pid"], successor["machine"]),
    ).fetchone()
    if legacy is not None:
        log.warning(
            "live session %s: not folding in %s (same pid %s on %s): it reports no process start time, "
            "so whether it is this process can't be established; its handle and claim stay with it",
            session_id, legacy["session_id"], successor["pid"], successor["machine"])


def _fold_in_predecessor(
    conn: Any, worktree_id: str, session_id: str, *, now: float,
    existing_conversation: bool = False,
) -> str | None:
    """Move a CLI-mode session's handle and claim to ``session_id`` when the
    same process re-registers under a new conversation id (a resume). Runs
    inside the caller's write transaction.

    The predecessor is found from durable live registrations, not the launch
    reservation (which a launcher may already have released, or which may have
    expired): same worktree and *known* machine (two unknown machines never
    match), ``cli_mode``, and the *same, known*
    PID. A missing PID on either side never counts as a match. A PID alone
    does not prove the same process (it can be reused), so when both rows
    carry ``process_started_at`` those must agree. When only one side has a
    start time the evidence is mixed: the only bridge would compare the
    bridge's own clock (``registered_at``) with the venue's, which skew can
    defeat, so identity can't be established, nothing is folded in, and that
    is logged. When neither does (older extensions), the fresh-or-wedged lease
    is the only evidence.
    """
    successor = conn.execute(
        "SELECT * FROM live_sessions WHERE session_id=? "
        "AND worktree_id=?",
        (session_id, worktree_id),
    ).fetchone()
    if successor is None or successor["pid"] is None or not successor["machine"]:
        return None
    started = successor["process_started_at"]
    predecessor = conn.execute(
        "SELECT * FROM live_sessions WHERE worktree_id=? "
        "AND session_id != ? AND cli_mode=1 AND pid IS NOT NULL "
        "AND status != 'taken-over' "
        # Never fold back the session this id was already renamed into.
        "AND session_id NOT IN (SELECT target_session_id FROM live_session_aliases "
        "WHERE alias_session_id=?) "
        "AND pid=? AND machine = ? COLLATE NOCASE AND CASE "
        "WHEN ? IS NOT NULL AND process_started_at IS NOT NULL "
        "THEN ABS(process_started_at - ?) < ? "
        # Only one side has a start time: mixed evidence (a cross-host clock
        # comparison could only guess), so identity can't be established.
        "WHEN ? IS NOT NULL OR process_started_at IS NOT NULL THEN 0 "
        # Neither side reports one (older extensions): the lease is all there is.
        "ELSE status='wedged' OR (status='live' AND updated_at >= ?) END "
        "ORDER BY updated_at DESC LIMIT 1",
        (worktree_id, session_id, session_id, successor["pid"], successor["machine"],
         started, started, PROCESS_START_TOLERANCE_SECONDS,
         started, now - LIVE_SESSION_STALE_SECONDS),
    ).fetchone()
    if predecessor is None:
        if started is not None:
            _report_unprovable_legacy_predecessor(conn, worktree_id, session_id, successor)
        return None
    predecessor_id = predecessor["session_id"]
    # A reservation this registration just claimed (a rejoin) is the
    # current venue; otherwise the one the predecessor holds.
    reservation = conn.execute(
        "SELECT venue FROM cli_mode_reservations "
        "WHERE worktree_id=? AND claimed_by_session_id IN (?, ?) "
        "ORDER BY claimed_by_session_id=? DESC LIMIT 1",
        (worktree_id, session_id, predecessor_id, session_id),
    ).fetchone()
    venue = (
        (reservation["venue"] if reservation is not None else None)
        or predecessor["venue"] or successor["venue"]
    )
    driven_by = successor["driven_by"] or predecessor["driven_by"]
    conn.execute(
        "UPDATE cli_mode_reservations SET claimed_by_session_id=? "
        "WHERE worktree_id=? AND claimed_by_session_id=?",
        (session_id, worktree_id, predecessor_id),
    )
    # Same process, so it keeps its place in the worktree's registration
    # order: a newer process that superseded it stays current.
    turn_state, last_activity_at = _newer_turn(predecessor, successor)
    pred_completed = predecessor["last_turn_completed_at"] if "last_turn_completed_at" in predecessor.keys() else None
    succ_completed = successor["last_turn_completed_at"] if "last_turn_completed_at" in successor.keys() else None
    completed_vals = [v for v in (pred_completed, succ_completed) if isinstance(v, (int, float))]
    last_turn_completed_at = max(completed_vals) if completed_vals else None
    conn.execute(
        "UPDATE live_sessions SET cli_mode=1, venue=?, driven_by=?, "
        "registered_at=?, updated_at=?, turn_state=?, last_activity_at=?, "
        "last_turn_completed_at=?, latest_progress=?, dispatch_origin_json=? WHERE session_id=?",
        (venue, driven_by, predecessor["registered_at"], now, turn_state,
         last_activity_at, last_turn_completed_at, _newer_progress(predecessor, successor),
         successor["dispatch_origin_json"] if existing_conversation
         else predecessor["dispatch_origin_json"], session_id),
    )
    conn.execute(
        "INSERT INTO live_session_aliases "
        "(alias_session_id, target_session_id, created_at) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(alias_session_id) DO UPDATE SET "
        "target_session_id=excluded.target_session_id, "
        "created_at=excluded.created_at",
        (predecessor_id, session_id, now),
    )
    conn.execute(
        "UPDATE live_session_aliases SET target_session_id=? "
        "WHERE target_session_id=?",
        (session_id, predecessor_id),
    )
    conn.execute(
        # Retained custody belongs to the original native context, not its
        # temporary routing alias. Legacy messages still follow the rename.
        "UPDATE live_messages SET session_id=? WHERE session_id=? "
        "AND exact_session=0 AND producer_target_json IS NULL "
        "AND runtime_custody_json IS NULL AND handoff_json IS NULL "
        "AND disposition_json IS NULL",
        (session_id, predecessor_id),
    )
    conn.execute(
        "DELETE FROM live_sessions WHERE session_id=?",
        (predecessor_id,),
    )
    return cast(str, predecessor_id)


_CLI_ASSIGNMENTS_DDL = (
    "CREATE TABLE IF NOT EXISTS cli_placement_assignments ("
    "session_id TEXT PRIMARY KEY, "
    "worktree_id TEXT, "
    "cwd TEXT, "
    "canonical_cwd TEXT, "
    "machine TEXT, "
    "venue TEXT, "
    "registered_at REAL, "
    "updated_at REAL NOT NULL, "
    "revision INTEGER NOT NULL DEFAULT 1"
    ")"
)
_CLI_ASSIGNMENTS_IDX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_cli_placement_assignments_wt "
    "ON cli_placement_assignments(worktree_id)"
)
_CLI_ASSIGNMENTS_UPSERT_CONFLICT = (
    "ON CONFLICT(session_id) DO UPDATE SET "
    "worktree_id=excluded.worktree_id, cwd=excluded.cwd, canonical_cwd=excluded.canonical_cwd, "
    "machine=excluded.machine, venue=excluded.venue, updated_at=excluded.updated_at, "
    "revision=cli_placement_assignments.revision + 1, "
    "registered_at=CASE WHEN ("
    "  (cli_placement_assignments.worktree_id IS NOT NULL "
    "   AND cli_placement_assignments.worktree_id = excluded.worktree_id) "
    "  OR (COALESCE(cli_placement_assignments.canonical_cwd, cli_placement_assignments.cwd) IS NOT NULL "
    "      AND COALESCE(cli_placement_assignments.canonical_cwd, cli_placement_assignments.cwd) = "
    "          COALESCE(excluded.canonical_cwd, excluded.cwd))"
    ") THEN MIN(COALESCE(cli_placement_assignments.registered_at, excluded.registered_at), "
    "           excluded.registered_at) "
    "ELSE excluded.registered_at END"
)


def ensure_cli_placement_assignments_table(conn: Any) -> None:
    """Ensure the durable CLI placement assignment table and columns exist on a writable connection."""
    conn.execute(_CLI_ASSIGNMENTS_DDL)
    conn.execute(_CLI_ASSIGNMENTS_IDX_DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(cli_placement_assignments)").fetchall()}
    if "registered_at" not in cols:
        conn.execute("ALTER TABLE cli_placement_assignments ADD COLUMN registered_at REAL")
    if "revision" not in cols:
        conn.execute("ALTER TABLE cli_placement_assignments ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")


def preserve_cli_assignment_row_in_tx(conn: Any, row: Any) -> None:
    """Retain durable assignment evidence (including original registered_at) for a non-taken-over CLI."""
    if row is None or (not row["worktree_id"] and not row["cwd"]) or row["status"] == "taken-over":
        return
    ensure_cli_placement_assignments_table(conn)
    reg_raw = row["registered_at"] if "registered_at" in row.keys() else None
    reg_at = float(reg_raw) if reg_raw is not None else float(row["updated_at"])
    conn.execute(
        "INSERT INTO cli_placement_assignments "
        "(session_id, worktree_id, cwd, canonical_cwd, machine, venue, registered_at, updated_at) "
        f"VALUES (?, ?, ?, ?, ?, ?, ?, ?) {_CLI_ASSIGNMENTS_UPSERT_CONFLICT}",
        (
            row["session_id"],
            row["worktree_id"],
            row["cwd"],
            row["canonical_cwd"],
            row["machine"],
            row["venue"],
            reg_at,
            float(row["updated_at"]),
        ),
    )


def sync_cli_placement_assignment_in_tx(
    conn: Any,
    session_id: str,
    *,
    retired_session_id: str | None = None,
) -> None:
    """Record or update durable CLI assignment evidence inside an active registration transaction."""
    ensure_cli_placement_assignments_table(conn)
    if retired_session_id and retired_session_id != session_id:
        conn.execute(
            "DELETE FROM cli_placement_assignments WHERE session_id=?",
            (retired_session_id,),
        )
    row = conn.execute(
        "SELECT session_id, worktree_id, cwd, canonical_cwd, machine, venue, registered_at, updated_at, status "
        "FROM live_sessions WHERE session_id=?",
        (session_id,),
    ).fetchone()
    if row is not None and (row["worktree_id"] or row["cwd"]) and row["status"] != "taken-over":
        preserve_cli_assignment_row_in_tx(conn, row)
    else:
        conn.execute("DELETE FROM cli_placement_assignments WHERE session_id=?", (session_id,))


def clear_cli_placement_assignments_for_worktree(
    db: Any,
    worktree_id: str,
    *,
    expected_session_id: str | None = None,
) -> None:
    """Remove durable assignment evidence on explicit worktree take-over."""
    if getattr(db, "_read_only", False):
        return
    conn = db._get_conn()
    with db._write_lock:
        ensure_cli_placement_assignments_table(conn)
        if expected_session_id is not None:
            resolved = db.resolve_live_session_id(expected_session_id)
            conn.execute(
                "DELETE FROM cli_placement_assignments "
                "WHERE worktree_id=? AND session_id IN (?, ?)",
                (worktree_id, expected_session_id, resolved),
            )
        else:
            conn.execute(
                "DELETE FROM cli_placement_assignments WHERE worktree_id=?",
                (worktree_id,),
            )
        conn.commit()


def preserve_expired_cli_assignments_before_purge(db: Any, dead_ids: list[str]) -> None:
    """Copy expired CLI rows to durable assignment evidence and drop taken-over rows before purge."""
    if not dead_ids or getattr(db, "_read_only", False):
        return
    placeholders = ",".join("?" * len(dead_ids))
    conn = db._get_conn()
    with db._write_lock:
        ensure_cli_placement_assignments_table(conn)
        conn.execute(
            "INSERT INTO cli_placement_assignments "
            "(session_id, worktree_id, cwd, canonical_cwd, machine, venue, registered_at, updated_at) "
            "SELECT session_id, worktree_id, cwd, canonical_cwd, machine, venue, "
            "COALESCE(registered_at, updated_at), updated_at "
            "FROM live_sessions "
            "WHERE status='expired' AND (worktree_id IS NOT NULL OR cwd IS NOT NULL) "
            f"AND session_id IN ({placeholders}) {_CLI_ASSIGNMENTS_UPSERT_CONFLICT}",
            tuple(dead_ids),
        )
        conn.execute(
            "DELETE FROM cli_placement_assignments "
            "WHERE session_id IN ("
            f"SELECT session_id FROM live_sessions WHERE status='taken-over' AND session_id IN ({placeholders})"
            ")",
            tuple(dead_ids),
        )
        conn.commit()


def durable_cli_assignment_session_ids(
    db: Any,
    worktree_id: str,
    *,
    local_machine: str,
    foreign_machines: frozenset[str],
) -> set[str]:
    """Return local CLI session IDs retained in ``cli_placement_assignments`` for ``worktree_id``."""
    from .placement_locality import _is_local_live_row

    exec_read = getattr(db, "execute_read", None)
    if not callable(exec_read):
        return set()
    try:
        rows = exec_read(
            "SELECT session_id, machine, venue FROM cli_placement_assignments "
            "WHERE worktree_id = ?",
            (worktree_id,),
        )
    except Exception:
        return set()
    out: set[str] = set()
    for row in rows:
        if not _is_local_live_row(dict(row), local_machine, foreign_machines=foreign_machines):
            continue
        sid = row["session_id"]
        if isinstance(sid, str) and sid:
            out.add(sid)
    return out


def collect_durable_cli_assignments_in_tx(
    conn: Any,
    *,
    worktree_id: str | None,
    target_keys: frozenset[str],
    exclude: set[str],
    local_machine: str,
    foreign_machines: frozenset[str],
    live_canonical_overrides: Any,
) -> dict[str, dict[str, int]]:
    """Collect matching local ``cli_placement_assignments`` with revisions inside an open SQLite transaction."""
    from .placement_admission import lexical_path_key
    from .placement_locality import _is_local_live_row

    out: dict[str, dict[str, int]] = {}
    if worktree_id:
        try:
            wt_rows = conn.execute(
                "SELECT session_id, machine, venue, revision FROM cli_placement_assignments WHERE worktree_id = ?",
                (worktree_id,),
            ).fetchall()
        except Exception:
            wt_rows = []
        for row in wt_rows:
            sid = row["session_id"]
            if (
                sid
                and sid not in exclude
                and _is_local_live_row(dict(row), local_machine, foreign_machines=foreign_machines)
            ):
                out.setdefault(worktree_id, {})[sid] = int(row["revision"] or 1)
    if target_keys:
        try:
            dir_rows = conn.execute(
                "SELECT session_id, worktree_id, cwd, canonical_cwd, machine, venue, revision "
                "FROM cli_placement_assignments WHERE worktree_id IS NOT NULL",
            ).fetchall()
        except Exception:
            dir_rows = []
        for row in dir_rows:
            r_wt = row["worktree_id"]
            sid = row["session_id"]
            if (
                not r_wt
                or not sid
                or sid in exclude
                or not _is_local_live_row(dict(row), local_machine, foreign_machines=foreign_machines)
            ):
                continue
            r_dirs = {
                d
                for d in (
                    lexical_path_key(row["cwd"]),
                    lexical_path_key(row["canonical_cwd"]),
                    lexical_path_key(live_canonical_overrides.get(sid)),
                )
                if d is not None
            }
            if r_dirs & target_keys:
                out.setdefault(r_wt, {})[sid] = int(row["revision"] or 1)
    return out

