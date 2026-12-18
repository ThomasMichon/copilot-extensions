"""Bounded evidence for the next finite child of an accepted standing owner."""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from typing import TYPE_CHECKING, TypedDict

from .admission_holds import STATE_NAME, inhibited, read_holds
from .assignment_workspace import AssignmentWorkspace
from .finite_routing import linked_child_available, read_routing_task
from .install_paths import install_dir
from .queue_records import TaskError
from .queue_standing_recovery import _recovery, recovery_binding
from .queue_task_relationships import latest_relationship

if TYPE_CHECKING:
    from .queue import TaskQueue

MAX_ROWS = 64
MAX_OPTIONS = 9


class NextCandidate(TypedDict):
    id: str
    generation: int
    updated_at: float
    event_id: int
    label: str


class NextSnapshot(TypedDict):
    version: int
    parent_id: str
    repo: str
    standing_revision: int
    assignment_generation: int
    head_revision: int
    label: str
    candidates: list[NextCandidate]
    unavailable: str | None


def _label(title: str) -> str:
    return " ".join(title.split())[:120]


def _snapshot(
    queue: TaskQueue, conn: sqlite3.Connection, task_id: str, repo: str,
) -> NextSnapshot:
    task = read_routing_task(conn, task_id)
    if task is None or task.repo != repo or task.kind != "standing-charter":
        raise TaskError("no standing charter in the requested repository lane")
    result: NextSnapshot = {
        "version": 1, "parent_id": task_id, "repo": repo,
        "standing_revision": task.standing_revision,
        "assignment_generation": task.generation,
        "head_revision": 0,
        "label": _label(task.title), "candidates": [], "unavailable": None,
    }

    def defer(reason: str) -> NextSnapshot:
        return {**result, "unavailable": reason}

    try:
        holds = frozenset(read_holds(install_dir() / STATE_NAME))
        if any(json.loads(key)[0] == "agent" for key in holds):
            return defer("agent_hold_unqualified")
        if inhibited(
            pool=None, instance=None, labels=task.labels, kind=task.kind, agents=(), holds=holds,
        ):
            return defer("standing_charter_held")
    except (OSError, ValueError, RecursionError, TypeError):
        return defer("admission_policy_unreadable")
    now = queue._now(None)
    try:
        row = latest_relationship(conn, task_id)
        if row is None:
            return defer("standing_relationship_unavailable")
        retained = json.loads(row["task_relationship"])
        workspace = AssignmentWorkspace.from_dict(retained["request"]["workspace"])
        relationship = queue._standing_relationship(conn, task, workspace)
        binding = recovery_binding(task, relationship)
        queue._require_standing_admission_open(conn, task, now)
        recovery = _recovery(task)
        if task.awaiting_steer or (recovery is not None and recovery["pending"] is not None):
            return defer("standing_charter_held")
        revision = binding["accepted_materialization"]["head"]["revision"]
    except (TaskError, ValueError, KeyError, TypeError):
        return defer("standing_relationship_unavailable")
    if type(revision) is not int or revision < 1:
        return defer("standing_relationship_unavailable")
    result["head_revision"] = revision

    rows = conn.execute(
        "SELECT id FROM tasks INDEXED BY idx_standing_queued_children "
        "WHERE standing_parent_id = ? AND kind = 'finite' AND status = 'queued' "
        "ORDER BY id LIMIT ?", (task.id, MAX_ROWS + 1),
    ).fetchall()
    if len(rows) > MAX_ROWS:
        return defer("child_scope_too_large")
    candidates: list[NextCandidate] = []
    for row in rows:
        child = read_routing_task(conn, row["id"])
        if child is None or not linked_child_available(
            queue, conn, child=child, parent=task, machine=workspace.machine,
            worktree=workspace.worktree, now=now, holds=holds,
        ):
            continue
        event_id = conn.execute(
            "SELECT max(id) FROM task_events WHERE task_id = ?", (child.id,),
        ).fetchone()[0]
        if (
            type(event_id) is not int or event_id < 1 or child.generation < 0
            or not math.isfinite(child.updated_at) or child.updated_at <= 0
        ):
            return defer("child_revision_unavailable")
        candidates.append({
            "id": child.id, "generation": child.generation, "updated_at": child.updated_at,
            "event_id": event_id, "label": _label(child.title),
        })
        if len(candidates) > MAX_OPTIONS:
            return defer("candidate_set_too_large")
    if not candidates:
        return defer("no_available_child")
    return {**result, "candidates": candidates}


def read_next_snapshot(queue: TaskQueue, task_id: str, repo: str) -> NextSnapshot:
    lane = queue._canonical_repo(repo)
    if not lane:
        raise TaskError("next-task evidence requires an explicit repository lane")
    ticks = 0

    def budget() -> int:
        nonlocal ticks
        ticks += 1
        return int(ticks > 100)

    try:
        connection = queue._open_connection(factory=sqlite3.Connection, configure_wal=False)
        with closing(connection) as conn:
            conn.execute("PRAGMA busy_timeout=250")
            conn.set_progress_handler(budget, 1000)
            conn.execute("BEGIN")
            return _snapshot(queue, conn, task_id, lane)
    except (sqlite3.OperationalError, ValueError, TypeError, RecursionError) as exc:
        raise TaskError("bounded next-task evidence is unavailable") from exc
