"""Transaction-local evidence shared by finite routing and linked wake records."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .admission_holds import inhibited
from .core_v2.bridge_sync import has_retained_core_v2_resources
from .queue_common import Task, machine_matches
from .queue_execution_handoff import closed_execution
from .queue_pool_placement import pool_assignment, require_historical_exclusivity
from .queue_records import SpawnState, Status, TaskError
from .queue_task_relationships import latest_relationship

if TYPE_CHECKING:
    import sqlite3

    from .queue import TaskQueue


def finite_available(
    queue: TaskQueue, conn: sqlite3.Connection, task: Task, now: float,
) -> bool:
    if (
        task.kind != "finite" or task.status != Status.QUEUED or task.not_before > now
        or task.owner is not None or task.hold_reason is not None or task.awaiting_steer
        or task.source == "ci-repair" or task.producer_fence is not None
        or inhibited(pool=None, instance=None, labels=task.labels, kind=task.kind, agents=())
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
    if latest_relationship(conn, task.id) is not None:
        return False
    try:
        require_historical_exclusivity(conn, task)
    except TaskError:
        return False
    return True


def linked_child_available(
    queue: TaskQueue,
    conn: sqlite3.Connection,
    *,
    child: Task,
    parent: Task,
    machine: str,
    worktree: str,
    now: float,
) -> bool:
    if (
        parent.repo is None or child.repo != parent.repo or child.standing_parent_id != parent.id
        or child.exclusive_key is not None
    ):
        return False
    proven = {f"machine:{machine}", f"worktree:{worktree}", f"repo:{parent.repo}"}
    for exclusion in child.excludes:
        dimension, _, value = exclusion.partition(":")
        if not value or dimension not in {"machine", "worktree", "repo"}:
            return False
        if exclusion in proven or (dimension == "machine" and machine_matches(value, machine)):
            return False
    return (
        set(child.requires) <= proven
        and machine_matches(child.target_machine, machine)
        and child.target_worktree in (None, worktree)
        and child.target_repo in (None, parent.repo)
        and finite_available(queue, conn, child, now)
    )
