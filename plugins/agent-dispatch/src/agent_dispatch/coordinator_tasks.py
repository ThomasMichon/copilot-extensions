"""Coordinator task CRUD, claim, and governance routes."""

from __future__ import annotations

import asyncio
import hashlib
import platform
from collections.abc import Callable, Iterable
from dataclasses import asdict
from typing import Any
import uuid

from fastapi import Depends, FastAPI, HTTPException, Query, Request

from . import telemetry
from . import emission_trace
from .assignment_workspace import AssignmentWorkspace
from .coordinator_auth import ControlTokenLike, _make_control_auth
from .coordinator_categories import CategorySelection, register_category_routes
from .coordinator_loops import DrainGate, DrainRequest
from .coordinator_pool_decline import enrich_task
from .task_obligations import enrich_task_detail
from .coordinator_task_models import (
    AbandonBody, ActivityBody, AssignmentWorkspaceBody, CardBody, CardDraftBody,
    ClaimBody, CompleteBody, ConfirmBody, CreateBody, GuardedCardDraftBody,
    HoldBody, OwnerSessionBody, ProducerScopeHandoffBody, ProgressBody, ReleaseBody,
    ReopenBody, ResetBody, ResumeBody, ScopedCardDraftBody, ScopedSteerBody,
    StartBody, SteerBody, SteerTakeBody, SuspendBody, UnexcludeBody, UnholdBody,
    WorkerBody, YieldBody,
)
from .coordinator_task_views import _bulk_task_dict, _event_task_dict, _task_dict
from .coordinator_verification import register_verification_routes
from .events import EventBus
from .lease import FencingGuard
from .queue import TaskQueue
from .queue_common import CompletionOutcome, ResultTooLargeError, ResultValidationError, Task, worker_id_for
from .queue_producer_fences import ProducerFenceError, ProducerScopeValidationError
from .queue_records import TaskError, WorkerAdmissionInhibited
from .task_authority import (
    mint_task_token, register_task_grant_route, resolve_task_authority, start_incarnation,
)
from .coordinator_emitter_steer import register_emitter_steer_route
from .queue_dedup import DedupConflictError
from .queue_emitter_steer import resolve_task_candidate_digest
from .steering import SteeringError, steer_request_fingerprint, steer_wake_message

# Heartbeats and activity still wake subscribers but are not state transitions.
_NO_TELEMETRY_EVENT_TYPES = frozenset({"task.heartbeat", "task.activity_updated"})


def _assignment_workspace(body: AssignmentWorkspaceBody) -> AssignmentWorkspace:
    return AssignmentWorkspace.from_dict(body.model_dump())


def _draft_scope(queue: TaskQueue) -> dict[str, Any]:
    from .install_paths import install_dir, normalized_path
    return {
        "queue": queue.run_waiter_coordinator_id(),
        "installation": hashlib.sha256(normalized_path(install_dir()).encode()).hexdigest(),
        "machine": platform.node().casefold(),
    }


def _run_waiter_summary(queue: TaskQueue, task_id: str) -> dict[str, Any] | None:
    """The active `run --detach` waiter for a task, trimmed to what a
    caller (the Tasks board, a claim-status callback, `agent-dispatch show`)
    actually needs to explain *why* a suspended task is suspended: the exact
    blocking-wait command, when it was armed, and its state. Returns ``None``
    when no waiter is currently active (including for a task that was never
    suspended via `run --detach` at all -- e.g. a plain operator suspend)."""
    waiter = queue.get_active_run_waiter(task_id)
    if waiter is None:
        return None
    from .queue_run_waiter_records import run_waiter_summary
    return run_waiter_summary(waiter)


def _task_with_spawn_dict(queue: TaskQueue, task: Task) -> dict[str, Any]:
    result = _task_dict(task)
    result["draft_scope"] = _draft_scope(queue)
    latest = queue.latest_reservation(task.id)
    if latest is not None:
        result["spawn_reservation"] = asdict(latest)
    run_waiter = _run_waiter_summary(queue, task.id)
    if run_waiter is not None:
        result["run_waiter"] = run_waiter
    return enrich_task(queue, task.id, result)


