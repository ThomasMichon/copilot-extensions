"""Coordinator HTTP routes for worktree-level "slow chat" steering cards."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from .events import EventBus
from .queue_records import TaskError
from .queue_worktree_steering import WorktreeSteerStore
from .queue_writer_epoch import WriterEpochRefused


class PostWorktreeSteerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    machine: str
    card: dict[str, Any]
    posture: str = "suspended_idle"
    task_id: str | None = None
    sender: str = ""
    supersede: bool = False
    request_id: str | None = None


class WorktreeSteerDraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    machine: str
    fields: dict[str, Any] = Field(default_factory=dict)
    expected_revision: str
    expected_draft_revision: int


class ClearWorktreeSteerDraftBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    machine: str
    expected_revision: str
    expected_draft_revision: int


class SubmitWorktreeSteerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    machine: str
    fields: dict[str, Any] = Field(default_factory=dict)
    expected_revision: str
    sender: str = ""
    request_id: str | None = None
    wake: bool = True


class TakeWorktreeSteerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    machine: str
    consumer: str = ""
    request_id: str | None = None
    steer_id: str | None = None
    expected_revision: str | None = None


class WithdrawWorktreeSteerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo: str
    machine: str
    expected_revision: str
    reason: str = ""
    request_id: str | None = None


def _http_error(exc: TaskError) -> HTTPException:
    msg = str(exc)
    if isinstance(exc, WriterEpochRefused):
        return HTTPException(status_code=409, detail=msg)
    if msg.startswith("no active steering") or msg.startswith("no answered steering"):
        return HTTPException(status_code=404, detail=msg)
    if (
        "already has an active steering request" in msg
        or "changed;" in msg
        or "already used for a different" in msg
    ):
        return HTTPException(status_code=409, detail=msg)
    return HTTPException(status_code=400, detail=msg)


def register_worktree_steering_routes(
    app: FastAPI,
    store: WorktreeSteerStore,
    bus: EventBus,
) -> None:
    app.state.worktree_steers = store

    def _emit(event_type: str, record: dict[str, Any]) -> None:
        bus.publish(
            {
                "type": event_type,
                "worktree_steer": {
                    "id": record["id"],
                    "worktree_id": record["worktree_id"],
                    "machine": record["machine"],
                    "repo": record["repo"],
                    "status": record["status"],
                    "posture": record["posture"],
                    "steering_revision": record["steering_revision"],
                    "card_draft_revision": record["card_draft_revision"],
                },
            }
        )

    @app.get("/worktree-steers")
    def list_worktree_steers(
        status: str | None = "awaiting_steer",
        machine: str | None = None,
        repo: str | None = None,
        worktree_id: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        try:
            return store.list_worktree_steers(
                status=status,
                machine=machine,
                repo=repo,
                worktree_id=worktree_id,
                limit=limit,
            )
        except TaskError as exc:
            raise _http_error(exc) from exc

    @app.get("/worktree-steers/{worktree_id}")
    def get_worktree_steer(
        worktree_id: str,
        repo: str,
        machine: str,
        steer_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            rec = store.get_worktree_steer(
                worktree_id, repo=repo, machine=machine, steer_id=steer_id
            )
        except TaskError as exc:
            raise _http_error(exc) from exc
        if rec is None:
            raise HTTPException(
                status_code=404,
                detail=f"no steering request for worktree {worktree_id!r}",
            )
        return rec

    @app.post("/worktree-steers/{worktree_id}")
    def post_worktree_steer(
        worktree_id: str,
        body: PostWorktreeSteerBody,
    ) -> dict[str, Any]:
        try:
            rec = store.post_worktree_steer(
                worktree_id,
                repo=body.repo,
                card=body.card,
                posture=body.posture,
                machine=body.machine,
                task_id=body.task_id,
                sender=body.sender,
                supersede=body.supersede,
                request_id=body.request_id,
            )
        except TaskError as exc:
            raise _http_error(exc) from exc
        if not rec.get("idempotent_replay"):
            _emit("worktree_steer.posted", rec)
        return rec

    @app.put("/worktree-steers/{worktree_id}/draft")
    def save_worktree_steer_draft(
        worktree_id: str,
        body: WorktreeSteerDraftBody,
    ) -> dict[str, Any]:
        try:
            rec = store.save_worktree_steer_draft(
                worktree_id,
                repo=body.repo,
                fields=body.fields,
                expected_revision=body.expected_revision,
                expected_draft_revision=body.expected_draft_revision,
                machine=body.machine,
            )
        except TaskError as exc:
            raise _http_error(exc) from exc
        _emit("worktree_steer.draft_saved", rec)
        return rec

    @app.post("/worktree-steers/{worktree_id}/draft/clear")
    def clear_worktree_steer_draft(
        worktree_id: str,
        body: ClearWorktreeSteerDraftBody,
    ) -> dict[str, Any]:
        try:
            rec = store.clear_worktree_steer_draft(
                worktree_id,
                repo=body.repo,
                expected_revision=body.expected_revision,
                expected_draft_revision=body.expected_draft_revision,
                machine=body.machine,
            )
        except TaskError as exc:
            raise _http_error(exc) from exc
        _emit("worktree_steer.draft_cleared", rec)
        return rec

    @app.post("/worktree-steers/{worktree_id}/submit")
    def submit_worktree_steer(
        worktree_id: str,
        body: SubmitWorktreeSteerBody,
    ) -> dict[str, Any]:
        try:
            rec = store.submit_worktree_steer(
                worktree_id,
                repo=body.repo,
                fields=body.fields,
                expected_revision=body.expected_revision,
                machine=body.machine,
                sender=body.sender,
                request_id=body.request_id,
                wake=body.wake,
            )
        except TaskError as exc:
            raise _http_error(exc) from exc
        if not rec.get("idempotent_replay"):
            _emit("worktree_steer.submitted", rec)
        return rec

    @app.post("/worktree-steers/{worktree_id}/take")
    def take_worktree_steer(
        worktree_id: str,
        body: TakeWorktreeSteerBody,
    ) -> dict[str, Any]:
        try:
            rec = store.take_worktree_steer(
                worktree_id,
                repo=body.repo,
                machine=body.machine,
                consumer=body.consumer,
                request_id=body.request_id,
                steer_id=body.steer_id,
                expected_revision=body.expected_revision,
            )
        except TaskError as exc:
            raise _http_error(exc) from exc
        if not rec.get("idempotent_replay"):
            _emit("worktree_steer.consumed", rec)
        return rec

    @app.post("/worktree-steers/{worktree_id}/withdraw")
    def withdraw_worktree_steer(
        worktree_id: str,
        body: WithdrawWorktreeSteerBody,
    ) -> dict[str, Any]:
        try:
            rec = store.withdraw_worktree_steer(
                worktree_id,
                repo=body.repo,
                expected_revision=body.expected_revision,
                machine=body.machine,
                reason=body.reason,
                request_id=body.request_id,
            )
        except TaskError as exc:
            raise _http_error(exc) from exc
        if not rec.get("idempotent_replay"):
            _emit("worktree_steer.withdrawn", rec)
        return rec
