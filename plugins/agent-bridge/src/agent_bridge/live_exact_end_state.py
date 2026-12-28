"""Retirement fences, non-alias DB retirement, custody checks, and busyness probes for live CLI/mux end."""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
import json
import os
from pathlib import Path
import re
import threading
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from .db_live_session_aliases import (
    PROCESS_START_TOLERANCE_SECONDS,
    ensure_cli_placement_assignments_table,
    preserve_cli_assignment_row_in_tx,
)

if TYPE_CHECKING:
    from .db import Database

_FENCE_LOCK = threading.Lock()
_SESSION_FENCES: dict[str, int] = {}
_WORKTREE_FENCES: dict[str, int] = {}
_CUSTODY_LOCKS_GUARD = threading.Lock()
_CUSTODY_LOCKS: dict[str, threading.RLock] = {}
_REG_LOCKS_GUARD = threading.Lock()
_REG_SESSION_LOCKS: dict[str, threading.RLock] = {}
_REG_WORKTREE_LOCKS: dict[str, threading.RLock] = {}

_SUBAGENT_LOCK = threading.Lock()
_ACTIVE_SUBAGENTS: dict[str, set[str]] = {}
_SEEN_SUBAGENT_EVENT_IDS: dict[str, set[str]] = {}
_SEEN_SUBAGENT_ORDER: dict[str, list[str]] = {}
_MAX_SEEN_SUBAGENT_IDS = 4096
_SUBAGENT_TRACKED_TYPES = frozenset({
    "subagent.started",
    "subagent.completed",
    "subagent.failed",
    "session.shutdown",
})

_BUSY_EVENT_TYPES = frozenset({
    "user.message",
    "assistant.turn_start",
    "assistant.message",
    "assistant.reasoning",
    "tool.execution_start",
    "tool.execution_complete",
    "permission.requested",
})
_SETTLED_EVENT_TYPES = frozenset({"assistant.turn_end", "assistant.idle", "session.idle"})
_BOUNDARY_EVENT_TYPES = frozenset({"session.start", "session.resume", "session.handoff"})
_INPUT_REQUESTED_TYPES = frozenset({"elicitation.requested", "user_input.requested"})
_INPUT_COMPLETED_TYPES = frozenset({"elicitation.completed", "user_input.completed"})
_INPUT_CLEARED_TYPES = frozenset({"session.shutdown", "session.error", "session.idle", "assistant.idle"})


def live_end_fence_active(session_id: str | None) -> bool:
    """Pure O(1) in-memory check: whether an exact retirement is fencing ``session_id``."""
    if not session_id:
        return False
    with _FENCE_LOCK:
        return _SESSION_FENCES.get(session_id, 0) > 0


def live_end_worktree_fence_active(worktree_id: str | None) -> bool:
    """Pure O(1) in-memory check: whether an exact retirement is fencing ``worktree_id``."""
    if not worktree_id:
        return False
    with _FENCE_LOCK:
        return _WORKTREE_FENCES.get(worktree_id, 0) > 0


def raise_if_live_end_fenced(
    *, session_id: str | None = None, worktree_id: str | None = None,
) -> None:
    """Reject mutations that race an in-flight exact CLI/mux retirement."""
    if live_end_fence_active(session_id) or live_end_worktree_fence_active(worktree_id):
        raise HTTPException(
            status_code=409,
            detail={"code": "session_teardown_active", "message": "Session teardown is in progress"},
        )


@contextlib.contextmanager
def live_end_fence_scope(
    session_id: str,
    worktree_id: str | None,
    *,
    extra_session_ids: tuple[str, ...] = (),
) -> Iterator[None]:
    """Fence registration, reservations, enqueue, and inbox delivery during exact retirement."""
    fenced_sids = tuple(dict.fromkeys((session_id, *(s for s in extra_session_ids if s))))
    with _FENCE_LOCK:
        for sid in fenced_sids:
            _SESSION_FENCES[sid] = _SESSION_FENCES.get(sid, 0) + 1
        if worktree_id:
            _WORKTREE_FENCES[worktree_id] = _WORKTREE_FENCES.get(worktree_id, 0) + 1
    try:
        yield
    finally:
        with _FENCE_LOCK:
            for sid in fenced_sids:
                sc = _SESSION_FENCES.get(sid, 1) - 1
                if sc <= 0:
                    _SESSION_FENCES.pop(sid, None)
                else:
                    _SESSION_FENCES[sid] = sc
            if worktree_id:
                wc = _WORKTREE_FENCES.get(worktree_id, 1) - 1
                if wc <= 0:
                    _WORKTREE_FENCES.pop(worktree_id, None)
                else:
                    _WORKTREE_FENCES[worktree_id] = wc


