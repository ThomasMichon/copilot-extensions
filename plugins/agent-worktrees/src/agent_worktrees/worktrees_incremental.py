"""Within-project incremental publication state for the resident roster producer.

After an initial full publication of a project, targeted events (``note_changed``
paths or point-refresh requests) only re-scan sessions, re-classify Git checkouts,
and re-materialize rows for the affected worktree(s) and their in-project
dependents, while preserving exact semantic parity with a full publication.
Periodic backstop sweeps and untargeted/global invalidations continue to run
full publications and refresh the snapshot.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from . import config as cfg, git_ops, sessions, tracking

_CHANGED_TARGET_LIMIT = 256
_RECORD_COMPARE_FIELDS: tuple[str, ...] | None = None


def _norm_path(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path))).rstrip("/\\")


def _record_equal(left: tracking.WorktreeRecord, right: tracking.WorktreeRecord) -> bool:
    """Compare two records ignoring transient ``_reporting_context``."""
    global _RECORD_COMPARE_FIELDS
    if left is right:
        return True
    if _RECORD_COMPARE_FIELDS is None:
        _RECORD_COMPARE_FIELDS = tuple(
            f.name for f in fields(type(left)) if f.name != "_reporting_context"
        )
    for name in _RECORD_COMPARE_FIELDS:
        if getattr(left, name) != getattr(right, name):
            return False
    return True


def _repo_key(repo: cfg.RepoConfig) -> tuple[str, str, str]:
    anchor = getattr(repo, "anchor", "")
    return (
        _norm_path(anchor) if anchor else "",
        str(getattr(repo, "default_branch", "") or ""),
        str(getattr(repo, "remote", "") or ""),
    )


def _reporting_key(records: Iterable[tracking.WorktreeRecord]) -> tuple[str, str, str] | None:
    for rec in records:
        ctx = getattr(rec, "_reporting_context", None)
        if ctx is not None:
            return (
                str(getattr(ctx, "machine", "") or ""),
                str(getattr(ctx, "environment", "") or ""),
                str(getattr(ctx, "execution_machine", "") or ""),
            )
        return (
            str(getattr(rec, "machine", "") or ""),
            str(getattr(rec, "platform", "") or ""),
            str(getattr(rec, "execution_machine", "") or ""),
        )
    return None


def _in_project_claim_targets(
    project: str, record: tracking.WorktreeRecord,
) -> frozenset[str]:
    from . import tracking

    local_machine = getattr(record, "execution_machine", "") or ""
    targets: set[str] = set()
    for claim in getattr(record, "resources", ()) or ():
        if getattr(claim, "kind", None) != "worktree" or not getattr(claim, "is_unsettled", False):
            continue
        parsed = tracking.parse_claim_ref(getattr(claim, "ref", ""))
        if parsed is None or not parsed.worktree_id:
            continue
        if parsed.project and parsed.project != project:
            continue
        if parsed.machine and local_machine and parsed.machine != local_machine:
            continue
        targets.add(parsed.worktree_id)
    return frozenset(targets)


def _caller_target_id(project: str, record: tracking.WorktreeRecord) -> str | None:
    raw = getattr(record, "caller_worktree", None)
    if not isinstance(raw, str) or not raw:
        return None
    from .delegate_cli import _caller_lookup_tokens

    _machine, proj_hint, caller_id = _caller_lookup_tokens(
        raw, default_project=getattr(record, "repo", None) or project,
    )
    if not caller_id:
        return None
    if proj_hint and proj_hint != project:
        return None
    return caller_id


def _owner_ref_target_id(project: str, record: tracking.WorktreeRecord) -> str | None:
    raw = getattr(record, "owner_ref", None)
    if not isinstance(raw, str) or not raw:
        return None
    from . import tracking

    parsed = tracking.parse_claim_ref(raw)
    if parsed is None:
        return raw if "/" not in raw and ":" not in raw else None
    if parsed.project and parsed.project != project:
        return None
    return parsed.worktree_id or None


def _record_session_ids(record: tracking.WorktreeRecord | None) -> set[str]:
    if record is None:
        return set()
    sids: set[str] = set()
    head = getattr(record, "resolved_head_session", None)
    if isinstance(head, str) and head:
        sids.add(head)
    for entry in getattr(record, "sessions", None) or ():
        sid = getattr(entry, "session_id", None)
        if isinstance(sid, str) and sid:
            sids.add(sid)
    return sids


def _controller_targets(
    project: str, record: tracking.WorktreeRecord,
) -> tuple[set[str], set[str]]:
    """Return ``(controller_worktree_ids, controller_session_ids)`` referenced by ``record``."""
    from . import tracking

    local_machine = getattr(record, "execution_machine", "") or ""
    wt_ids: set[str] = set()
    sess_ids: set[str] = set()
    for rel in getattr(record, "controllers", ()) or ():
        ref_raw = getattr(rel, "controller_ref", None)
        if isinstance(ref_raw, str) and ref_raw:
            parsed = tracking.parse_claim_ref(ref_raw)
            if parsed is not None:
                if (
                    (not parsed.project or parsed.project == project)
                    and (not parsed.machine or not local_machine or parsed.machine == local_machine)
                    and parsed.worktree_id
                ):
                    wt_ids.add(parsed.worktree_id)
                if parsed.session:
                    sess_ids.add(parsed.session)
        ctrl_sid = getattr(rel, "controller_session_id", None)
        if isinstance(ctrl_sid, str) and ctrl_sid:
            sess_ids.add(ctrl_sid)
    return wt_ids, sess_ids


@dataclass
class ProjectPublishSnapshot:
    """In-memory snapshot of one project's last accepted resident publication."""

    generation: str
    revision: int
    wire_platform: str | None
    repo_key: tuple[str, str, str]
    reporting_key: tuple[str, str, str] | None
    records: dict[str, tracking.WorktreeRecord]
    rows: dict[str, dict[str, Any]]
    selection_rows: dict[str, dict[str, Any]]
    state_map: dict[str, git_ops.WorktreeStateInfo]
    mux_map: dict[str, sessions.MuxInfo]
    mux_observed: bool
    unobserved_mux_ids: frozenset[str]
    bare_orphan_wts: frozenset[str]
    bare_orphan_sessions: dict[str, frozenset[str]]
    bridge_live_wts: frozenset[str]
    bridge_live_locks: dict[str, frozenset[Path]]
    session_state_dir_mtime_ns: int | None
    known_bridge_dirs: frozenset[str]
    active_claims_by_id: dict[str, frozenset[tuple[str, str]]]
    claim_deps_by_id: dict[str, frozenset[str]]
    in_project_claim_targets: dict[str, frozenset[str]]
    claim_parents: dict[str, set[str]]
    delegate_children: dict[str, set[str]]
    pair_siblings: dict[str, set[str]]
    owner_ref_dependents: dict[str, set[str]]
    controller_dependents: dict[str, set[str]]
    controller_session_dependents: dict[str, set[str]]
    active_worktree_ids: frozenset[str]
    content_path_by_id: dict[str, str]
    record_heads: dict[str, dict[str, Any]]
    last_activity_by_id: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class IncrementalPlan:
    dirty_ids: frozenset[str]
    added_ids: frozenset[str]
    removed_ids: frozenset[str]
    records_by_id: dict[str, tracking.WorktreeRecord]


