"""Coordinator HTTP routes for cooperative Pass-1 runtime & guidance refresh."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .core_v2.models import LeaseOwnershipError, TaskStoreError
from .core_v2.store import TaskStoreV2
from .core_v2.store_refresh import DEFAULT_REFRESH_GRACE_SECONDS
from .events import EventBus
from .queue import TaskQueue
from .task_authority import resolve_task_authority


class RefreshRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="runtime/guidance refresh", min_length=1, max_length=500)
    grace_seconds: float = Field(default=DEFAULT_REFRESH_GRACE_SECONDS, gt=0, le=86400)
    request_id: str | None = Field(default=None, min_length=1, max_length=128)
    sender: str = Field(default="operator", min_length=1, max_length=128)
    dry_run: bool = False


class SuspendForUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: str | None = Field(default=None, min_length=1, max_length=256)
    refresh_id: str = Field(min_length=1, max_length=128)
    reason: str = Field(default="ready for runtime/guidance refresh", min_length=1, max_length=500)
    expected_attempt: int | None = Field(default=None, ge=0)
    expected_attachment_id: int | None = Field(default=None, ge=1)


def register_refresh_routes(app: FastAPI, queue: TaskQueue, bus: EventBus) -> None:
    """Register cooperative runtime/guidance refresh routes backed by ``TaskStoreV2``."""

    def _v2_store() -> TaskStoreV2:
        return TaskStoreV2(queue.db_path)

    @app.post("/tasks/{task_id}/refresh")
    def request_refresh(task_id: str, body: RefreshRequestBody) -> dict[str, Any]:
        store = _v2_store()
        try:
            if body.dry_run:
                return store.preview_cooperative_refresh(
                    task_id,
                    reason=body.reason,
                    grace_seconds=body.grace_seconds,
                    request_id=body.request_id,
                )
            req = store.request_cooperative_refresh(
                task_id,
                reason=body.reason,
                grace_seconds=body.grace_seconds,
                request_id=body.request_id,
                sender=body.sender,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except (TaskStoreError, LeaseOwnershipError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        finally:
            store.close()
        result = req.to_dict()
        bus.publish({"type": "task.refresh_requested", **result})
        return result

    @app.get("/tasks/{task_id}/refresh")
    def get_refresh(task_id: str) -> dict[str, Any]:
        store = _v2_store()
        try:
            req = store.get_refresh_request(task_id)
        finally:
            store.close()
        if req is None:
            raise HTTPException(status_code=404, detail=f"no refresh request for task {task_id!r}")
        return req.to_dict()

    @app.post("/tasks/{task_id}/suspend-for-update")
    def suspend_for_update(
        task_id: str, body: SuspendForUpdateBody, request: Request
    ) -> dict[str, Any]:
        fencing_guard = getattr(request.app.state, "task_fencing_guard", None)
        worker_id, _ = resolve_task_authority(
            request, queue, fencing_guard, task_id, body.worker_id
        )
        store = _v2_store()
        try:
            task, req = store.acknowledge_refresh_update(
                task_id,
                worker_id,
                refresh_id=body.refresh_id,
                reason=body.reason,
                expected_attempt=body.expected_attempt,
                expected_attachment_id=body.expected_attachment_id,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except (TaskStoreError, LeaseOwnershipError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        finally:
            store.close()
        payload: dict[str, Any] = {
            "task_id": task.id,
            "status": task.status.value,
            "monitor_kind": task.monitor_kind,
            "suspend_reason": task.suspend_reason,
            "refresh": req.to_dict(),
        }
        bus.publish({"type": "task.suspended_for_update", **payload})
        return payload
