"""Review retired waiter evidence without asking the workspace owner to act."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from .hibernation_claims import waiter_claim_key
from .queue_records import SpawnState, Status, TaskError
from .wake_recovery_target import HISTORY_LIMIT

if TYPE_CHECKING:
    from .queue import TaskQueue

_Text = Annotated[str, Field(strict=True, min_length=1, max_length=386)]
_Count = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
_Nonce = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,255}$")]
_PART = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
OWNER_PATTERN = rf"^{_PART}/{_PART}/[^#\s\\\x00-\x1f\x7f]{{1,256}}$"


def validate_subject(task_id: str, generation: int) -> None:
    if not isinstance(task_id, str) or not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise ValueError("the original task ID is required")
    if type(generation) is not int or not 1 <= generation < 2**63:
        raise ValueError("the original positive waiter generation is required")


class OriginalWaiterClaim(BaseModel):
    """Only fields needed from a retained launch result; never send its argv."""

    model_config = ConfigDict(extra="forbid")

    task_id: _Text
    waiter_generation: _Count
    task_generation: _Count
    waiter_owner: _Text
    owner_session_id: _Text
    waiter_pid: _Count
    resume_worktree: _Text
    owner_ref: Annotated[str, Field(strict=True, pattern=OWNER_PATTERN)]
    claim_ref: _Text
    record_nonce: _Nonce
    claim_nonce: _Nonce

    @classmethod
    def from_launch(cls, value: Any) -> OriginalWaiterClaim:
        try:
            if value["detached"] is not True:
                raise ValueError
            waiter = value["waiter"]
            suspended = value["suspended"]
            claim = suspended["claim"]
            binding = claim["claim_binding"]
            if (
                waiter["state"] != "preparing" or claim["state"] != "active"
                or binding["contract"] != "context-handoff-creator-claim/v1"
                or binding["kind"] != "task" or claim["kind"] != "task"
                or claim["worktree_id"] != binding["worktree_id"]
                or claim["ref"] != binding["ref"] or suspended["claim_key"] != binding["ref"]
                or suspended["waiter_generation"] != waiter["generation"]
                or suspended["owner_session_id"] != waiter["owner_session_id"]
                or suspended["generation"] != waiter["task_generation"]
                or value["resume_worktree"] != waiter["resume_worktree"]
            ):
                raise ValueError
            return cls(
                task_id=waiter["task_id"], waiter_generation=waiter["generation"],
                task_generation=waiter["task_generation"], waiter_owner=waiter["owner"],
                owner_session_id=waiter["owner_session_id"], waiter_pid=value["pid"],
                resume_worktree=waiter["resume_worktree"],
                owner_ref="/".join(binding[key] for key in ("machine", "project", "worktree_id")),
                claim_ref=binding["ref"], record_nonce=binding["creation_nonce"],
                claim_nonce=binding["claim_nonce"],
            )
        except (KeyError, TypeError, ValueError) as error:
            raise TaskError(
                "original detached launch has no qualified waiter claim receipt",
            ) from error

    def process_match(self, waiter: dict[str, Any]) -> str:
        if self.waiter_pid <= 0:
            return "mismatch"
        if waiter["pid"] == 0 and waiter["start_token"] in (None, ""):
            return "never_armed"
        if waiter["pid"] == self.waiter_pid and waiter["start_token"]:
            return "pid_matches_incarnation_unverified"
        return "mismatch"

    def matches(self, waiter: dict[str, Any], owner_ref: str) -> bool:
        machine, project, worktree = owner_ref.split("/", 2)
        retained_host = waiter["host"]
        if not isinstance(retained_host, str) or retained_host.casefold() != machine.casefold():
            return False
        resume_targets = {
            worktree, f"{machine}/{worktree}", owner_ref,
            f"{retained_host}/{worktree}", f"{retained_host}/{project}/{worktree}",
        }
        return (
            self.task_id == waiter["task_id"]
            and self.waiter_generation == waiter["generation"]
            and self.task_generation == waiter["task_generation"]
            and self.waiter_owner == waiter["owner"]
            and self.owner_session_id == waiter["owner_session_id"]
            and self.process_match(waiter) != "mismatch"
            and self.resume_worktree == waiter["resume_worktree"]
            and self.resume_worktree in resume_targets
            and self.owner_ref == owner_ref
            and self.claim_ref == waiter_claim_key(self.task_id, self.waiter_generation)
        )


def preview(
    queue: TaskQueue, task_id: str, generation: int, owner_ref: str,
    original: OriginalWaiterClaim | None = None,
) -> dict[str, Any]:
    try:
        validate_subject(task_id, generation)
    except ValueError as error:
        raise TaskError(str(error)) from error
    if not re.fullmatch(OWNER_PATTERN, owner_ref):
        raise TaskError("the qualified workspace owner is required")
    with queue._connect() as conn:
        conn.execute("BEGIN")
        task = queue._fetch(conn, task_id)
        if task is None:
            raise TaskError("no such task")
        exact = conn.execute(
            "SELECT task_id,generation,task_generation,owner,owner_session_id,host,"
            " pid,start_token,resume_worktree,kind,state FROM run_waiters"
            " WHERE task_id=? AND generation=? LIMIT 2", (task_id, generation),
        ).fetchall()
        active = conn.execute(
            "SELECT 1 FROM run_waiters WHERE task_id=?"
            " AND state IN ('preparing','active') LIMIT 1",
            (task_id,),
        ).fetchone()
        states = sorted(SpawnState.ACTIVE)
        placeholders = ",".join("?" for _ in states)
        reservation = conn.execute(
            f"SELECT 1 FROM spawn_reservations WHERE task_id=? AND (state IN ({placeholders})"  # noqa: S608
            " OR native_release_pending OR cooling_token IS NOT NULL) LIMIT 1",
            (task_id, *states),
        ).fetchone()
        wakes = conn.execute(
            "SELECT id,status,attempts,execution_send_state,"
            " (execution_scope_key IS NOT NULL OR execution_send IS NOT NULL"
            " OR execution_send_state IS NOT NULL"
            " OR COALESCE(execution_send_detail,'') != '') AS has_custody"
            " FROM run_waiter_wakes WHERE task_id=? AND waiter_generation=? ORDER BY id LIMIT ?",
            (task_id, generation, HISTORY_LIMIT + 1),
        ).fetchall()
        queue_row = conn.execute(
            "SELECT identity FROM workspace_queue_identity WHERE singleton = 1",
        ).fetchone()
    queue_identity = queue_row["identity"] if queue_row is not None else None
    if not isinstance(queue_identity, str) or not re.fullmatch(r"[a-f0-9]{32}", queue_identity):
        raise TaskError("queue incarnation is not qualified")
    if len(wakes) > HISTORY_LIMIT:
        raise TaskError("selected waiter wakes exceed the bounded preview")
    waiter = dict(exact[0]) if len(exact) == 1 else None
    reasons = []
    if task.status not in Status.TERMINAL or task.hold_reason is not None:
        reasons.append("task is not terminal or has an independent hold")
    if active is not None:
        reasons.append("a retained waiter is still active")
    if reservation is not None:
        reasons.append("an independent native execution reservation remains unsettled")
    retired = waiter is not None and waiter["state"] == "retired" and waiter["kind"] == "process"
    if not retired:
        reasons.append("exact retired legacy process waiter is unavailable")
    matches = (
        waiter is not None and retired and original is not None
        and original.matches(waiter, owner_ref)
    )
    if original is None:
        reasons.append("original detached launch claim receipt is missing")
    elif not matches:
        reasons.append("original launch receipt does not match the retained waiter fields")
    has_custody = any(row["has_custody"] for row in wakes)
    if has_custody:
        reasons.append("recorded execution custody must be verified by its original owner")
    if any(row["status"] not in {"stale", "failed"} for row in wakes):
        reasons.append("a waiter wake is not stale or failed")
    process_evidence = (
        original.process_match(waiter)
        if matches and waiter is not None and original is not None else "unavailable"
    )
    return {
        "protocol": "legacy-waiter-preview/v1", "queue_identity": queue_identity,
        "task_id": task_id, "task_status": task.status,
        "waiter_generation": generation, "waiter_state": waiter["state"] if waiter else None,
        "retained_host": waiter["host"] if waiter else None,
        "retained_resume_worktree": waiter["resume_worktree"] if waiter else None,
        "owner_ref": owner_ref, "claim_ref": waiter_claim_key(task_id, generation),
        "retained_waiter_fields_match": matches,
        "original_claim_binding": "unverified",
        "process_evidence": process_evidence,
        "execution_custody": "recorded_unverified" if has_custody else "not_recorded",
        "wake_history": [
            {"id": row["id"], "status": row["status"], "attempts": row["attempts"],
             "recorded_send_state": row["execution_send_state"]}
            for row in wakes
        ],
        "dispatch_refusals": reasons, "workspace_claim": "unobserved",
    }
