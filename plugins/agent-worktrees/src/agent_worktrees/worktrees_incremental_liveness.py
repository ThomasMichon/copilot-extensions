"""Scoped bridge-lock and bare-orphan observers for incremental roster publication.

Avoids full ``<session-state>`` directory sweeps on targeted wakes while
retaining every previously discovered live bridge lock and unregistered bare
orphan session until each one actually exits.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from . import tracking
    from .worktrees_incremental import ProjectPublishSnapshot


@dataclass
class _SweepLivenessCache:
    bare_orphans: tuple[set[str], dict[str, frozenset[str]]] | None = None
    bridge_live: tuple[set[str], dict[str, frozenset[Path]], int | None, frozenset[str]] | None = None


_SWEEP_LIVENESS: contextvars.ContextVar[_SweepLivenessCache | None] = contextvars.ContextVar(
    "worktrees_sweep_liveness_cache", default=None,
)


@contextlib.contextmanager
def sweep_liveness_scope() -> Iterator[None]:
    """Share machine-global bridge-lock and bare-orphan scans across projects in one sweep."""
    existing = _SWEEP_LIVENESS.get()
    if existing is not None:
        yield
        return
    token = _SWEEP_LIVENESS.set(_SweepLivenessCache())
    try:
        yield
    finally:
        _SWEEP_LIVENESS.reset(token)


def collect_bridge_live_observations() -> tuple[
    set[str], dict[str, frozenset[Path]], int | None, frozenset[str],
]:
    """Scan ``<session-state>`` once for live ``bridge.lock`` worktrees, lock paths, and dir snapshot."""
    cache = _SWEEP_LIVENESS.get()
    if cache is not None and cache.bridge_live is not None:
        c_wts, c_locks, c_mtime_ns, c_known_dirs = cache.bridge_live
        return set(c_wts), dict(c_locks), c_mtime_ns, c_known_dirs

    from . import locks, sessions

    live_wts: set[str] = set()
    found: dict[str, set[Path]] = {}
    mtime_ns: int | None = None
    known_dirs: set[str] = set()
    scan_ok = False
    try:
        state_dir = sessions._session_state_dir()
        if not state_dir.exists():
            result: tuple[set[str], dict[str, frozenset[Path]], int | None, frozenset[str]] = (
                set(), {}, None, frozenset(),
            )
            if cache is not None:
                cache.bridge_live = result
            return set(), {}, None, frozenset()
        mtime_ns = state_dir.stat().st_mtime_ns
        with os.scandir(state_dir) as entries:
            for entry in entries:
                if not entry.is_dir():
                    continue
                known_dirs.add(entry.name)
                lock_path = Path(entry.path) / "bridge.lock"
                data = locks.read_lock(lock_path)
                if data and locks.lock_is_live(data):
                    wt = data.get("worktree_id")
                    if wt:
                        wt_str = str(wt)
                        live_wts.add(wt_str)
                        found.setdefault(wt_str, set()).add(lock_path)
        scan_ok = True
    except OSError:
        pass
    frozen_locks = {wid: frozenset(paths) for wid, paths in found.items()}
    frozen_dirs = frozenset(known_dirs)
    if scan_ok and cache is not None:
        cache.bridge_live = (set(live_wts), dict(frozen_locks), mtime_ns, frozen_dirs)
    return live_wts, frozen_locks, mtime_ns, frozen_dirs


def collect_bridge_live_locks(
    bridge_live_wts: Iterable[str],
) -> tuple[dict[str, frozenset[Path]], int | None, frozenset[str]]:
    """Record every live ``bridge.lock`` path per worktree ID plus ``<session-state>`` dir snapshot."""
    live = set(bridge_live_wts)
    _wts, found, mtime_ns, known_dirs = collect_bridge_live_observations()
    if not live:
        return {}, mtime_ns, known_dirs
    return {wid: paths for wid, paths in found.items() if wid in live}, mtime_ns, known_dirs


def _record_known_session_ids(record: tracking.WorktreeRecord) -> set[str]:
    from . import tracking as tracking_mod

    sids: set[str] = set()
    for attr in ("head_session", "resolved_head_session"):
        val = getattr(record, attr, None)
        if isinstance(val, str) and val:
            sids.add(val)
    for entry in getattr(record, "sessions", None) or ():
        sid = getattr(entry, "session_id", None)
        if isinstance(sid, str) and sid:
            sids.add(sid)
    leg = tracking_mod.derive_execution_leg(record)
    if leg is not None:
        leg_sid = leg.blob.get("session_id")
        if isinstance(leg_sid, str) and leg_sid:
            sids.add(leg_sid)
    return {sid for sid in sids if "/" not in sid and "\\" not in sid and ".." not in sid}


def collect_bare_orphan_observations() -> tuple[set[str], dict[str, frozenset[str]]]:
    """Run full bare-orphan discovery once per sweep and retain worktree and session IDs."""
    cache = _SWEEP_LIVENESS.get()
    if cache is not None and cache.bare_orphans is not None:
        wts_cached, by_wt_cached = cache.bare_orphans
        return set(wts_cached), dict(by_wt_cached)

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
    frozen_by_wt = {wid: frozenset(sids) for wid, sids in by_wt.items()}
    if cache is not None:
        cache.bare_orphans = (set(wts), dict(frozen_by_wt))
    return wts, frozen_by_wt


def targeted_bridge_live_worktrees(
    snapshot: ProjectPublishSnapshot,
    dirty_records: Iterable[tracking.WorktreeRecord],
    *,
    removed_ids: frozenset[str],
) -> tuple[set[str], dict[str, frozenset[Path]], set[str], int | None, frozenset[str]]:
    """Update ``bridge_live_wts`` touching ONLY known live locks, dirty sessions, and new dirs.

    Retains all live lock paths per worktree so one exiting session never clears
    ``session_bridge_live`` while another live lock for that worktree remains.
    When ``<session-state>``'s directory mtime changes (a new session directory
    was created), checks ``bridge.lock`` in ONLY the newly added directory names
    so unregistered bridge sessions are discovered without sweeping unrelated
    session history.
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
    mtime_ns = snapshot.session_state_dir_mtime_ns
    known_dirs = snapshot.known_bridge_dirs
    try:
        if state_dir.exists():
            current_mtime = state_dir.stat().st_mtime_ns
            if current_mtime != mtime_ns:
                current_dirs: set[str] = set()
                with os.scandir(state_dir) as entries:
                    for entry in entries:
                        if entry.is_dir():
                            current_dirs.add(entry.name)
                new_dirs = current_dirs - set(known_dirs)
                for dirname in new_dirs:
                    lock_path = state_dir / dirname / "bridge.lock"
                    data = locks.read_lock(lock_path)
                    if data and locks.lock_is_live(data):
                        wt = str(data.get("worktree_id") or "")
                        if wt and wt not in removed_ids:
                            was_live = wt in live_wts
                            live_wts.add(wt)
                            live_locks.setdefault(wt, set()).add(lock_path)
                            if not was_live:
                                newly_changed.add(wt)
                mtime_ns = current_mtime
                known_dirs = frozenset(current_dirs)
    except OSError:
        pass

    for rec in dirty_records:
        wid = rec.worktree_id
        was_live = wid in live_wts
        discovered = set(live_locks.get(wid, ()))
        if state_dir.exists():
            for sid in _record_known_session_ids(rec):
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

    return (
        live_wts,
        {wid: frozenset(paths) for wid, paths in live_locks.items()},
        newly_changed,
        mtime_ns,
        known_dirs,
    )


