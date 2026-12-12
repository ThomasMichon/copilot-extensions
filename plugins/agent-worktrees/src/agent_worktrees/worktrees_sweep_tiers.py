"""Tiered active-worktree sweep selection and claims-graph blast-radius helpers.

Separates resident roster sweeps into three demand tiers so tight periodic ticks
and event-driven wakes only observe worktrees whose live state can actually
change:

* **Tier 1 (active + blast radius)** -- worktrees with a live multiplexer
  session, live Copilot/session-host process, live bridge/ACP lock, live bare
  orphan, pending handoff, or active cross-project claim, closed over forward
  unsettled ``worktree`` claims.
* **Tier 2 (potentially active / background)** -- unfinalized checkouts that
  still exist on disk without an observed live agent, swept on a slow
  background cadence (or immediately on tracking/hook events or explicit
  ``--refresh``).
* **Tier 3 (passive)** -- ``archived``, ``finalized``, and absent-checkout
  worktrees, updated only when their tracking record changes, on explicit point
  refresh, or during full baseline/safety reconciliation.
"""

from __future__ import annotations

import os
import platform
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import sessions, tracking
    from .worktrees_incremental import IncrementalPublicationState, ProjectPublishSnapshot
    from .worktrees_runtime import WorktreesRuntime

SWEEP_FULL = "full"
SWEEP_BACKGROUND = "background"
SWEEP_ACTIVE = "active"
SWEEP_TARGETED = "targeted"

DEFAULT_BACKGROUND_MIN_S = 300.0
DEFAULT_BACKGROUND_MULTIPLIER = 10.0
DEFAULT_FULL_BACKSTOP_MIN_S = 1800.0
DEFAULT_FULL_BACKSTOP_MULTIPLIER = 60.0

_PASSIVE_STATUSES = frozenset({"finalized", "archived"})
#: Unbound unfinalized checkouts idle longer than this cool into Tier 3 (passive).
POTENTIALLY_ACTIVE_WINDOW_S = 86400.0
_SESSION_FLAG_RE = re.compile(r"(?:--resume|--session-id)(?:=|\s+)([A-Za-z0-9._-]+)")
_CWD_FLAG_RE = re.compile(r"""(?:(?:^|\s)(?:-C|--cwd)(?:=|\s+))(?:"([^"]+)"|'([^']+)'|(\S+))""")
_WRAPPER_NAMES = frozenset({"python", "python3", "python.exe", "pythonw.exe", "node", "node.exe"})


def default_background_interval(interval: float) -> float:
    """Slow background cadence for Tier-2 potentially-active checkouts."""
    return max(DEFAULT_BACKGROUND_MIN_S, DEFAULT_BACKGROUND_MULTIPLIER * float(interval))


def default_full_backstop_interval(interval: float) -> float:
    """Long safety cadence for full roster reconciliation."""
    return max(DEFAULT_FULL_BACKSTOP_MIN_S, DEFAULT_FULL_BACKSTOP_MULTIPLIER * float(interval))


def _norm_path(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path))).rstrip("/\\")


def _is_direct_agent_name(name: str) -> bool:
    low = name.lower()
    return "copilot" in low or "session-host" in low


def _is_candidate_process_name(name: str) -> bool:
    low = name.lower()
    if _is_direct_agent_name(low):
        return True
    if low in _WRAPPER_NAMES:
        return True
    return low.startswith("python3.")


def _parse_argv_hints(tokens: Iterable[str]) -> tuple[list[str], list[str]]:
    """Extract ``(cwds, session_ids)`` from parsed argv tokens."""
    cwds: list[str] = []
    sids: list[str] = []
    argv = list(tokens)
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok in ("-C", "--cwd") and idx + 1 < len(argv):
            if argv[idx + 1]:
                cwds.append(argv[idx + 1])
            idx += 2
            continue
        if tok.startswith("--cwd="):
            val = tok.split("=", 1)[1]
            if val:
                cwds.append(val)
        elif tok in ("--resume", "--session-id") and idx + 1 < len(argv):
            if argv[idx + 1]:
                sids.append(argv[idx + 1])
            idx += 2
            continue
        elif tok.startswith(("--resume=", "--session-id=")):
            val = tok.split("=", 1)[1]
            if val:
                sids.append(val)
        idx += 1
    return cwds, sids