@contextlib.contextmanager
def live_inbox_custody_guard(
    session_id: str, *, timeout: float | None = None,
) -> Iterator[None]:
    """Coordinate inbox poll/begin custody writes with retirement fence and custody checks."""
    with _CUSTODY_LOCKS_GUARD:
        lock = _CUSTODY_LOCKS.get(session_id)
        if lock is None:
            lock = threading.RLock()
            _CUSTODY_LOCKS[session_id] = lock
    acquired = (
        lock.acquire()
        if timeout is None
        else (lock.acquire(blocking=False) if timeout <= 0.0 else lock.acquire(timeout=timeout))
    )
    if not acquired:
        raise TimeoutError(f"Timed out acquiring inbox custody guard for {session_id}")
    try:
        yield
    finally:
        lock.release()


@contextlib.contextmanager
def live_registration_guard(
    session_id: str | None,
    worktree_id: str | None,
    *,
    timeout: float | None = None,
) -> Iterator[None]:
    """Coordinate live-session registration writes with retirement fence activation."""
    # Acquire worktree lock before session lock consistently across callers to prevent deadlock.
    import time as _time

    wt_lock: threading.RLock | None = None
    sess_lock: threading.RLock | None = None
    with _REG_LOCKS_GUARD:
        if worktree_id:
            wt_lock = _REG_WORKTREE_LOCKS.get(worktree_id)
            if wt_lock is None:
                wt_lock = threading.RLock()
                _REG_WORKTREE_LOCKS[worktree_id] = wt_lock
        if session_id:
            sess_lock = _REG_SESSION_LOCKS.get(session_id)
            if sess_lock is None:
                sess_lock = threading.RLock()
                _REG_SESSION_LOCKS[session_id] = sess_lock
    deadline = None if timeout is None else (_time.monotonic() + max(0.0, timeout))
    acquired: list[threading.RLock] = []
    try:
        for lock in (wt_lock, sess_lock):
            if lock is None:
                continue
            if deadline is None:
                ok = lock.acquire()
            elif timeout is not None and timeout <= 0.0:
                ok = lock.acquire(blocking=False)
            else:
                rem = max(0.0, deadline - _time.monotonic())
                ok = lock.acquire(blocking=False) if rem <= 0.0 else lock.acquire(timeout=rem)
            if not ok:
                raise TimeoutError(
                    f"Timed out acquiring registration guard for {session_id or worktree_id}",
                )
            acquired.append(lock)
        yield
    finally:
        for lock in reversed(acquired):
            lock.release()


def _ensure_stopped_incarnations_table(conn: Any) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS live_stopped_incarnations ("
        "session_id TEXT PRIMARY KEY, pid INTEGER, process_started_at REAL, stopped_at REAL NOT NULL)"
    )


def _matches_stopped_incarnation(
    stopped_pid: object,
    stopped_started: object,
    new_pid: object,
    new_started: object,
) -> bool:
    """True when a registration cannot prove a distinct process incarnation from a stopped one."""
    if isinstance(new_pid, int) and isinstance(stopped_pid, int) and new_pid != stopped_pid:
        return False
    if (
        isinstance(new_started, (int, float))
        and isinstance(stopped_started, (int, float))
        and abs(float(new_started) - float(stopped_started)) >= PROCESS_START_TOLERANCE_SECONDS
    ):
        return False
    return True


def _stopped_incarnation_status(
    db: Database, session_id: str, new_pid: object, new_started: object,
) -> tuple[bool, bool]:
    """Return ``(rejected, has_marker)`` without mutating ``live_stopped_incarnations``."""
    has_table = db.execute_read(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='live_stopped_incarnations'",
    )
    if not has_table:
        return False, False
    rows = db.execute_read(
        "SELECT pid, process_started_at FROM live_stopped_incarnations WHERE session_id=?",
        (session_id,),
    )
    if not rows:
        return False, False
    stopped = rows[0]
    if _matches_stopped_incarnation(
        stopped["pid"], stopped["process_started_at"], new_pid, new_started,
    ):
        return True, True
    return False, True