class IncrementalPublicationState:
    """Thread-safe holder for per-project snapshots and bounded changed paths."""

    def __init__(self) -> None:
        from .worktrees_runtime_contract import SnapshotRootIndex

        self._lock = threading.Lock()
        self._snapshots: dict[str, ProjectPublishSnapshot] = {}
        self._targets: dict[str, set[str] | None] = {}
        self._reverse_claim_cache: Any = None
        self.root_index = SnapshotRootIndex()

    def get(self, project: str) -> ProjectPublishSnapshot | None:
        with self._lock:
            return self._snapshots.get(project)

    def unique_worktree_path(self, worktree_id: str) -> str | None:
        with self._lock:
            matches = {str(h["workspace"]) for s in self._snapshots.values() if (h := s.record_heads.get(worktree_id)) and h.get("workspace")}
        return next(iter(matches)) if len(matches) == 1 else None

    def worktree_path_for(self, project: str, worktree_id: str) -> str | None:
        with self._lock:
            snap = self._snapshots.get(project)
            return str(h["workspace"]) if snap and (h := snap.record_heads.get(worktree_id)) and h.get("workspace") else None

    def put(self, project: str, snapshot: ProjectPublishSnapshot, *, full: bool = False) -> None:
        with self._lock: self._snapshots[project] = snapshot; self._reverse_claim_cache = None
        self.root_index.set_project(project, snapshot.record_heads, refresh_canonical=full)

    def discard(self, project: str) -> None:
        with self._lock: self._snapshots.pop(project, None); self._targets.pop(project, None); self._reverse_claim_cache = None
        self.root_index.remove_project(project)

    def clear(self) -> None:
        with self._lock: self._snapshots.clear(); self._targets.clear(); self._reverse_claim_cache = None
        self.root_index.clear()

    def record_targets(self, targeted: Mapping[str, set[str]], full_projects: Iterable[str]) -> None:
        with self._lock:
            for project in full_projects:
                self._targets[project] = None
            for project, paths in targeted.items():
                if not paths or (project in self._targets and self._targets[project] is None):
                    continue
                bucket = self._targets.setdefault(project, set())
                assert bucket is not None
                if len(bucket) + len(paths) > _CHANGED_TARGET_LIMIT:
                    self._targets[project] = None
                else:
                    bucket.update(paths)

    def targets_for(self, project: str) -> tuple[bool, frozenset[str]]:
        """Return ``(has_bounded_targets, paths)``; ``(False, empty)`` if full or absent."""
        with self._lock:
            entry = self._targets.get(project)
            return (True, frozenset(entry)) if entry is not None else (False, frozenset())

    def has_untargeted(self, project: str) -> bool:
        with self._lock:
            return project in self._targets and self._targets[project] is None

    def clear_targets(self, project: str) -> None:
        with self._lock:
            self._targets.pop(project, None)


