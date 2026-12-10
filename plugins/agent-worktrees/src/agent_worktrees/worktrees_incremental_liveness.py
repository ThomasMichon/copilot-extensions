"""Scoped bridge-lock and bare-orphan observers for incremental roster publication.

Avoids full ``<session-state>`` directory sweeps on targeted wakes while
retaining every previously discovered live bridge lock and unregistered bare
orphan session until each one actually exits.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import tracking
    from .worktrees_incremental import ProjectPublishSnapshot


def collect_bridge_live_locks(bridge_live_wts: Iterable[str]) -> dict[str, frozenset[Path]]:
    """Record every live ``bridge.lock`` path per worktree ID."""
    from . import locks, sessions

    live = set(bridge_live_wts)
    if not live:
        return {}
    found: dict[str, set[Path]] = {}
    try:
        state_dir = sessions._session_state_dir()
        if not state_dir.exists():
            return {}
        for lock_path in state_dir.glob("*/bridge.lock"):
            data = locks.read_lock(lock_path)
            if data and locks.lock_is_live(data):
                wt = data.get("worktree_id")
                if wt and str(wt) in live:
                    found.setdefault(str(wt), set()).add(lock_path)
    except OSError:
        return {wid: frozenset(paths) for wid, paths in found.items()}
    return {wid: frozenset(paths) for wid, paths in found.items()}


def collect_bare_orphan_observations() -> tuple[set[str], dict[str, frozenset[str]]]:
    """Run full bare-orphan discovery once and retain both worktree IDs and session IDs."""
    from . import reclaim

    wts: set[str] = set()
    by_wt: dict[str, set[str]] = {}
    for item in reclaim.find_bare_orphans():
        wid = item.get("worktree_id")
        if not wid:
            continue
        wid_str = str(wid)
        wts.add(wid_str)
        sid = item.get("session_id")
        if isinstance(sid, str) and sid:
            by_wt.setdefault(wid_str, set()).add(sid)
    return wts, {wid: frozenset(sids) for wid, sids in by_wt.items()}


def targeted_bridge_live_worktrees(
    snapshot: ProjectPublishSnapshot,
    dirty_records: Iterable[tracking.WorktreeRecord],
    *,
    removed_ids: frozenset[str],
) -> tuple[set[str], dict[str, frozenset[Path]], set[str]]:
    """Update ``bridge_live_wts`` touching ONLY known live locks and dirty records' sessions.

    Retains all live lock paths per worktree so one exiting session never clears
    ``session_bridge_live`` while another live lock for the same worktree remains.
    """
    from . import locks, sessions

    live_wts = set(snapshot.bridge_live_wts) - removed_ids
    live_locks: dict[str, set[Path]] = {
        wid: set(paths)
        for wid, paths in snapshot.bridge_live_locks.items()
        if wid not in removed_ids
    }
    newly_changed: set[str] = set()

    # Re-verify every previously live bridge lock (never a directory sweep).
    for wid, paths in list(live_locks.items()):
        still_live: set[Path] = set()
        for lock_path in paths:
            data = locks.read_lock(lock_path)
            if data and locks.lock_is_live(data) and str(data.get("worktree_id") or "") == wid:
                still_live.add(lock_path)
        if still_live:
            live_locks[wid] = still_live
        else:
            live_locks.pop(wid, None)
            if wid in live_wts:
                live_wts.discard(wid)
                newly_changed.add(wid)

    state_dir = sessions._session_state_dir()
    for rec in dirty_records:
        wid = rec.worktree_id
        was_live = wid in live_wts
        discovered = set(live_locks.get(wid, ()))
        if state_dir.exists():
            for entry in getattr(rec, "sessions", None) or ():
                sid = getattr(entry, "session_id", None)
                if not sid or "/" in sid or "\\" in sid or ".." in sid:
                    continue
                lock_path = state_dir / sid / "bridge.lock"
                data = locks.read_lock(lock_path)
                if data and locks.lock_is_live(data) and str(data.get("worktree_id") or "") == wid:
                    discovered.add(lock_path)
        if discovered:
            live_wts.add(wid)
            live_locks[wid] = discovered
        else:
            live_locks.pop(wid, None)
            live_wts.discard(wid)
        if (wid in live_wts) != was_live:
            newly_changed.add(wid)

    return live_wts, {wid: frozenset(paths) for wid, paths in live_locks.items()}, newly_changed


def targeted_bare_orphan_worktrees(
    snapshot: ProjectPublishSnapshot,
    dirty_records: Iterable[tracking.WorktreeRecord],
    *,
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    removed_ids: frozenset[str],
) -> tuple[set[str], dict[str, frozenset[str]], set[str]]:
    """Update ``bare_orphan_wts`` touching ONLY dirty and previously-orphan records' sessions.

    Revalidates both registered sessions and previously discovered unregistered
    bare-orphan session IDs retained in ``snapshot.bare_orphan_sessions``.
    """
    from . import process_table_cache, reclaim, reclaim_binding, session_dir_cache, sessions

    bare_wts = set(snapshot.bare_orphan_wts) - removed_ids
    bare_sessions: dict[str, frozenset[str]] = {
        wid: sids
        for wid, sids in snapshot.bare_orphan_sessions.items()
        if wid not in removed_ids
    }
    newly_changed: set[str] = set()
    state_dir = sessions._session_state_dir()
    if not state_dir.exists():
        if bare_wts:
            newly_changed.update(bare_wts)
            bare_wts.clear()
        bare_sessions.clear()
        return bare_wts, bare_sessions, newly_changed

    check_ids = (
        {rec.worktree_id for rec in dirty_records}
        | (bare_wts & records_by_id.keys())
        | (bare_sessions.keys() & records_by_id.keys())
    )
    if not check_ids:
        return bare_wts, bare_sessions, newly_changed

    me = os.getpid()
    table: dict[int, dict[str, Any]] | None = None

    for wid in sorted(check_ids):
        rec = records_by_id.get(wid)
        if rec is None:
            continue
        was_bare = wid in bare_wts
        prev_discovered = bare_sessions.get(wid, frozenset())
        reg_sessions = getattr(rec, "sessions", None) or ()
        sid_set: set[str] = set(prev_discovered)
        for entry in reg_sessions:
            sid = getattr(entry, "session_id", None)
            if isinstance(sid, str) and sid:
                sid_set.add(sid)
        sids = [
            sid for sid in sorted(sid_set)
            if "/" not in sid and "\\" not in sid and ".." not in sid
        ]
        # Skip process-table construction when none of this record's sessions hold a lock.
        candidate_sids: list[str] = []
        for sid in sids:
            sdir = state_dir / sid
            if not sdir.is_dir():
                continue
            pids = (
                session_dir_cache.read_lock_pids_cached(sdir, reclaim._lock_pids_checked)
                if reclaim._lock_pids is reclaim._read_lock_pids
                else reclaim._lock_pids(sdir)
            )
            if pids:
                candidate_sids.append(sid)

        confirmed_sids: set[str] = set()
        if candidate_sids:
            if table is None:
                table = process_table_cache.cached(reclaim.build_process_table)
            for finding in reclaim_binding.resolve_bound_copilots(
                session_ids=candidate_sids,
                worktree_id=wid,
                table=table,
            ):
                if finding.get("homing") != "bare":
                    continue
                finding_cwd = finding.get("cwd")
                finding_sid = str(finding.get("session_id") or "")
                if (
                    rec.worktree_path
                    and finding_cwd
                    and not reclaim._cwd_under(finding_cwd, rec.worktree_path)
                    and finding_sid not in prev_discovered
                ):
                    continue
                subtree = {finding["pid"]} | reclaim.descendants_of(finding["pid"], table)
                if me not in subtree and finding_sid:
                    confirmed_sids.add(finding_sid)

        if confirmed_sids:
            bare_wts.add(wid)
            bare_sessions[wid] = frozenset(confirmed_sids)
        else:
            bare_wts.discard(wid)
            bare_sessions.pop(wid, None)
        if bool(confirmed_sids) != was_bare:
            newly_changed.add(wid)

    return bare_wts, bare_sessions, newly_changed
