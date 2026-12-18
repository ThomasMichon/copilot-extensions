"""Operator recovery routes, separate from worker-scoped lifecycle authority."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from .control_authority import as_control_authority
from .coordinator_auth import ControlTokenLike, _make_control_auth
from .events import EventBus
from .queue import TaskQueue
from .queue_records import TaskError
from .waiter_claim_receipt import OriginalWaiterClaim

RECOVERY_CONTRACT = {
    "protocol": "task_recovery/v1",
    "operations": [
        "detach_agent", "reset_proposed", "reset_queued", "reconcile_wake", "settle_wake",
        "legacy_waiter_closeout",
    ],
}


class RecoveryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: str = Field(strict=True, min_length=1, max_length=128)
    request_id: str = Field(strict=True, min_length=1, max_length=256)
    actor: str = Field(strict=True, min_length=1, max_length=256)
    reason: str = Field(strict=True, min_length=1, max_length=4096)


class ReconcileWakeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outbox: Literal["wake_outbox", "run_waiter_wakes"]
    wake_id: str = Field(strict=True, min_length=1, max_length=1024)
    expected_revision: str = Field(strict=True, min_length=1, max_length=128)
    actor: str = Field(strict=True, min_length=1, max_length=256)
    reason: str = Field(strict=True, min_length=1, max_length=4096)
    settle_native_send: bool = Field(default=False, strict=True)


class LegacyWaiterPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_ref: str = Field(strict=True, min_length=1, max_length=386)
    original: OriginalWaiterClaim


class LegacyWaiterAttestation(LegacyWaiterPreview):
    queue_identity: str = Field(strict=True, pattern=r"^[a-f0-9]{32}$")
    expected_revision: str = Field(strict=True, pattern=r"^[a-f0-9]{64}$")
    actor: str = Field(strict=True, min_length=1, max_length=256)
    reason: str = Field(strict=True, min_length=1, max_length=4096)
    operator_attestation: bool = Field(strict=True)


def register_task_recovery_routes(
    app: FastAPI, queue: TaskQueue, bus: EventBus, *, control_token: ControlTokenLike,
) -> None:
    control = _make_control_auth(
        control_token, lambda kind, detail: bus.publish({"type": kind, **detail}),
        operation="task_recovery", rejection_event="task.recovery_rejected",
        code_prefix="task_recovery",
        unavailable_message="task recovery requires configured control authority",
        forbidden_message="task recovery requires control authority",
    )

    @app.get("/tasks/{task_id}/diagnostics")
    def diagnostics(task_id: str) -> dict[str, Any]:
        try:
            return {
                **queue.task_diagnostics(task_id),
                "authority": {
                    "recovery_control_configured": as_control_authority(control_token).configured,
                    "required": "coordinator control authority",
                },
            }
        except TaskError as exc:
            raise HTTPException(404, detail=str(exc)) from exc

    @app.post("/tasks/{task_id}/recovery/{operation}", dependencies=[Depends(control)])
    def recover(
        task_id: str, operation: Literal["detach_agent", "reset_proposed", "reset_queued"],
        body: RecoveryBody,
    ) -> dict[str, Any]:
        try:
            result = queue.recover_task(task_id, operation=operation, **body.model_dump())
        except TaskError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        if not result["replayed"]:
            bus.publish({"type": "task.recovered", **result})
        return result

    @app.post("/tasks/{task_id}/wakes/reconcile", dependencies=[Depends(control)])
    def reconcile(task_id: str, body: ReconcileWakeBody) -> dict[str, Any]:
        from .task_wake_recovery import reconcile_wake
        try:
            result = reconcile_wake(queue, task_id, **body.model_dump())
        except TaskError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        if not result["replayed"]:
            bus.publish({"type": "task.wake_reconciled", **result})
        return result

    @app.get("/tasks/{task_id}/legacy-waiter-closeout/{generation}", dependencies=[Depends(control)])
    def waiter_closeout_status(
        task_id: str, generation: int, owner_ref: str = Query(min_length=1, max_length=386),
    ) -> dict[str, Any]:
        from .legacy_waiter_closeout import inspect
        from .waiter_claim_owner import WorktreesWaiterClaims

        try:
            return inspect(queue, task_id, generation, owner_ref, claims=WorktreesWaiterClaims())
        except TaskError as exc:
            raise HTTPException(409, detail=str(exc)) from exc

    @app.post(
        "/tasks/{task_id}/legacy-waiter-closeout/{generation}/preview",
        dependencies=[Depends(control)],
    )
    def preview_waiter_closeout(
        task_id: str, generation: int, body: LegacyWaiterPreview,
    ) -> dict[str, Any]:
        from .legacy_waiter_closeout import inspect
        from .waiter_claim_owner import WorktreesWaiterClaims

        try:
            return inspect(queue, task_id, generation, body.owner_ref,
                           claims=WorktreesWaiterClaims(), original=body.original)
        except TaskError as exc:
            raise HTTPException(409, detail=str(exc)) from exc

    @app.post("/tasks/{task_id}/legacy-waiter-closeout/{generation}", dependencies=[Depends(control)])
    def attest_waiter_closeout(
        task_id: str, generation: int, body: LegacyWaiterAttestation,
    ) -> dict[str, Any]:
        from .legacy_waiter_closeout import attest
        from .waiter_claim_owner import WorktreesWaiterClaims

        gate = app.state.drain_gate
        try:
            with gate.track_claim():
                if not getattr(app.state, "legacy_waiter_closeout_enabled", False) or gate.draining:
                    raise HTTPException(503, detail="coordinator cleanup drainer is not accepting work")
                return attest(
                    queue, task_id, generation,
                    **body.model_dump(exclude={"original"}),
                    claims=WorktreesWaiterClaims(),
                    original=body.original,
                    check_current=lambda: not gate.draining,
                )
        except TaskError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