_ReverseMaps = tuple[
    dict[str, frozenset[str]], dict[str, set[str]], dict[str, set[str]],
    dict[str, set[str]], dict[str, set[str]], dict[str, set[str]], dict[str, set[str]],
]


def _cow_edge(
    mapping: dict[str, set[str]], copied: set[str], key: str, member: str, *, add: bool,
) -> None:
    bucket = mapping.get(key)
    if add:
        if bucket is None:
            mapping[key] = {member}
            copied.add(key)
            return
        if member in bucket:
            return
    elif bucket is None or member not in bucket:
        return
    if key not in copied:
        bucket = set(bucket)
        mapping[key] = bucket
        copied.add(key)
    if add:
        bucket.add(member)
    else:
        bucket.discard(member)
        if not bucket:
            del mapping[key]
            copied.discard(key)


def _apply_reverse_edges(
    project: str,
    wid: str,
    rec: tracking.WorktreeRecord,
    maps: _ReverseMaps,
    copied: tuple[set[str], ...],
    *,
    add: bool,
) -> None:
    in_proj, claims, delegates, pairs, owners, ctrls, ctrl_sids = maps
    targets = _in_project_claim_targets(project, rec) if add else in_proj.pop(wid, frozenset())
    if add and targets:
        in_proj[wid] = targets
    for target_wid in targets:
        _cow_edge(claims, copied[0], target_wid, wid, add=add)
    caller_id = _caller_target_id(project, rec)
    if caller_id:
        _cow_edge(delegates, copied[1], caller_id, wid, add=add)
    pair_id = getattr(rec, "pair_id", None)
    if isinstance(pair_id, str) and pair_id:
        _cow_edge(pairs, copied[2], pair_id, wid, add=add)
    owner_wid = _owner_ref_target_id(project, rec)
    if owner_wid:
        _cow_edge(owners, copied[3], owner_wid, wid, add=add)
    c_wids, c_sids = _controller_targets(project, rec)
    for ctrl_wid in c_wids:
        _cow_edge(ctrls, copied[4], ctrl_wid, wid, add=add)
    for ctrl_sid in c_sids:
        _cow_edge(ctrl_sids, copied[5], ctrl_sid, wid, add=add)


def _update_reverse_maps(
    project: str,
    snapshot: ProjectPublishSnapshot,
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    changed_ids: frozenset[str],
    removed_ids: frozenset[str],
) -> _ReverseMaps:
    maps: _ReverseMaps = (
        dict(snapshot.in_project_claim_targets),
        dict(snapshot.claim_parents),
        dict(snapshot.delegate_children),
        dict(snapshot.pair_siblings),
        dict(snapshot.owner_ref_dependents),
        dict(snapshot.controller_dependents),
        dict(snapshot.controller_session_dependents),
    )
    copied: tuple[set[str], ...] = tuple(set() for _ in range(6))
    for wid in changed_ids | removed_ids:
        prev = snapshot.records.get(wid)
        if prev is not None:
            _apply_reverse_edges(project, wid, prev, maps, copied, add=False)
    for wid in changed_ids:
        rec = records_by_id.get(wid)
        if rec is not None:
            _apply_reverse_edges(project, wid, rec, maps, copied, add=True)
    return maps


def _rebuild_reverse_maps(
    project: str,
    records: Mapping[str, tracking.WorktreeRecord],
) -> _ReverseMaps:
    maps: _ReverseMaps = ({}, {}, {}, {}, {}, {}, {})
    copied: tuple[set[str], ...] = tuple(set() for _ in range(6))
    for wid, rec in records.items():
        _apply_reverse_edges(project, wid, rec, maps, copied, add=True)
    return maps