def targeted_bare_orphan_worktrees(
    snapshot: ProjectPublishSnapshot,
    dirty_records: Iterable[tracking.WorktreeRecord],
    *,
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    removed_ids: frozenset[str],
) -> tuple[set[str], dict[str, frozenset[str]], set[str]]:
    """Update ``bare_orphan_wts`` touching ONLY dirty and previously-orphan records' sessions.

    Revalidates both registered sessions and previously discovered unregistered
    bare-orphan session IDs retained in ``snapshot.bare_orphan_sessions``, using
    a single batched ``resolve_bound_copilots`` call so pane-TTY discovery runs
    at most once per publication.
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

    check_ids = sorted(
        {rec.worktree_id for rec in dirty_records}
        | (bare_wts & records_by_id.keys())
        | (bare_sessions.keys() & records_by_id.keys())
    )
    if not check_ids:
        return bare_wts, bare_sessions, newly_changed

    # Gather lock-bearing session IDs across all checked worktrees before resolving once.
    sid_to_wids: dict[str, set[str]] = {}
    prev_discovered_by_wt: dict[str, frozenset[str]] = {}
    all_candidate_sids: set[str] = set()
    for wid in check_ids:
        rec = records_by_id.get(wid)
        if rec is None:
            continue
        prev_discovered = bare_sessions.get(wid, frozenset())
        prev_discovered_by_wt[wid] = prev_discovered
        sid_set: set[str] = set(prev_discovered)
        for entry in getattr(rec, "sessions", None) or ():
            sid = getattr(entry, "session_id", None)
            if isinstance(sid, str) and sid:
                sid_set.add(sid)
        for sid in sorted(sid_set):
            if "/" in sid or "\\" in sid or ".." in sid:
                continue
            sdir = state_dir / sid
            if not sdir.is_dir():
                continue
            pids = (
                session_dir_cache.read_lock_pids_cached(sdir, reclaim._lock_pids_checked)
                if reclaim._lock_pids is reclaim._read_lock_pids
                else reclaim._lock_pids(sdir)
            )
            if pids:
                all_candidate_sids.add(sid)
                sid_to_wids.setdefault(sid, set()).add(wid)

    confirmed_by_wt: dict[str, set[str]] = {wid: set() for wid in check_ids}
    if all_candidate_sids:
        me = os.getpid()
        table = process_table_cache.cached(reclaim.build_process_table)
        for finding in reclaim_binding.resolve_bound_copilots(
            session_ids=sorted(all_candidate_sids),
            table=table,
        ):
            if finding.get("homing") != "bare":
                continue
            finding_sid = str(finding.get("session_id") or "")
            if not finding_sid:
                continue
            subtree = {finding["pid"]} | reclaim.descendants_of(finding["pid"], table)
            if me in subtree:
                continue
            finding_cwd = finding.get("cwd")
            finding_wt = finding.get("worktree_id")
            for wid in sid_to_wids.get(finding_sid, ()):
                rec = records_by_id.get(wid)
                if rec is None:
                    continue
                if finding_wt and finding_wt != wid and finding_sid not in prev_discovered_by_wt[wid]:
                    continue
                if (
                    rec.worktree_path
                    and finding_cwd
                    and not reclaim._cwd_under(finding_cwd, rec.worktree_path)
                    and finding_sid not in prev_discovered_by_wt[wid]
                ):
                    continue
                confirmed_by_wt[wid].add(finding_sid)

    for wid in check_ids:
        was_bare = wid in bare_wts
        confirmed_sids = confirmed_by_wt.get(wid, set())
        if confirmed_sids:
            bare_wts.add(wid)
            bare_sessions[wid] = frozenset(confirmed_sids)
        else:
            bare_wts.discard(wid)
            bare_sessions.pop(wid, None)
        if bool(confirmed_sids) != was_bare:
            newly_changed.add(wid)

    return bare_wts, bare_sessions, newly_changed
