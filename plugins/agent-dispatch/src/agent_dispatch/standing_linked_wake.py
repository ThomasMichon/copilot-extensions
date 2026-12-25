"""Record exact eligible linked work without claiming it or waking its owner."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .admission_holds import inhibited
from .finite_routing import linked_child_available
from .queue_records import TaskError
from .queue_standing_charters import _encoded
from .queue_standing_recovery import _recovery
from .standing_park import inspect_park

if TYPE_CHECKING:
    from .assignment_workspace import AssignmentWorkspace
    from .queue import TaskQueue
    from .queue_common import Task
    from .standing_idle import StandingIdleFence


@dataclass(frozen=True)
class StandingLinkedWorkEvent:
    workspace: AssignmentWorkspace
    fence: StandingIdleFence
    child_id: str
    child_updated_at: float


@contextmanager
def _event_transaction(queue: TaskQueue) -> Iterator[sqlite3.Connection]:
    try:
        connection = queue._open_connection(factory=sqlite3.Connection, configure_wal=False)
        with closing(connection) as conn:
            conn.execute("PRAGMA busy_timeout=250")
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
    except sqlite3.OperationalError as exc:
        raise TaskError("standing linked wake transaction is unavailable") from exc


def retain_linked_work_event(
    queue: TaskQueue, task_id: str, event: StandingLinkedWorkEvent,
) -> Task:
    workspace, fence = event.workspace, event.fence
    with _event_transaction(queue) as conn:
        park = inspect_park(
            queue, conn, task_id, workspace, generation=fence.generation,
            session_id=fence.session_id, head_revision=fence.head_revision,
        )
        task = park.task
        standing = dict(task.standing_charter or {})
        recovery = _recovery(task)
        if (
            task.awaiting_steer
            or (recovery is not None and recovery["pending"] is not None)
            or inhibited(pool=None, instance=None, labels=task.labels, kind=task.kind, agents=())
        ):
            raise TaskError("standing linked wake is held or has unresolved native recovery")
        identity = park.identity()
        record = {
            **identity,
            "state": "recorded",
            "standing_revision_before_record": fence.revision,
            "child_id": event.child_id,
            "child_updated_at": event.child_updated_at,
        }
        old = standing.get("linked_work_wake")
        if isinstance(old, dict) and old.get("park_revision") == park.revision:
            if all(old.get(key) == value for key, value in record.items()):
                return task
            raise TaskError("standing park already retains a different linked-work event")
        queue._require_standing(conn, task_id, fence.revision)
        child = queue._fetch(conn, event.child_id)
        now = queue._now(None)
        if (
            child is None or child.updated_at != event.child_updated_at
            or not linked_child_available(
                queue, conn, parent=task, child=child, machine=workspace.machine,
                worktree=workspace.worktree, now=now,
            )
        ):
            raise TaskError(
                "standing linked wake requires the exact currently eligible finite child"
            )
        child_event_id = conn.execute(
            "SELECT max(id) FROM task_events WHERE task_id = ?", (child.id,),
        ).fetchone()[0]
        if type(child_event_id) is not int or child_event_id < 1:
            raise TaskError("standing linked wake requires the child's queue event evidence")
        standing["linked_work_wake"] = {
            **record,
            "child_generation": child.generation,
            "child_event_id": child_event_id,
        }
        result = queue._change_standing(
            conn, task, {"standing_charter": _encoded(standing)}, action="linked-work-wake-record",
            ts=now,
        )
    queue._notify_owned_transition()
    return result
