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


def default_background_interval(interval: float) -> float:
    """Slow background cadence for Tier-2 potentially-active checkouts."""
    return max(DEFAULT_BACKGROUND_MIN_S, DEFAULT_BACKGROUND_MULTIPLIER * float(interval))


def default_full_backstop_interval(interval: float) -> float:
    """Long safety cadence for full roster reconciliation."""
    return max(DEFAULT_FULL_BACKSTOP_MIN_S, DEFAULT_FULL_BACKSTOP_MULTIPLIER * float(interval))


def _norm_path(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path))).rstrip("/\\")


def _is_agent_process_entry(entry: Mapping[str, Any]) -> bool:
    name = str(entry.get("name") or "").lower()
    cmd = str(entry.get("cmd") or "").lower()
    if "copilot" in name or "session-host" in cmd:
        return True
    if not cmd:
        return False
    # Ignore unrelated wrappers that merely mention copilot in an unrelated argument
    # unless the executable itself is copilot or session-host.
    first = cmd.split(None, 1)[0].strip("\"'")
    base = os.path.basename(first)
    return "copilot" in base or "session-host" in base


def _extract_proc_hints(pid: int, entry: Mapping[str, Any], *, posix: bool) -> tuple[list[str], list[str]]:
    """Return ``(candidate_cwds, candidate_session_ids)`` for one live agent process."""
    cwds: list[str] = []
    sids: list[str] = []
    if posix:
        try:
            proc_cwd = os.readlink(f"/proc/{pid}/cwd")
            if proc_cwd:
                cwds.append(proc_cwd)
        except OSError:
            pass
    cmd = str(entry.get("cmd") or "")
    if cmd:
        for match in _SESSION_FLAG_RE.finditer(cmd):
            sid = match.group(1)
            if sid:
                sids.append(sid)
        for match in _CWD_FLAG_RE.finditer(cmd):
            raw_cwd = match.group(1) or match.group(2) or match.group(3)
            if raw_cwd:
                cwds.append(raw_cwd)
    return cwds, sids


def discover_live_process_worktree_ids(
    records_by_id: Mapping[str, tracking.WorktreeRecord],
) -> set[str]:
    """Identify worktrees currently hosting a live Copilot or session-host process.

    Runs in O(live agent processes) using the cached process table and
    ``/proc/<pid>/cwd`` (on POSIX) plus command-line flags, avoiding full
    ``<session-state>`` directory scans on tight active ticks.
    """
    if not records_by_id:
        return set()
    from . import process_table_cache, reclaim

    try:
        table = process_table_cache.cached(reclaim.build_process_table)
    except Exception:
        return set()
    if not table:
        return set()

    posix = platform.system() != "Windows"
    cwds: list[str] = []
    sids: set[str] = set()
    for pid, entry in table.items():
        if not isinstance(entry, Mapping) or not _is_agent_process_entry(entry):
            continue
        p_cwds, p_sids = _extract_proc_hints(pid, entry, posix=posix)
        cwds.extend(p_cwds)
        sids.update(p_sids)
    if not cwds and not sids:
        return set()

    matched: set[str] = set()
    cwd_prefixes: list[tuple[str, str]] = []
    sid_to_wids: dict[str, set[str]] = {}
    for wid, rec in records_by_id.items():
        if rec.worktree_path:
            cwd_prefixes.append((_norm_path(rec.worktree_path), wid))
        if sids:
            head = getattr(rec, "resolved_head_session", None)
            if isinstance(head, str) and head:
                sid_to_wids.setdefault(head, set()).add(wid)
            for sess in getattr(rec, "sessions", None) or ():
                sid = getattr(sess, "session_id", None)
                if isinstance(sid, str) and sid:
                    sid_to_wids.setdefault(sid, set()).add(wid)
    if cwds and cwd_prefixes:
        cwd_prefixes.sort(key=lambda item: len(item[0]), reverse=True)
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
    return matched


def _close_in_project_claims(
    project: str,
    seeds: set[str],
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    snapshot: ProjectPublishSnapshot,
) -> set[str]:
    """Transitively add every in-project worktree claimed by ``seeds``."""
    from . import worktrees_incremental

    closed = set(seeds) & records_by_id.keys()
    queue = list(closed)
    while queue:
        wid = queue.pop()
        rec = records_by_id.get(wid)
        targets = (
            worktrees_incremental._in_project_claim_targets(project, rec)
            if rec is not None else frozenset()
        )
        prev_targets = snapshot.in_project_claim_targets.get(wid, frozenset())
        for target_wid in targets | prev_targets:
            if target_wid in records_by_id and target_wid not in closed:
                closed.add(target_wid)
                queue.append(target_wid)
    return closed


