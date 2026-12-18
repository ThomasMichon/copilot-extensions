"""The original detached-launch acknowledgement, not a reconstruction from current state."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from .hibernation_claims import waiter_claim_key
from .queue_records import TaskError
from .waiter_claim_owner import NONCE, ClaimOwner

_Text = Annotated[str, Field(strict=True, min_length=1, max_length=386)]
_Count = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]


class OriginalWaiterClaim(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: _Text
    waiter_generation: _Count
    task_generation: _Count
    waiter_owner: _Text
    owner_session_id: _Text
    waiter_pid: _Count
    resume_worktree: _Text
    owner_ref: _Text
    claim_ref: _Text
    record_nonce: _Text
    claim_nonce: _Text

    @classmethod
    def from_launch(cls, value: Any) -> OriginalWaiterClaim:
        """Project the retained `run --detach` result without forwarding its argv."""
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

    @property
    def pins(self) -> tuple[str, str]:
        return self.record_nonce, self.claim_nonce

    def matches(self, waiter: dict[str, Any], owner: ClaimOwner) -> bool:
        return (
            self.task_id == waiter["task_id"]
            and self.waiter_generation == waiter["generation"]
            and self.task_generation == waiter["task_generation"]
            and self.waiter_owner == waiter["owner"]
            and self.owner_session_id == waiter["owner_session_id"]
            and self.waiter_pid > 0 and self.waiter_pid == waiter["pid"]
            and self.resume_worktree == waiter["resume_worktree"]
            and self.owner_ref == owner.ref
            and self.claim_ref == waiter_claim_key(self.task_id, self.waiter_generation)
            and all(NONCE.fullmatch(pin) for pin in self.pins)
        )
