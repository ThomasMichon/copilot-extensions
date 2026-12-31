"""Resolve live Copilot bindings through exact locks or explicit fleet discovery."""

from __future__ import annotations

from typing import Any
from collections.abc import Iterable


import platform
import os
import re

from . import config as cfg
from . import locks, process_table_cache, session_dir_cache, sessions, tracking

_DEFAULT_FIND_BY_CWD = tracking.find_worktree_id_by_cwd
_DEFAULT_FIND_BY_SESSION = tracking.find_worktree_id_by_session


def _build_record_lookup(
    records: Iterable[tracking.WorktreeRecord] | None = None,
) -> tuple[list[tuple[str, str]], dict[str, str | None]]:
    """Load (or reuse) the active project's tracked records for cwd/session resolution."""
    if records is None:
        try:
            tracking_path = cfg.tracking_dir()
            if not tracking_path.exists():
                return [], {}
            records = tracking.list_records(tracking_path, copy_records=False)
        except Exception:
            return [], {}
    cwd_entries: list[tuple[str, str]] = []
    session_matches: dict[str, set[str]] = {}
    for rec in records:
        wp = rec.worktree_path
        if wp:
            wnorm = os.path.normcase(os.path.normpath(wp)).rstrip("/\\")
            cwd_entries.append((wnorm, rec.worktree_id))
        for entry in rec.sessions or ():
            if entry.session_id:
                session_matches.setdefault(entry.session_id, set()).add(rec.worktree_id)
    session_map: dict[str, str | None] = {
        sid: next(iter(wids)) if len(wids) == 1 else None
        for sid, wids in session_matches.items()
    }
    return cwd_entries, session_map


def _lookup_cwd(cwd: str, cwd_entries: list[tuple[str, str]]) -> str | None:
    norm = os.path.normcase(os.path.normpath(cwd)).rstrip("/\\")
    best_id: str | None = None
    best_len = -1
    for wnorm, wid in cwd_entries:
        if norm == wnorm or norm.startswith(wnorm + os.sep):
            if len(wnorm) > best_len:
                best_len = len(wnorm)
                best_id = wid
    return best_id