def build_snapshot(
    *,
    project: str,
    generation: str,
    revision: int,
    wire_platform: str | None,
    repo: cfg.RepoConfig,
    records: list[tracking.WorktreeRecord],
    rows: list[dict[str, Any]],
    selection_rows: dict[str, dict[str, Any]],
    state_map: dict[str, git_ops.WorktreeStateInfo],
    mux_map: dict[str, sessions.MuxInfo],
    mux_observed: bool,
    unobserved_mux_ids: set[str],
    bare_orphan_wts: set[str],
    bare_orphan_sessions: dict[str, frozenset[str]],
    bridge_live_wts: set[str],
    bridge_live_locks: dict[str, frozenset[Path]],
    session_state_dir_mtime_ns: int | None,
    known_bridge_dirs: frozenset[str],
    active_claims_by_id: dict[str, frozenset[tuple[str, str]]],
    claim_deps_by_id: dict[str, frozenset[str]],
    active_worktree_ids: set[str],
    content_path_by_id: dict[str, str],
    record_heads: dict[str, dict[str, Any]],
    last_activity_by_id: dict[str, str] | None = None,
) -> ProjectPublishSnapshot:
    records_by_id = {rec.worktree_id: rec for rec in records}
    rows_by_id = {row["id"]: dict(row) for row in rows}
    (
        in_project_targets,
        claim_parents,
        delegate_children,
        pair_siblings,
        owner_ref_dependents,
        controller_dependents,
        controller_session_dependents,
    ) = _rebuild_reverse_maps(project, records_by_id)
    return ProjectPublishSnapshot(
        generation=generation,
        revision=revision,
        wire_platform=wire_platform,
        repo_key=_repo_key(repo),
        reporting_key=_reporting_key(records),
        records=records_by_id,
        rows=rows_by_id,
        selection_rows=dict(selection_rows),
        state_map=dict(state_map),
        mux_map=dict(mux_map),
        mux_observed=mux_observed,
        unobserved_mux_ids=frozenset(unobserved_mux_ids),
        bare_orphan_wts=frozenset(bare_orphan_wts),
        bare_orphan_sessions=dict(bare_orphan_sessions),
        bridge_live_wts=frozenset(bridge_live_wts),
        bridge_live_locks=dict(bridge_live_locks),
        session_state_dir_mtime_ns=session_state_dir_mtime_ns,
        known_bridge_dirs=frozenset(known_bridge_dirs),
        active_claims_by_id=dict(active_claims_by_id),
        claim_deps_by_id=dict(claim_deps_by_id),
        in_project_claim_targets=in_project_targets,
        claim_parents=claim_parents,
        delegate_children=delegate_children,
        pair_siblings=pair_siblings,
        owner_ref_dependents=owner_ref_dependents,
        controller_dependents=controller_dependents,
        controller_session_dependents=controller_session_dependents,
        active_worktree_ids=frozenset(active_worktree_ids), content_path_by_id=dict(content_path_by_id),
        record_heads=dict(record_heads), last_activity_by_id=dict(last_activity_by_id or {}),
    )