def register_live_session_fenced(
    db: Database, session_id: str, **kwargs: Any,
) -> str:
    """Run ``db.register_live_session`` coordinated with active retirement fences.

    Resolves aliases to the canonical live row and its retained worktree so an
    id-only registration (including ``clear_targeting_metadata=True``) for a
    retired alias cannot bypass the canonical row's retirement fence.
    """
    worktree_id = kwargs.get("worktree_id")
    wt_str = worktree_id if isinstance(worktree_id, str) and worktree_id else None
    new_pid = kwargs.get("pid")
    new_started = kwargs.get("process_started_at")
    for _ in range(3):
        resolved = db.get_live_session(session_id)
        canonical_sid = str(resolved["session_id"]) if resolved is not None else session_id
        retained_wt = (
            str(resolved["worktree_id"])
            if resolved is not None
            and isinstance(resolved.get("worktree_id"), str)
            and resolved.get("worktree_id")
            else None
        )
        # Lock every involved worktree then every involved session in sorted order
        # (consistent with live_registration_guard) so no deadlock is possible.
        wt_ids = sorted({w for w in (wt_str, retained_wt) if w})
        sid_ids = sorted({s for s in (session_id, canonical_sid) if s})
        locks_to_hold: list[threading.RLock] = []
        with _REG_LOCKS_GUARD:
            for wid in wt_ids:
                lk = _REG_WORKTREE_LOCKS.get(wid)
                if lk is None:
                    lk = threading.RLock()
                    _REG_WORKTREE_LOCKS[wid] = lk
                locks_to_hold.append(lk)
            for sid in sid_ids:
                lk = _REG_SESSION_LOCKS.get(sid)
                if lk is None:
                    lk = threading.RLock()
                    _REG_SESSION_LOCKS[sid] = lk
                locks_to_hold.append(lk)
        with contextlib.ExitStack() as stack:
            for lk in locks_to_hold:
                stack.enter_context(lk)
            re = db.get_live_session(session_id)
            re_sid = str(re["session_id"]) if re is not None else session_id
            re_wt = (
                str(re["worktree_id"])
                if re is not None and isinstance(re.get("worktree_id"), str) and re.get("worktree_id")
                else None
            )
            if re_sid != canonical_sid or re_wt != retained_wt:
                continue
            for wid in wt_ids:
                raise_if_live_end_fenced(worktree_id=wid)
            for sid in sid_ids:
                raise_if_live_end_fenced(session_id=sid)
            rejected_orig, has_marker_orig = _stopped_incarnation_status(
                db, session_id, new_pid, new_started,
            )
            rejected_canon, has_marker_canon = (
                _stopped_incarnation_status(db, canonical_sid, new_pid, new_started)
                if canonical_sid != session_id
                else (False, False)
            )
            if rejected_orig or rejected_canon:
                return "taken-over"
            prior = get_live_session_exact(db, canonical_sid)
            status = db.register_live_session(session_id, **kwargs)
            if status == "live":
                for sid, has_m in ((session_id, has_marker_orig), (canonical_sid, has_marker_canon)):
                    if has_m:
                        db.execute_write(
                            "DELETE FROM live_stopped_incarnations WHERE session_id=?",
                            (sid,),
                        )
                incarnation_changed = False
                if prior is not None:
                    prior_pid = prior.get("pid")
                    prior_started = prior.get("process_started_at")
                    incarnation_changed = (
                        (isinstance(new_pid, int) and isinstance(prior_pid, int) and new_pid != prior_pid)
                        or (
                            isinstance(new_started, (int, float))
                            and isinstance(prior_started, (int, float))
                            and abs(float(new_started) - float(prior_started)) >= PROCESS_START_TOLERANCE_SECONDS
                        )
                    )
                    if incarnation_changed:
                        clear_live_subagents(canonical_sid)
                if not incarnation_changed:
                    for alias_id in db.live_session_aliases_to(canonical_sid):
                        alias_live_subagents(alias_id, canonical_sid)
            return status
    raise HTTPException(
        status_code=409,
        detail={"code": "session_teardown_active", "message": "Session alias changed repeatedly during registration"},
    )


def alias_live_subagents(old_id: str, new_id: str) -> None:
    """Transfer active sub-agent and seen-event bookkeeping across a same-process rollover."""
    if not old_id or not new_id or old_id == new_id:
        return
    with _SUBAGENT_LOCK:
        old_active = _ACTIVE_SUBAGENTS.pop(old_id, None)
        if old_active:
            _ACTIVE_SUBAGENTS.setdefault(new_id, set()).update(old_active)
        old_seen = _SEEN_SUBAGENT_EVENT_IDS.pop(old_id, None)
        old_order = _SEEN_SUBAGENT_ORDER.pop(old_id, None)
        if old_seen and old_order:
            new_seen = _SEEN_SUBAGENT_EVENT_IDS.setdefault(new_id, set())
            new_order = _SEEN_SUBAGENT_ORDER.setdefault(new_id, [])
            for eid in old_order:
                if eid not in new_seen:
                    new_seen.add(eid)
                    new_order.append(eid)
            while len(new_order) > _MAX_SEEN_SUBAGENT_IDS:
                new_seen.discard(new_order.pop(0))


