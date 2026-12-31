"""Immediate live-session shutdown route and shared deregister/termination helper."""

from __future__ import annotations

import json
import math
import os
from typing import TYPE_CHECKING, Any, cast

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

if TYPE_CHECKING:
    from ..db import Database

router = APIRouter()


class ShutdownLiveSessionRequest(BaseModel):
    """Best-effort shutdown notification emitted on CLI exit or mux pane teardown."""

    pid: int | None = None
    process_started_at: float | None = None
    reason: str = "cli_exit"
    exit_code: int | None = None
    source: str = "extension"
    worktree_id: str | None = None
    project: str | None = None
    machine: str | None = None
    worktree_path: str | None = None
    mux_session: str | None = None
    session_incarnation: str | None = None
    pane_id: str | None = None
    pane_ended_at: float | None = None


def _require_finite(value: float | None, name: str = "process_started_at") -> None:
    if value is not None and not math.isfinite(value):
        raise HTTPException(status_code=422, detail=f"{name} must be finite")


def _live_sync_projection(row: dict[str, Any] | None) -> tuple[Any, ...]:
    if row is None:
        return ()
    return (
        row.get("turn_state"),
        row.get("latest_progress"),
        row.get("last_turn_completed_at"),
        row.get("status"),
    )


def _live_registration_changed(prev: dict[str, Any] | None, current: dict[str, Any]) -> bool:
    if prev is None:
        return True
    return any(
        prev.get(k) != current.get(k)
        for k in ("session_id", "worktree_id", "machine", "cwd", "repo", "branch", "status", "turn_state", "latest_progress")
    )


def wake_federation(
    request: Request, *, sync: bool = False, events: bool = False
) -> None:
    """Wake the spoke federation runtime immediately after a live-session mutation."""
    fed_spoke = getattr(request.app.state, "federation_spoke", None)
    if fed_spoke is None:
        return
    if sync:
        trigger = getattr(fed_spoke, "trigger_sync", None)
        if callable(trigger):
            trigger()
    if events:
        trigger_ev = getattr(fed_spoke, "trigger_events", None)
        if callable(trigger_ev):
            trigger_ev()


def _db(request: Request) -> Database:
    db = getattr(request.app.state, "db", None)
    if db is None:
        raise HTTPException(status_code=503, detail="database not ready")
    return cast("Database", db)


def _norm_path(raw: str) -> str:
    return os.path.normcase(os.path.abspath(raw))


def _path_matches(row_cwd: Any, worktree_path: str) -> bool:
    if not isinstance(row_cwd, str) or not row_cwd:
        return False
    norm_cwd = _norm_path(row_cwd)
    norm_wt = _norm_path(worktree_path)
    return norm_cwd == norm_wt or norm_cwd.startswith(norm_wt + os.sep)


