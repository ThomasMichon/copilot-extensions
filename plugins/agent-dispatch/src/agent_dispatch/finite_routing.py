"""Transaction-local evidence shared by finite routing and linked wake records."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING

from .admission_holds import inhibited
from .core_v2.bridge_sync import has_retained_core_v2_resources
from .queue_common import Task, machine_matches
from .queue_execution_handoff import closed_execution
from .queue_pool_placement import pool_assignment
from .queue_records import Status, TaskError
from .queue_task_relationships import latest_relationship

if TYPE_CHECKING:
    import sqlite3

    from .queue import TaskQueue

MAX_ROUTING_METADATA_BYTES = 32 * 1024


def routing_metadata_size(conn: sqlite3.Connection, task_id: str) -> int | None:
    size = conn.execute(
        "SELECT coalesce(length(cast(requires AS blob)),0) "
        "+ coalesce(length(cast(excludes AS blob)),0) "
        "+ coalesce(length(cast(labels AS blob)),0) + coalesce(length(cast(affinity AS blob)),0) "
        "+ coalesce(length(cast(repo AS blob)),0) + coalesce(length(cast(source AS blob)),0) "
        "+ coalesce(length(cast(target_machine AS blob)),0) "
        "+ coalesce(length(cast(target_worktree AS blob)),0) "
        "+ coalesce(length(cast(owner AS blob)),0) "
        "+ coalesce(length(cast(owner_session_id AS blob)),0) "
        "+ coalesce(length(cast(exclusive_key AS blob)),0) "
        "+ coalesce(length(cast(dedup_key AS blob)),0) "
        "+ coalesce(length(cast(standing_charter AS blob)),0) "
        "FROM tasks WHERE id = ?", (task_id,),
    ).fetchone()
    return int(size[0]) if size is not None else None


def read_routing_task(
    conn: sqlite3.Connection, task_id: str, *, checked_size: int | None = None,
) -> Task | None:
    size = routing_metadata_size(conn, task_id) if checked_size is None else checked_size
    if size is None:
        return None
    if size > MAX_ROUTING_METADATA_BYTES:
        raise TaskError("task routing metadata exceeds its preview budget")
    row = conn.execute(
        "SELECT id, substr(title,1,120) AS title, status, kind, repo, requires, excludes, labels, "
        "target_machine, target_worktree, source, exclusive_key, dedup_key, owner, affinity, "
        "execution_mode, origin_ref IS NOT NULL AS sourced, "
        "producer_fence IS NOT NULL AS fenced, "
        "owner_session_id, not_before, updated_at, generation, hold_reason IS NOT NULL AS held, "
        "awaiting_steer, standing_charter, standing_revision, standing_parent_id "
        "FROM tasks WHERE id = ?", (task_id,),
    ).fetchone()
    if row is None:
        return None
    requires, excludes, labels = (
        json.loads(row[name] or "[]") for name in ("requires", "excludes", "labels")
    )
    affinity = json.loads(row["affinity"] or "{}")
    if any(
        not isinstance(values, list) or len(values) > 32
        or any(not isinstance(value, str) or not 1 <= len(value) <= 256 for value in values)
        for values in (requires, excludes, labels)
    ) or (
        not isinstance(affinity, dict) or len(affinity) > 16
        or any(not 1 <= len(key) <= 64 or not isinstance(value, str) or len(value) > 256
               for key, value in affinity.items())
    ):
        raise TaskError("task routing selectors exceed their preview budget")
    return Task(
        id=row["id"], title=row["title"], prompt="", status=row["status"], kind=row["kind"],
        repo=row["repo"], requires=requires, excludes=excludes, labels=labels,
        target_machine=row["target_machine"], target_worktree=row["target_worktree"],
        affinity=affinity, execution_mode=row["execution_mode"],
        origin_ref="sourced" if row["sourced"] else None,
        source=row["source"], exclusive_key=row["exclusive_key"], dedup_key=row["dedup_key"],
        producer_fence={} if row["fenced"] else None, owner=row["owner"],
        owner_session_id=row["owner_session_id"], not_before=row["not_before"],
        updated_at=row["updated_at"], generation=row["generation"],
        hold_reason="held" if row["held"] else None, awaiting_steer=bool(row["awaiting_steer"]),
        standing_charter=json.loads(row["standing_charter"]) if row["standing_charter"] else None,
        standing_revision=row["standing_revision"], standing_parent_id=row["standing_parent_id"],
    )


def finite_available(
    queue: TaskQueue, conn: sqlite3.Connection, task: Task, now: float,
    *, holds: frozenset[str] | None = None,
) -> bool:
    if (
        task.kind != "finite" or task.status != Status.QUEUED or task.not_before > now
        or task.owner is not None or task.hold_reason is not None or task.awaiting_steer
        or task.exclusive_key is not None or task.dedup_key is not None
        or task.source == "ci-repair" or task.producer_fence is not None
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
            "SELECT 1 FROM spawn_reservations WHERE task_id = ? LIMIT 1", (task.id,),
        ).fetchone()
    ):
        return False
    row = conn.execute(
        "SELECT id, status, repo, source, labels, producer_fence, producer_request_hash "
        "FROM tasks WHERE id = ?", (task.id,),
    ).fetchone()
    if row is None or queue._claim_fence_rejection(conn, row) is not None:
        return False
    return latest_relationship(conn, task.id) is None


def linked_child_available(
    queue: TaskQueue,
    conn: sqlite3.Connection,
    *,
    child: Task,
    parent: Task,
    machine: str,
    worktree: str,
    now: float,
    holds: frozenset[str] | None = None,
) -> bool:
    if parent.repo is None or child.repo != parent.repo or child.standing_parent_id != parent.id:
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
        and finite_available(queue, conn, child, now, holds=holds)
    )