def _parse_cmdline_str_hints(cmd: str) -> tuple[list[str], list[str]]:
    cwds: list[str] = []
    sids: list[str] = []
    for match in _SESSION_FLAG_RE.finditer(cmd):
        if match.group(1):
            sids.append(match.group(1))
    for match in _CWD_FLAG_RE.finditer(cmd):
        raw_cwd = match.group(1) or match.group(2) or match.group(3)
        if raw_cwd:
            cwds.append(raw_cwd)
    return cwds, sids


def _inspect_linux_proc(pid: int, name: str) -> tuple[bool, list[str], list[str]]:
    """Read ``/proc/<pid>/cmdline`` and ``/proc/<pid>/cwd`` for one candidate Linux PID."""
    is_agent = _is_direct_agent_name(name)
    cwds: list[str] = []
    sids: list[str] = []
    try:
        raw_cmd = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        raw_cmd = b""
    if raw_cmd:
        tokens = [part.decode("utf-8", errors="ignore") for part in raw_cmd.split(b"\x00") if part]
        joined_low = " ".join(tokens).lower()
        if not is_agent and ("copilot" in joined_low or "session-host" in joined_low):
            is_agent = True
        if is_agent:
            p_cwds, p_sids = _parse_argv_hints(tokens)
            cwds.extend(p_cwds)
            sids.extend(p_sids)
    if not is_agent:
        return False, [], []
    try:
        proc_cwd = os.readlink(f"/proc/{pid}/cwd")
        if proc_cwd:
            cwds.append(proc_cwd)
    except OSError:
        pass
    return True, cwds, sids


def _inspect_windows_proc(pid: int, name: str, k32: Any) -> tuple[bool, list[str], list[str]]:
    """Read native Windows process command line and CWD without spawning a shell."""
    from . import procs, windows_process_census

    is_agent = _is_direct_agent_name(name)
    cwds: list[str] = []
    sids: list[str] = []
    cmdline = windows_process_census.command_line(pid)
    if cmdline:
        low = cmdline.lower()
        if not is_agent and ("copilot" in low or "session-host" in low):
            is_agent = True
        if is_agent:
            p_cwds, p_sids = _parse_cmdline_str_hints(cmdline)
            cwds.extend(p_cwds)
            sids.extend(p_sids)
    if not is_agent:
        return False, [], []
    try:
        proc_cwd, _proc_name = procs._win_read_cwd(k32, pid)
        if isinstance(proc_cwd, str) and proc_cwd:
            cwds.append(proc_cwd)
    except Exception:
        pass
    return True, cwds, sids


def _discover_lock_backed_worktree_ids(
    live_pids: set[int] | None,
    sid_to_wids: Mapping[str, set[str]],
    cwd_prefixes: list[tuple[str, str]],
    *,
    snapshot: ProjectPublishSnapshot | None = None,
) -> set[str]:
    """Cross-platform lock check on registered sessions and newly created session dirs.

    When ``live_pids`` is provided (Linux/Windows process table), checks only
    ``inuse.<pid>.lock`` for those live PIDs. When ``live_pids`` is ``None``
    (e.g. macOS where ``build_process_table()`` has no ``/proc``), reads lock
    PIDs via ``session_dir_cache`` and validates live Copilot PIDs directly.
    """
    if live_pids is not None and not live_pids:
        return set()
    from . import reclaim, session_dir_cache, sessions

    state_dir = sessions._session_state_dir()
    if not state_dir.exists():
        return set()

    def _dir_has_live_lock(sdir: Path) -> bool:
        if live_pids is not None:
            return any((sdir / f"inuse.{pid}.lock").exists() for pid in live_pids)
        if not sdir.is_dir():
            return False
        raw_pids = (
            session_dir_cache.read_lock_pids_cached(sdir, reclaim._lock_pids_checked)
            if reclaim._lock_pids is reclaim._read_lock_pids
            else reclaim._lock_pids(sdir)
        )
        return any(
            sessions._is_process_alive(pid) and sessions._is_copilot_process(pid)
            for pid in raw_pids
        )

    matched: set[str] = set()
    for sid, wids in sid_to_wids.items():
        if "/" in sid or "\\" in sid or ".." in sid:
            continue
        if _dir_has_live_lock(state_dir / sid):
            matched.update(wids)
    # If <session-state> mtime changed since snapshot, inspect ONLY newly created session dirs.
    if snapshot is not None and snapshot.session_state_dir_mtime_ns is not None and cwd_prefixes:
        try:
            current_mtime = state_dir.stat().st_mtime_ns
        except OSError:
            current_mtime = None
        if current_mtime is not None and current_mtime != snapshot.session_state_dir_mtime_ns:
            sep = os.sep
            try:
                with os.scandir(state_dir) as entries:
                    new_dirs = [
                        e.name for e in entries
                        if e.is_dir() and e.name not in snapshot.known_bridge_dirs
                    ]
            except OSError:
                new_dirs = []
            for dirname in new_dirs:
                sdir = state_dir / dirname
                if not _dir_has_live_lock(sdir):
                    continue
                cwd = reclaim._session_cwd(sdir)
                if not cwd:
                    continue
                norm = _norm_path(cwd)
                for prefix, wid in cwd_prefixes:
                    if norm == prefix or norm.startswith(prefix + sep):
                        matched.add(wid)
                        break
    return matched


