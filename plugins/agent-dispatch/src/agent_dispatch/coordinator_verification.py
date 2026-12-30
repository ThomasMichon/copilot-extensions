"""Verification, event-note, and detached-run waiter routes."""

from __future__ import annotations

import os
import secrets
from collections.abc import Callable
from typing import Any, Annotated, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from . import remote_dispatch
from .coordinator_auth import (
    ControlTokenLike, _make_control_auth, current_control_or_503, scoped_control_token,
)
from .events import EventBus
from .queue import TaskQueue
from .queue_common import Task
from .queue_records import TaskError
from .registrations import RegistrationKind

PositiveInt = Annotated[int, Field(strict=True, gt=0, lt=2**63)]
NonEmptyText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class EventNoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sender: NonEmptyText
    note: NonEmptyText


class VerifySubmittedBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evaluator_ref: str | None = None


class RunWaiterRegisterBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    worker_id: NonEmptyText
    reason: NonEmptyText
    host: NonEmptyText
    resume_worktree: NonEmptyText
    command: list[str] = Field(default_factory=list)
    kind: Literal["process", "delegated"] = "process"
    delegation: dict[str, Any] | None = None
    release_exclusive: bool = False

    @model_validator(mode="after")
    def validate_kind(self) -> RunWaiterRegisterBody:
        from .delegated_waiter_contract import validate_delegation
        if self.kind == "delegated":
            validate_delegation(self.delegation)
        elif self.delegation is not None:
            raise ValueError("process waiters have no delegation")
        return self


class RunWaiterArmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: PositiveInt
    pid: PositiveInt
    host: NonEmptyText
    start_token: NonEmptyText


class RunWaiterFinishBody(RunWaiterArmBody):
    message: NonEmptyText


class DelegatedArmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: PositiveInt
    kind: Literal["delegated"]
    delegation: dict[str, Any]

    @model_validator(mode="after")
    def validate_identity(self) -> DelegatedArmBody:
        from .delegated_waiter_contract import validate_delegation
        validate_delegation(self.delegation, armed=True)
        return self


class DelegatedFinishBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: PositiveInt
    kind: Literal["delegated"]
    delegation: dict[str, Any]
    event: dict[str, Any]

    @model_validator(mode="after")
    def validate_identity(self) -> DelegatedFinishBody:
        from .delegated_waiter_contract import validate_delegation, validate_event
        validate_delegation(self.delegation)
        validate_event(self.event, self.delegation)
        return self


class RunWaiterAbortBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    generation: PositiveInt
    message: NonEmptyText
    wake: bool = True


