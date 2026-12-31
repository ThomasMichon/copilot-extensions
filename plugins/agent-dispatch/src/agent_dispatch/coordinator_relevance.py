"""Provider-first, control-authorized relevance for effective local sources."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict
import os
from typing import Any, Iterator, Literal, cast

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from .coordinator_auth import ControlTokenLike, _make_control_auth
from .coordinator_task_views import _event_task_dict
from .queue import TaskQueue
from .queue_records import TaskError
from .queue_common import CompletionOutcome
from .queue_relevance_registration import RelevanceAdmission, RelevanceRegistration
from .registrar_discovery import RegistrarSources
from .relevance_source import RelevanceSource
from .task_relevance_contract import RELEVANCE_PATH, RELEVANCE_PROTOCOL, relevance_contract


class RelevanceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = Field(strict=True, ge=1, le=1)
    registration_id: str = Field(min_length=1, max_length=4096)
    registration_revision: int = Field(strict=True, ge=0, le=2**63 - 1)
    effective_revision: str | None = Field(default=None, min_length=1, max_length=4096)
    request_id: str = Field(min_length=1, max_length=4096)
    expected_generation: int = Field(strict=True, ge=0, le=2**63 - 1)
    expected_revision: int = Field(strict=True, ge=0, le=2**63 - 1)
    verdict: Literal["needed", "obsolete", "unknown"]
    reason: str = Field(min_length=1, max_length=4096)
    observation_ref: str = Field(min_length=1, max_length=4096)


@contextmanager
def local_policy() -> Iterator[tuple[str, str, frozenset[str]]]:
    from . import config, overrides, remote_dispatch

    machine = remote_dispatch.local_machine()
    if not machine:
        raise TaskError("relevance executing machine is unavailable")
    env = os.environ.get("AGENT_DISPATCH_ENV") or "default"
    with overrides.locked_overrides(config.overrides_path()) as policy:
        yield machine, env, frozenset(overrides.overridden_off_ids(policy))


def publish_task_transition(queue: TaskQueue, bus: Any, outcome: CompletionOutcome) -> None:
    """Run the normal terminal-transition side effects for one committed outcome."""
    from . import telemetry
    from .handoff_claim_release import release_if_handoff

    task = asdict(outcome.task)
    release_if_handoff(task, cancel_pending=True, queue=queue)
    event_task = _event_task_dict(task)
    bus.publish({"type": outcome.event_type, "task": event_task})
    telemetry.emit_for(bus, telemetry.task_lifecycle_event(cast(str, outcome.event_type), event_task))


def register_relevance_routes(
    app: FastAPI, queue: TaskQueue, *, control_token: ControlTokenLike,
    sources: RegistrarSources | None = None,
) -> None:
    source = RelevanceSource(sources)
    auth = _make_control_auth(
        control_token or None, lambda *_args: None, operation="task_relevance",
        code_prefix="relevance_control",
    )
    dependencies = [Depends(auth)]

    def envelope(result: dict[str, Any]) -> dict[str, Any]:
        return {"protocol": RELEVANCE_PROTOCOL, "version": 1, "result": result}

    def transition(outcome: CompletionOutcome) -> None:
        publish_task_transition(queue, app.state.bus, outcome)

    @app.get(f"{RELEVANCE_PATH}/contract", dependencies=dependencies)
    def contract(request: Request) -> dict[str, Any]:
        return relevance_contract(
            control_token,
            local_os_control=bool(getattr(request.app.state, "local_control_ipc", False)),
        )

    @app.get(f"{RELEVANCE_PATH}/tasks/{{task_id}}", dependencies=dependencies)
    def snapshot(task_id: str, registration_id: str) -> dict[str, Any]:
        try:
            with local_policy() as (machine, env, disabled):
                result = queue.relevance_snapshot(
                    task_id, registration=RelevanceRegistration(registration_id, machine, env),
                    disabled_ids=disabled,
                    registration_admission=source.prepare(),
                )
        except (TaskError, OSError, ValueError, TimeoutError) as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        return envelope(result)

    @app.post(f"{RELEVANCE_PATH}/tasks/{{task_id}}", dependencies=dependencies, response_model=None)
    def reconcile(task_id: str, body: RelevanceBody, request: Request) -> dict[str, Any] | JSONResponse:
        return decide(task_id, body, request, source.prepare())

    def decide(
        task_id: str, body: RelevanceBody, request: Request, admission: RelevanceAdmission,
    ) -> dict[str, Any] | JSONResponse:
        gate = request.app.state.drain_gate
        try:
            with gate.track_claim():
                if gate.draining:
                    raise TaskError("relevance decisions are inhibited while draining")
                with local_policy() as (machine, env, disabled):
                    result = queue.reconcile_task_relevance(
                        task_id, request_id=body.request_id,
                        scope=RelevanceRegistration(
                            body.registration_id, machine, env, body.registration_revision,
                            body.effective_revision,
                        ),
                        expected_generation=body.expected_generation,
                        expected_revision=body.expected_revision, verdict=body.verdict,
                        reason=body.reason, observation_ref=body.observation_ref,
                        reporter=f"registration:{body.registration_id}", disabled_ids=disabled,
                        on_transition=transition,
                        registration_admission=admission,
                    )
        except (TaskError, OSError, ValueError, TimeoutError) as exc:
            # The synchronous decision has finished. Only its atomic receipt
            # can distinguish a rejected write from a post-commit callback error.
            accepted: dict[str, Any] | bool | None
            try:
                accepted = queue.relevance_receipt(
                    task_id, body.request_id, registration_id=body.registration_id,
                )
            except (TaskError, OSError, ValueError, TimeoutError):
                accepted = True
            if accepted is None:
                return JSONResponse(status_code=409, content={
                    "detail": str(exc),
                    "relevance_rejection": {
                        "code": "relevance_not_accepted", "task_id": task_id,
                        "request_id": body.request_id, "message": str(exc),
                    },
                })
            raise HTTPException(409, detail=str(exc)) from exc
        return envelope(result)

    from .coordinator_relevance_batch import register_batch_routes

    register_batch_routes(
        app, queue, dependencies=dependencies, source=source, decide=decide,
        envelope=envelope, policy=local_policy,
    )

    from .coordinator_relevance_finalize_first import register_finalize_first_routes

    register_finalize_first_routes(app, queue, dependencies=dependencies, transition=transition)

    @app.get(
        f"{RELEVANCE_PATH}/tasks/{{task_id}}/receipts/{{request_id:path}}",
        dependencies=dependencies,
    )
    def receipt(task_id: str, request_id: str, registration_id: str) -> dict[str, Any]:
        try:
            result = queue.relevance_receipt(
                task_id, request_id, registration_id=registration_id,
            )
        except TaskError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        if result is None:
            raise HTTPException(404, detail="no such relevance receipt")
        return envelope(result)