def discover_live_process_worktree_ids(
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    *,
    snapshot: ProjectPublishSnapshot | None = None,
) -> set[str]:
    """Identify worktrees currently hosting a live Copilot or session-host process.

    Runs in O(live agent processes) using the real ``reclaim.build_process_table``
    schema (``{pid: {ppid, name, start_time}}``) paired with native OS process
    inspection (``/proc`` on Linux, Win32 PEB helpers on Windows) and
    cross-platform ``inuse.<pid>.lock`` matching (including macOS when the
    process table is empty), avoiding full ``<session-state>`` sweeps.
    """
    if not records_by_id:
        return set()
    from . import process_table_cache, reclaim

    try:
        table = process_table_cache.cached(reclaim.build_process_table)
    except Exception:
        table = {}

    sys_name = platform.system()
    has_procfs = sys_name == "Linux" and Path("/proc/self/cmdline").exists()
    win_k32: Any = None
    if sys_name == "Windows" and table:
        try:
            from . import procs

            win_k32 = getattr(procs, "_win_kernel32")()
        except Exception:
            win_k32 = None

    cwds: list[str] = []
    sids: set[str] = set()
    unmatched_agent_pids: set[int] = set()
    for pid, entry in (table or {}).items():
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "")
        if not _is_candidate_process_name(name):
            continue
        if has_procfs:
            is_agent, p_cwds, p_sids = _inspect_linux_proc(pid, name)
        elif sys_name == "Windows" and win_k32 is not None:
            is_agent, p_cwds, p_sids = _inspect_windows_proc(pid, name, win_k32)
        else:
            is_agent = _is_direct_agent_name(name)
            p_cwds, p_sids = [], []
        if is_agent:
            if not p_cwds and not p_sids:
                unmatched_agent_pids.add(pid)
            cwds.extend(p_cwds)
            sids.update(p_sids)
    # On platforms without a populated process table (e.g. macOS without /proc),
    # fall back to table-free lock-PID liveness checks on registered + new dirs.
    use_tableless_locks = not table and sys_name != "Windows" and not has_procfs
    if not cwds and not sids and not unmatched_agent_pids and not use_tableless_locks:
        return set()

    matched: set[str] = set()
    cwd_prefixes: list[tuple[str, str]] = []
    sid_to_wids: dict[str, set[str]] = {}
    for wid, rec in records_by_id.items():
        if rec.worktree_path:
            cwd_prefixes.append((_norm_path(rec.worktree_path), wid))
        head = getattr(rec, "resolved_head_session", None)
        if isinstance(head, str) and head:
            sid_to_wids.setdefault(head, set()).add(wid)
        for sess in getattr(rec, "sessions", None) or ():
            sid = getattr(sess, "session_id", None)
            if isinstance(sid, str) and sid:
                sid_to_wids.setdefault(sid, set()).add(wid)
    cwd_prefixes.sort(key=lambda item: len(item[0]), reverse=True)
    if cwds and cwd_prefixes:
        sep = os.sep
        for raw_cwd in cwds:
            norm = _norm_path(raw_cwd)
            if not norm:
                continue
            for prefix, wid in cwd_prefixes:
                if norm == prefix or norm.startswith(prefix + sep):
                    matched.add(wid)
                    break
    for sid in sids:
        for wid in sid_to_wids.get(sid, ()):
            matched.add(wid)
    if use_tableless_locks:
        matched.update(_discover_lock_backed_worktree_ids(
            None, sid_to_wids, cwd_prefixes, snapshot=snapshot,
        ))
    elif unmatched_agent_pids:
        matched.update(_discover_lock_backed_worktree_ids(
            unmatched_agent_pids, sid_to_wids, cwd_prefixes, snapshot=snapshot,
        ))
    return matched