def update_snapshot(
    snapshot: ProjectPublishSnapshot,
    *,
    project: str,
    revision: int,
    records_by_id: dict[str, tracking.WorktreeRecord],
    dirty_rows: list[dict[str, Any]],
    dirty_selection_rows: dict[str, dict[str, Any]],
    dirty_state_map: dict[str, git_ops.WorktreeStateInfo],
    mux_map: dict[str, sessions.MuxInfo],
    unobserved_mux_ids: set[str],
    bare_orphan_wts: set[str],
    bare_orphan_sessions: dict[str, frozenset[str]],
    bridge_live_wts: set[str],
    bridge_live_locks: dict[str, frozenset[Path]],
    session_state_dir_mtime_ns: int | None,
    known_bridge_dirs: frozenset[str],
    dirty_active_claims: dict[str, frozenset[tuple[str, str]]],
    dirty_claim_deps: dict[str, frozenset[str]],
    dirty_active_ids: set[str],
    dirty_content_paths: dict[str, str],
    dirty_ids: frozenset[str],
    removed_ids: frozenset[str],
    dirty_record_heads: dict[str, dict[str, Any]],
    dirty_last_activity: dict[str, str] | None = None,
) -> ProjectPublishSnapshot:
    rows = {wid: row for wid, row in snapshot.rows.items() if wid not in removed_ids}
    for row in dirty_rows:
        rows[row["id"]] = dict(row)
    selection_rows = {
        wid: row for wid, row in snapshot.selection_rows.items() if wid not in removed_ids
    }
    selection_rows.update(dirty_selection_rows)
    state_map = {wid: st for wid, st in snapshot.state_map.items() if wid not in removed_ids}
    state_map.update(dirty_state_map)
    active_claims = {
        wid: val for wid, val in snapshot.active_claims_by_id.items()
        if wid not in removed_ids and wid not in dirty_ids
    }
    active_claims.update(dirty_active_claims)
    claim_deps = {
        wid: val for wid, val in snapshot.claim_deps_by_id.items()
        if wid not in removed_ids and wid not in dirty_ids
    }
    claim_deps.update(dirty_claim_deps)
    active_worktree_ids = (
        (set(snapshot.active_worktree_ids) - removed_ids - dirty_ids) | dirty_active_ids
    )
    content_paths = {
        wid: path for wid, path in snapshot.content_path_by_id.items()
        if wid not in removed_ids and wid not in dirty_ids
    }
    content_paths.update(dirty_content_paths)
    record_heads = {wid: val for wid, val in snapshot.record_heads.items() if wid not in removed_ids}
    record_heads.update(dirty_record_heads)
    last_activity = {wid: val for wid, val in snapshot.last_activity_by_id.items() if wid not in removed_ids and wid not in dirty_ids}
    if dirty_last_activity:
        last_activity.update(dirty_last_activity)
    (
        in_project_targets,
        claim_parents,
        delegate_children,
        pair_siblings,
        owner_ref_dependents,
        controller_dependents,
        controller_session_dependents,
    ) = _update_reverse_maps(project, snapshot, records_by_id, dirty_ids, removed_ids)
    return ProjectPublishSnapshot(
        generation=snapshot.generation,
        revision=revision,
        wire_platform=snapshot.wire_platform,
        repo_key=snapshot.repo_key,
        reporting_key=_reporting_key(records_by_id.values()) or snapshot.reporting_key,
        records=dict(records_by_id),
        rows=rows,
        selection_rows=selection_rows,
        state_map=state_map,
        mux_map=dict(mux_map),
        mux_observed=snapshot.mux_observed,
        unobserved_mux_ids=frozenset(unobserved_mux_ids),
        bare_orphan_wts=frozenset(bare_orphan_wts),
        bare_orphan_sessions=dict(bare_orphan_sessions),
        bridge_live_wts=frozenset(bridge_live_wts),
        bridge_live_locks=dict(bridge_live_locks),
        session_state_dir_mtime_ns=session_state_dir_mtime_ns,
        known_bridge_dirs=frozenset(known_bridge_dirs),
        active_claims_by_id=active_claims,
        claim_deps_by_id=claim_deps,
        in_project_claim_targets=in_project_targets,
        claim_parents=claim_parents,
        delegate_children=delegate_children,
        pair_siblings=pair_siblings,
        owner_ref_dependents=owner_ref_dependents,
        controller_dependents=controller_dependents,
        controller_session_dependents=controller_session_dependents,
        active_worktree_ids=frozenset(active_worktree_ids), content_path_by_id=content_paths,
        record_heads=record_heads, last_activity_by_id=last_activity,
    )


def _resolve_path_to_worktree_id(
    path: str,
    *,
    tracking_dir_norm: str,
    yaml_to_id: Mapping[str, str],
    worktree_prefixes: list[tuple[str, str]],
) -> tuple[bool, str | None]:
    """Return ``(matched, worktree_id_or_None)``.

    ``(True, None)`` means the path is ``tracking_dir`` itself (whose changes are
    already discovered by diffing ``records``). ``(False, None)`` means unknown
    and triggers a full-publication fallback.
    """
    norm = _norm_path(path)
    if not norm:
        return False, None
    if norm == tracking_dir_norm:
        return True, None
    wid = yaml_to_id.get(norm)
    if wid is not None:
        return True, wid
    sep = os.sep
    for prefix, candidate_wid in worktree_prefixes:
        if norm == prefix or norm.startswith(prefix + sep):
            return True, candidate_wid
    return False, None


def _delegate_host_changed(
    prev: tracking.WorktreeRecord | None,
    cur: tracking.WorktreeRecord | None,
) -> bool:
    if prev is None or cur is None:
        return True
    return (
        prev.status != cur.status
        or prev.worktree_path != cur.worktree_path
        or prev.repo != cur.repo
        or prev.machine != cur.machine
        or prev.platform != cur.platform
        or prev.execution_machine != cur.execution_machine
    )


def _owner_liveness_changed(
    prev: tracking.WorktreeRecord | None,
    cur: tracking.WorktreeRecord | None,
    *,
    mux_changed: bool,
) -> bool:
    if prev is None or cur is None or mux_changed:
        return True
    return (
        prev.status != cur.status
        or prev.reaped_at != cur.reaped_at
        or prev.completed_at != cur.completed_at
        or prev.worktree_path != cur.worktree_path
        or prev.branch != cur.branch
        or prev.started_at != cur.started_at
        or prev.last_resumed_at != cur.last_resumed_at
        or prev.sessions != cur.sessions
        or prev.mux_live != cur.mux_live
        or prev.mux_live_at != cur.mux_live_at
        or prev.bound_live != cur.bound_live
        or prev.bound_live_at != cur.bound_live_at
    )


def _pair_sibling_changed(
    prev: tracking.WorktreeRecord | None,
    cur: tracking.WorktreeRecord | None,
) -> bool:
    if prev is None or cur is None:
        return True
    return (
        prev.status != cur.status
        or prev.reaped_at != cur.reaped_at
        or prev.pair_id != cur.pair_id
    )


