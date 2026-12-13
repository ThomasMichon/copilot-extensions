"""Coordinator HTTP route for drain-gated, revision-CAS emitter update-steering."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, HTTPException, Request

from .coordinator_task_models import EmitterSteerBody
from .queue import TaskQueue
from .queue_common import CompletionOutcome, Task
from .queue_emitter_steer import lookup_emitter_observation_receipt
from .queue_records import TaskError
from .steering import steer_wake_message


def register_emitter_steer_route(
    app: FastAPI,
    queue: TaskQueue,
    guard: Callable[[Callable[[], Task | CompletionOutcome], str | None], dict[str, Any]],
) -> None:
    """Mount the dedicated drain-gated guarded emitter update-steer endpoint on ``app``."""

    @app.post("/tasks/{task_id}/steer/emitter")
    def emitter_steer(task_id: str, body: EmitterSteerBody, request: Request) -> dict[str, Any]:
        gate = request.app.state.drain_gate
        request_id = body.idempotency_key.strip()
        message = steer_wake_message(task_id, body.message)
        with gate.track_claim():
            if gate.draining:
                raise HTTPException(
                    status_code=503, detail="coordinator is draining; retry after cutover"
                )
            task = guard(
                lambda: queue.submit_emitter_steer_outcome(
                    task_id,
                    fields=body.fields,
                    idempotency_key=request_id,
                    expected_candidate_digest=body.expected_candidate_digest,
                    expected_candidate_revision=body.expected_candidate_revision,
                    expected_repo=body.expected_repo,
                    expected_source=body.expected_source,
                    expected_origin_ref=body.expected_origin_ref,
                    expected_dedup_key=body.expected_dedup_key,
                    sender=body.sender,
                    wake_message=message,
                    prompt=body.prompt,
                    payload_inline=body.payload_inline,
                    payload_ref=body.payload_ref,
                ),
                None,
            )
        try:
            receipt = queue.steer_receipt(task_id, request_id)
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if receipt is None:
            receipt = lookup_emitter_observation_receipt(queue, task_id, request_id)
        if receipt is None:
            raise HTTPException(
                status_code=409, detail="steering acceptance receipt is unavailable"
            )
        return {
            **task,
            "steer_receipt": receipt,
            "steer_woken": None,
            "steer_wake_status": receipt["wake_status"],
        }