def _close_in_project_claims(
    project: str,
    seeds: set[str],
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    snapshot: ProjectPublishSnapshot,
    *,
    extra_walk_roots: Iterable[str] = (),
) -> set[str]:
    """Transitively add active in-project worktrees claimed by ``seeds``.

    Walks unsettled claims *through* passive (``archived`` / ``finalized``)
    intermediates so active grandchildren are never missed, while excluding
    passive claim targets themselves unless they were direct live seeds.
    """
    from . import worktrees_incremental

    direct = set(seeds) & records_by_id.keys()
    walk_roots = direct | (set(extra_walk_roots) & records_by_id.keys())
    visited = set(walk_roots)
    queue = list(walk_roots)
    while queue:
        wid = queue.pop()
        rec = records_by_id.get(wid)
        targets = (
            worktrees_incremental._in_project_claim_targets(project, rec)
            if rec is not None else frozenset()
        )
        prev_targets = snapshot.in_project_claim_targets.get(wid, frozenset())
        for target_wid in targets | prev_targets:
            if target_wid in records_by_id and target_wid not in visited:
                visited.add(target_wid)
                queue.append(target_wid)
    return direct | {
        wid for wid in visited if records_by_id[wid].status not in _PASSIVE_STATUSES
    }


def active_tier_seed_ids(
    project: str,
    snapshot: ProjectPublishSnapshot,
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    *,
    mux_map: Mapping[str, sessions.MuxInfo],
    unobserved_mux_ids: set[str],
    external_claimed_ids: Iterable[str] = (),
    include_process_scan: bool = True,
    now_dt: Any = None,
) -> set[str]:
    """Return Tier-1 (actually-active, recently-active <15m, + transitive claims blast radius) IDs."""
    from datetime import datetime, timezone
    from . import display_observation_memo

    current_dt = now_dt or datetime.now(timezone.utc)
    recent_window = display_observation_memo.RECENT_SECONDS
    seeds: set[str] = set()
    # Keep previously active worktrees in the tight sweep so exits/settlements publish promptly.
    seeds.update(snapshot.active_worktree_ids)
    seeds.update(snapshot.bridge_live_wts)
    seeds.update(snapshot.bare_orphan_wts)
    seeds.update(unobserved_mux_ids)
    for wid, rec in records_by_id.items():
        mux = mux_map.get(wid)
        if mux is not None and mux.exists:
            seeds.add(wid)
            continue
        if rec.status not in _PASSIVE_STATUSES and getattr(rec, "pending_handoffs", None):
            seeds.add(wid)
            continue
        # Preserve the documented <=60s dirtiness bound for recently active (<15m) checkouts.
        if _is_potentially_active_record(rec, snapshot, now_dt=current_dt, window_s=recent_window, treat_missing_ts_as_active=False):
            seeds.add(wid)
    if include_process_scan:
        seeds.update(discover_live_process_worktree_ids(records_by_id, snapshot=snapshot))
    return _close_in_project_claims(
        project, seeds, records_by_id, snapshot, extra_walk_roots=external_claimed_ids,
    )


def _is_potentially_active_record(
    rec: tracking.WorktreeRecord,
    snapshot: ProjectPublishSnapshot,
    *,
    now_dt: Any,
    window_s: float = POTENTIALLY_ACTIVE_WINDOW_S,
    treat_missing_ts_as_active: bool = True,
) -> bool:
    """True when ``rec`` is an unfinalized, checkout-present worktree within ``window_s``."""
    if rec.status in _PASSIVE_STATUSES or not rec.worktree_path:
        return False
    sel = snapshot.selection_rows.get(rec.worktree_id)
    if sel is not None and sel.get("checkout_present") is False:
        return False
    if sel is None or sel.get("checkout_present") is not True:
        wt = Path(rec.worktree_path)
        if not (wt.exists() and (wt / ".git").exists()):
            return False
    from . import sessions_messages

    snap_row = snapshot.rows.get(rec.worktree_id)
    msg_act = snap_row.get("message_activity") if isinstance(snap_row, Mapping) else None
    last_msg = msg_act.get("last_message_at") if isinstance(msg_act, Mapping) else None
    instants = [
        sessions_messages.timestamp(value)
        for value in (
            snapshot.last_activity_by_id.get(rec.worktree_id),
            last_msg,
            snap_row.get("live_intent_at") if isinstance(snap_row, Mapping) else None,
            snap_row.get("live_rest_at") if isinstance(snap_row, Mapping) else None,
            getattr(rec, "activity_at", None),
            getattr(rec, "status_note_at", None),
            rec.last_resumed_at,
            rec.started_at,
        )
    ]
    latest = max((instant for instant in instants if instant is not None), default=None)
    if latest is None:
        return treat_missing_ts_as_active
    return bool((now_dt - latest).total_seconds() < window_s)


