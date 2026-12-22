"""Bounded, read-only source and PR evidence from outbound worktree claims."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import TypedDict

from . import config, tracking
from .claims_transitive_cli import _is_safe_path_component
from .config_cache import cached_load_config_scope
from .git_state_types import WorktreeState, WorktreeStateInfo

_MAX_CLAIM_EDGES = 128
QUALIFIED_STYLES = {
    "DIRTY*": "dirty", "WIP*": "wip", "PR*": "merged-blocked", "MERGED*": "merged-blocked",
}
_Key = tuple[str, str, str]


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
        source_unmerged = state in (WorktreeState.WIP, WorktreeState.ACTIVE)
        if source_unmerged or (info is not None and info.ahead > 0):
            self.unmerged = True
        if not source_unmerged and state not in (
            WorktreeState.DIRTY, WorktreeState.COMPLETED, WorktreeState.UNUSED, WorktreeState.CONVO,
        ):
            self.unknown = True

    def project(self, state: str | None) -> DownstreamProjection:
        label = None
        if state == WorktreeState.COMPLETED:
            if self.dirty:
                label = "DIRTY*"
            elif self.unmerged:
                label = "WIP*"
            elif self.open_pr:
                label = "PR*"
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
        evidence = _Evidence(open_pr=record.has_live_pr())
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
        return evidence.project(state) if edges or evidence.open_pr else None


def project(
    record: tracking.WorktreeRecord, state: str | None, *, observation: Observation | None = None,
) -> DownstreamProjection | None:
    """Return the shared presentation evidence without inspecting the parent checkout."""
    if observation is not None:
        return observation.project(record, state)
    with cached_load_config_scope():
        return Observation().project(record, state)
