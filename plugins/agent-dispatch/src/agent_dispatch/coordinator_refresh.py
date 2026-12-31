"""Coordinator HTTP routes for cooperative Pass-1 runtime & guidance refresh."""

from __future__ import annotations

import threading
import weakref
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from .core_v2.models import LeaseOwnershipError, TaskStoreError
from .core_v2.store import TaskStoreV2
from .core_v2.store_refresh import DEFAULT_REFRESH_GRACE_SECONDS
from .epoch_task_queue import EpochTaskQueue
from .events import EventBus
from .queue import TaskQueue
from .queue_writer_epoch import WriterEpochRefused
from .task_authority import resolve_task_authority


_REFRESH_ID_PATTERN = r"^[A-Za-z0-9._:-]+$"


class RefreshRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="runtime/guidance refresh", min_length=1, max_length=500)
    grace_seconds: float = Field(default=DEFAULT_REFRESH_GRACE_SECONDS, gt=0, le=86400)
    request_id: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=_REFRESH_ID_PATTERN
    )
    sender: str = Field(default="operator", min_length=1, max_length=128)
    dry_run: bool = False


class SuspendForUpdateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: str | None = Field(default=None, min_length=1, max_length=256)
    refresh_id: str = Field(min_length=1, max_length=128, pattern=_REFRESH_ID_PATTERN)
    reason: str = Field(default="ready for runtime/guidance refresh", min_length=1, max_length=500)
    expected_attempt: int | None = Field(default=None, ge=0)
    expected_attachment_id: int | None = Field(default=None, ge=1)


def register_refresh_routes(app: FastAPI, queue: TaskQueue, bus: EventBus) -> None:
    """Register cooperative runtime/guidance refresh routes backed by a single coordinator-lifetime ``TaskStoreV2``."""
    store_lock = threading.Lock()
    store_holder: list[TaskStoreV2] = []
    writer_epoch = queue.writer_epoch if isinstance(queue, EpochTaskQueue) else None

    def _get_store() -> TaskStoreV2:
        with store_lock:
            if not store_holder:
                store_holder.append(TaskStoreV2(queue.db_path, writer_epoch=writer_epoch))
            return store_holder[0]

    def _close_store(holder: list[TaskStoreV2]) -> None:
        if holder:
            holder[0].close()
            holder.clear()

    weakref.finalize(app, _close_store, store_holder)

    @app.post("/tasks/{task_id}/refresh")
    def request_refresh(task_id: str, body: RefreshRequestBody) -> dict[str, Any]:
        try:
            v2_store = _get_store()
            if body.dry_run:
                return v2_store.preview_cooperative_refresh(
                    task_id,
                    reason=body.reason,
                    grace_seconds=body.grace_seconds,
                    request_id=body.request_id,
                )
            req = v2_store.request_cooperative_refresh(
                task_id,
                reason=body.reason,
                grace_seconds=body.grace_seconds,
                request_id=body.request_id,
                sender=body.sender,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except (TaskStoreError, LeaseOwnershipError, WriterEpochRefused) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        result = req.to_dict()
        bus.publish({"type": "task.refresh_requested", **result})
        return result

    @app.get("/tasks/{task_id}/refresh")
    def get_refresh(task_id: str) -> dict[str, Any]:
        try:
            req = _get_store().get_refresh_request(task_id)
        except WriterEpochRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        if req is None:
            raise HTTPException(status_code=404, detail=f"no refresh request for task {task_id!r}")
        return req.to_dict()

    @app.post("/tasks/{task_id}/suspend-for-update")
    def suspend_for_update(
        task_id: str, body: SuspendForUpdateBody, request: Request
    ) -> dict[str, Any]:
        try:
            fencing_guard = getattr(request.app.state, "task_fencing_guard", None)
            worker_id, _ = resolve_task_authority(
                request, queue, fencing_guard, task_id, body.worker_id
            )
            scope = getattr(request.state, "task_scope", None)
            task, req = _get_store().acknowledge_refresh_update(
                task_id,
                worker_id,
                refresh_id=body.refresh_id,
                reason=body.reason,
                expected_attempt=body.expected_attempt,
                expected_attachment_id=body.expected_attachment_id,
                expected_owner=scope.worker_id if scope is not None else None,
                expected_owner_session_id=scope.owner_session_id if scope is not None else None,
                expected_generation=scope.generation if scope is not None else None,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from None
        except (TaskStoreError, LeaseOwnershipError, WriterEpochRefused) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None
        payload: dict[str, Any] = {
            "task_id": task.id,
            "status": task.status.value,
            "monitor_kind": task.monitor_kind,
            "suspend_reason": task.suspend_reason,
            "refresh": req.to_dict(),
        }
        bus.publish({"type": "task.suspended_for_update", **payload})
        return payload