def background_tier_seed_ids(
    project: str,
    snapshot: ProjectPublishSnapshot,
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    *,
    mux_map: Mapping[str, sessions.MuxInfo],
    unobserved_mux_ids: set[str],
    external_claimed_ids: Iterable[str] = (),
    include_process_scan: bool = True,
    now_dt: Any = None,
) -> set[str]:
    """Return Tier-1 plus Tier-2 (warm unfinalized present checkouts).

    Tier-3 passive records (``archived``, ``finalized``, absent checkouts, and
    long-dormant unbound worktrees idle >= 24h) stay passive unless their
    tracking record changes, a live agent appears, or a point refresh runs.
    """
    from datetime import datetime, timezone

    current_dt = now_dt or datetime.now(timezone.utc)
    seeds = active_tier_seed_ids(
        project, snapshot, records_by_id,
        mux_map=mux_map, unobserved_mux_ids=unobserved_mux_ids,
        external_claimed_ids=external_claimed_ids,
        include_process_scan=include_process_scan,
    )
    for wid, rec in records_by_id.items():
        if wid in seeds:
            continue
        if _is_potentially_active_record(rec, snapshot, now_dt=current_dt):
            seeds.add(wid)
    return _close_in_project_claims(project, seeds, records_by_id, snapshot)


def sweep_extra_seeds(
    sweep_mode: str | None,
    project: str,
    snapshot: ProjectPublishSnapshot,
    records: Iterable[tracking.WorktreeRecord],
    *,
    mux_map: Mapping[str, sessions.MuxInfo],
    unobserved_mux_ids: set[str],
    external_claimed_ids: Iterable[str] = (),
) -> set[str]:
    """Dispatch Tier-1 or Tier-2 seed discovery for ``sweep_mode``."""
    if sweep_mode not in (SWEEP_ACTIVE, SWEEP_BACKGROUND):
        return set()
    by_id = {rec.worktree_id: rec for rec in records}
    seed_fn = background_tier_seed_ids if sweep_mode == SWEEP_BACKGROUND else active_tier_seed_ids
    return seed_fn(
        project, snapshot, by_id,
        mux_map=mux_map, unobserved_mux_ids=unobserved_mux_ids,
        external_claimed_ids=external_claimed_ids,
    )


def expand_blast_radius_paths(
    incremental: IncrementalPublicationState,
    matched_paths: Iterable[str],
) -> tuple[str, ...]:
    """Expand worktree paths over transitive unsettled ``worktree`` claims across snapshots."""
    seed_paths = [p for p in matched_paths if p]
    if not seed_paths:
        return ()
    from . import worktrees_producer

    result: list[str] = list(dict.fromkeys(seed_paths))
    seen_paths: set[str] = set(result)
    with incremental._lock:
        snapshots = dict(incremental._snapshots)
    if not snapshots:
        return tuple(result)

    path_to_node: dict[str, tuple[str, str]] = {}
    for proj, snap in snapshots.items():
        for wid, head in snap.record_heads.items():
            ws = head.get("workspace")
            if isinstance(ws, str) and ws:
                path_to_node[_norm_path(ws)] = (proj, wid)

    queue: list[tuple[str, str]] = []
    visited: set[tuple[str, str]] = set()
    for raw in result:
        node = path_to_node.get(_norm_path(raw))
        if node is not None and node not in visited:
            visited.add(node)
            queue.append(node)

    while queue:
        cur_proj, cur_wid = queue.pop()
        cur_snap = snapshots.get(cur_proj)
        if cur_snap is None:
            continue
        targets: set[tuple[str, str]] = set(cur_snap.active_claims_by_id.get(cur_wid, ()))
        for in_proj_wid in cur_snap.in_project_claim_targets.get(cur_wid, ()):
            targets.add((cur_proj, in_proj_wid))
        rec = cur_snap.records.get(cur_wid)
        if rec is not None:
            local_machine = getattr(rec, "execution_machine", "") or ""
            for claim in getattr(rec, "resources", ()) or ():
                target = worktrees_producer._safe_local_claim_target(claim, cur_proj, local_machine)
                if target is not None:
                    targets.add(target)
        for nxt in targets:
            if nxt in visited:
                continue
            visited.add(nxt)
            nxt_snap = snapshots.get(nxt[0])
            if nxt_snap is None:
                continue
            nxt_head = nxt_snap.record_heads.get(nxt[1])
            ws = nxt_head.get("workspace") if isinstance(nxt_head, dict) else None
            if isinstance(ws, str) and ws and ws not in seen_paths:
                seen_paths.add(ws)
                result.append(ws)
            queue.append(nxt)
    return tuple(result)


