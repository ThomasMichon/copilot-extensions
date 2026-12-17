"""Retain exact standing wake events without sending or admitting native work."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Any, Literal

from .assignment_workspace import AssignmentWorkspace
from .queue_records import TaskError
from .queue_standing_charters import _encoded
from .queue_standing_recovery import recovery_binding

if TYPE_CHECKING:
    import sqlite3

    from .queue import TaskQueue
    from .queue_common import Task
    from .queue_worktree_steering import WorktreeSteerStore


@dataclass(frozen=True)
class StandingSteeringEvent:
    workspace: AssignmentWorkspace
    expected_revision: int
    expected_generation: int
    owner_session_id: str
    expected_head_revision: int
    card_id: str
    card_revision: str


def retain_steering_event(
    queue: TaskQueue,
    store: WorktreeSteerStore,
    task_id: str,
    event: StandingSteeringEvent,
    *,
    action: Literal["arm", "record"],
) -> Task:
    """Arm one exact waiting card or record the answer to that previously armed card.

    Neither action contains answer fields, sends a prompt or grants a wake.
    """

    def inspect(conn: sqlite3.Connection) -> tuple[Task, dict[str, Any], int, dict[str, Any]]:
        task = queue._fetch(conn, task_id)
        if task is None or task.kind != "standing-charter":
            raise TaskError("operation requires a standing charter task")
        queue._require_standing_admission_open(conn, task, queue._now(None))
        relationship = queue._standing_relationship(conn, task, event.workspace)
        binding: dict[str, Any] = recovery_binding(task, relationship)
        participant = relationship.get("native_participant")
        park = (task.standing_charter or {}).get("idle_park")
        if (
            task.generation != event.expected_generation
            or task.owner_session_id != event.owner_session_id
            or binding["accepted_materialization"]["head"]["revision"]
            != event.expected_head_revision
            or not isinstance(park, dict)
            or type(park.get("version")) is not int
            or park["version"] != 1
            or park.get("binding") != binding
            or type(park.get("revision")) is not int
            or not 1 <= park["revision"] < task.standing_revision
            or relationship["request"]["authority"] != "local"
            or not isinstance(participant, dict)
            or participant.get("native_session_id") != event.owner_session_id
        ):
            raise TaskError("standing wake requires its exact logically parked native pairing")
        return task, binding, park["revision"], participant

    with queue._connect() as conn:
        conn.execute("BEGIN")
        task, binding, park_revision, participant = inspect(conn)
    participant_digest = sha256(_encoded(participant).encode()).hexdigest()
    identity = {
        "version": 1,
        "binding": binding,
        "park_revision": park_revision,
        "card_id": event.card_id,
        "participant_digest": participant_digest,
    }

    def retained_for_park(task: Task) -> dict[str, Any] | None:
        retained = (task.standing_charter or {}).get("steering_wake")
        if not isinstance(retained, dict) or not all(
            retained.get(key) == value
            for key, value in identity.items()
            if key not in {"card_id", "participant_digest"}
        ):
            return None
        if retained.get("participant_digest") != participant_digest:
            raise TaskError("standing wake retains a different original native participant")
        return retained

    def replay(retained: dict[str, Any] | None) -> bool:
        return (
            retained is not None
            and retained.get("card_id") == event.card_id
            and (
                (action == "arm" and retained.get("card_post_revision") == event.card_revision)
                or (
                    action == "record"
                    and retained.get("state") == "recorded"
                    and retained.get("answer_revision") == event.card_revision
                )
            )
        )

    if replay(retained_for_park(task)):
        return task
    workspace = event.workspace
    if task.repo is None:
        raise TaskError("standing wake requires a repository lane")
    # The card store commits independently. At delivery the owner must again
    # prove the answer is still unconsumed and pin its original admission.
    card = store.get_worktree_steer(
        workspace.worktree,
        repo=task.repo,
        machine=workspace.machine,
        steer_id=event.card_id,
    )
    if (
        card is None
        or card["id"] != event.card_id
        or card["task_id"] != task_id
        or card["posture"] != "suspended_idle"
        or card["steering_revision"] != event.card_revision
    ):
        raise TaskError("standing wake card does not match its exact idle event")
    if action == "arm" and card["status"] != "awaiting_steer":
        raise TaskError("standing wake only arms an unanswered idle card")
    if action == "record" and (
        card["status"] != "answered"
        or card["wake_requested"] is not True
        or not isinstance(card["answer"], dict)
        or card["answered_at"] is None
    ):
        raise TaskError("standing wake requires an unconsumed answer that requests wake")

    with queue._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        current, current_binding, current_park_revision, current_participant = inspect(conn)
        if (current_binding, current_park_revision, current_participant) != (
            binding,
            park_revision,
            participant,
        ):
            raise TaskError("standing park changed during wake event observation")
        standing = dict(current.standing_charter or {})
        retained = retained_for_park(current)
        if replay(retained):
            return current
        if action == "arm":
            if retained is not None:
                raise TaskError("standing park already retains a different wake event")
            next_state = {**identity, "state": "armed", "card_post_revision": event.card_revision}
        else:
            if retained is None or retained.get("card_id") != event.card_id:
                raise TaskError("standing wake requires the originally armed card")
            if (
                retained.get("state") != "armed"
                or retained.get("card_post_revision") == event.card_revision
            ):
                raise TaskError("standing wake answer conflicts with its retained event")
            next_state = {
                **retained,
                "state": "recorded",
                "answer_revision": event.card_revision,
                "answered_at": card["answered_at"],
            }
        queue._require_standing(conn, task_id, event.expected_revision)
        standing["steering_wake"] = next_state
        result = queue._change_standing(
            conn,
            current,
            {"standing_charter": _encoded(standing)},
            action=f"steering-wake-{action}",
            ts=queue._now(None),
        )
    queue._notify_owned_transition()
    return result
