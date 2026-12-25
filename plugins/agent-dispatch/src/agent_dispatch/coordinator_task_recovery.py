"""Operator recovery routes, separate from worker-scoped lifecycle authority."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .control_authority import as_control_authority
from .coordinator_auth import ControlTokenLike, _make_control_auth
from .events import EventBus
from .legacy_waiter_preview import OWNER_PATTERN, OriginalWaiterClaim, preview
from .queue import TaskQueue
from .queue_records import TaskError

RECOVERY_CONTRACT = {
    "protocol": "task_recovery/v1",
    "operations": [
        "detach_agent", "reset_proposed", "reset_queued", "reconcile_wake", "settle_wake",
        "legacy_waiter_preview",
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


class LegacyWaiterPreviewBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner_ref: str = Field(strict=True, min_length=1, max_length=386, pattern=OWNER_PATTERN)
    original: OriginalWaiterClaim | None = None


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

    @app.post(
        "/tasks/{task_id}/legacy-waiter-preview/{generation}", dependencies=[Depends(control)],
    )
    def legacy_waiter_preview(
        task_id: str, generation: int, body: LegacyWaiterPreviewBody,
    ) -> dict[str, Any]:
        try:
            return preview(queue, task_id, generation, body.owner_ref, body.original)
        except TaskError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