def collect_transitive_active_claimed_targets(
    project: str,
    record: tracking.WorktreeRecord,
    *,
    loaded_records: dict[tuple[str, str, str], tracking.WorktreeRecord] | None = None,
) -> frozenset[tuple[str, str]]:
    """Return every same-machine descendant ``(project, worktree_id)`` transitively claimed by ``record``."""
    from . import config as cfg, tracking as tracking_mod, worktrees_producer

    local_machine = getattr(record, "execution_machine", "") or ""
    if not local_machine:
        return frozenset()
    claimed: set[tuple[str, str]] = set()
    queue: list[tuple[str, str]] = []
    visited: set[tuple[str, str]] = {(project, record.worktree_id)}
    for claim in getattr(record, "resources", ()) or ():
        target = worktrees_producer._safe_local_claim_target(claim, project, local_machine)
        if target is not None:
            claimed.add(target)
            if target not in visited:
                visited.add(target)
                queue.append(target)
    while queue:
        cur_proj, cur_wid = queue.pop()
        key = (local_machine, cur_proj, cur_wid)
        child = loaded_records.get(key) if loaded_records is not None else None
        if child is None:
            try:
                candidate = cfg.tracking_dir(cur_proj) / f"{cur_wid}.yaml"
                if not candidate.is_file():
                    continue
                child = tracking_mod.load_record(candidate, copy_result=False)
            except Exception:
                continue
            if loaded_records is not None:
                loaded_records[key] = child
        for claim in getattr(child, "resources", ()) or ():
            target = worktrees_producer._safe_local_claim_target(claim, cur_proj, local_machine)
            if target is not None:
                claimed.add(target)
                if target not in visited:
                    visited.add(target)
                    queue.append(target)
    return frozenset(claimed)


def cross_project_claim_edges(
    project: str,
    records: Iterable[tracking.WorktreeRecord],
    *,
    loaded_records: dict[tuple[str, str, str], tracking.WorktreeRecord] | None = None,
) -> frozenset[tuple[str, str, str]]:
    """Return every transitive cross-project claim edge ``(owner_wid, target_proj, target_wid)``."""
    edges: set[tuple[str, str, str]] = set()
    for rec in records:
        for tproj, twid in collect_transitive_active_claimed_targets(
            project, rec, loaded_records=loaded_records,
        ):
            if tproj != project:
                edges.add((rec.worktree_id, tproj, twid))
    return frozenset(edges)


_ReverseClaimCache = tuple[
    tuple[tuple[str, Any], ...],
    dict[tuple[str, str], set[tuple[str, str]]],
    dict[str, frozenset[str]],
    dict[str, tuple[dict[str, str], tuple[tuple[str, str], ...], dict[str, str]]],
]


def _build_reverse_claim_index(
    snapshots: Mapping[str, ProjectPublishSnapshot],
) -> tuple[
    dict[tuple[str, str], set[tuple[str, str]]],
    dict[str, frozenset[str]],
    dict[str, tuple[dict[str, str], tuple[tuple[str, str], ...], dict[str, str]]],
]:
    """Build transitive reverse claim adjacency and per-project path indexes from ``snapshots``."""
    from . import worktrees_producer

    reverse_edges: dict[tuple[str, str], set[tuple[str, str]]] = {}
    deps_by_proj: dict[str, frozenset[str]] = {}
    target_indexes: dict[str, tuple[dict[str, str], tuple[tuple[str, str], ...], dict[str, str]]] = {}
    for proj, snap in snapshots.items():
        deps_by_proj[proj] = frozenset(
            dep for deps in snap.claim_deps_by_id.values() for dep in deps
        )
        exact_ws: dict[str, str] = {}
        ws_list: list[tuple[str, str]] = []
        for wid, head in snap.record_heads.items():
            ws = head.get("workspace")
            if isinstance(ws, str) and ws:
                ws_norm = _norm_path(ws)
                if ws_norm and ws_norm not in exact_ws:
                    exact_ws[ws_norm] = wid
                    ws_list.append((ws_norm, wid))
        ws_list.sort(key=lambda item: len(item[0]), reverse=True)
        yaml_to_wid: dict[str, str] = {}
        for wid, claims in snap.active_claims_by_id.items():
            for tgt in claims:
                reverse_edges.setdefault(tgt, set()).add((proj, wid))
        for wid, in_targets in snap.in_project_claim_targets.items():
            for tgt_wid in in_targets:
                reverse_edges.setdefault((proj, tgt_wid), set()).add((proj, wid))
        for wid, rec in snap.records.items():
            yp = rec.yaml_path
            if yp is not None:
                yaml_to_wid[_norm_path(yp)] = wid
            local_machine = getattr(rec, "execution_machine", "") or ""
            for claim in getattr(rec, "resources", ()) or ():
                rec_tgt = worktrees_producer._safe_local_claim_target(claim, proj, local_machine)
                if rec_tgt is not None:
                    reverse_edges.setdefault(rec_tgt, set()).add((proj, wid))
        target_indexes[proj] = (exact_ws, tuple(ws_list), yaml_to_wid)
    return reverse_edges, deps_by_proj, target_indexes