def _parse_venue(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _is_local_process_exited(pid: int) -> bool:
    """Return True only when the local OS process for *pid* has provably exited.

    Works on both POSIX and Windows (where ``db_core.local_pid_alive`` returns ``None``).
    Does not compare extension-computed ``Date.now()/1000 - process.uptime()`` against
    ``psutil.Process.create_time()`` so clock/uptime drift never misclassifies a live CLI.
    """
    from ..db_core import local_pid_alive

    posix_alive = local_pid_alive(pid)
    if posix_alive is False:
        return True
    try:
        import psutil

        proc = psutil.Process(pid)
        try:
            if proc.status() == psutil.STATUS_ZOMBIE:
                return True
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            return True
        except psutil.AccessDenied:
            return False
        return False
    except Exception as exc:
        # Handle psutil.NoSuchProcess / ZombieProcess without hard-importing psutil at module load.
        if exc.__class__.__name__ in {"NoSuchProcess", "ZombieProcess"}:
            return True
        return False


def _pane_candidate_matches(
    row: dict[str, Any],
    req: ShutdownLiveSessionRequest,
    *,
    explicit_machine: str | None = None,
    local_host: str | None = None,
    foreign_machines: set[str] | frozenset[str] | None = None,
) -> bool:
    # Scope pane shutdown to the pane's owning machine so a remaining remote CLI
    # with the same worktree_id and cwd can never be deleted after local deregistration.
    row_machine = row.get("machine")
    row_machine_str = row_machine if isinstance(row_machine, str) else None
    if explicit_machine:
        if not row_machine_str or row_machine_str.strip().casefold() != explicit_machine:
            return False
    elif local_host:
        from ..placement_locality import is_local_machine_name

        if not is_local_machine_name(
            row_machine_str,
            local_host,
            foreign_machines=foreign_machines,
        ):
            return False
    # Guard against delayed pane exit retiring a replacement session that started later.
    if req.pane_ended_at is not None:
        reg_at = row.get("registered_at")
        if isinstance(reg_at, (int, float)) and float(reg_at) > req.pane_ended_at:
            return False
    # Guard against cross-project worktree_id collisions via worktree_path.
    if req.worktree_path and not _path_matches(row.get("cwd"), req.worktree_path):
        return False
    # Guard against mux incarnation / pane mismatch when venue carries mux fields.
    venue = _parse_venue(row.get("venue"))
    # Local pane notifications without an explicit remote machine never target remote-venue rows.
    if not req.machine and isinstance(venue.get("kind"), str) and venue["kind"].strip():
        return False
    pane_associated = False
    if req.mux_session:
        v_mux = (
            venue.get("mux_session_name")
            or venue.get("mux_session")
            or venue.get("session_name")
        )
        if isinstance(v_mux, str) and v_mux:
            if v_mux != req.mux_session:
                return False
            pane_associated = True
    if req.session_incarnation:
        v_inc = venue.get("session_incarnation") or venue.get("native_session_incarnation")
        if isinstance(v_inc, str) and v_inc:
            if v_inc != req.session_incarnation:
                return False
            pane_associated = True
    if req.pane_id:
        v_pane = venue.get("pane_id")
        if isinstance(v_pane, str) and v_pane:
            if v_pane != req.pane_id:
                return False
            pane_associated = True
    # Ordinary local registrations carry venue=None (no pane association). Never remove an
    # unassociated candidate unless its local process has provably exited so a still-running
    # unrelated CLI in the same worktree is never touched after the exiting pane deregisters.
    if not pane_associated:
        row_pid = row.get("pid")
        if not isinstance(row_pid, int) or not _is_local_process_exited(row_pid):
            return False
    return True


def _emit_ended_and_drop(
    request: Request,
    *,
    session_id: str,
    worktree_id: str | None,
    reason: str,
    exit_code: int | None,
    source: str,
    registered_at: float | None = None,
) -> None:
    from ..live_exact_end_state import clear_live_subagents

    clear_live_subagents(session_id)
    ended_seq: int | None = None
    store = getattr(request.app.state, "live_event_store", None)
    if store is not None:
        ev_log = store.get(session_id)
        if ev_log is not None:
            end_payload: dict[str, Any] = {"reason": reason, "source": source}
            if exit_code is not None:
                end_payload["exit_code"] = exit_code
            if worktree_id:
                end_payload["worktree_id"] = worktree_id
            evt = ev_log.append("session_ended", end_payload)
            ended_seq = evt.id
        for sid in store.ids_of(session_id) or [session_id]:
            store.drop(sid)
    fed_spoke = getattr(request.app.state, "federation_spoke", None)
    notify = getattr(fed_spoke, "notify_live_session_ended", None)
    if callable(notify):
        notify(
            session_id,
            worktree_id=worktree_id,
            reason=reason,
            exit_code=exit_code,
            source=source,
            seq=ended_seq,
            registered_at=registered_at,
        )


def finish_live_session(
    request: Request,
    session_id: str,
    *,
    pid: int | None = None,
    process_started_at: float | None = None,
    reason: str = "cli_exit",
    exit_code: int | None = None,
    source: str = "extension",
    worktree_id: str | None = None,
    pane_req: ShutdownLiveSessionRequest | None = None,
) -> dict[str, Any]:
    """Deregister an exact live session, emit terminal ``session_ended``, and notify federation."""
    _require_finite(process_started_at, "process_started_at")
    db = _db(request)

    if source == "pane_lifecycle" and pane_req is not None:
        _require_finite(pane_req.pane_ended_at, "pane_ended_at")
        # Require at least worktree_path or exact mux identity before matching by worktree_id.
        if not (
            pane_req.worktree_path
            or pane_req.mux_session
            or pane_req.session_incarnation
            or pane_req.pane_id
        ):
            return {"ok": True, "session_id": session_id, "ended": False}
        from ..placement_locality import sync_resolver_locality

        local_host = sync_resolver_locality(db, getattr(request.app.state, "resolver", None))
        foreign_hosts = getattr(db, "_foreign_machine_keys", None)
        raw_machine = pane_req.machine.strip() if isinstance(pane_req.machine, str) else ""
        explicit_machine = raw_machine.casefold() if raw_machine else None
        wt_lookup = pane_req.worktree_id or session_id
        rows = db.list_live_sessions(worktree_id=wt_lookup, include_dead=False)
        matched = [
            r
            for r in rows
            if _pane_candidate_matches(
                r,
                pane_req,
                explicit_machine=explicit_machine,
                local_host=local_host,
                foreign_machines=foreign_hosts if isinstance(foreign_hosts, (set, frozenset)) else None,
            )
        ]
        if len(matched) != 1:
            return {"ok": True, "session_id": session_id, "ended": False}
        row = matched[0]
        target_sid = str(row["session_id"])
        row_pid = row.get("pid") if isinstance(row.get("pid"), int) else None
        row_started = (
            float(row["process_started_at"])
            if isinstance(row.get("process_started_at"), (int, float))
            else None
        )
        deleted = db.deregister_live_session(
            target_sid, pid=row_pid, process_started_at=row_started
        )
        if deleted:
            wt = row.get("worktree_id")
            _emit_ended_and_drop(
                request,
                session_id=target_sid,
                worktree_id=wt if isinstance(wt, str) else wt_lookup,
                reason=reason,
                exit_code=exit_code,
                source=source,
                registered_at=row.get("registered_at"),
            )
        return {"ok": True, "session_id": target_sid, "ended": bool(deleted)}

    # Exact-row semantics for DELETE and extension /shutdown: never follow
    # retired rollover aliases to delete a live successor!
    exact_row = db.get_live_session(session_id)
    is_exact = isinstance(exact_row, dict) and exact_row.get("session_id") == session_id
    resolved_wt = (
        exact_row.get("worktree_id")
        if is_exact and isinstance(exact_row, dict)
        else worktree_id
    )
    deleted = db.deregister_live_session(
        session_id, pid=pid, process_started_at=process_started_at
    )
    if deleted:
        _emit_ended_and_drop(
            request,
            session_id=session_id,
            worktree_id=resolved_wt if isinstance(resolved_wt, str) else None,
            reason=reason,
            exit_code=exit_code,
            source=source,
            registered_at=exact_row.get("registered_at") if is_exact and exact_row else None,
        )
    return {"ok": True, "session_id": session_id, "ended": bool(deleted)}


@router.post("/{session_id}/shutdown")
async def shutdown_live_session(
    session_id: str,
    request: Request,
    body: ShutdownLiveSessionRequest | None = None,
) -> dict[str, Any]:
    """Explicit immediate shutdown signal from the CLI extension or mux pane teardown."""
    payload = body if body is not None else ShutdownLiveSessionRequest()
    return finish_live_session(
        request,
        session_id,
        pid=payload.pid,
        process_started_at=payload.process_started_at,
        reason=payload.reason,
        exit_code=payload.exit_code,
        source=payload.source,
        worktree_id=payload.worktree_id,
        pane_req=payload if payload.source == "pane_lifecycle" else None,
    )
