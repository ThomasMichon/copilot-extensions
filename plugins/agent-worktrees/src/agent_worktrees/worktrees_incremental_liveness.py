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
    bare_orphans_by_project: dict[str, tuple[set[str], dict[str, frozenset[str]]]]
    locked_session_ids: tuple[str, ...] | None = None
    locked_scan_valid: bool = False
    bridge_live: tuple[set[str], dict[str, frozenset[Path]], int | None, frozenset[str]] | None = None
    session_dir_scan: tuple[bool, int | None, tuple[tuple[str, str, os.stat_result | None], ...]] | None = None


_SWEEP_LIVENESS: contextvars.ContextVar[_SweepLivenessCache | None] = contextvars.ContextVar(
    "worktrees_sweep_liveness_cache", default=None,
)


@contextlib.contextmanager
def sweep_liveness_scope() -> Iterator[None]:
    """Share project-independent session-state scans across projects in one sweep."""
    existing = _SWEEP_LIVENESS.get()
    if existing is not None:
        yield
        return
    token = _SWEEP_LIVENESS.set(_SweepLivenessCache(bare_orphans_by_project={}))
    try:
        yield
    finally:
        _SWEEP_LIVENESS.reset(token)


@contextlib.contextmanager
def fresh_liveness_scope() -> Iterator[None]:
    """Isolate a fresh sweep liveness cache for a captured project-refresh batch."""
    token = _SWEEP_LIVENESS.set(_SweepLivenessCache(bare_orphans_by_project={}))
    try:
        yield
    finally:
        _SWEEP_LIVENESS.reset(token)


def _scan_session_state_dirs(
    cache: _SweepLivenessCache | None,
) -> tuple[bool, int | None, tuple[tuple[str, str, os.stat_result | None], ...]] | None:
    """Scan ``<session-state>`` once per sweep with direct ``os.stat`` per subdir.

    Returns ``(exists, state_dir_mtime_ns, ((name, path_str, stat_or_none), ...))``
    or ``None`` when ``state_dir`` cannot be scanned.
    """
    if cache is not None and cache.session_dir_scan is not None:
        return cache.session_dir_scan

    from . import session_dir_cache, sessions

    state_dir = sessions._session_state_dir()
    try:
        if not state_dir.exists():
            empty: tuple[bool, int | None, tuple[tuple[str, str, os.stat_result | None], ...]] = (
                False, None, (),
            )
            if cache is not None:
                cache.session_dir_scan = empty
            return empty
        mtime_ns = state_dir.stat().st_mtime_ns
        subdirs: list[tuple[str, str, os.stat_result | None]] = []
        with os.scandir(state_dir) as entries:
            for entry in entries:
                if not entry.is_dir():
                    continue
                spath = entry.path
                # Direct os.stat(spath) (never parent DirEntry.stat()) for NTFS accuracy.
                subdirs.append((entry.name, spath, session_dir_cache._stat_or_none(spath)))
    except OSError:
        return None
    scanned = (True, mtime_ns, tuple(subdirs))
    if cache is not None:
        cache.session_dir_scan = scanned
    return scanned


def collect_bridge_live_observations() -> tuple[
    set[str], dict[str, frozenset[Path]], int | None, frozenset[str],
]:
    """Scan ``<session-state>`` once for live ``bridge.lock`` worktrees, lock paths, and dir snapshot."""
    cache = _SWEEP_LIVENESS.get()
    if cache is not None and cache.bridge_live is not None:
        c_wts, c_locks, c_mtime_ns, c_known_dirs = cache.bridge_live
        return set(c_wts), dict(c_locks), c_mtime_ns, c_known_dirs

    from . import locks, session_dir_cache

    live_wts: set[str] = set()
    found: dict[str, set[Path]] = {}
    mtime_ns: int | None = None
    known_dirs: set[str] = set()
    scan_ok = False
    scanned = _scan_session_state_dirs(cache)
    if scanned is not None:
        exists, mtime_ns, subdirs = scanned
        if not exists:
            result: tuple[set[str], dict[str, frozenset[Path]], int | None, frozenset[str]] = (
                set(), {}, None, frozenset(),
            )
            if cache is not None:
                cache.bridge_live = result
            return set(), {}, None, frozenset()
        use_cached_bridge = locks.read_lock is _DEFAULT_READ_LOCK
        for name, spath, dir_stat in subdirs:
            known_dirs.add(name)
            data = (
                session_dir_cache.read_bridge_lock_cached(spath, locks.read_lock, dir_stat=dir_stat)
                if use_cached_bridge
                else locks.read_lock(Path(spath) / "bridge.lock")
            )
            if data and locks.lock_is_live(data):
                wt = data.get("worktree_id")
                if wt:
                    wt_str = str(wt)
                    live_wts.add(wt_str)
                    found.setdefault(wt_str, set()).add(Path(spath) / "bridge.lock")
        scan_ok = True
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