def _cached_reverse_claim_index(
    incremental: IncrementalPublicationState,
) -> tuple[
    dict[str, ProjectPublishSnapshot],
    dict[tuple[str, str], set[tuple[str, str]]],
    dict[str, frozenset[str]],
    dict[str, tuple[dict[str, str], tuple[tuple[str, str], ...], dict[str, str]]],
]:
    """Return cached reverse claim adjacency for ``incremental``, rebuilding only on snapshot change."""
    with incremental._lock:
        snapshots = dict(incremental._snapshots)
        snap_pairs = tuple(sorted(snapshots.items()))
        cached: _ReverseClaimCache | None = getattr(incremental, "_reverse_claim_cache", None)
        if (
            cached is not None
            and len(cached[0]) == len(snap_pairs)
            and all(lp == rp and ls is rs for (lp, ls), (rp, rs) in zip(cached[0], snap_pairs))
        ):
            return snapshots, cached[1], cached[2], cached[3]
    reverse_edges, deps_by_proj, target_indexes = _build_reverse_claim_index(snapshots)
    with incremental._lock:
        cur_pairs = tuple(sorted(incremental._snapshots.items()))
        if len(cur_pairs) == len(snap_pairs) and all(
            lp == rp and ls is rs for (lp, ls), (rp, rs) in zip(cur_pairs, snap_pairs)
        ):
            setattr(incremental, "_reverse_claim_cache", (snap_pairs, reverse_edges, deps_by_proj, target_indexes))
    return snapshots, reverse_edges, deps_by_proj, target_indexes


