"""Record logical idle posture against the original accepted standing owner."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .assignment_local_standing import LocalStandingRelationshipWriter
from .assignment_workspace import AssignmentWorkspace
from .config import overrides_path
from .overrides import StandingAttachmentSelector, standing_attachment_admission
from .queue_records import TaskError
from .queue_standing_charters import _encoded
from .queue_standing_recovery import _recovery, recovery_binding
from .standing_recovery_driver import _NativeOwner

if TYPE_CHECKING:
    from .queue import TaskQueue
    from .queue_common import Task


@dataclass(frozen=True)
class StandingIdleFence:
    revision: int
    generation: int
    session_id: str
    head_revision: int

    def __post_init__(self) -> None:
        if (
            any(
                type(n) is not int or n < 1
                for n in (self.revision, self.generation, self.head_revision)
            )
            or not isinstance(self.session_id, str)
            or not self.session_id
            or self.session_id.strip() != self.session_id
            or len(self.session_id) > 1024
        ):
            raise TaskError(
                "standing idle posture requires exact revision, generation and native head"
            )


def set_idle_posture(
    queue: TaskQueue,
    task_id: str,
    workspace: AssignmentWorkspace,
    *,
    fence: StandingIdleFence,
    parked: bool,
) -> Task:
    """Record posture only; do not stop, wake, reassign or replay the session."""

    def inspect(conn: sqlite3.Connection) -> tuple[Task, dict[str, Any], dict[str, Any]]:
        task = queue._require_standing(conn, task_id, fence.revision)
        queue._require_standing_admission_open(conn, task, queue._now(None))
        relationship = queue._standing_relationship(conn, task, workspace)
        binding = recovery_binding(task, relationship)
        participant = relationship.get("native_participant")
        accepted_head = binding["accepted_materialization"]["head"]
        if (
            task.generation != fence.generation
            or task.owner_session_id != fence.session_id
            or accepted_head["revision"] != fence.head_revision
            or not isinstance(participant, dict)
            or participant.get("native_session_id") != fence.session_id
            or relationship["request"]["authority"] != "local"
        ):
            raise TaskError("standing idle posture no longer matches its accepted native pairing")
        recovery = _recovery(task)
        if recovery is not None and recovery["pending"] is not None:
            raise TaskError(
                "standing idle posture cannot change during unresolved native recovery"
            )
        return task, relationship, binding

    with queue._connect() as conn:
        conn.execute("BEGIN")
        task, retained, binding = inspect(conn)
    owner, authority = queue._relationship_selection(task)
    if authority != "local" or not isinstance(owner, LocalStandingRelationshipWriter):
        raise TaskError("standing idle posture requires the supported local native standing owner")

    head = binding["accepted_materialization"]["head"]
    native = _NativeOwner(owner, retained["request"], admission=False)
    try:
        owner._source(task)
    except (OSError, ValueError) as exc:
        raise TaskError("standing idle declaration source is unconfirmed") from exc
    receipt = native.writer.inspect_head(retained["request"], head)
    if receipt.get("ref") != binding["relationship_ref"]:
        raise TaskError("standing idle observation no longer matches its accepted relationship")
    observed = native.qualify(retained["native_participant"], automatic=parked)
    if (
        observed.get("target_type") != "local"
        or observed.get("project") != workspace.project
        or observed.get("worktree_id") != workspace.worktree
        or observed.get("target_dir") != workspace.path
    ):
        raise TaskError("standing idle observation does not confirm its retained local workspace")
    if parked and not (
        observed.get("status") == "idle"
        and observed.get("quiescent") is True
        and observed.get("stopping") is False
        and type(observed.get("pid")) is int
        and observed["pid"] > 0
    ):
        raise TaskError("standing idle posture requires a positively quiescent native session")
    declaration = binding["declaration"]
    selector = StandingAttachmentSelector(
        declaration["namespace"],
        declaration["charter_key"],
        declaration["lane_key"],
    )
    try:
        with (
            queue._connect() as conn,
            standing_attachment_admission(
                overrides_path(),
                selector,
                timeout=0.5,
            ),
        ):
            # Keep operator policy writes responsive when another queue writer is busy.
            conn.execute("PRAGMA busy_timeout=250")
            conn.execute("BEGIN IMMEDIATE")
            current, relationship, current_binding = inspect(conn)
            if relationship != retained or current_binding != binding:
                raise TaskError("standing pairing changed during native idle observation")
            standing = dict(current.standing_charter or {})
            previous = standing.get("idle_park")
            if parked:
                if previous is not None and previous.get("binding") == binding:
                    return current
                standing["idle_park"] = {
                    "version": 1,
                    "binding": binding,
                    "revision": fence.revision,
                }
            else:
                if previous is None:
                    return current
                del standing["idle_park"]
            result = queue._change_standing(
                conn,
                current,
                {"standing_charter": _encoded(standing)},
                action="idle-park" if parked else "idle-clear",
                ts=queue._now(None),
            )
            conn.commit()
    except (OSError, ValueError, sqlite3.OperationalError) as exc:
        raise TaskError(f"standing idle admission is unconfirmed: {exc}") from exc
    queue._notify_owned_transition()
    return result
