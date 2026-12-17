"""Bounded read-only candidate snapshots for decision-assisted Dispatch routing."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Literal

from .admission_holds import STATE_NAME, inhibited, read_holds
from .core_v2.bridge_sync import has_retained_core_v2_resources
from .install_paths import install_dir
from .queue_common import Task, machine_matches
from .queue_execution_handoff import closed_execution
from .queue_pool_placement import (
    pool_assignment,
    pools_with_capacity,
    require_historical_exclusivity,
)
from .queue_records import SpawnState, Status, TaskError
from .queue_task_relationships import latest_relationship
from .task_execution import require_spawn_intent

if TYPE_CHECKING:
    from .queue import TaskQueue

RoutingMode = Literal["pool", "next"]
MAX_CANDIDATES = 9  # The choice model allows ten options, including defer.


@dataclass(frozen=True)
class Candidate:
    ref: tuple[str, ...]
    revision: float
    label: str
    tags: tuple[str, ...] = ()


@dataclass(frozen=True)
class CandidateSnapshot:
    mode: RoutingMode
    subject_id: str
    subject_revision: float
    basis: int
    label: str
    tags: tuple[str, ...]
    candidates: tuple[Candidate, ...] = ()
    unavailable: str | None = None

    def document(self) -> dict[str, object]:
        return asdict(self)


def _label(title: str) -> str:
    return " ".join(title.split())[:120]


def _tags(labels: list[str]) -> tuple[str, ...]:
    return tuple(_label(label)[:48] for label in labels[:8])


def _finite_available(
    queue: TaskQueue, conn: sqlite3.Connection, task: Task, now: float, holds: frozenset[str],
) -> bool:
    if (
        task.kind != "finite" or task.status != Status.QUEUED or task.not_before > now
        or task.hold_reason is not None or task.awaiting_steer or task.source == "ci-repair"
        or task.producer_fence is not None
        or inhibited(
            pool=None, instance=None, labels=task.labels, kind=task.kind, agents=(), holds=holds,
        )
    ):
        return False
    if (
        conn.execute(
            "SELECT 1 FROM task_relevance_closeouts WHERE task_id = ?", (task.id,),
        ).fetchone()
        or closed_execution(conn, task.id) is not None
        or has_retained_core_v2_resources(conn, task.id)
        or pool_assignment(conn, task.id, include_released=True) is not None
        or conn.execute(
            "SELECT 1 FROM spawn_reservations WHERE state IN (?, ?, ?, ?) "
            "AND (task_id = ? OR (exclusive_key = ? AND exclusive_released = 0)) LIMIT 1",
            (
                SpawnState.RESERVING, SpawnState.SPAWNED, SpawnState.COLD, SpawnState.RELEASING,
                task.id, task.exclusive_key,
            ),
        ).fetchone()
    ):
        return False
    row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task.id,)).fetchone()
    if row is None or queue._claim_fence_rejection(conn, row) is not None:
        return False
    relationship = latest_relationship(conn, task.id)
    if relationship is not None:
        return False
    try:
        require_historical_exclusivity(conn, task)
    except TaskError:
        return False
    return True


def _pool_snapshot(
    queue: TaskQueue, conn: sqlite3.Connection, task: Task, now: float, holds: frozenset[str],
) -> CandidateSnapshot:
    catalog = queue._pool_catalog_from_conn(conn, now=now)

    def snapshot(
        candidates: tuple[Candidate, ...] = (), unavailable: str | None = None,
    ) -> CandidateSnapshot:
        return CandidateSnapshot(
            "pool", task.id, task.updated_at, catalog.revision, _label(task.title),
            _tags(task.labels), candidates, unavailable,
        )

    if task.origin_ref or not _finite_available(queue, conn, task, now, holds):
        return snapshot(unavailable="task_not_available")
    try:
        require_spawn_intent(conn, task)
    except TaskError:
        return snapshot(unavailable="task_not_available")
    if not catalog.ready or not catalog.configured_ready:
        return snapshot(unavailable="catalog_not_ready")
    if len(catalog.definitions) > 128:
        return snapshot(unavailable="catalog_too_large")
    candidates: list[Candidate] = []
    available = tuple(
        definition for definition in catalog.definitions if not inhibited(
            pool=None, instance=definition.identity, labels=task.labels, kind=task.kind, agents=(),
            holds=holds,
        )
    )
    if not available:
        return snapshot(unavailable="no_available_pool")
    try:
        for selected in pools_with_capacity(conn, task, available, scoped_admission=True):
            candidates.append(Candidate(
                selected.identity, float(catalog.revision), _label(selected.registration_id),
                _tags(sorted(selected.filters.permit.get("task-type", ()))),
            ))
            if len(candidates) > MAX_CANDIDATES:
                return snapshot(unavailable="candidate_set_too_large")
    except TaskError:
        return snapshot(unavailable="no_available_pool")
    return snapshot(tuple(candidates), None if candidates else "no_available_pool")


def _standing_scope(task: Task, holds: frozenset[str]) -> tuple[str, str] | None:
    standing = task.standing_charter or {}
    accepted = standing.get("accepted_materialization")
    declaration = standing.get("declaration")
    if (
        task.kind != "standing-charter" or task.status != Status.STARTED
        or not task.owner_session_id or task.hold_reason is not None
        or task.awaiting_steer or standing.get("lifecycle") != "active"
        or not isinstance(accepted, dict) or not isinstance(declaration, dict)
        or accepted.get("generation") != task.generation
        or accepted.get("materialization_ref") != declaration.get("materialization_ref")
        or accepted.get("source_revision") != declaration.get("source_revision")
        or accepted.get("materialization_revision")
        != declaration.get("expected_materialization_revision")
        or inhibited(
            pool=None, instance=None, labels=task.labels, kind=task.kind, agents=(), holds=holds,
        )
    ):
        return None
    head = accepted.get("head")
    if not isinstance(head, dict) or head.get("session_id") != task.owner_session_id:
        return None
    machine, _, worktree = (task.owner or "").partition("/")
    return (machine, worktree) if machine and worktree else None


def _next_snapshot(
    queue: TaskQueue, conn: sqlite3.Connection, charter: Task, now: float, holds: frozenset[str],
) -> CandidateSnapshot:
    def snapshot(
        candidates: tuple[Candidate, ...] = (), unavailable: str | None = None,
    ) -> CandidateSnapshot:
        return CandidateSnapshot(
            "next", charter.id, 0, charter.standing_revision, _label(charter.title),
            _tags(charter.labels), candidates, unavailable,
        )

    scope = _standing_scope(charter, holds)
    if scope is None:
        return snapshot(unavailable="standing_charter_not_available")
    machine, worktree = scope
    proven = {f"machine:{machine}", f"worktree:{worktree}", f"repo:{charter.repo}"}
    # The bound limits reads even when most children fail later admission tests.
    rows = conn.execute(
        "SELECT id FROM tasks WHERE kind='finite' AND repo=? AND standing_parent_id=? "
        "AND status=? AND not_before<=? AND hold_reason IS NULL AND awaiting_steer=0 "
        "ORDER BY created_at, id LIMIT 129",
        (charter.repo, charter.id, Status.QUEUED, now),
    ).fetchall()
    if len(rows) > 128:
        return snapshot(unavailable="child_scope_too_large")
    candidates: list[Candidate] = []
    for row in rows:
        task = queue._fetch(conn, row["id"])
        if (
            task is None or task.exclusive_key is not None or not set(task.requires) <= proven
            or _uncertain_or_matching_exclusion(task.excludes, proven)
            or not machine_matches(task.target_machine, machine)
            or task.target_worktree not in (None, worktree)
            or not _finite_available(queue, conn, task, now, holds)
        ):
            continue
        candidates.append(Candidate(
            (task.id,), task.updated_at, _label(task.title), _tags(task.labels),
        ))
        if len(candidates) > MAX_CANDIDATES:
            return snapshot(unavailable="candidate_set_too_large")
    return snapshot(tuple(candidates), None if candidates else "no_available_child")


def _uncertain_or_matching_exclusion(exclusions: list[str], scope: set[str]) -> bool:
    qualified = {token.partition(":")[0] for token in scope}
    for exclusion in exclusions:
        dimension, _, value = exclusion.partition(":")
        if dimension not in qualified or not value:
            return True
        if exclusion in scope or (
            dimension == "machine"
            and any(
                token.startswith("machine:")
                and machine_matches(value, token.partition(":")[2])
                for token in scope
            )
        ):
            return True
    return False


def read_candidates(
    queue: TaskQueue, mode: RoutingMode, subject_id: str, repo: str,
) -> CandidateSnapshot:
    lane = queue._canonical_repo(repo)
    if not lane:
        raise TaskError("advisory routing requires an explicit repository lane")
    queue.require_worker_admission()
    now = queue._now(None)
    with queue._connect() as conn:
        conn.execute("BEGIN")
        task = queue._fetch(conn, subject_id)
        if task is None or task.repo != lane:
            raise TaskError("no matching task in the repository lane")
        try:
            holds = frozenset(read_holds(install_dir() / STATE_NAME))
            # No launch envelope exists to prove the body or named agent.
            unqualified = any(json.loads(selector)[0] == "agent" for selector in holds)
        except (OSError, ValueError, RecursionError, TypeError):
            unqualified = True
            holds = frozenset()
        if unqualified:
            return CandidateSnapshot(
                mode, task.id, task.updated_at, 0, _label(task.title), _tags(task.labels),
                unavailable="agent_hold_unqualified",
            )
        if mode == "pool":
            return _pool_snapshot(queue, conn, task, now, holds)
        return _next_snapshot(queue, conn, task, now, holds)