def _scan_locked_session_ids(cache: _SweepLivenessCache) -> tuple[str, ...] | None:
    """Scan ``<session-state>`` once per sweep for valid lock-bearing session IDs.

    Returns ``None`` if any lock-bearing directory name is not a valid session ID
    or if scanning fails, signalling the caller to fall back to ``reclaim.find_bare_orphans()``.
    """
    if cache.locked_scan_valid:
        return cache.locked_session_ids

    from . import reclaim, session_dir_cache
    from .session_projection import _valid_session_id

    scanned = _scan_session_state_dirs(cache)
    if scanned is None:
        return None
    exists, _mtime_ns, subdirs = scanned
    if not exists:
        cache.locked_session_ids = ()
        cache.locked_scan_valid = True
        return ()
    locked: list[str] = []
    use_cached_pids = reclaim._lock_pids is reclaim._read_lock_pids
    try:
        for name, spath, dir_stat in subdirs:
            if use_cached_pids:
                pids, ok = session_dir_cache.read_lock_pids_cached_checked(
                    spath, reclaim._lock_pids_checked, dir_stat=dir_stat,
                )
                if not ok:
                    return None
            else:
                pids = reclaim._lock_pids(Path(spath))
            if not pids:
                continue
            if not _valid_session_id(name):
                return None
            locked.append(name)
    except OSError:
        return None
    result = tuple(sorted(locked, key=os.path.normcase))
    cache.locked_session_ids = result
    cache.locked_scan_valid = True
    return result


def collect_bare_orphan_observations(
    *,
    records: Iterable[tracking.WorktreeRecord] | None = None,
) -> tuple[set[str], dict[str, frozenset[str]]]:
    """Run bare-orphan discovery per active project, sharing raw lock scans per sweep."""
    from . import config as cfg, process_table_cache, push_timeout, reclaim, reclaim_binding

    project_key = cfg.active_project() or ""
    cache = _SWEEP_LIVENESS.get()
    if cache is not None and project_key in cache.bare_orphans_by_project:
        wts_cached, by_wt_cached = cache.bare_orphans_by_project[project_key]
        return set(wts_cached), dict(by_wt_cached)

    findings: list[dict[str, object]] | None = None
    if (
        cache is not None
        and reclaim.find_bare_orphans is _DEFAULT_FIND_BARE_ORPHANS
        and reclaim.resolve_bound_copilots is reclaim_binding.resolve_bound_copilots
    ):
        locked_sids = _scan_locked_session_ids(cache)
        if locked_sids is not None:
            if not locked_sids:
                findings = []
            else:
                table = process_table_cache.cached(reclaim.build_process_table)
                me = os.getpid()
                try:
                    resolved = reclaim_binding.resolve_bound_copilots(
                        session_ids=locked_sids, table=table, records=records,
                    )
                except push_timeout.ObservationUnavailable:
                    findings = None
                else:
                    findings = []
                    for item in resolved:
                        if item.get("homing") != "bare":
                            continue
                        subtree = {item["pid"]} | reclaim.descendants_of(item["pid"], table)
                        if me in subtree:
                            continue
                        findings.append(item)

    raw_items = findings if findings is not None else reclaim.find_bare_orphans()
    wts: set[str] = set()
    by_wt: dict[str, set[str]] = {}
    for item in raw_items:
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
        cache.bare_orphans_by_project[project_key] = (set(wts), dict(frozen_by_wt))
    return wts, frozen_by_wt


from . import locks as _locks_mod, reclaim as _reclaim_mod

_DEFAULT_FIND_BARE_ORPHANS = _reclaim_mod.find_bare_orphans
_DEFAULT_READ_LOCK = _locks_mod.read_lock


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