def resolve_bound_copilots(
    *,
    session_id: str | None = None,
    worktree_id: str | None = None,
    worktree_path: str | None = None,
    table: dict[int, dict[str, Any]] | None = None,
    session_ids: Iterable[str] | None = None,
    strict: bool = False,
    records: Iterable[tracking.WorktreeRecord] | None = None,
) -> list[dict[str, Any]]:
    """Resolve lock-backed live Copilots and their mux/bare/unknown homing.

    ``session_ids`` selects exact registered session directories without a
    session-state sweep. An empty registry returns immediately. A registered
    binding requires the native session CWD to match the selected worktree.
    Without that selector this retains explicit fleet discovery, filtered by
    the session ID/prefix, resolved worktree ID or cwd under ``worktree_path``.
    Detached parent-continuations and dead/non-Copilot lock owners are excluded.
    """
    from . import reclaim

    if strict and session_ids is None:
        raise ValueError("Strict binding observation requires registered session IDs")
    state_dir = sessions._session_state_dir()
    results: list[dict[str, Any]] = []
    if not strict and not state_dir.exists():
        return results
    listed_dirs: set[str] | None = None
    if session_ids is None:
        # One scandir pass: dirent types answer is_dir without a stat per entry.
        with os.scandir(state_dir) as scanned:
            listed = [(item.name, item.is_dir()) for item in scanned]
        names = sorted((name for name, _is_dir in listed), key=os.path.normcase)
        entries = [state_dir / name for name in names]
        listed_dirs = {name for name, is_dir in listed if is_dir}
    else:
        from .session_projection import _valid_session_id

        ids = sorted(set(session_ids))
        if any(not _valid_session_id(sid) for sid in ids):
            raise ValueError("Invalid registered session identity")
        if not ids:
            return results
        entries = [state_dir / sid for sid in ids]
    # Defer the full host process-table scan until a live Copilot lock PID is
    # actually discovered; cold launches have zero live PIDs and stay O(1).
    posix = platform.system() != "Windows"
    pane_ttys: list[set[str] | None] = [None]
    use_batch_lookup = (
        reclaim._resolve_worktree_id_for_cwd is reclaim._DEFAULT_RESOLVE_WORKTREE_ID_FOR_CWD
        and tracking.find_worktree_id_by_cwd is _DEFAULT_FIND_BY_CWD
        and tracking.find_worktree_id_by_session is _DEFAULT_FIND_BY_SESSION
    )
    batch_lookup: tuple[list[tuple[str, str]], dict[str, str | None]] | None = None

    for entry in entries:
        if not strict and not (
            entry.name in listed_dirs if listed_dirs is not None else entry.is_dir()
        ):
            continue
        sid = entry.name
        if session_id and not (sid == session_id or sid.startswith(session_id)):
            continue
        if strict:
            from . import session_liveness
            from .push_timeout import ObservationUnavailable

            try:
                with os.scandir(entry) as lock_entries:
                    names = [item.name for item in lock_entries
                             if item.name.startswith("inuse.") and item.name.endswith(".lock")]
            except OSError as error:
                raise ObservationUnavailable("Registered session locks could not be observed") from error
            live_pids = []
            for name in names:
                match = re.fullmatch(r"inuse\.(\d+)\.lock", name)
                if match is None or int(match[1]) <= 0:
                    raise ObservationUnavailable("Registered session has an unrecognized lock")
                pid = int(match[1])
                state = session_liveness.lock_pid_state(pid, lock_path=entry / name)
                if state is None:
                    raise ObservationUnavailable("Registered session process observation is unavailable")
                if state is True:
                    live_pids.append(pid)
        else:
            raw_pids = (
                session_dir_cache.read_lock_pids_cached(entry, reclaim._lock_pids_checked)
                if reclaim._lock_pids is reclaim._read_lock_pids
                else reclaim._lock_pids(entry)
            )
            live_pids = [
                pid for pid in raw_pids
                if sessions._is_process_alive(pid)
                and sessions._call_is_copilot_process(pid, lock_path=entry / f"inuse.{pid}.lock")
            ]
            if session_ids is not None and not live_pids:
                observed_pid, _stale = sessions._session_entry_lock_state(
                    state_dir, sid, worktree_path, strict_cwd=True,
                )
                if observed_pid is not None:
                    live_pids.append(observed_pid)
        if not live_pids or sessions._is_detached_session(entry):
            continue
        cwd = reclaim._session_cwd(entry)
        if worktree_path and not cwd:
            if session_ids is None:
                continue
            from .push_timeout import ObservationUnavailable

            raise ObservationUnavailable("Registered session working directory is unavailable")
        if worktree_path and not reclaim._cwd_under(cwd, worktree_path):
            continue
        wt_id: str | None
        if session_ids is not None and worktree_id:
            wt_id = worktree_id
        elif use_batch_lookup:
            if batch_lookup is None:
                batch_lookup = _build_record_lookup(records)
            cwd_entries, session_map = batch_lookup
            wt_id = _lookup_cwd(cwd, cwd_entries) if cwd else None
            if wt_id is None and cwd:
                wt_id = reclaim._worktree_id_from_path(cwd)
            if wt_id is None:
                wt_id = session_map.get(sid)
        else:
            wt_id = reclaim._resolve_worktree_id_for_cwd(cwd) if cwd else None
            if wt_id is None:
                try:
                    wt_id = tracking.find_worktree_id_by_session(sid)
                except Exception:
                    wt_id = None
        if worktree_id and wt_id != worktree_id:
            continue
        if table is None:
            table = process_table_cache.cached(reclaim.build_process_table)
        for pid in live_pids:
            homing = reclaim.homing_of(pid, table)
            if homing == "bare" and posix:
                if pane_ttys[0] is None:
                    from . import remux

                    pane_ttys[0] = remux.tmux_pane_ttys()
                if pane_ttys[0]:
                    from . import remux

                    tty = remux.process_tty(pid)
                    if tty and tty in pane_ttys[0]:
                        homing = "mux"
            results.append({
                "session_id": sid,
                "pid": pid,
                "start_time": locks.process_start_time(pid),
                "cwd": cwd,
                "worktree_id": wt_id,
                "homing": homing,
            })
    return results