def register_task_routes(
    app: FastAPI,
    queue: TaskQueue,
    bus: EventBus,
    *,
    control_token: ControlTokenLike,
    resolve_owner_session_id: Callable[[str | None], str | None],
    fencing_guard: FencingGuard | None = None,
) -> None:
    emission_trace.start()
    register_task_grant_route(app, queue, control_token, fencing_guard, bus)
    from .coordinator_task_recovery import register_task_recovery_routes
    register_task_recovery_routes(app, queue, bus, control_token=control_token)
    from .acquisition_receipts import register_routes
    register_routes(app, queue)
    from .coordinator_handoff_claim import register_routes as register_handoff_claim_routes
    register_handoff_claim_routes(app, queue, bus, control_token=control_token)
    register_category_routes(app, queue, control_token=control_token,
                             emit=lambda kind, data: bus.publish({"type": kind, **data}))
    def _require(task: Task | None) -> Task:
        if task is None:
            raise HTTPException(status_code=404, detail="no such task")
        return task

    def _bulk_tasks(tasks: Iterable[Task]) -> list[dict[str, Any]]:
        scope = _draft_scope(queue)
        return [_bulk_task_dict(task, scope) for task in tasks]

    from .admission_page import register as register_admission_page
    register_admission_page(app, queue, _bulk_tasks)

    def _resolve_task_authority(
        request: Request,
        task_id: str,
        worker_id: str | None,
        owner_session_id: str | None = None,
    ) -> tuple[str | None, str | None]:
        return resolve_task_authority(
            request, queue, fencing_guard, task_id, worker_id, owner_session_id
        )

    def _scoped_generation(request: Request, fallback: int | None = None) -> int | None:
        scope = getattr(request.state, "task_scope", None)
        return scope.generation if scope is not None else fallback

    def _emit(event_type: str, task: dict[str, Any]) -> None:
        event_task = _event_task_dict(task)
        bus.publish({"type": event_type, "task": event_task})
        # Heartbeat/activity wake subscribers but are not state transitions.
        if event_type not in _NO_TELEMETRY_EVENT_TYPES:
            telemetry.emit_for(bus, telemetry.task_lifecycle_event(event_type, event_task))

    def _emit_producer_event(event_type: str, detail: dict[str, object]) -> None:
        bus.publish({"type": event_type, "producer_fence": detail})
        telemetry.emit_for(bus, telemetry.producer_fence_event(event_type, detail))

    def _producer_rejection(exc: ProducerFenceError) -> None:
        _emit_producer_event(
            "task.create_rejected", exc.event(operation="create")
        )

    def _guard(op: Callable[[], Task | CompletionOutcome], event_type: str | None = None) -> dict[str, Any]:
        try:
            mutation = op()
            if isinstance(mutation, CompletionOutcome):
                event_type = mutation.event_type
                mutation = mutation.task
            result = _task_dict(mutation)
        except ResultTooLargeError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except ResultValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except TaskError as exc:
            msg = str(exc)
            status = 404 if msg.startswith("no such task") else 409
            raise HTTPException(status_code=status, detail=msg) from exc
        if event_type in ("task.submitted", "task.completed", "task.abandoned"):
            # A shared terminal-transition hook: every caller that reaches a
            # genuine (not idempotent-retry) completion or an abandon funnels
            # through this same _guard, whether over HTTP (the CLI's own
            # transport) or an in-process call from an MCP tool
            # (mcp_http.py's dispatch_complete/dispatch_abandon, which call
            # queue.complete_with_outcome/abandon directly, not through this
            # route) -- so this alone does not cover MCP; mcp_http.py wires
            # the same release call itself, right after its own equivalent
            # mutation succeeds.
            from . import handoff_claim_release

            handoff_claim_release.release_if_handoff(
                result, cancel_pending=event_type == "task.abandoned", queue=queue,
            )
        if event_type is not None:
            _emit(event_type, result)
        return result

    from .coordinator_relevance_closeout import register_closeout_routes
    register_closeout_routes(app, queue, guard=_guard)

    @app.get("/producer-scopes/status")
    def producer_scope_status(repo: str, source: str) -> dict[str, Any]:
        try:
            return asdict(queue.producer_scope_status(repo, source))
        except ProducerScopeValidationError as exc:
            raise HTTPException(
                status_code=400, detail=exc.detail(operation="status")
            ) from exc

    @app.post(
        "/producer-scopes/handoff",
        dependencies=[
            Depends(_make_control_auth(control_token, _emit_producer_event))
        ],
    )
    def producer_scope_handoff(body: ProducerScopeHandoffBody) -> dict[str, Any]:
        try:
            transition = queue.handoff_producer_scope(
                body.repo,
                body.source,
                producer_id=body.producer_id,
                expected_generation=body.expected_generation,
                required_label=body.required_label,
            )
        except ProducerScopeValidationError as exc:
            detail = exc.detail(operation="transition")
            _emit_producer_event(
                "producer_scope.transition_rejected",
                {key: value for key, value in detail.items() if key != "message"},
            )
            raise HTTPException(status_code=400, detail=detail) from exc
        except ProducerFenceError as exc:
            detail = exc.detail(operation="transition")
            _emit_producer_event(
                "producer_scope.transition_rejected",
                exc.event(operation="transition"),
            )
            raise HTTPException(status_code=409, detail=detail) from exc
        result = transition.as_dict()
        state = transition.state
        transition_detail: dict[str, object] = {
            "repo": state.scope["repo"],
            "source": state.scope["source"],
            "from_generation": body.expected_generation,
            "to_generation": state.current_generation,
            "active_producer": state.active_producer,
            "replayed": transition.replayed,
        }
        if state.required_label is not None:
            transition_detail["required_label"] = state.required_label
        _emit_producer_event("producer_scope.transitioned", transition_detail)
        return result

    @app.post("/tasks")
    def create(body: CreateBody) -> dict[str, Any]:
        data = body.model_dump()
        proposed = data.pop("proposed")
        try:
            outcome = (
                queue.propose_outcome(**data)
                if proposed
                else queue.create_outcome(**data)
            )
            task = _task_dict(outcome.task)
        except ProducerScopeValidationError as exc:
            detail = exc.detail(operation="create")
            _emit_producer_event(
                "task.create_rejected",
                {key: value for key, value in detail.items() if key != "message"},
            )
            raise HTTPException(status_code=400, detail=detail) from exc
        except ProducerFenceError as exc:
            _producer_rejection(exc)
            status = 403 if exc.reason == "invalid_capability" else 409
            raise HTTPException(
                status_code=status, detail=exc.detail(operation="create")
            ) from exc
        except DedupConflictError as exc:
            raise HTTPException(status_code=409, detail=exc.detail()) from exc
        except WorkerAdmissionInhibited as exc:
            raise HTTPException(status_code=409, detail=exc.detail()) from exc
        except TaskError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if body.origin_ref:
            emission_trace.record("dispatch.create_result", body.origin_ref, row=data, task_id=task["id"], outcome=outcome.disposition)
        if outcome.event_type is not None:
            _emit(outcome.event_type, task)
        if not body.track_candidate_digest:
            task.pop("candidate_digest", None)
            task.pop("candidate_revision", None)
            return task
        digest, unavailable = resolve_task_candidate_digest(queue, outcome.task)
        extra: dict[str, Any] = {
            "create_disposition": outcome.disposition,
            "candidate_digest": digest,
            "candidate_revision": outcome.task.candidate_revision,
        }
        if unavailable:
            extra["candidate_digest_unavailable"] = True
        if outcome.observation_already_recorded:
            extra["observation_already_recorded"] = True
        return {**task, **extra}

    @app.get("/tasks")
    def list_tasks(
        repo: str | None = None,
        status: str | None = None,
        target_machine: str | None = None,
        target_repo: str | None = None,
        label: str | None = None,
        evaluator_ref: str | None = None,
        source: str | None = None,
        origin_ref: str | None = None,
        exclusive_key: str | None = None,
        category: CategorySelection | None = None,
        q: str | None = None,
        dedup_key: str | None = None,
        sweep: bool = False,
        limit: int | None = None,
        standing_parent_id: str | None = None,
        kind: str | None = None,
    ) -> list[dict[str, Any]]:
        if dedup_key is not None:
            selectors = {
                "status": status, "target_machine": target_machine, "target_repo": target_repo,
                "label": label, "evaluator_ref": evaluator_ref, "source": source,
                "origin_ref": origin_ref, "exclusive_key": exclusive_key, "category": category,
                "q": q, "limit": limit, "standing_parent_id": standing_parent_id, "kind": kind,
            }
            conflicts = [key for key, value in selectors.items() if value is not None]
            if sweep:
                conflicts.append("sweep")
            if conflicts:
                raise HTTPException(
                    status_code=400,
                    detail=f"dedup_key lookup cannot combine selectors: {conflicts}",
                )
            try:
                task = queue.lookup_dedup(dedup_key, repo=repo)
            except DedupConflictError as exc:
                raise HTTPException(status_code=409, detail=exc.detail()) from exc
            except TaskError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            return [] if task is None else [_task_with_spawn_dict(queue, task)]
        limit = 200 if limit is None else limit
        if standing_parent_id is not None and (sweep or q is not None):
            raise HTTPException(400, detail="standing_parent_id cannot combine with sweep or q")
        if kind is not None and (sweep or q is not None):
            raise HTTPException(400, detail="kind cannot combine with sweep or q")
        if kind not in (None, "finite", "standing-charter"):
            raise HTTPException(400, detail="kind must be 'finite' or 'standing-charter'")
        if sweep:
            return _bulk_tasks(queue.sweep(repo=repo, limit=limit, category=category))
        if q is not None:
            return _bulk_tasks(queue.find(q, repo=repo, limit=limit, category=category))
        status_filter: str | list[str] | None = None
        if status is not None:
            parts = [s.strip() for s in status.split(",") if s.strip()]
            status_filter = parts[0] if len(parts) == 1 else parts
        tasks = queue.list(
            repo=repo, status=status_filter, target_machine=target_machine,
            target_repo=target_repo, label=label, evaluator_ref=evaluator_ref, source=source,
            origin_ref=origin_ref, exclusive_key=exclusive_key, category=category, limit=limit,
            standing_parent_id=standing_parent_id, kind=kind,
        )
        return _bulk_tasks(tasks)

    @app.get("/run-waiters")
    def list_run_waiters() -> dict[str, dict[str, Any]]:
        """Every currently-active `run --detach` waiter, keyed by task id --
        a single bulk lookup so a board/list consumer can explain *why* each
        suspended task is suspended (the exact blocking-wait command) without
        an N+1 per-task query. Trimmed the same way :func:`_run_waiter_summary`
        trims the single-task shape, for one consistent wire shape either way."""
        from .queue_run_waiter_records import run_waiter_summary
        return {
            waiter["task_id"]: run_waiter_summary(waiter)
            for waiter in queue.list_active_run_waiters()
        }

    @app.get("/tasks/mine")
    def mine(machine: str, worktree: str, repo: str | None = None) -> dict[str, Any]:
        result = queue.mine(machine, worktree, repo=repo)
        return {k: _bulk_tasks(v) for k, v in result.items()}

    @app.get("/tasks/{task_id}")
    def get_task(
        task_id: str, native_restart_policy: bool = False,
        obligation_assignment_event_id: int | None = Query(None, ge=1, le=2**63 - 1),
    ) -> dict[str, Any]:
        if native_restart_policy and obligation_assignment_event_id is not None:
            raise HTTPException(422, detail="task obligation and native restart observations are separate")
        if native_restart_policy:
            from .native_restart_policy import read_snapshot

            policy = read_snapshot(queue, task_id)
            if policy is None:
                raise HTTPException(status_code=404, detail="no such task")
            return {"exists": True, "native_restart_policy": policy}
        return enrich_task_detail(
            queue, _task_with_spawn_dict(queue, _require(queue.get(task_id))),
            assignment_event_id=obligation_assignment_event_id,
        )

    @app.get("/tasks/{task_id}/result")
    def get_result(task_id: str) -> dict[str, Any]:
        task = _require(queue.get(task_id))
        return {
            "task_id": task.id,
            "ref": task.result_ref,
            "result": queue.read_result(task),
        }

    from .coordinator_standing import register_standing_routes
    from .coordinator_task_relationships import register_task_relationship_routes
    register_task_relationship_routes(app, queue, control_token=control_token, emit_event=_emit_producer_event)
    register_standing_routes(
        app, queue, control_token=control_token, emit_task=_emit, emit_event=_emit_producer_event,
    )

    @app.get("/tasks/{task_id}/events")
    def get_events(task_id: str) -> list[dict[str, Any]]:
        _require(queue.get(task_id))
        return queue.events(task_id)

    @app.get("/tasks/{task_id}/wakes")
    def get_wakes(task_id: str) -> list[dict[str, Any]]:
        _require(queue.get(task_id))
        return [asdict(wake) for wake in queue.list_wakes(task_id)]

    @app.get("/tasks/{task_id}/progress-log")
    def get_progress_log(task_id: str) -> list[dict[str, Any]]:
        _require(queue.get(task_id))
        return queue.progress_log(task_id)

    @app.get("/tasks/{task_id}/attachments")
    def get_attachments(task_id: str) -> list[dict[str, Any]]:
        _require(queue.get(task_id))
        return [asdict(record) for record in queue.attachment_history(task_id)]

    @app.get("/sessions/{session_id}/tasks")
    def get_tasks_for_session(session_id: str) -> list[dict[str, Any]]:
        return [asdict(entry) for entry in queue.tasks_for_session(session_id)]

    @app.get("/tasks/{task_id}/payload")
    def get_payload(task_id: str) -> dict[str, Any]:
        task = _require(queue.get(task_id))
        content = queue.read_payload(task)
        return {
            "task_id": task.id,
            "ref": task.payload_ref,
            "inline": task.payload_inline is not None,
            "payload": content,
        }

    @app.post("/tasks/{task_id}/approve")
    def approve(task_id: str) -> dict[str, Any]:
        return _guard(lambda: queue.approve(task_id), "task.approved")

    @app.post("/claim")
    def claim(request: Request, body: ClaimBody) -> dict[str, Any] | None:
        gate: DrainGate = request.app.state.drain_gate
        owner = body.worker_id
        if owner is None and body.machine and body.worktree:
            owner = worker_id_for(body.machine, body.worktree)
        if owner is None:
            raise HTTPException(
                status_code=422, detail="claim requires worker_id, or both machine and worktree"
            )
        if body.all_repos and body.repo:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "claim_scope_invalid",
                    "message": "claim accepts repo or all_repos=true, not both",
                },
            )
        if not body.all_repos and not body.repo:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "claim_scope_required",
                    "message": "claim requires repo or explicit all_repos=true",
                },
            )
        with gate.track_claim():
            if gate.draining:
                return None
            try:
                outcome = queue.claim_outcome(
                    owner,
                    body.capabilities,
                    repo=None if body.all_repos else body.repo,
                    machine=body.machine,
                    worktree=body.worktree,
                    task_id=body.task_id,
                    lease_seconds=body.lease_seconds,
                    evaluation=body.evaluation,
                    **({"assignment_workspace": _assignment_workspace(body.assignment_workspace)}
                       if body.assignment_workspace is not None else {}),
                )
            except WorkerAdmissionInhibited as exc:
                raise HTTPException(status_code=409, detail=exc.detail()) from exc
            except TaskError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        for rejection in outcome.producer_rejections:
            _emit_producer_event("producer.claim_rejected", rejection)
        task = outcome.task
        if task is None:
            return None
        result = _task_dict(task)
        _emit("task.claimed", result)
        return result

    @app.post("/drain")
    async def drain(request: Request, body: DrainRequest | None = None) -> dict[str, Any]:
        gate: DrainGate = request.app.state.drain_gate
        opts = body or DrainRequest()
        timeout = max(0.0, float(opts.timeout))
        poll = max(0.05, float(opts.poll))
        gate.set_draining(True)
        clean = await asyncio.to_thread(gate.wait_for_claims, timeout=timeout, poll=poll)
        forced = bool(opts.force and not clean)
        drained = clean or forced
        return {
            "drained": drained,
            "clean": clean,
            "forced": forced,
            "busy_claims": gate.claims,
        }

    @app.post("/undrain")
    async def undrain(request: Request) -> dict[str, Any]:
        gate: DrainGate = request.app.state.drain_gate
        gate.set_draining(False)
        return {"draining": False}

    @app.post("/shutdown")
    def shutdown(request: Request) -> dict[str, Any]:
        server = getattr(request.app.state, "uvicorn_server", None)
        if server is not None:
            server.should_exit = True
        return {"shutdown": True}

    @app.post("/adopt-relay")
    def adopt_relay() -> dict[str, Any]:
        return {"adopted": False, "reason": "agent-dispatch has no relay"}

    @app.post("/tasks/{task_id}/start")
    @app.post("/tasks/{task_id}/pool-start")
    def start(task_id: str, body: StartBody, request: Request) -> dict[str, Any]:
        if request.url.path.endswith("/pool-start") and body.pool_placement_version is None:
            raise HTTPException(422, detail="explicit pool start requires pool_placement_version")
        worker_id, owner_session_id = _resolve_task_authority(
            request, task_id, body.worker_id, body.owner_session_id
        )
        owner_session_id = owner_session_id or resolve_owner_session_id(worker_id)
        if worker_id is None:
            raise HTTPException(403, detail="missing task worker identity")
        generation, expected_owner = start_incarnation(request, body, owner_session_id)
        result = _guard(
            lambda: queue.start(
                task_id, worker_id, owner_session_id=owner_session_id,
                expected_owner_session_id=expected_owner, expected_generation=generation,
                require_pool_assignment=body.pool_placement_version is not None,
                pool_recovery_revision=body.pool_recovery_revision,
            ),
            "task.started",
        )
        if getattr(request.state, "task_scope", None) is None:
            token = mint_task_token(
                control_token, fencing_guard, task_id, worker_id,
                result.get("owner_session_id"), result["generation"],
            )
            if token is not None:
                result["task_token"] = token
        return result

    @app.post("/tasks/{task_id}/yield")
    def yield_task(task_id: str, body: YieldBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.yield_task(
                task_id,
                body.worker_id,
                note=body.note,
                exclude=body.exclude,
                release_spawn=body.release_spawn,
            ),
            "task.yielded",
        )

    @app.post("/tasks/{task_id}/suspend")
    def suspend(task_id: str, body: SuspendBody) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if "cooldown_seconds" in body.model_fields_set:
            kwargs["cooldown_seconds"] = body.cooldown_seconds
        return _guard(
            lambda: queue.suspend(
                task_id,
                body.worker_id,
                reason=body.reason,
                expected_status=body.expected_status,
                expected_generation=body.expected_generation,
                expected_owner_session_id=body.expected_owner_session_id,
                reject_pending_steer=body.reject_pending_steer,
                **kwargs,
            ),
            "task.suspended",
        )

    @app.post("/tasks/{task_id}/resume")
    def resume(task_id: str, body: ResumeBody) -> dict[str, Any]:
        message = body.message or (
            f"Task {task_id} has been resumed. Continue toward its goal "
            "from the durable progress already recorded."
        )
        if body.adopt_session and body.adopt_owner_session_id:
            raise HTTPException(
                status_code=422,
                detail="resume accepts adopt_session or adopt_owner_session_id, not both",
            )
        adopt_owner_session_id = body.adopt_owner_session_id
        if body.adopt_session:
            adopt_owner_session_id = resolve_owner_session_id(body.worker_id)
            if adopt_owner_session_id is None:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"cannot adopt task {task_id}: no current live session "
                        f"for owner {body.worker_id!r}"
                    ),
                )
        task = _guard(
            lambda: queue.resume(
                task_id,
                body.worker_id,
                wake_requested=body.wake,
                wake_message=message,
                adopt_owner_session_id=adopt_owner_session_id,
                reuse_session=body.reuse_session,
                expected_owner_session_id=body.expected_owner_session_id,
                expected_generation=body.expected_generation,
            ),
            "task.resumed",
        )
        return {
            **task,
            "resume_woken": None,
            "resume_wake_status": (
                task.get("wake_status") if body.wake else "not_requested"
            ),
        }

    @app.post("/tasks/{task_id}/release")
    def release(task_id: str, body: ReleaseBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.release_suspended(
                task_id, body.worker_id, reason=body.reason
            ),
            "task.released",
        )

    @app.post("/tasks/{task_id}/complete")
    def complete(task_id: str, body: CompleteBody, request: Request) -> dict[str, Any]:
        worker_id, owner_session_id = _resolve_task_authority(
            request, task_id, body.worker_id, body.expected_owner_session_id
        )
        if worker_id is None:
            raise HTTPException(403, detail="missing task worker identity")
        return _guard(
            lambda: queue.complete_with_outcome(
                task_id,
                worker_id,
                result_ref=body.result_ref,
                result=body.result,
                expected_status=body.expected_status,
                expected_owner_session_id=owner_session_id,
                expected_generation=_scoped_generation(request, body.expected_generation),
            )
        )

    @app.post("/tasks/{task_id}/abandon")
    def abandon(task_id: str, body: AbandonBody, request: Request) -> dict[str, Any]:
        worker_id, owner_session_id = _resolve_task_authority(
            request, task_id, body.worker_id, body.expected_owner_session_id
        )
        return _guard(
            lambda: queue.abandon_with_outcome(
                task_id,
                worker_id=worker_id,
                permitted=body.permitted,
                reason=body.reason,
                expected_status=body.expected_status,
                expected_generation=_scoped_generation(request, body.expected_generation),
                expected_owner_session_id=owner_session_id,
            )
        )

    @app.post("/tasks/{task_id}/hold")
    def hold(task_id: str, body: HoldBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.set_hold(
                task_id,
                reason=body.reason,
                actor=body.actor,
                expected_status=body.expected_status,
            ),
            "task.held",
        )

    @app.post("/tasks/{task_id}/unhold")
    def unhold(task_id: str, body: UnholdBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.clear_hold(
                task_id,
                actor=body.actor,
                expected_status=body.expected_status,
            ),
            "task.unheld",
        )

    @app.post("/tasks/{task_id}/unexclude")
    def unexclude(task_id: str, body: UnexcludeBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.clear_exclude(
                task_id,
                exclude=body.exclude,
                actor=body.actor,
                expected_status=body.expected_status,
            ),
            "task.unexcluded",
        )

    @app.post("/tasks/{task_id}/reset")
    def reset(task_id: str, body: ResetBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.reset(
                task_id,
                reason=body.reason,
                expected_status=body.expected_status,
                expected_generation=body.expected_generation,
                expected_owner_session_id=body.expected_owner_session_id,
            ),
            "task.reset",
        )

    @app.post("/tasks/{task_id}/confirm")
    def confirm(task_id: str, body: ConfirmBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.confirm(
                task_id,
                actor=body.actor,
                expected_status=body.expected_status,
                expected_generation=body.expected_generation,
            ),
            "task.completed",
        )

    @app.post("/tasks/{task_id}/reopen")
    def reopen(task_id: str, body: ReopenBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.reopen_completed(
                task_id,
                reason=body.reason,
                steer_fields=body.steer_fields,
                sender=body.sender,
                expected_status=body.expected_status,
                expected_generation=body.expected_generation,
            ),
            "task.reopened",
        )

    @app.post("/tasks/{task_id}/heartbeat")
    def heartbeat(task_id: str, body: WorkerBody, request: Request) -> dict[str, Any]:
        worker_id, session_id = _resolve_task_authority(request, task_id, body.worker_id)
        if worker_id is None:
            raise HTTPException(403, detail="missing task worker identity")
        return _guard(
            lambda: queue.heartbeat(
                task_id, worker_id,
                expected_owner_session_id=session_id,
                expected_generation=_scoped_generation(request),
            ), "task.heartbeat",
        )

    @app.post("/tasks/{task_id}/activity")
    def activity(task_id: str, body: ActivityBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.set_activity(
                task_id, body.activity, reservation_key=body.reservation_key,
                observed_at=body.observed_at,
                admission_fence=body.admission_fence,
            ),
            "task.activity_updated",
        )

    @app.post("/tasks/{task_id}/owner-session")
    def bind_owner_session(task_id: str, body: OwnerSessionBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.bind_owner_session(
                task_id,
                body.worker_id,
                body.owner_session_id,
                expected_generation=body.expected_generation,
            ),
            "task.owner_session_bound",
        )

    @app.post("/tasks/{task_id}/progress")
    def progress(task_id: str, body: ProgressBody, request: Request) -> dict[str, Any]:
        worker_id, session_id = _resolve_task_authority(request, task_id, body.worker_id)
        if worker_id is None:
            raise HTTPException(403, detail="missing task worker identity")
        return _guard(
            lambda: queue.record_progress(
                task_id,
                worker_id,
                phase=body.phase,
                summary=body.summary,
                blocker=body.blocker,
                pr=body.pr,
                expected_owner_session_id=session_id,
                expected_generation=_scoped_generation(request),
            ),
            "task.progress",
        )

    @app.post("/tasks/{task_id}/detach")
    def detach(task_id: str) -> dict[str, Any]:
        return _guard(lambda: queue.detach(task_id), "task.detached")

    @app.post("/tasks/{task_id}/card")
    def set_card(task_id: str, body: CardBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.set_card(task_id, body.worker_id, card=body.card),
            "task.card",
        )

    @app.post("/tasks/{task_id}/steer")
    def steer(task_id: str, body: SteerBody) -> dict[str, Any]:
        message = steer_wake_message(task_id, body.message)
        try:
            request_id = body.idempotency_key or (
                "card:" + steer_request_fingerprint(
                    fields=body.fields, sender=body.sender, wake_requested=body.wake,
                    wake_message=message, expected_status=body.expected_status,
                    expected_revision=body.expected_revision,
                ) if body.expected_revision is not None else uuid.uuid4().hex
            )
        except SteeringError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        task = _guard(
            lambda: queue.submit_steer(
                task_id,
                fields=body.fields, sender=body.sender, wake_requested=body.wake,
                wake_message=message, expected_status=body.expected_status,
                expected_revision=body.expected_revision, idempotency_key=request_id,
            ),
            "task.steer",
        )
        try:
            receipt = queue.steer_receipt(task_id, request_id)
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if receipt is None:
            raise HTTPException(status_code=409, detail="steering acceptance receipt is unavailable")
        return {
            **task,
            "steer_receipt": receipt,
            "steer_woken": None,
            "steer_wake_status": receipt["wake_status"],
        }

    @app.post("/tasks/{task_id}/steer/guarded")
    def guarded_steer(task_id: str, body: SteerBody) -> dict[str, Any]:
        if not body.expected_revision:
            raise HTTPException(status_code=422, detail="expected_revision is required for guarded steering")
        return steer(task_id, body)

    register_emitter_steer_route(app, queue, _guard)

    @app.get("/tasks/{task_id}/steer-receipt")
    def get_steer_receipt(task_id: str, request_id: str) -> dict[str, Any]:
        _require(queue.get(task_id))
        try:
            receipt = queue.steer_receipt(task_id, request_id)
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if receipt is None:
            raise HTTPException(status_code=404, detail="no such steering receipt")
        return receipt

    def _require_steering_scope(expected: dict[str, Any]) -> dict[str, Any]:
        scope = _draft_scope(queue)
        if expected != scope:
            raise HTTPException(
                status_code=409, detail="steering belongs to another scope; retain the original request",
            )
        return scope

    @app.post("/tasks/{task_id}/steer/scoped")
    def scoped_steer(task_id: str, body: ScopedSteerBody) -> dict[str, Any]:
        scope = _require_steering_scope(body.expected_scope.model_dump())
        return {**steer(task_id, body), "steering_scope": scope}

    @app.get("/tasks/{task_id}/steer-receipt/scoped")
    def scoped_steer_receipt(
        task_id: str, request_id: str, queue: str, installation: str, machine: str,
    ) -> dict[str, Any]:
        scope = _require_steering_scope({
            "queue": queue, "installation": installation, "machine": machine,
        })
        return {**get_steer_receipt(task_id, request_id), "steering_scope": scope}

    @app.post("/tasks/{task_id}/card-draft")
    def save_card_draft(task_id: str, body: CardDraftBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.save_card_draft(task_id, fields=body.fields),
            "task.card_draft",
        )

    @app.delete("/tasks/{task_id}/card-draft")
    def clear_card_draft(task_id: str) -> dict[str, Any]:
        return _guard(
            lambda: queue.clear_card_draft(task_id),
            "task.card_draft_cleared",
        )

    @app.post("/tasks/{task_id}/card-draft/guarded")
    def save_guarded_card_draft(task_id: str, body: GuardedCardDraftBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.save_card_draft(
                task_id, fields=body.fields, expected_revision=body.expected_revision,
                expected_draft_revision=body.expected_draft_revision,
            ),
            "task.card_draft",
        )

    @app.post("/tasks/{task_id}/card-draft/guarded-clear")
    def clear_guarded_card_draft(task_id: str, body: GuardedCardDraftBody) -> dict[str, Any]:
        return _guard(
            lambda: queue.clear_card_draft(
                task_id, expected_revision=body.expected_revision,
                expected_draft_revision=body.expected_draft_revision,
            ),
            "task.card_draft_cleared",
        )

    def _scoped_draft(task_id: str, body: ScopedCardDraftBody, *, clear: bool) -> dict[str, Any]:
        scope = _draft_scope(queue)
        if body.expected_queue_id != scope["queue"]:
            raise HTTPException(status_code=409, detail="draft belongs to another queue; refresh before retrying")
        result = (clear_guarded_card_draft if clear else save_guarded_card_draft)(task_id, body)
        result["draft_scope"] = scope
        return result

    @app.post("/tasks/{task_id}/card-draft/scoped")
    def save_scoped_card_draft(task_id: str, body: ScopedCardDraftBody) -> dict[str, Any]:
        return _scoped_draft(task_id, body, clear=False)

    @app.post("/tasks/{task_id}/card-draft/scoped-clear")
    def clear_scoped_card_draft(task_id: str, body: ScopedCardDraftBody) -> dict[str, Any]:
        return _scoped_draft(task_id, body, clear=True)

    @app.post("/tasks/{task_id}/steer/take")
    def steer_take(task_id: str, body: SteerTakeBody) -> dict[str, Any]:
        try:
            steer = queue.take_steer(
                task_id, body.worker_id, all_pending=body.all_pending
            )
        except TaskError as exc:
            msg = str(exc)
            status = 404 if msg.startswith("no such task") else 409
            raise HTTPException(status_code=status, detail=msg) from exc
        # A board-sort-/liveness-relevant mutation (updates `lease_expires_at`/
        # `last_seen_at`/`updated_at`): publish a content-free wake so the
        # agent-dispatch relay's `--subscribe` fast path treats it as a
        # trigger for a full re-fetch, the same as every other mutation here.
        bus.publish({"type": "task.steer_taken", "task_id": task_id})
        key = "steers" if body.all_pending else "steer"
        return {"task_id": task_id, key: steer}

    @app.get("/tasks/{task_id}/steer-log")
    def get_steer_log(task_id: str) -> list[dict[str, Any]]:
        _require(queue.get(task_id))
        return queue.steer_log(task_id)

    @app.post("/recover")
    def recover() -> dict[str, Any]:
        counts = queue.reconcile_liveness()
        # Manual recovery can requeue, suspend, or dead-letter rows: publish
        # a content-free wake so the agent-dispatch relay's `--subscribe`
        # fast path treats it as a trigger for a full re-fetch, the same as
        # every other mutation here.
        bus.publish({"type": "task.recovered", **counts})
        return {"recovered": counts["requeued"], **counts}

    register_verification_routes(
        app,
        queue,
        bus,
        control_token=control_token,
        task_dict=_task_dict,
        event_task_dict=_event_task_dict,
    )