def active_tier_seed_ids(
    project: str,
    snapshot: ProjectPublishSnapshot,
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    *,
    mux_map: Mapping[str, sessions.MuxInfo],
    unobserved_mux_ids: set[str],
    external_claimed_ids: Iterable[str] = (),
    include_process_scan: bool = True,
) -> set[str]:
    """Return Tier-1 (actually-active + transitive claims-graph blast radius) IDs."""
    seeds: set[str] = set()
    # Keep previously active worktrees in the tight sweep so exits/settlements publish promptly.
    seeds.update(snapshot.active_worktree_ids)
    seeds.update(snapshot.bridge_live_wts)
    seeds.update(snapshot.bare_orphan_wts)
    seeds.update(unobserved_mux_ids)
    seeds.update(external_claimed_ids)
    for wid, rec in records_by_id.items():
        mux = mux_map.get(wid)
        if mux is not None and mux.exists:
            seeds.add(wid)
            continue
        if getattr(rec, "pending_handoffs", None):
            seeds.add(wid)
    if include_process_scan:
        seeds.update(discover_live_process_worktree_ids(records_by_id))
    return _close_in_project_claims(project, seeds, records_by_id, snapshot)


def _is_potentially_active_record(
    rec: tracking.WorktreeRecord,
    snapshot: ProjectPublishSnapshot,
    *,
    now_dt: Any,
    window_s: float = POTENTIALLY_ACTIVE_WINDOW_S,
) -> bool:
    """True when ``rec`` is an unfinalized, checkout-present worktree warm enough for Tier 2."""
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

    instants = [
        sessions_messages.timestamp(value)
        for value in (
            getattr(rec, "activity_at", None),
            getattr(rec, "status_note_at", None),
            rec.last_resumed_at,
            rec.started_at,
        )
    ]
    latest = max((instant for instant in instants if instant is not None), default=None)
    if latest is None:
        return True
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


def claiming_parent_paths_for_target(
    incremental: IncrementalPublicationState,
    target_project: str | None,
    target_path: str | None,
) -> dict[str, tuple[str, ...]]:
    """Map each published parent project to the exact claiming worktree paths for ``target_path``.

    Only parent projects that currently hold a snapshot in ``incremental`` are
    included in the returned dict (with an empty tuple when no worktree in that
    parent claims the target). Callers fall back to untargeted project
    invalidation for any dependent project absent from the returned dict.
    """
    if not target_project or not target_path:
        return {}
    from . import worktrees_producer

    with incremental._lock:
        snapshots = dict(incremental._snapshots)
    target_snap = snapshots.get(target_project)
    if target_snap is None:
        return {}

    norm_target = _norm_path(target_path)
    target_wid: str | None = None
    best_len = -1
    sep = os.sep
    for wid, head in target_snap.record_heads.items():
        ws = head.get("workspace")
        if isinstance(ws, str) and ws:
            ws_norm = _norm_path(ws)
            if (norm_target == ws_norm or norm_target.startswith(ws_norm + sep)) and len(ws_norm) > best_len:
                best_len = len(ws_norm)
                target_wid = wid
    if target_wid is None:
        for wid, rec in target_snap.records.items():
            yp = rec.yaml_path
            if yp is not None and _norm_path(yp) == norm_target:
                target_wid = wid
                break
    if target_wid is None:
        return {}

    needle = (target_project, target_wid)
    parents: dict[str, tuple[str, ...]] = {}
    for proj, snap in snapshots.items():
        if proj == target_project:
            continue
        found: list[str] = []
        seen: set[str] = set()
        for wid, claims in snap.active_claims_by_id.items():
            if needle in claims:
                ws = (snap.record_heads.get(wid) or {}).get("workspace")
                if isinstance(ws, str) and ws and ws not in seen:
                    seen.add(ws)
                    found.append(ws)
        for wid, rec in snap.records.items():
            local_machine = getattr(rec, "execution_machine", "") or ""
            for claim in getattr(rec, "resources", ()) or ():
                if worktrees_producer._safe_local_claim_target(claim, proj, local_machine) == needle:
                    ws = (snap.record_heads.get(wid) or {}).get("workspace")
                    if isinstance(ws, str) and ws and ws not in seen:
                        seen.add(ws)
                        found.append(ws)
                    break
        parents[proj] = tuple(found)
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
    matched, all_matched = root_index.match(paths, fallback_cwd=fallback_cwd)
    for wt_path in matched:
        runtime.note_changed(wt_path)
    if all_matched:
        return
    if not paths or runtime._project_resolver is None:
        runtime.invalidate_publication()
        return

    projects: set[str] = set()
    unresolved_any = False
    for path in paths:
        resolved = runtime._resolve_project(path)
        if resolved is None:
            unresolved_any = True
        else:
            projects.add(resolved)
    if unresolved_any:
        matched_cwd = root_index.match((fallback_cwd,))[0] if fallback_cwd else ()
        if matched_cwd:
            seen = set(matched)
            for wt_path in matched_cwd:
                if wt_path not in seen:
                    runtime.note_changed(wt_path)
        elif not projects and not matched:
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
