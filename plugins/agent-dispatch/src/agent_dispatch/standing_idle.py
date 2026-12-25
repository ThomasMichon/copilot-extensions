"""Record logical idle posture against the original accepted standing owner."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from .assignment_local_standing import LocalStandingRelationshipWriter
from .assignment_workspace import AssignmentWorkspace
from .config import overrides_path
from .core_v2.bridge_adapter import HttpKeyedBridgeClient
from .core_v2.models import BridgeAdapterError
from .overrides import StandingAttachmentSelector, standing_attachment_admission
from .queue_records import TaskError
from .queue_standing_charters import _encoded
from .queue_standing_recovery import _recovery, recovery_binding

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


def _observe_native(participant: dict[str, Any]) -> dict[str, Any]:
    sid = participant.get("bridge_session_id")
    if not isinstance(sid, str) or not sid.strip():
        raise TaskError("standing idle observation requires an exact Bridge session")
    client = HttpKeyedBridgeClient(timeout_s=3.0)
    try:
        connection = client._connection()
        _, health = client._request_json(
            "GET",
            "/health",
            pinned_conn=connection,
            retry_on_conn_refresh=False,
        )
        _, observed = client._request_json(
            "GET",
            f"/api/v1/sessions/{quote(sid, safe='')}?worktree_writer=true",
            pinned_conn=connection,
            retry_on_conn_refresh=False,
        )
    except (BridgeAdapterError, OSError, ValueError) as exc:
        raise TaskError(
            "standing idle observation requires an already-running Bridge owner"
        ) from exc
    capabilities = health.get("capabilities", {}) if isinstance(health, dict) else {}
    writer = observed.get("worktree_writer_observation") if isinstance(observed, dict) else None
    installation = writer.get("bridge_instance") if isinstance(writer, dict) else None
    if not (
        isinstance(health, dict)
        and health.get("service") == "agent-bridge"
        and health.get("ready") is True
        and health.get("draining") is False
        and isinstance(capabilities, dict)
        and type(capabilities.get("retained_workspace_creation_writer_inspection")) is int
        and capabilities["retained_workspace_creation_writer_inspection"] == 1
        and isinstance(observed, dict)
        and observed.get("session_id") == sid
        and observed.get("acp_session_id") == participant.get("native_session_id")
        and isinstance(writer, dict)
        and writer.get("key_digest") == participant.get("journal_key")
        and writer.get("worktree_writer") == participant.get("writer_requirement")
        and isinstance(installation, dict)
        and installation.get("installation_root") == participant.get("bridge_installation")
    ):
        raise TaskError(
            "standing idle observation does not confirm its retained Bridge participant"
        )
    return observed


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
    writer = owner._writer(retained["request"], source_required=False)
    try:
        owner._source(task)
    except (OSError, ValueError) as exc:
        raise TaskError("standing idle declaration source is unconfirmed") from exc
    writer._inspect_resident(workspace, retained["request"]["request_id"], head)
    observed = _observe_native(retained["native_participant"])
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
        and observed["worktree_writer_observation"].get("automatic_recovery_stopped") is False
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
            closing(
                queue._open_connection(factory=sqlite3.Connection, configure_wal=False)
            ) as conn,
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
