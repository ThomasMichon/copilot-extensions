"""Bounded, read-only source and PR evidence from outbound worktree claims."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, TypedDict

from . import config, tracking
from .claims_transitive_cli import _is_safe_path_component
from .config_cache import cached_load_config_scope
from .git_state_types import WorktreeState, WorktreeStateInfo

_MAX_CLAIM_EDGES = 128
QUALIFIED_STYLES = {
    "DIRTY*": "dirty", "WIP*": "wip", "MERGED*": "merged-blocked",
}
_Key = tuple[str, str, str]


def managed_pr_landed(record: tracking.WorktreeRecord, state: str | None) -> bool:
    return (
        state in (WorktreeState.UNUSED, WorktreeState.CONVO)
        and not record.has_live_pr()
        and any(pr.state == "merged" for pr in record.prs)
    )


class DownstreamProjection(TypedDict):
    """Additive wire evidence, independent of the checkout and cleanup facts."""

    dirty: bool
    unmerged: bool
    open_pr: bool
    unknown: bool
    confirmed: bool
    label: str | None
    style: str | None


@dataclass
class _Evidence:
    dirty: bool = False
    unmerged: bool = False
    open_pr: bool = False
    unknown: bool = False

    def inspect(self, record: tracking.WorktreeRecord, info: WorktreeStateInfo | None) -> None:
        self.open_pr |= record.has_live_pr()
        state = info.state if info is not None else record.git_state
        if state == WorktreeState.DIRTY or (info is not None and info.dirty > 0):
            self.dirty = True
        if state in (WorktreeState.WIP, WorktreeState.ACTIVE):
            self.unmerged = True
        elif state == WorktreeState.DIRTY:
            if info is not None and info.ahead > 0:
                self.unmerged = True
        elif state not in (
            WorktreeState.COMPLETED, WorktreeState.UNUSED, WorktreeState.CONVO,
        ):
            self.unknown = True

    def project(self, *, landed: bool) -> DownstreamProjection:
        label = None
        if landed:
            if self.dirty:
                label = "DIRTY*"
            elif self.unmerged:
                label = "WIP*"
            elif self.unknown:
                label = "MERGED*"
        return {
            "dirty": self.dirty, "unmerged": self.unmerged, "open_pr": self.open_pr,
            "unknown": self.unknown, "confirmed": not self.unknown,
            "label": label, "style": QUALIFIED_STYLES.get(label) if label else None,
        }


def _key(record: tracking.WorktreeRecord) -> _Key:
    return record.execution_machine, record.repo, record.worktree_id


class Observation:
    """Reuse one batch's records and classifications before reading cached YAML.

    A classified UNKNOWN takes precedence over older tracking evidence. No
    descendant Git or provider subprocesses run in any display path.
    """

    def __init__(
        self,
        records: Iterable[tracking.WorktreeRecord] = (),
        states: Mapping[str, WorktreeStateInfo] | None = None,
        *,
        claim_records: Mapping[_Key, tracking.WorktreeRecord] | None = None,
    ) -> None:
        self._claim_records = claim_records
        self._records: dict[_Key, tracking.WorktreeRecord | None] = {}
        self._states: dict[_Key, WorktreeStateInfo] = {}
        for record in records:
            key = _key(record)
            self._records[key] = record
            if states is not None and record.worktree_id in states:
                self._states[key] = states[record.worktree_id]

    def _load(self, key: _Key, platform: str) -> tracking.WorktreeRecord | None:
        if key not in self._records:
            child = self._claim_records.get(key) if self._claim_records is not None else None
            if child is None:
                _, project, worktree_id = key
                try:
                    child = tracking.load_record_by_id(
                        worktree_id, tracking_path=config.project_dir(project) / "worktrees",
                    )
                except Exception:
                    child = None  # An unavailable project root is an unresolved edge.
            self._records[key] = child
        child = self._records[key]
        if (
            child is not None and _key(child) == key and child.platform == platform
            and not getattr(child._reporting_context, "unavailable", False)
        ):
            return child
        return None

    def project(
        self, record: tracking.WorktreeRecord, state: str | None,
    ) -> DownstreamProjection | None:
        """Walk unsettled claims once per target, with an edge budget and cycle guard."""
        evidence = _Evidence()
        root = _key(record)
        machine = root[0]
        path = {root}
        visited: set[_Key] = set()
        frames: list[tuple[_Key, Iterator[tracking.ResourceClaim]]] = [(root, iter(record.resources))]
        edges = 0
        while frames:
            key, claims = frames[-1]
            claim = next(claims, None)
            if claim is None:
                frames.pop()
                path.remove(key)
                visited.add(key)
                continue
            if claim.kind not in ("pr", "worktree") or not claim.is_unsettled:
                continue
            edges += 1
            if edges > _MAX_CLAIM_EDGES:
                evidence.unknown = True
                break
            if claim.kind == "pr":
                evidence.open_pr = True
                continue
            ref = tracking.parse_claim_ref(claim.ref)
            if (
                ref is None or ref.machine != machine or not ref.project
                or not _is_safe_path_component(ref.project)
                or not _is_safe_path_component(ref.worktree_id)
            ):
                evidence.unknown = True
                continue
            child_key = (machine, ref.project, ref.worktree_id)
            if child_key in path:
                evidence.unknown = True
                continue
            if child_key in visited:
                continue
            child = self._load(child_key, record.platform)
            if child is None:
                evidence.unknown = True
                visited.add(child_key)
                continue
            evidence.inspect(child, self._states.get(child_key))
            path.add(child_key)
            frames.append((child_key, iter(child.resources)))
        landed = state == WorktreeState.COMPLETED or managed_pr_landed(record, state)
        return evidence.project(landed=landed) if edges else None


def project(
    record: tracking.WorktreeRecord, state: str | None, *, observation: Observation | None = None,
) -> DownstreamProjection | None:
    """Return the shared presentation evidence without inspecting the parent checkout."""
    if observation is not None:
        return observation.project(record, state)
    with cached_load_config_scope():
        return Observation().project(record, state)


def changed_git_claim_ancestors(
    project: str,
    dirty_state_map: Mapping[str, WorktreeStateInfo],
    previous_state_map: Mapping[str, WorktreeStateInfo],
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    claim_parents: Mapping[str, set[str]],
    *,
    excluded_ids: set[str] | frozenset[str],
    removed_ids: set[str] | frozenset[str] = frozenset(),
) -> set[str]:
    """Return transitive in-project claim ancestors whose descendant Git state changed."""
    changed = [
        wid for wid, info in dirty_state_map.items()
        if previous_state_map.get(wid) != info
    ]
    if not changed:
        return set()
    parents_by_child: dict[str, set[str]] = {
        child: set(owners) for child, owners in claim_parents.items()
    }
    for wid, record in records_by_id.items():
        if wid in removed_ids:
            continue
        local_machine = record.execution_machine or ""
        for claim in record.resources:
            if claim.kind != "worktree" or not claim.is_unsettled:
                continue
            ref = tracking.parse_claim_ref(claim.ref)
            if (
                ref is not None and ref.worktree_id
                and (not ref.project or ref.project == project)
                and (not ref.machine or not local_machine or ref.machine == local_machine)
            ):
                parents_by_child.setdefault(ref.worktree_id, set()).add(wid)
    ancestors: set[str] = set()
    queue = list(changed)
    seen = set(changed)
    while queue:
        child_id = queue.pop()
        for owner_id in parents_by_child.get(child_id, ()):
            if owner_id in seen or owner_id not in records_by_id:
                continue
            seen.add(owner_id)
            if owner_id not in excluded_ids:
                ancestors.add(owner_id)
            queue.append(owner_id)
    return ancestors


def expand_git_change_ancestors(
    project: str,
    dirty_ids: set[str],
    dirty_records: list[tracking.WorktreeRecord],
    dirty_state_map: dict[str, WorktreeStateInfo],
    dirty_session_ctx: Any,
    snapshot: Any,
    records_by_id: Mapping[str, tracking.WorktreeRecord],
    removed_ids: set[str] | frozenset[str],
    scan_sessions: Any,
    classify_live: Any,
) -> tuple[frozenset[str], list[tracking.WorktreeRecord], Any]:
    """Add transitive claim ancestors whose descendant Git state changed, reusing cached states."""
    previous_state_map: Mapping[str, WorktreeStateInfo] = snapshot.state_map
    excluded = frozenset(dirty_ids) | removed_ids
    ancestors = changed_git_claim_ancestors(
        project, dirty_state_map, previous_state_map, records_by_id,
        snapshot.claim_parents, excluded_ids=excluded, removed_ids=removed_ids,
    )
    if not ancestors:
        return frozenset(dirty_ids), dirty_records, dirty_session_ctx
    dirty_ids |= ancestors
    frozen = frozenset(dirty_ids)
    updated_records = [records_by_id[wid] for wid in sorted(dirty_ids)]
    missing = [records_by_id[wid] for wid in sorted(ancestors) if wid not in previous_state_map]
    for wid in ancestors:
        if wid in previous_state_map:
            dirty_state_map[wid] = previous_state_map[wid]
    updated_ctx = scan_sessions(updated_records)
    if missing:
        dirty_state_map.update(classify_live(missing, updated_ctx))
    return frozen, updated_records, updated_ctx