def record_live_subagent_events(
    session_id: str,
    raw_events: list[dict[str, Any]],
    *,
    already_seen: frozenset[str] = frozenset(),
) -> None:
    """Track active background sub-agents observed on represented SDK event batches."""
    if not session_id or not raw_events:
        return
    relevant = [ev for ev in raw_events if ev.get("type") in _SUBAGENT_TRACKED_TYPES]
    if not relevant:
        return
    with _SUBAGENT_LOCK:
        active = _ACTIVE_SUBAGENTS.get(session_id)
        seen = _SEEN_SUBAGENT_EVENT_IDS.get(session_id)
        order = _SEEN_SUBAGENT_ORDER.get(session_id)
        for ev in relevant:
            eid = ev.get("id")
            if isinstance(eid, str) and eid:
                if eid in already_seen or (seen is not None and eid in seen):
                    continue
                if seen is None:
                    seen = set()
                    _SEEN_SUBAGENT_EVENT_IDS[session_id] = seen
                if order is None:
                    order = []
                    _SEEN_SUBAGENT_ORDER[session_id] = order
                seen.add(eid)
                order.append(eid)
                while len(order) > _MAX_SEEN_SUBAGENT_IDS:
                    seen.discard(order.pop(0))
            etype = ev.get("type")
            raw_data = ev.get("data")
            data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
            sub_id = ev.get("agentId") or data.get("agentId")
            call_id = data.get("toolCallId")
            subagent = bool(sub_id or data.get("parentToolCallId"))
            if etype == "subagent.started":
                marker = str(sub_id or call_id or eid or "")
                if marker:
                    if active is None:
                        active = set()
                        _ACTIVE_SUBAGENTS[session_id] = active
                    active.add(marker)
            elif etype in {"subagent.completed", "subagent.failed"} and active:
                for key in (sub_id, call_id):
                    if key:
                        active.discard(str(key))
                if not active:
                    _ACTIVE_SUBAGENTS.pop(session_id, None)
                    active = None
            elif etype == "session.shutdown" and not subagent:
                _ACTIVE_SUBAGENTS.pop(session_id, None)
                _SEEN_SUBAGENT_EVENT_IDS.pop(session_id, None)
                _SEEN_SUBAGENT_ORDER.pop(session_id, None)
                active = None
                seen = None
                order = None


def active_live_subagents(session_id: str) -> list[str]:
    """Return currently open sub-agent IDs tracked for ``session_id``."""
    with _SUBAGENT_LOCK:
        return sorted(_ACTIVE_SUBAGENTS.get(session_id, ()))


def clear_live_subagents(session_id: str) -> None:
    with _SUBAGENT_LOCK:
        _ACTIVE_SUBAGENTS.pop(session_id, None)
        _SEEN_SUBAGENT_EVENT_IDS.pop(session_id, None)
        _SEEN_SUBAGENT_ORDER.pop(session_id, None)


def get_live_session_exact(db: Database, session_id: str) -> dict[str, Any] | None:
    """Read only the exact ``live_sessions`` row for ``session_id`` (never follows aliases)."""
    rows = db.execute_read(
        "SELECT * FROM live_sessions WHERE session_id=?",
        (session_id,),
    )
    return dict(rows[0]) if rows else None


def claim_live_controls_fenced(
    db: Database, session_id: str, now: float, max_age_seconds: float, **kwargs: Any,
) -> list[dict[str, Any]]:
    """Claim legacy live controls coordinated with retirement fence and canonical custody guard.

    Re-resolves the canonical session ID inside the worker thread so a rollover
    from ``A -> B`` always guards ``B``'s custody lock and checks ``B``'s fence.
    """
    live = db.get_live_session(session_id)
    if live is None:
        return []
    canonical_sid = str(live["session_id"])
    with live_inbox_custody_guard(canonical_sid, timeout=5.0):
        if live_end_fence_active(canonical_sid) or live_end_fence_active(session_id):
            return []
        recheck = db.get_live_session(session_id)
        if recheck is None or str(recheck["session_id"]) != canonical_sid:
            return []
        return db.claim_live_controls(canonical_sid, now, max_age_seconds, **kwargs)