def _claim_parent_inputs_changed(
    prev: tracking.WorktreeRecord | None,
    cur: tracking.WorktreeRecord | None,
) -> bool:
    if prev is None or cur is None:
        return True
    return (
        prev.resources != cur.resources
        or prev.prs != cur.prs
        or prev.status != cur.status
    )


def _forward_claim_inputs_changed(
    prev: tracking.WorktreeRecord | None,
    cur: tracking.WorktreeRecord | None,
    *,
    mux_changed: bool,
) -> bool:
    if prev is None or cur is None or mux_changed:
        return True
    return (
        prev.resources != cur.resources
        or prev.status != cur.status
        or prev.sessions != cur.sessions
    )


def _controller_inputs_changed(
    prev: tracking.WorktreeRecord | None,
    cur: tracking.WorktreeRecord | None,
) -> bool:
    if prev is None or cur is None:
        return True
    return (
        prev.status != cur.status
        or prev.head_session != cur.head_session
        or prev.resolved_head_session != cur.resolved_head_session
        or getattr(prev, "head_session_yielded", None) != getattr(cur, "head_session_yielded", None)
        or prev.sessions != cur.sessions
        or getattr(prev, "handoffs", None) != getattr(cur, "handoffs", None)
        or getattr(prev, "pending_handoff", None) != getattr(cur, "pending_handoff", None)
        or prev.reaped_at != cur.reaped_at
        or prev.completed_at != cur.completed_at
        or prev.worktree_path != cur.worktree_path
        or prev.machine != cur.machine
        or prev.platform != cur.platform
        or prev.execution_machine != cur.execution_machine
    )


def expand_dependents(
    project: str,
    seed_ids: set[str],
    removed_ids: set[str],
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    snapshot: ProjectPublishSnapshot,
    *,
    mux_changed_ids: frozenset[str] = frozenset(),
) -> set[str]:
    """Close ``seed_ids`` over in-project cross-row dependencies whose inputs changed."""
    dirty = set(seed_ids) & records_by_id.keys()
    # Include newly added/changed records' own claim/delegate/pair/owner/controller edges too.
    (
        _, new_claim_parents, new_delegate_children, new_pair_siblings,
        new_owner_dependents, new_controller_dependents, new_controller_session_dependents,
    ) = _rebuild_reverse_maps(project, {wid: records_by_id[wid] for wid in dirty})

    queue = list(dirty | removed_ids)
    visited = set(queue)
    # Multi-hop claim projection chains (A -> B -> C): changing C invalidates B
    # AND must keep walking up claim_parents to A even when B's own YAML did not change.
    claim_tainted: set[str] = set()
    while queue:
        wid = queue.pop()
        prev_rec = snapshot.records.get(wid)
        cur_rec = records_by_id.get(wid)
        mux_changed = wid in mux_changed_ids
        neighbors: set[str] = set()
        if wid in claim_tainted or _claim_parent_inputs_changed(prev_rec, cur_rec):
            parents = set(snapshot.claim_parents.get(wid, ())) | set(new_claim_parents.get(wid, ()))
            for parent in parents:
                if parent in records_by_id and parent not in claim_tainted:
                    claim_tainted.add(parent)
                    # Re-enqueue an already-visited ancestor if it was visited before becoming tainted.
                    if parent in visited:
                        queue.append(parent)
            neighbors.update(parents)
        if _delegate_host_changed(prev_rec, cur_rec):
            neighbors.update(snapshot.delegate_children.get(wid, ()))
            neighbors.update(new_delegate_children.get(wid, ()))
        if _owner_liveness_changed(prev_rec, cur_rec, mux_changed=mux_changed):
            neighbors.update(snapshot.owner_ref_dependents.get(wid, ()))
            neighbors.update(new_owner_dependents.get(wid, ()))
        if _controller_inputs_changed(prev_rec, cur_rec):
            neighbors.update(snapshot.controller_dependents.get(wid, ()))
            neighbors.update(new_controller_dependents.get(wid, ()))
            for sid in _record_session_ids(prev_rec) | _record_session_ids(cur_rec):
                neighbors.update(snapshot.controller_session_dependents.get(sid, ()))
                neighbors.update(new_controller_session_dependents.get(sid, ()))
        if _forward_claim_inputs_changed(prev_rec, cur_rec, mux_changed=mux_changed):
            neighbors.update(snapshot.in_project_claim_targets.get(wid, ()))
            if cur_rec is not None:
                neighbors.update(_in_project_claim_targets(project, cur_rec))
        if _pair_sibling_changed(prev_rec, cur_rec):
            if cur_rec is not None:
                pair_id = getattr(cur_rec, "pair_id", None)
                if isinstance(pair_id, str) and pair_id:
                    neighbors.update(snapshot.pair_siblings.get(pair_id, ()))
                    neighbors.update(new_pair_siblings.get(pair_id, ()))
            if prev_rec is not None:
                prev_pair = getattr(prev_rec, "pair_id", None)
                if isinstance(prev_pair, str) and prev_pair:
                    neighbors.update(snapshot.pair_siblings.get(prev_pair, ()))
                    neighbors.update(new_pair_siblings.get(prev_pair, ()))
        for nxt in neighbors:
            if nxt in records_by_id and nxt not in visited:
                visited.add(nxt)
                dirty.add(nxt)
                queue.append(nxt)
    return dirty


