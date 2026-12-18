"""Review retired waiter evidence without asking the workspace owner to act."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from .hibernation_claims import waiter_claim_key
from .queue_records import SpawnState, Status, TaskError
from .queue_task_recovery import _captured
from .wake_recovery_target import HISTORY_LIMIT

if TYPE_CHECKING:
    from .queue import TaskQueue

_Text = Annotated[str, Field(strict=True, min_length=1, max_length=386)]
_Count = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
_Nonce = Annotated[str, Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,255}$")]
_PART = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
OWNER_PATTERN = rf"^{_PART}/{_PART}/{_PART}$"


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

    def matches(self, waiter: dict[str, Any], owner_ref: str) -> bool:
        machine, _project, worktree = owner_ref.split("/")
        legacy_owner = f"{machine}/{worktree}"
        never_armed = waiter["pid"] == 0 and waiter["start_token"] in (None, "")
        armed = waiter["pid"] == self.waiter_pid and bool(waiter["start_token"])
        return (
            self.task_id == waiter["task_id"]
            and self.waiter_generation == waiter["generation"]
            and self.task_generation == waiter["task_generation"]
            and self.waiter_owner == waiter["owner"]
            and self.waiter_owner in {legacy_owner, owner_ref}
            and self.owner_session_id == waiter["owner_session_id"]
            and self.waiter_pid > 0 and (never_armed or armed)
            and self.resume_worktree == waiter["resume_worktree"]
            and self.resume_worktree in {worktree, legacy_owner, owner_ref}
            and waiter["host"] == machine
            and self.owner_ref == owner_ref
            and self.claim_ref == waiter_claim_key(self.task_id, self.waiter_generation)
        )


def preview(
    queue: TaskQueue, task_id: str, generation: int, owner_ref: str,
    original: OriginalWaiterClaim | None = None,
) -> dict[str, Any]:
    if not re.fullmatch(r"[a-f0-9]{32}", task_id) or not re.fullmatch(OWNER_PATTERN, owner_ref):
        raise TaskError("the original task ID and qualified workspace owner are required")
    if type(generation) is not int or not 1 <= generation < 2**63:
        raise TaskError("the original positive waiter generation is required")
    with queue._connect() as conn:
        conn.execute("BEGIN")
        captured = _captured(queue, conn, task_id)
        queue_row = conn.execute(
            "SELECT identity FROM workspace_queue_identity WHERE singleton = 1",
        ).fetchone()
    queue_identity = queue_row["identity"] if queue_row is not None else None
    if not isinstance(queue_identity, str) or not re.fullmatch(r"[a-f0-9]{32}", queue_identity):
        raise TaskError("queue incarnation is not qualified")
    if any(len(value) > HISTORY_LIMIT for key, value in captured.items() if key != "task"):
        raise TaskError("retained history exceeds the bounded preview")
    task = captured["task"]
    waiters = captured["waiters"]
    exact = [row for row in waiters if row["generation"] == generation]
    waiter = exact[0] if len(exact) == 1 else None
    reasons = []
    if task["status"] not in Status.TERMINAL or task["hold_reason"] is not None:
        reasons.append("task is not terminal or has an independent hold")
    if any(row["state"] in {"preparing", "active"} for row in waiters):
        reasons.append("a retained waiter is still active")
    if any(
        row["state"] in SpawnState.ACTIVE or row["native_release_pending"]
        or row["cooling_token"] is not None for row in captured["reservations"]
    ):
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
        reasons.append("original launch receipt does not match the retained waiter and owner")
    wakes = [
        row for row in captured["run_waiter_wakes"] if row["waiter_generation"] == generation
    ]
    missing_receipt = not any(
        row["execution_send"] is not None or row["execution_send_state"] is not None
        or row.get("execution_send_detail") for row in wakes
    )
    if not missing_receipt:
        reasons.append("qualified or unresolved execution custody requires its original owner")
    if any(row["status"] not in {"stale", "failed"} for row in wakes):
        reasons.append("a waiter wake is not stale or failed")
    return {
        "protocol": "legacy-waiter-preview/v1", "queue_identity": queue_identity,
        "task_id": task_id, "task_status": task["status"],
        "waiter_generation": generation, "waiter_state": waiter["state"] if waiter else None,
        "owner_ref": owner_ref, "claim_ref": waiter_claim_key(task_id, generation),
        "original_receipt_matches": matches, "missing_qualified_send_receipt": missing_receipt,
        "wake_history": [{"id": row["id"], "status": row["status"], "attempts": row["attempts"]}
                         for row in wakes],
        "dispatch_refusals": reasons, "workspace_claim": "unobserved",
    }