def register_verification_routes(
    app: FastAPI,
    queue: TaskQueue,
    bus: EventBus,
    *,
    control_token: ControlTokenLike,
    task_dict: Callable[[Task], dict[str, Any]],
    event_task_dict: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    def _emit_producer_event(event_type: str, detail: dict[str, object]) -> None:
        bus.publish({"type": event_type, "producer_fence": detail})

    current_machine = remote_dispatch.local_machine()
    current_env = os.environ.get("AGENT_DISPATCH_ENV") or "default"

    def _require_trusted_emitter(task: Task, sender: str) -> None:
        record = queue.get_registration(sender)
        if record is None or record.kind != RegistrationKind.EMITTER:
            raise HTTPException(status_code=403, detail="event note sender is not a registered emitter")
        if record.status != "active":
            raise HTTPException(status_code=403, detail="event note sender is not active")
        if record.machine not in (None, current_machine):
            raise HTTPException(status_code=403, detail="event note sender belongs to a different machine")
        if str(record.env or "default") != current_env:
            raise HTTPException(status_code=403, detail="event note sender belongs to a different environment")
        spec = record.spec or {}
        if not (spec.get("all_repos") or spec.get("repo") == task.repo):
            raise HTTPException(status_code=403, detail="event note sender is not registered for this task's repo")
        emitter_id = spec.get("id")
        if not isinstance(emitter_id, str) or not emitter_id:
            raise HTTPException(status_code=403, detail="event note sender has no stable emitter id")
        if task.origin_ref != emitter_id:
            raise HTTPException(
                status_code=403,
                detail="event note sender is not subscribed to this task",
            )

    @app.post("/tasks/{task_id}/verify-submitted")
    def verify_submitted(task_id: str, body: VerifySubmittedBody | None = None) -> dict[str, Any]:
        try:
            if body is not None and body.evaluator_ref is not None:
                _task, request = queue.opt_in_submitted_verification(
                    task_id,
                    evaluator_ref=body.evaluator_ref,
                    actor="backfill",
                )
            else:
                request = queue.request_submitted_verification(task_id, trigger="backfill")
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        # Updates `updated_at`: publish a content-free wake so the
        # agent-dispatch relay's `--subscribe` fast path treats it as a
        # trigger for a full re-fetch.
        bus.publish({"type": "task.verification_requested", "task_id": task_id})
        return {"task_id": task_id, "queued": True, "request_id": request.id}

    @app.post("/tasks/{task_id}/event-note")
    def append_event_note(
        task_id: str,
        body: EventNoteBody,
        request: Request,
        _auth: None = Depends(_make_control_auth(control_token, _emit_producer_event)),  # noqa: B008
        sender_proof: str | None = Header(default=None, alias="X-Agent-Dispatch-Sender-Proof"),
    ) -> dict[str, Any]:
        local_peer = getattr(request.state, "local_os_peer", None)
        if local_peer is None or sender_proof is not None:
            control = current_control_or_503(control_token)
            if control is None:
                raise HTTPException(
                    status_code=503,
                    detail={
                        "code": "producer_control_unavailable",
                        "operation": "event_note",
                        "reason": "control_authority_not_configured",
                        "message": "event-note sender proof requires a configured control token",
                        "retryable": False,
                    },
                )
            expected = scoped_control_token(control, f"event-note:{body.sender}")
            if sender_proof is None or not secrets.compare_digest(sender_proof, expected):
                _emit_producer_event(
                    "producer_scope.transition_rejected",
                    {
                        "code": "producer_control_forbidden",
                        "operation": "event_note",
                        "reason": "invalid_control_authority",
                        "retryable": False,
                    },
                )
                raise HTTPException(
                    status_code=403, detail="invalid or missing producer control bearer",
                )
        task = queue.get(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail=f"no such task {task_id!r}")
        _require_trusted_emitter(task, body.sender)
        try:
            task, _event_id, _wake_kind = queue.append_event_note(
                task_id,
                sender=body.sender,
                note=body.note,
                enqueue_verification=True,
                wake_agent=True,
            )
        except TaskError as exc:
            msg = str(exc)
            status = 404 if msg.startswith("no such task") else 409
            raise HTTPException(status_code=status, detail=msg) from exc
        result = task_dict(task)
        bus.publish(
            {
                "type": "task.event_note",
                "task": event_task_dict(result),
                "sender": body.sender,
                "note": body.note,
            }
        )
        return result

    @app.post("/tasks/{task_id}/run-waiter/register")
    def register_run_waiter(task_id: str, body: RunWaiterRegisterBody) -> dict[str, Any]:
        try:
            result = queue.prepare_run_waiter(
                task_id,
                worker_id=body.worker_id,
                host=body.host,
                reason=body.reason,
                resume_worktree=body.resume_worktree,
                command=body.command,
                kind=body.kind,
                delegation=body.delegation,
                release_exclusive=body.release_exclusive,
            )
        except TaskError as exc:
            msg = str(exc)
            status = 404 if msg.startswith("no such task") else 409
            raise HTTPException(status_code=status, detail=msg) from exc
        # Can move a task from `started` to `suspended` and updates
        # `updated_at`: publish a content-free wake so the agent-dispatch
        # relay's `--subscribe` fast path treats it as a trigger for a full
        # re-fetch.
        bus.publish({"type": "task.run_waiter_registered", "task_id": task_id})
        return result

    @app.get("/tasks/{task_id}/run-waiter/preparation/{preparation_id}")
    def delegated_preparation(task_id: str, preparation_id: str) -> dict[str, Any]:
        return {"waiter": queue.find_delegated_preparation(task_id, preparation_id),
                "coordinator_id": queue.run_waiter_coordinator_id()}

    @app.post("/tasks/{task_id}/run-waiter/arm")
    def arm_run_waiter(task_id: str, body: RunWaiterArmBody | DelegatedArmBody) -> dict[str, Any]:
        try:
            waiter = queue.arm_run_waiter(
                task_id,
                **body.model_dump(),
            )
        except TaskError as exc:
            msg = str(exc)
            status = 404 if msg.startswith("no such task") else 409
            raise HTTPException(status_code=status, detail=msg) from exc
        return {"accepted": waiter is not None, "waiter": waiter}

    @app.post("/tasks/{task_id}/run-waiter/finish")
    def finish_run_waiter(task_id: str, body: RunWaiterFinishBody | DelegatedFinishBody) -> dict[str, Any]:
        if isinstance(body, DelegatedFinishBody):
            message = (
                "PR watch timed out; re-check the external state before continuing."
                if body.event["timed_out"] else
                "PR watch observed: " + ", ".join(body.event["transitions"]) + ". Re-check current PR state."
            )
            kwargs: dict[str, Any] = {"generation": body.generation, "delegation": body.delegation,
                      "event": body.event, "message": message}
        else:
            kwargs = body.model_dump()
        try:
            waiter = queue.retire_run_waiter_with_wake(
                task_id, **kwargs, reason="waiter completed", sender="agent-dispatch-hibernate",
            )
        except (TaskError, ValueError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"accepted": waiter is not None, "waiter": waiter}

    @app.get("/tasks/{task_id}/run-waiter/{generation}/claim-status")
    def run_waiter_claim_status(task_id: str, generation: int) -> dict[str, Any]:
        from . import waiter_claim_status

        try:
            snapshot = waiter_claim_status.read_snapshot(queue, task_id, generation)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "exists": bool(snapshot["task_exists"]),
            "waiter_claim_status": snapshot,
        }

    @app.post("/tasks/{task_id}/run-waiter/abort")
    def abort_run_waiter(task_id: str, body: RunWaiterAbortBody) -> dict[str, Any]:
        if body.wake:
            waiter = queue.abort_preparing_run_waiter(
                task_id,
                generation=body.generation,
                reason="waiter failed before arming",
                message=body.message,
                sender="agent-dispatch-hibernate",
            )
        else:
            waiter = queue.cancel_preparing_run_waiter(
                task_id,
                generation=body.generation,
                reason="waiter cancelled before arming",
            )
        return {"accepted": waiter is not None, "waiter": waiter}