def plan_incremental_dirty_set(
    *,
    project: str,
    snapshot: ProjectPublishSnapshot,
    generation: str,
    current_revision: int | None,
    wire_platform: str | None,
    repo: cfg.RepoConfig,
    tracking_dir: Path,
    records: list[tracking.WorktreeRecord],
    targeted_paths: frozenset[str],
    point_refresh_ids: Iterable[str],
    mux_map: Mapping[str, sessions.MuxInfo],
    mux_observed: bool,
    unobserved_mux_ids: set[str],
    extra_seed_ids: Iterable[str] = (),
) -> IncrementalPlan | None:
    """Return an :class:`IncrementalPlan`, or ``None`` to fall back to full publication."""
    if (
        snapshot.generation != generation
        or current_revision is None
        or snapshot.revision != current_revision
        or snapshot.wire_platform != wire_platform
        or snapshot.repo_key != _repo_key(repo)
        or snapshot.mux_observed != mux_observed
    ):
        return None
    if records and snapshot.reporting_key is not None:
        if _reporting_key(records) != snapshot.reporting_key:
            return None

    records_by_id = {rec.worktree_id: rec for rec in records}
    added_ids = records_by_id.keys() - snapshot.records.keys()
    removed_ids = snapshot.records.keys() - records_by_id.keys()
    modified_ids = {
        wid for wid, rec in records_by_id.items()
        if wid in snapshot.records and not _record_equal(rec, snapshot.records[wid])
    }

    mutation_seeds: set[str] = set(added_ids) | set(modified_ids)
    for wid in point_refresh_ids:
        if wid in records_by_id:
            mutation_seeds.add(wid)

    # Map notified paths against both current and previous records.
    if targeted_paths:
        tracking_dir_norm = _norm_path(tracking_dir)
        yaml_to_id: dict[str, str] = {}
        wt_paths: dict[str, str] = {}
        for source in (snapshot.records, records_by_id):
            for wid, rec in source.items():
                if rec.yaml_path is not None:
                    yaml_to_id[_norm_path(rec.yaml_path)] = wid
                else:
                    yaml_to_id[_norm_path(tracking_dir / f"{wid}.yaml")] = wid
                if rec.worktree_path:
                    wt_paths[_norm_path(rec.worktree_path)] = wid
        worktree_prefixes = sorted(wt_paths.items(), key=lambda item: len(item[0]), reverse=True)
        for path in targeted_paths:
            matched, resolved_wid = _resolve_path_to_worktree_id(
                path,
                tracking_dir_norm=tracking_dir_norm,
                yaml_to_id=yaml_to_id,
                worktree_prefixes=worktree_prefixes,
            )
            if not matched:
                return None
            if resolved_wid is not None and resolved_wid in records_by_id:
                mutation_seeds.add(resolved_wid)

    # Mux state transitions are cheap to diff across all records (one batch query).
    mux_changed: set[str] = set()
    for wid in unobserved_mux_ids ^ set(snapshot.unobserved_mux_ids):
        if wid in records_by_id:
            mutation_seeds.add(wid)
            mux_changed.add(wid)
    for wid in records_by_id:
        if mux_map.get(wid) != snapshot.mux_map.get(wid):
            mutation_seeds.add(wid)
            mux_changed.add(wid)

    tier_seeds = set(extra_seed_ids) & records_by_id.keys()
    dirty_ids = expand_dependents(
        project, mutation_seeds | tier_seeds, set(removed_ids), records_by_id, snapshot,
        mux_changed_ids=frozenset(mux_changed),
    )
    threshold = max(32, len(records_by_id) // 2)
    too_large = (len(mutation_seeds) >= threshold or len(dirty_ids) >= len(records_by_id)) if tier_seeds else len(dirty_ids) >= threshold
    if len(records_by_id) >= 4 and too_large:
        return None
    return IncrementalPlan(frozenset(dirty_ids), frozenset(added_ids), frozenset(removed_ids), records_by_id)


def active_in_project_claimed_targets(
    project: str,
    snapshot: ProjectPublishSnapshot,
    *,
    exclude_ids: frozenset[str],
) -> set[str]:
    """In-project worktree IDs actively claimed by clean records in ``snapshot``."""
    claimed: set[str] = set()
    for wid in snapshot.active_worktree_ids:
        if wid in exclude_ids:
            continue
        for target_proj, target_wid in snapshot.active_claims_by_id.get(wid, ()):
            if target_proj == project:
                claimed.add(target_wid)
    return claimed


def annotate_dirty_delegates(
    dirty_rows: list[dict[str, Any]],
    *,
    clean_rows: Mapping[str, dict[str, Any]],
    excluded_ids: frozenset[str],
) -> None:
    """Annotate ``dirty_rows`` identically to full ``annotate_delegate_graph(rows, current_only=True)``.

    ``excluded_ids`` must include both dirty IDs (already present in ``dirty_rows``)
    and removed IDs so deleted callers are never resurrected from ``clean_rows``.
    """
    if not dirty_rows:
        return
    from . import delegate_cli

    needed_host_ids: set[str] = set()
    for row in dirty_rows:
        raw_caller = row.get("caller_worktree")
        if not isinstance(raw_caller, str) or not raw_caller:
            continue
        _machine, _proj, caller_id = delegate_cli._caller_lookup_tokens(
            raw_caller,
            default_project=row.get("repo") if isinstance(row.get("repo"), str) else None,
        )
        if caller_id and caller_id not in excluded_ids and caller_id in clean_rows:
            needed_host_ids.add(caller_id)

    # Clone clean lookup hosts so annotate_delegate_graph never mutates snapshot dicts.
    subset = list(dirty_rows)
    if needed_host_ids:
        subset.extend(dict(clean_rows[hid]) for hid in sorted(needed_host_ids))
    delegate_cli.annotate_delegate_graph(subset, current_only=True)


def prepare_for_publish(
    store: Any,
    project: str,
    rows: Iterable[dict[str, Any]],
    *,
    observed_at: float,
    incremental: tuple[Iterable[str], int] | None,
) -> Any:
    """Delegate to ``store.prepare`` or ``store.prepare_incremental``."""
    from . import worktrees_reporting

    pub_rows = (worktrees_reporting.publication_row(row) for row in rows)
    if incremental is None:
        return store.prepare(project, pub_rows, observed_at=observed_at)
    removed_ids, expected_revision = incremental
    return store.prepare_incremental(
        project,
        changed_rows=pub_rows,
        removed_ids=removed_ids,
        observed_at=observed_at,
        expected_revision=expected_revision,
    )


def publish_hook_facts(
    hook_facts: Any,
    store: Any,
    project: str,
    prepared: Any,
    *,
    incremental: tuple[Iterable[str], int] | None,
    record_heads: dict[str, dict[str, Any]] | None,
) -> None:
    """Publish hook facts incrementally when possible, falling back to full read."""
    if incremental is not None and prepared.incremental_ids is not None:
        removed_ids, _expected_revision = incremental
        if hook_facts.publish_incremental(
            project,
            store.read_ids(project, prepared.incremental_ids, contract_version=2),
            removed_ids=removed_ids,
            record_heads=record_heads,
        ):
            return
    hook_facts.publish(
        project, store.read(project, contract_version=2), record_heads=record_heads,
    )


def resolve_changed_targets(
    paths: Iterable[str],
    *,
    everything: bool,
    queued_parents: set[str],
    published: set[str],
    resolve: Any,
) -> tuple[set[str], dict[str, set[str]], set[str]]:
    """Attribute changed paths to projects and mark full-resweep projects."""
    projects: set[str] = set()
    targeted: dict[str, set[str]] = {}
    full_projects: set[str] = set()
    parent_hits = queued_parents & published
    projects |= parent_hits
    full_projects |= parent_hits
    unresolved = everything
    for path in () if everything else paths:
        try:
            project = resolve(path)
        except Exception:
            project = None
        if isinstance(project, str) and project:
            projects.add(project)
            targeted.setdefault(project, set()).add(path)
        else:
            unresolved = True
    if unresolved:
        projects |= published
        full_projects |= published
    return projects, targeted, full_projects


def changed_targets_for_runtime(
    runtime: Any,
    project: str,
) -> tuple[bool, frozenset[str], bool]:
    """Return ``(has_bounded_targets, paths, untargeted)`` for ``project``."""
    with runtime._lock:
        changed_all = runtime._changed_all
        in_changed = project in runtime._changed_projects
        live_paths = tuple(runtime._changed_paths)
    state = runtime.incremental
    if state.has_untargeted(project) or changed_all or in_changed:
        return False, frozenset(), True
    has_targets, paths = state.targets_for(project)
    if live_paths:
        merged = set(paths)
        for path in live_paths:
            resolved = runtime._resolve_project(path)
            if resolved is None or resolved == project:
                merged.add(path)
        return bool(merged), frozenset(merged), False
    return has_targets, paths, False