def live_custody_and_inflight_check(
    db: Database,
    session_id: str,
    worktree_id: str,
    *,
    now: float,
    known_aliases: tuple[str, ...] = (),
) -> tuple[str | None, str | None, str | None]:
    """Check Bridge custody, reservations, and in-flight inbox/control rows.

    Includes ``known_aliases`` (retired same-process rollover IDs whose retained
    messages stay keyed on their original ID) without changing the exact target.
    None of these checks are ever bypassed by ``--force``.
    """
    ownership = db.get_worktree_ownership(worktree_id)
    if ownership is not None:
        owner_sid = ownership.get("session_id")
        if isinstance(owner_sid, str) and owner_sid:
            managed_row = db.get_session(owner_sid)
            if managed_row is not None and managed_row.get("status") not in ("ended",):
                return (
                    "native_end_custody_held",
                    f"Worktree {worktree_id} is owned by managed session {owner_sid}",
                    None,
                )

    gates = db.execute_read(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='acquisition_launch_gates'",
    )
    if gates:
        held_gate = db.execute_read(
            "SELECT driver FROM acquisition_launch_gates WHERE worktree_id=? LIMIT 1",
            (worktree_id,),
        )
        if held_gate:
            return (
                "native_end_custody_held",
                f"Worktree {worktree_id} has an active acquisition launch gate ({held_gate[0]['driver']})",
                None,
            )

    self_reservation_id: str | None = None
    res = db.get_cli_mode_reservation(worktree_id)
    if res is not None and float(res.get("expires_at") or 0.0) > now:
        claimed_by = res.get("claimed_by_session_id")
        if claimed_by != session_id:
            return (
                "native_end_custody_held",
                f"Worktree {worktree_id} holds an active CLI-mode reservation",
                None,
            )
        res_id = res.get("reservation_id")
        if isinstance(res_id, str) and res_id:
            self_reservation_id = res_id

    scope_ids = tuple(dict.fromkeys((session_id, *(a for a in known_aliases if a))))
    placeholders = ",".join("?" * len(scope_ids))

    custody_rows = db.execute_read(
        f"SELECT 1 FROM live_messages WHERE session_id IN ({placeholders}) "
        "AND consumed_at IS NULL AND disposition_json IS NULL "
        "AND (runtime_custody_json IS NOT NULL OR handoff_json IS NOT NULL "
        "     OR producer_target_json IS NOT NULL) LIMIT 1",
        scope_ids,
    )
    if custody_rows:
        return (
            "native_end_custody_held",
            f"Session {session_id} has unreconciled retained inbox custody",
            None,
        )

    inflight_rows = db.execute_read(
        f"SELECT 1 FROM live_messages WHERE session_id IN ({placeholders}) "
        "AND consumed_at IS NULL AND disposition_json IS NULL "
        "AND kind NOT LIKE 'control:%' "
        "AND (delivered_at IS NOT NULL OR claimed_at IS NOT NULL) LIMIT 1",
        scope_ids,
    )
    if inflight_rows:
        return (
            "native_end_busy",
            f"Session {session_id} has in-flight delivered inbox input awaiting consumption",
            None,
        )

    started_controls = db.execute_read(
        f"SELECT 1 FROM live_messages WHERE session_id IN ({placeholders}) "
        "AND disposition_json IS NOT NULL "
        "AND json_valid(disposition_json) "
        "AND json_extract(disposition_json, '$.state') = 'started' LIMIT 1",
        scope_ids,
    )
    if started_controls:
        return (
            "native_end_busy",
            f"Session {session_id} has a started retained control still executing",
            None,
        )

    claimed_controls = db.execute_read(
        f"SELECT 1 FROM live_messages WHERE session_id IN ({placeholders}) "
        "AND kind LIKE 'control:%' "
        "AND claimed_at IS NOT NULL AND delivered_at IS NULL AND outcome IS NULL LIMIT 1",
        scope_ids,
    )
    if claimed_controls:
        return (
            "native_end_busy",
            f"Session {session_id} has a claimed control awaiting outcome",
            None,
        )

    return None, None, self_reservation_id


def count_exact_pending_live_messages(
    db: Database, session_id: str, *, known_aliases: tuple[str, ...] = (),
) -> int:
    """Count exact-row undelivered/unconsumed non-control inbox messages across current and rollover aliases."""
    scope_ids = tuple(dict.fromkeys((session_id, *(a for a in known_aliases if a))))
    placeholders = ",".join("?" * len(scope_ids))
    rows = db.execute_read(
        f"SELECT COUNT(*) AS n FROM live_messages "
        f"WHERE session_id IN ({placeholders}) AND consumed_at IS NULL AND disposition_json IS NULL "
        "AND (delivered_at IS NULL OR consumption_tracked=1) "
        "AND kind NOT LIKE 'control:%'",
        scope_ids,
    )
    return int(rows[0]["n"]) if rows else 0


