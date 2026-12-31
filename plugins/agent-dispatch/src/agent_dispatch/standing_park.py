"""Resolve the queue's original logically parked standing pairing."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Any

from .queue_records import TaskError
from .queue_standing_charters import _encoded
from .queue_standing_recovery import recovery_binding

if TYPE_CHECKING:
    import sqlite3

    from .assignment_workspace import AssignmentWorkspace
    from .queue import TaskQueue
    from .queue_common import Task


@dataclass(frozen=True)
class ParkedPairing:
    task: Task
    binding: dict[str, Any]
    revision: int
    participant: dict[str, Any]

    def identity(self) -> dict[str, Any]:
        return {
            "version": 1,
            "binding": self.binding,
            "park_revision": self.revision,
            "participant_digest": sha256(_encoded(self.participant).encode()).hexdigest(),
        }


def inspect_park(
    queue: TaskQueue,
    conn: sqlite3.Connection,
    task_id: str,
    workspace: AssignmentWorkspace,
    *,
    generation: int,
    session_id: str,
    head_revision: int,
) -> ParkedPairing:
    task = queue._fetch(conn, task_id)
    if task is None or task.kind != "standing-charter":
        raise TaskError("operation requires a standing charter task")
    queue._require_standing_admission_open(conn, task, queue._now(None))
    relationship = queue._standing_relationship(conn, task, workspace)
    binding: dict[str, Any] = recovery_binding(task, relationship)
    participant = relationship.get("native_participant")
    park = (task.standing_charter or {}).get("idle_park")
    if (
        task.generation != generation
        or task.owner_session_id != session_id
        or binding["accepted_materialization"]["head"]["revision"] != head_revision
        or not isinstance(park, dict)
        or type(park.get("version")) is not int
        or park["version"] != 1
        or park.get("binding") != binding
        or type(park.get("revision")) is not int
        or not 1 <= park["revision"] < task.standing_revision
        or relationship["request"]["authority"] != "local"
        or not isinstance(participant, dict)
        or participant.get("native_session_id") != session_id
    ):
        raise TaskError("standing wake requires its exact logically parked native pairing")
    return ParkedPairing(task, binding, park["revision"], participant)