def claiming_parent_paths_for_target(
    incremental: IncrementalPublicationState,
    target_project: str | None,
    target_path: str | None,
    *,
    target_worktree_id: str | None = None,
) -> dict[str, tuple[str, ...]]:
    """Map each provably-covered published ancestor project to its exact claiming worktree paths.

    Walks reverse claim edges transitively across all snapshots (both cross-project
    and in-project claim edges) so chains such as ``A/a -> B/b -> C/c`` or
    ``A/a -> B/b -> B/b2`` notify every transitive ancestor. Any ancestor project
    whose transitive claim dependencies include an unpublished intermediate
    project, or whose claiming ancestor lacks a recorded workspace path, is
    omitted so callers fall back safely to untargeted project invalidation.
    """
    if not target_project or (not target_path and not target_worktree_id):
        return {}
    from . import config as cfg

    snapshots, reverse_edges, deps_by_proj, target_indexes = _cached_reverse_claim_index(incremental)
    target_snap = snapshots.get(target_project)
    if target_snap is None:
        return {}

    target_wid: str | None = (
        target_worktree_id if isinstance(target_worktree_id, str) and target_worktree_id else None
    )
    if target_wid is None and target_path:
        norm_target = _norm_path(target_path)
        exact_ws, ws_prefixes, yaml_to_wid = target_indexes[target_project]
        target_wid = exact_ws.get(norm_target) or yaml_to_wid.get(norm_target)
        if target_wid is None:
            sep = os.sep
            for ws_norm, wid in ws_prefixes:
                if norm_target.startswith(ws_norm + sep):
                    target_wid = wid
                    break
        if target_wid is None and norm_target.endswith(".yaml"):
            try:
                tracking_norm = _norm_path(cfg.tracking_dir(target_project))
            except Exception:
                tracking_norm = ""
            if tracking_norm and norm_target.startswith(tracking_norm + os.sep):
                stem = Path(target_path).stem
                if stem and "/" not in stem and "\\" not in stem:
                    target_wid = stem
    if target_wid is None:
        # Unknown/relocated/symlink-aliased path: preserve safe untargeted parent invalidation.
        return {}

    ancestors_by_proj: dict[str, set[str]] = {}
    queue: list[tuple[tuple[str, str], bool]] = [((target_project, target_wid), False)]
    visited: set[tuple[tuple[str, str], bool]] = {((target_project, target_wid), False)}
    while queue:
        node, crossed = queue.pop()
        for parent_node in reverse_edges.get(node, ()):
            next_crossed = crossed or (parent_node[0] != target_project)
            state = (parent_node, next_crossed)
            if state in visited:
                continue
            visited.add(state)
            queue.append(state)
            if parent_node[0] != target_project:
                ancestors_by_proj.setdefault(parent_node[0], set()).add(parent_node[1])
            elif next_crossed and parent_node[1] != target_wid:
                # Return-to-project ancestor across another project (A/parent -> B/mid -> A/child).
                ancestors_by_proj.setdefault(target_project, set()).add(parent_node[1])

    parents: dict[str, tuple[str, ...]] = {}
    for proj, snap in snapshots.items():
        all_deps = deps_by_proj[proj]
        if proj == target_project:
            found_same = ancestors_by_proj.get(target_project, set())
            if not found_same:
                continue
        if not all_deps.issubset(snapshots.keys()):
            continue
        found_wids = ancestors_by_proj.get(proj, set())
        found_paths: list[str] = []
        seen: set[str] = set()
        missing_workspace = False
        for wid in sorted(found_wids):
            ws = (snap.record_heads.get(wid) or {}).get("workspace")
            if not isinstance(ws, str) or not ws:
                missing_workspace = True
                break
            if ws not in seen:
                seen.add(ws)
                found_paths.append(ws)
        if missing_workspace:
            continue
        parents[proj] = tuple(found_paths)
    return parents


def invalidate_targets(
    runtime: WorktreesRuntime,
    targets: Iterable[str] | None,
    *,
    fallback_cwd: str | None = None,
) -> None:
    """Scope hook mutations to the affected worktrees and their claims-graph blast radius.

    Avoids bumping the global ``_publication_epoch`` when ``fallback_cwd`` or
    ``targets`` resolve to known worktrees in the live snapshot index, so
    in-flight sweeps of unrelated projects (or unrelated dormant worktrees) are
    never forced into untargeted full-roster resweeps.
    """
    root_index = runtime.incremental.root_index
    if targets is None:
        matched_cwd = root_index.match((fallback_cwd,))[0] if fallback_cwd else ()
        if matched_cwd:
            for wt_path in expand_blast_radius_paths(runtime.incremental, matched_cwd):
                runtime.note_changed(wt_path)
            return
        runtime.invalidate_publication()
        return

    paths = [str(p) for p in targets if p]
    matched_set: set[str] = set()
    matched_order: list[str] = []
    unmatched_paths: list[str] = []
    for path in paths:
        one_matched, one_ok = root_index.match((path,), fallback_cwd=fallback_cwd)
        if one_ok and one_matched:
            for wt_path in one_matched:
                if wt_path not in matched_set:
                    matched_set.add(wt_path)
                    matched_order.append(wt_path)
        else:
            unmatched_paths.append(path)
    for wt_path in matched_order:
        runtime.note_changed(wt_path)
    if paths and not unmatched_paths:
        return
    if not paths or runtime._project_resolver is None:
        runtime.invalidate_publication()
        return

    projects: set[str] = set()
    unresolved_any = False
    for path in unmatched_paths:
        resolved = runtime._resolve_project(path)
        if resolved is None:
            unresolved_any = True
        else:
            projects.add(resolved)
    if unresolved_any:
        matched_cwd = root_index.match((fallback_cwd,))[0] if fallback_cwd else ()
        if matched_cwd:
            for wt_path in matched_cwd:
                if wt_path not in matched_set:
                    matched_set.add(wt_path)
                    runtime.note_changed(wt_path)
        elif not projects and not matched_set:
            if fallback_cwd:
                fb_proj = runtime._resolve_project(fallback_cwd)
                if fb_proj is not None:
                    projects.add(fb_proj)
                else:
                    runtime.invalidate_publication()
                    return
            else:
                runtime.invalidate_publication()
                return
    for project in projects:
        runtime.invalidate_publication(project=project)