def _session_state_dir() -> Path:
    override = os.environ.get("COPILOT_SESSION_STATE_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".copilot" / "session-state"


_BG_SHELL_NOTIFY_DONE_RE = re.compile(
    r"\(shellId:\s*([A-Za-z0-9][\w.-]*)\)\s+has\s+(?:completed|exited|failed|stopped|been\s+stopped)",
    re.IGNORECASE,
)


def _update_transcript_bg_shells(
    open_bg_shells: set[str],
    tool_name: str,
    tool_args: Any,
    result_raw: Any,
    *,
    failed: bool,
) -> None:
    from . import session_activity as sa

    norm_name = tool_name.strip().split()[0].split(":")[-1].split("/")[-1].split(".")[-1] if tool_name.strip() else ""
    tok = sa._tool_token(norm_name)
    is_launch = sa._is_shell_launch_tool(norm_name, tool_args)
    is_stop = tok in {"stop_bash", "stop_powershell"}
    is_status = tok in sa._BG_SHELL_STATUS_TOOLS_ONLY or sa._has_shell_control_input(tool_args)
    if not (is_launch or is_stop or is_status):
        return
    if not failed and is_stop and isinstance(tool_args, dict):
        sid = tool_args.get("shellId")
        if isinstance(sid, str) and sid:
            open_bg_shells.discard(sid)
            return
    if failed:
        return
    if isinstance(result_raw, str):
        text = result_raw
    elif isinstance(result_raw, dict):
        text = "\n".join(
            result_raw[k]
            for k in ("content", "detailedContent", "output", "text", "stdout")
            if isinstance(result_raw.get(k), str) and result_raw[k]
        )
    else:
        text = ""
    last_line = sa._last_nonempty_line(text)
    if not last_line:
        return
    detached = isinstance(tool_args, dict) and tool_args.get("detach") is True
    if is_launch:
        for pat in sa._BG_SHELL_LAUNCH_LINE_RES:
            m = pat.match(last_line)
            if m:
                sid = m.group(1)
                if detached:
                    open_bg_shells.discard(sid)
                else:
                    open_bg_shells.add(sid)
                return
    if is_status or is_stop:
        if m := sa._BG_SHELL_DONE_LINE_RE.match(last_line):
            open_bg_shells.discard(m.group(1))
        if m := sa._BG_SHELL_STOPPED_LINE_RE.match(last_line):
            open_bg_shells.discard(m.group(1))


def _update_transcript_schedules(
    open_schedules: set[str],
    tool_call_id: str,
    tool_name: str,
    tool_args: Any,
    result_raw: Any,
    *,
    failed: bool,
) -> None:
    from . import session_activity as sa

    norm_name = tool_name.strip().split()[0].split(":")[-1].split("/")[-1].split(".")[-1] if tool_name.strip() else ""
    if failed or not sa._is_schedule_tool(norm_name, tool_args):
        return
    action = str(tool_args.get("action") or "").strip().lower() if isinstance(tool_args, dict) else ""
    if isinstance(result_raw, str):
        text = result_raw
    elif isinstance(result_raw, dict):
        text = "\n".join(
            result_raw[k]
            for k in ("content", "detailedContent", "output", "text", "stdout")
            if isinstance(result_raw.get(k), str) and result_raw[k]
        )
    else:
        text = ""
    if action in {"create", "wakeup"}:
        sched_id = sa._extract_schedule_id(text, tool_args, result_raw) or tool_call_id
        open_schedules.add(sched_id)
    elif action == "stop":
        stop_id = sa._extract_schedule_id(text, tool_args, result_raw)
        if stop_id is not None:
            open_schedules.discard(stop_id)
    elif action == "list":
        listed = sa._parse_schedule_list_ids(text, result_raw)
        if listed is not None:
            open_schedules.clear()
            open_schedules.update(listed)


def transcript_busy_reason(session_id: str, *, state_dir: Path | None = None) -> str | None:
    """Corroborate busyness by streaming Copilot's local transcript (never proves idle alone)."""
    root = state_dir if state_dir is not None else _session_state_dir()
    events_path = root / session_id / "events.jsonl"
    try:
        if not events_path.is_file():
            return None
        open_tools: set[str] = set()
        tool_meta: dict[str, tuple[str, Any]] = {}
        open_bg_shells: set[str] = set()
        open_schedules: set[str] = set()
        open_subagents: set[str] = set()
        pending_permissions: set[str] = set()
        pending_inputs: set[str] = set()
        busy = False
        saw_any = False
        trailing_incomplete = False
        with events_path.open("rb") as handle:
            while True:
                raw_line = handle.readline()
                if not raw_line:
                    break
                if not raw_line.endswith(b"\n"):
                    trailing_incomplete = True
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except ValueError:
                    return "malformed transcript record"
                if not isinstance(ev, dict):
                    return "malformed transcript record"
                saw_any = True
                etype = ev.get("type")
                raw_data = ev.get("data")
                data: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                sub_id = ev.get("agentId") or data.get("agentId")
                subagent = bool(sub_id or data.get("parentToolCallId"))
                if etype in _BOUNDARY_EVENT_TYPES and not subagent:
                    open_tools.clear()
                    tool_meta.clear()
                    open_bg_shells.clear()
                    open_schedules.clear()
                    open_subagents.clear()
                    pending_permissions.clear()
                    pending_inputs.clear()
                    busy = False
                call_id = data.get("toolCallId")
                req_id = data.get("requestId")
                if etype == "subagent.started":
                    marker = str(sub_id or call_id or ev.get("id") or "")
                    if marker:
                        open_subagents.add(marker)
                elif etype in {"subagent.completed", "subagent.failed"}:
                    for key in (sub_id, call_id):
                        if key:
                            open_subagents.discard(str(key))
                elif etype == "tool.execution_start" and isinstance(call_id, str) and call_id:
                    t_name = str(data.get("toolName") or data.get("name") or "")
                    t_args = data.get("arguments") if "arguments" in data else data.get("input")
                    tool_meta[call_id] = (t_name, t_args)
                    if data.get("toolName") == "ask_user" and not subagent:
                        pending_inputs.add(call_id)
                    else:
                        open_tools.add(call_id)
                elif etype == "tool.execution_complete" and isinstance(call_id, str) and call_id:
                    open_tools.discard(call_id)
                    pending_inputs.discard(call_id)
                    t_name, t_args = tool_meta.pop(call_id, ("", None))
                    if not t_name:
                        t_name = str(data.get("toolName") or data.get("name") or "")
                    if t_args is None:
                        t_args = data.get("arguments") if "arguments" in data else data.get("input")
                    _update_transcript_bg_shells(
                        open_bg_shells,
                        t_name,
                        t_args,
                        data.get("result") if "result" in data else data.get("output"),
                        failed=(data.get("success") is False),
                    )
                    _update_transcript_schedules(
                        open_schedules,
                        call_id,
                        t_name,
                        t_args,
                        data.get("result") if "result" in data else data.get("output"),
                        failed=(data.get("success") is False),
                    )
                elif etype in {"user.message", "system.notification"} and not subagent:
                    msg_val = data.get("content") or data.get("message") or ""
                    if isinstance(msg_val, str) and msg_val:
                        for m in _BG_SHELL_NOTIFY_DONE_RE.finditer(msg_val):
                            open_bg_shells.discard(m.group(1))
                elif etype == "permission.requested":
                    pending_permissions.add(str(req_id or ev.get("id") or "permission"))
                elif etype == "permission.completed" and req_id:
                    pending_permissions.discard(str(req_id))
                elif etype in _INPUT_REQUESTED_TYPES and not subagent:
                    pending_inputs.add(str(req_id or call_id or ev.get("id") or "input"))
                elif etype in _INPUT_COMPLETED_TYPES and not subagent:
                    for key in (req_id, call_id):
                        if key:
                            pending_inputs.discard(str(key))
                elif etype in _INPUT_CLEARED_TYPES and not subagent:
                    if etype == "session.shutdown":
                        open_tools.clear()
                        tool_meta.clear()
                        open_bg_shells.clear()
                        open_schedules.clear()
                        open_subagents.clear()
                        pending_permissions.clear()
                        pending_inputs.clear()
                        busy = False
                        continue
                    pending_inputs.clear()
                    if etype in {"assistant.idle", "session.idle"}:
                        pending_permissions.clear()
                if etype in _BUSY_EVENT_TYPES or etype in _SETTLED_EVENT_TYPES:
                    if not subagent:
                        busy = etype in _BUSY_EVENT_TYPES
    except FileNotFoundError:
        return None
    except OSError:
        return "transcript unreadable"
    if trailing_incomplete:
        return "incomplete trailing transcript record"
    if not saw_any:
        return None
    if open_subagents:
        return "active background sub-agent in transcript"
    if open_bg_shells:
        return "active background shell in transcript"
    if open_schedules:
        return "active scheduled prompt in transcript"
    if pending_permissions or pending_inputs:
        return "unanswered permission or user input in transcript"
    if open_tools:
        return "in-flight tool call in transcript"
    if busy:
        return "active turn in transcript"
    return None


def retire_live_session_exact(
    db: Database,
    session_id: str,
    *,
    worktree_id: str,
    pid: int | None,
    process_started_at: float | None,
    release_assignment: bool,
    now: float,
    release_reservation_id: str | None = None,
    known_aliases: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Atomically commit exact live-session retirement without following aliases or touching successors."""
    conn = db._get_conn()
    with db._write_lock:
        conn.execute("BEGIN IMMEDIATE")
        try:
            ensure_cli_placement_assignments_table(conn)
            alias_rows = conn.execute(
                "SELECT alias_session_id FROM live_session_aliases WHERE target_session_id=?",
                (session_id,),
            ).fetchall()
            retired_aliases = sorted(
                {
                    *(a for a in known_aliases if isinstance(a, str) and a and a != session_id),
                    *(
                        str(r["alias_session_id"])
                        for r in alias_rows
                        if r["alias_session_id"] and str(r["alias_session_id"]) != session_id
                    ),
                }
            )
            row = conn.execute(
                "SELECT session_id, worktree_id, cwd, canonical_cwd, machine, venue, "
                "pid, process_started_at, registered_at, updated_at, status "
                "FROM live_sessions WHERE session_id=?",
                (session_id,),
            ).fetchone()
            dropped_messages = 0
            registered_at: float | None = None
            if row is not None:
                registered_at = float(row["registered_at"]) if row["registered_at"] is not None else None
                if row["worktree_id"] != worktree_id:
                    conn.rollback()
                    raise ValueError("expected_native_mismatch")
                if pid is not None and row["pid"] is not None and int(row["pid"]) != pid:
                    conn.rollback()
                    raise ValueError("expected_native_mismatch")
                if (
                    process_started_at is not None
                    and row["process_started_at"] is not None
                    and abs(float(row["process_started_at"]) - process_started_at)
                    >= PROCESS_START_TOLERANCE_SECONDS
                ):
                    conn.rollback()
                    raise ValueError("expected_native_mismatch")
                if release_assignment:
                    # Transition exact row to terminal 'taken-over' so a late heartbeat
                    # from the exiting CLI cannot resurrect it.
                    conn.execute(
                        "UPDATE live_sessions SET status='taken-over', updated_at=? "
                        "WHERE session_id=?",
                        (now, session_id),
                    )
                else:
                    preserve_cli_assignment_row_in_tx(conn, row)
                    conn.execute(
                        "DELETE FROM live_sessions WHERE session_id=?",
                        (session_id,),
                    )
            all_scope_ids = tuple(dict.fromkeys((session_id, *retired_aliases)))
            scope_placeholders = ",".join("?" * len(all_scope_ids))
            cur_msg = conn.execute(
                f"DELETE FROM live_messages WHERE session_id IN ({scope_placeholders}) "
                "AND delivered_at IS NULL AND consumed_at IS NULL "
                "AND disposition_json IS NULL AND runtime_custody_json IS NULL "
                "AND handoff_json IS NULL AND producer_target_json IS NULL "
                "AND kind != 'control:answer-question'",
                all_scope_ids,
            )
            dropped_messages = int(cur_msg.rowcount or 0)
            conn.execute(
                f"DELETE FROM live_session_aliases WHERE alias_session_id IN ({scope_placeholders}) "
                f"OR target_session_id IN ({scope_placeholders})",
                (*all_scope_ids, *all_scope_ids),
            )
            if not release_assignment:
                # Preserve exact stopped-incarnation evidence for current AND retired aliases
                # so a delayed heartbeat from the stopped process cannot recreate it as live
                # under any prior alias after the fence lifts.
                _ensure_stopped_incarnations_table(conn)
                stopped_pid = (
                    int(row["pid"])
                    if row is not None and row["pid"] is not None
                    else pid
                )
                stopped_started = (
                    float(row["process_started_at"])
                    if row is not None and row["process_started_at"] is not None
                    else process_started_at
                )
                for sid in (session_id, *retired_aliases):
                    conn.execute(
                        "INSERT OR REPLACE INTO live_stopped_incarnations "
                        "(session_id, pid, process_started_at, stopped_at) VALUES (?, ?, ?, ?)",
                        (sid, stopped_pid, stopped_started, now),
                    )
            else:
                # Preserve terminal 'taken-over' tombstones for current (if already deregistered
                # during graceful exit) and every retired alias so delayed heartbeats cannot
                # resurrect the ended session or recreate its released placement assignment.
                tombstone_ids = (
                    (session_id, *retired_aliases) if row is None else tuple(retired_aliases)
                )
                for sid in tombstone_ids:
                    conn.execute(
                        "INSERT OR IGNORE INTO live_sessions "
                        "(session_id, worktree_id, status, registered_at, updated_at) "
                        "VALUES (?, ?, 'taken-over', ?, ?)",
                        (sid, worktree_id, now, now),
                    )
                for sid in (session_id, *retired_aliases):
                    conn.execute(
                        "DELETE FROM cli_placement_assignments WHERE worktree_id=? AND session_id=?",
                        (worktree_id, sid),
                    )
                if release_reservation_id is not None:
                    conn.execute(
                        "DELETE FROM cli_mode_reservations "
                        "WHERE worktree_id=? AND reservation_id=? AND claimed_by_session_id=?",
                        (worktree_id, release_reservation_id, session_id),
                    )
            conn.commit()
            return {
                "row_present": row is not None,
                "dropped_messages": dropped_messages,
                "registered_at": registered_at,
                "assignment_released": release_assignment,
            }
        except Exception:
            conn.rollback()
            raise
