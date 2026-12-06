"""Coordinator spawn-reservation and routing-assignment routes."""

from __future__ import annotations

from dataclasses import asdict
from collections.abc import Callable, Iterable
import logging
import sqlite3
import subprocess
from typing import Any, Literal, cast

from fastapi import Body, Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, FiniteFloat, Field

from .control_authority import ControlTokenLike
from .events import EventBus
from .queue import TaskQueue
from .queue_placement_audit import record_placement_decision as _record_placement
from .queue_records import SpawnReservation, TaskError, WorkerAdmissionInhibited
from .routing_provenance import RoutingAssignment
from .queue_pool_placement import (
    ConfiguredPoolPlacementRequired, POOL_PLACEMENT_PROTOCOL, POOL_PLACEMENT_VERSION,
    pool_placement_contract,
)


Json = dict[str, Any]


class ReserveSpawnBody(BaseModel):
    task_id: str
    reserved_by: str | None = None
    allow_suspended_reembodiment: bool = False
    driver: str | None = None
    session_origin_transport: Literal["baseline", "origin-v1", "prefer-origin-v1"] | None = None
    allocation_revision: int | None = Field(default=None, ge=1, le=2**63 - 1, strict=True)


class PoolInstanceBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    registration_id: str = Field(min_length=1, strict=True)
    machine: str = Field(min_length=1, strict=True)
    env: str = Field(min_length=1, strict=True)


class PoolPlacementBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str
    version: int = Field(default=1, ge=1, le=1, strict=True)
    reserved_by: str = Field(min_length=1)
    catalog_revision: int = Field(ge=0, strict=True)
    driver: Literal["cli", "ordinary-bridge"] = "cli"
    session_origin_transport: Literal["baseline", "origin-v1", "prefer-origin-v1"] | None = None
    expected_instance: PoolInstanceBody | None = None
    startup_timeout: FiniteFloat = Field(default=600, gt=0)


class RoutingAssignmentBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    purpose: str
    selected_model: str
    eligibility_state: str
    selection_reason: str
    execution_surface: str
    decision_ref: str
    parent_assignment_id: str | None = None
    containment_profile_ref: str | None = None
    trial_ref: str | None = None
    coordinator_session_ref: str | None = None


class RoutingTransitionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_type: str
    actor_role: str
    terminal_disposition: str | None = None
    reason_code: str | None = None
    worker_session_ref: str | None = None


class RoutingBillingRefBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_id: str
    provider: str
    provider_billing_event_ref: str
    actor_role: str
    occurred_at: FiniteFloat | None = None


class RecordSpawnBody(BaseModel):
    session_handle: str | None = None
    worktree: str | None = None
    session_info: Json | None = None
    startup_complete: bool | None = Field(default=None, strict=True)
    startup_revision: int | None = Field(default=None, ge=1, strict=True)
    ordinary_redrive: Json | None = None

class FenceSpawnStartupBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    startup_revision: int = Field(ge=1, strict=True)


class ClaimSpawnCoolingBody(FenceSpawnStartupBody):
    session_handle: str = Field(min_length=1)
    state: str
    body_gone: bool = False


class RecordSpawnWorktreeBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worktree: str
    ownership: str = "unknown"
    creating_host: str | None = None
    execution_machine: str | None = None
    driver: str | None = None
    allocation_project: str | None = None
    worktree_path: str | None = None
    creation_nonce: str | None = Field(default=None, min_length=1)
    pool_creation_nonce: str | None = Field(default=None, min_length=1)
    worktree_writer_requirement: Json | None = None


class RecordSpawnAllocationBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project: str = Field(min_length=1)
    worktree_writer_requirement: Json | None = None
    cohort_transport: Literal["baseline", "cohort-v1"] | None = None


class ReservationDetailBody(BaseModel):
    detail: str | None = None
    conclusion_state: str | None = None
    conclusion_detail: str | None = None
    claim_token: str | None = None
    release_requested: bool = False


class FailSpawnBody(ReservationDetailBody):
    force: bool = False
    confirmed_absent: bool = False


class DeferSpawnBody(ReservationDetailBody):
    expected_generation: int | None = Field(default=None, ge=0, le=2**63 - 1, strict=True)
    startup_revision: int | None = Field(default=None, ge=1, strict=True)
    cooling_token: str | None = Field(default=None, min_length=1)


class RecordColdBody(BaseModel):
    release_exclusive: bool = False
    startup_revision: int | None = Field(default=None, ge=1, strict=True)
    cooling_token: str | None = Field(default=None, min_length=1)


class RequestSpawnReleaseBody(BaseModel):
    detail: str | None = None
    disposition: str = "failed"
    session_handle: str | None = None
    worktree: str | None = None
    finished_startup_revision: int | None = Field(default=None, ge=1, strict=True)


class RetireSpawnBody(ReservationDetailBody):
    exact_absence: bool = False


class ValidateConclusionClaimBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    claim_token: str
    claimant_machine: str | None = None


class ClaimConclusionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    claimant_machine: str | None = None


class RecordConclusionBody(ReservationDetailBody):
    model_config = ConfigDict(extra="forbid", strict=True)

    claimant_machine: str | None = None


class RearmClaimHeldConclusionBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    expected_detail: str
    claimant_machine: str | None = None


class RearmSpawnBody(BaseModel):
    permitted: bool = False
    reason: str | None = None
    min_failures: int = 3


class AuthorizeFreshBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reservation_key: str
    worktree: str
    expected_generation: int
    permitted: bool = False
    confirmed_no_live_holder: bool = False
    reason: str


class AdoptLegacyCapacityBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    apply: bool = False
    permitted: bool = False
    reason: str = ""


class FenceHistoryBody(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    before: float
    apply: bool = False
    permitted: bool = False
    confirmed_no_live_holder: bool = False
    reason: str = ""
    reservation_keys: list[str] | None = None
    expected_preview: str | None = None


def _reservation_dict(res: SpawnReservation | None) -> Json:
    if res is None:
        raise HTTPException(404, detail="no such reservation")
    return asdict(res)


def register_spawn_routes(
    app: FastAPI,
    queue: TaskQueue,
    bus: EventBus,
    control_token: ControlTokenLike = None,
    *,
    restricted_ingress_authenticated: bool = False,
) -> None:
    from .coordinator_auth import _make_control_auth
    from .coordinator_execution_runtime import coordinator_incarnation

    incarnation = coordinator_incarnation(app)

    def rejected(event: str, detail: dict[str, object]) -> None:
        logging.getLogger("agent-dispatch").warning("%s: %s", event, detail)
    control_auth = _make_control_auth(control_token, rejected)
    from .coordinator_cleanup_recovery import register as register_cleanup_recovery
    cast(Callable[..., None], register_cleanup_recovery)(app, queue, bus, control_auth)

    @app.post(
        "/spawn-reservations/tasks/{task_id}/authorize-fresh",
        dependencies=[Depends(control_auth)],
    )
    def authorize_fresh(task_id: str, body: AuthorizeFreshBody) -> Json:
        try:
            from .acquisition_receipts import verify_recovery_bridge
            verify_recovery_bridge()
            return queue.authorize_fresh_acquisition(task_id, **body.model_dump())
        except TaskError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(503, detail="recovery bridge readiness unavailable") from exc

    @app.post("/spawn-reservations/history/fence", dependencies=[Depends(control_auth)])
    def fence_history(body: FenceHistoryBody) -> Json:
        try:
            if body.apply:
                from .acquisition_receipts import verify_recovery_bridge
                verify_recovery_bridge()
            return queue.fence_legacy_history(**body.model_dump())
        except TaskError as exc:
            raise HTTPException(409, detail=str(exc)) from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise HTTPException(503, detail="recovery bridge readiness unavailable") from exc

    @app.post("/spawn-reservations/history/adopt", dependencies=[Depends(control_auth)])
    def adopt_legacy_capacity(body: AdoptLegacyCapacityBody) -> Json:
        try:
            return queue.adopt_legacy_capacity(**body.model_dump())
        except TaskError as exc:
            raise HTTPException(409, detail=str(exc)) from exc

    def _require_task(task_id: str) -> None:
        if queue.get(task_id) is None:
            raise HTTPException(status_code=404, detail="no such task")

    def _reservation_guard(op: Callable[[], SpawnReservation]) -> Json:
        try:
            return _reservation_dict(op())
        except TaskError as exc:
            msg = str(exc)
            status = 404 if msg.startswith("no such reservation") else 409
            raise HTTPException(status_code=status, detail=msg) from exc

    def _routing_guard(op: Callable[[], tuple[RoutingAssignment, bool]]) -> tuple[RoutingAssignment, bool]:
        try:
            return op()
        except TaskError as exc:
            msg = str(exc)
            status = 404 if msg.startswith("no such") else 409
            raise HTTPException(status_code=status, detail=msg) from exc

    pool_control = _make_control_auth(
        control_token or None, rejected, operation="pool-placement",
        code_prefix="pool_placement_control",
        unavailable_message="pool placement requires configured control authority",
        forbidden_message="pool placement requires control authority",
    )
    from .coordinator_pool_startup import register as register_pool_startup
    register_pool_startup(app, queue, bus, pool_control)

    @app.get("/pool-placements/contract", dependencies=[Depends(pool_control)])
    def placement_contract() -> Json:
        return pool_placement_contract()

    @app.get("/tasks/{task_id}/pool-start/contract")
    def task_start_contract(task_id: str) -> Json:
        if queue.get(task_id) is None:
            raise HTTPException(status_code=404, detail="no such task")
        return {"pool_placement": pool_placement_contract()}

    @app.post("/pool-placements", dependencies=[Depends(pool_control)])
    def place_pool_task(body: PoolPlacementBody, request: Request) -> Json:
        gate = request.app.state.drain_gate
        with gate.track_claim():
            if gate.draining:
                raise HTTPException(409, detail="pool placement is inhibited while draining")
            try:
                placement = queue.place_pool_task(
                    body.task_id, reserved_by=body.reserved_by, driver=body.driver,
                    catalog_revision=body.catalog_revision,
                    expected_instance=(
                        (body.expected_instance.registration_id, body.expected_instance.machine, body.expected_instance.env)
                        if body.expected_instance is not None else None
                    ),
                    startup_timeout=body.startup_timeout,
                    session_origin_transport=body.session_origin_transport,
                )
            except WorkerAdmissionInhibited as exc:
                raise HTTPException(409, detail=exc.detail()) from exc
            except TaskError as exc:
                raise HTTPException(409, detail=str(exc)) from exc
        reservation, reserved, assignment = placement.reservation, placement.reserved, placement.assignment
        if reserved:
            bus.publish({"type": "task.claimed", "task_id": body.task_id})
            bus.publish({"type": "spawn.reserved", "reservation": asdict(reservation)})
        return {
            "protocol": POOL_PLACEMENT_PROTOCOL, "version": POOL_PLACEMENT_VERSION,
            "reserved": reserved, "reservation": asdict(reservation),
            "assignment": asdict(assignment),
        }

    @app.post("/spawn-reservations")
    @app.post("/spawn-reservations/revisions")
    def reserve_spawn(body: ReserveSpawnBody, request: Request) -> Json:
        if request.url.path.endswith("/revisions") and body.allocation_revision is None:
            raise HTTPException(status_code=422, detail="explicit allocation revision is required")
        _require_task(body.task_id)
        try:
            reservation, reserved = queue.reserve_spawn(
                body.task_id,
                reserved_by=body.reserved_by,
                allow_suspended_reembodiment=body.allow_suspended_reembodiment,
                driver=body.driver,
                allocation_revision=body.allocation_revision,
                session_origin_transport=body.session_origin_transport,
            )
        except WorkerAdmissionInhibited as exc:
            raise HTTPException(status_code=409, detail=exc.detail()) from exc
        except ConfiguredPoolPlacementRequired as exc:
            raise HTTPException(status_code=409, detail=exc.detail()) from exc
        except TaskError as exc:
            msg = str(exc)
            status = 404 if msg.startswith("no such task") else 409
            raise HTTPException(status_code=status, detail=msg) from exc
        result = _reservation_dict(reservation)
        task = queue.get(body.task_id)
        if reserved and task and task.source == "ci-repair":
            # CI bodies launch inside the trusted coordinator, never the
            # caller-selected supervisor factory. Return no launch permission.
            from .ci_launch_observation import ObservationConflict, ObservationDeferred
            from .ci_repair_spawn import make_ci_repair_spawn
            from .coordinator_execution_sender import CoordinatorExecutionSender
            registration = queue.get_registration(task.origin_ref) if task.origin_ref else None
            sender = CoordinatorExecutionSender(queue, task, reservation, incarnation, registration)
            spec = registration.spec if registration else {}
            try:
                if not registration or registration.status != "active":
                    raise ValueError("CI repair registration is no longer active")
                spawn = make_ci_repair_spawn(
                    spec["ci_repair_bindings"],
                    admission_command=spec["ci_repair_admission_command"],
                    route=" --shared" if spec.get("shared") is True else "",
                    execution_sender=sender,
                )
                ok, handle = spawn(asdict(task))
            except ObservationConflict as exc:
                deferred = isinstance(exc, ObservationDeferred)
                return {
                    "reserved": False,
                    "reservation": _reservation_dict(queue.get_reservation(reservation.key)),
                    "coordinator_launch": {
                        "ok": False, "retryable": deferred, "error": str(exc),
                        **({"outcome": "deferred"} if deferred else {}),
                    },
                }
            except (TaskError, ValueError, KeyError, OSError) as exc:
                ok, handle = False, {"error": str(exc)}
            if ok:
                queue.record_staging_spawn(reservation.key, handle["session"])
                from .ci_repair_spawn import authority_snapshot, reservation_authorized
                with queue._connect() as probe:
                    expected = authority_snapshot(probe, task)
                    ok = reservation_authorized(probe, task, task.origin_ref, transition={
                        "phase": "spawned", "session_handle": handle["session"],
                    })
                if not ok:
                    queue.request_spawn_release(reservation.key, session_handle=handle["session"], detail="spawned identity admission refused")
                    return {"reserved": False, "reservation": _reservation_dict(queue.get_reservation(reservation.key)),
                            "coordinator_launch": {"ok": False, "error": "spawned identity admission refused", **handle}}
                try:
                    queue.record_spawn(reservation.key, session_handle=handle["session"], authority_expected=expected)
                except TaskError:
                    queue.request_spawn_release(reservation.key, session_handle=handle["session"], detail="authority changed before publication")
                    return {"reserved": False, "reservation": _reservation_dict(queue.get_reservation(reservation.key)),
                            "coordinator_launch": {"ok": False, "error": "authority changed"}}
                bus.publish({"type": "spawn.spawned", "reservation": _reservation_dict(queue.get_reservation(reservation.key))})
                from . import bridge
                delivery_error = "admitted task turn delivery failed"
                delivery_attempted = False
                delivered = None
                try:
                    with sender.attempt("deliver") as attempt:
                        delivery_attempted = True
                        delivered = bridge.resume_worker(handle["session"].removeprefix("local-body:"), handle["task_seed"], timeout=30)
                        if delivered:
                            attempt.sent()
                except (TaskError, OSError, sqlite3.Error, subprocess.SubprocessError,
                        bridge.BridgeUnavailable) as exc:
                    if delivery_attempted:
                        # Transport or receipt settlement may fail after acceptance.
                        # Keep custody; release is not observation recovery.
                        return {
                            "reserved": False,
                            "reservation": _reservation_dict(queue.get_reservation(reservation.key)),
                            "coordinator_launch": {
                                "ok": False, "outcome": "unknown", "retryable": False,
                                "delivery_accepted": delivered,
                                "error": str(exc), "session": handle["session"],
                            },
                        }
                    delivered = False
                    delivery_error = str(exc)
                if not delivered:
                    queue.request_spawn_release(reservation.key, detail=delivery_error)
                    return {"reserved": False, "reservation": _reservation_dict(queue.get_reservation(reservation.key)),
                            "coordinator_launch": {"ok": False, "error": delivery_error}}
                queue.record_spawn(
                    reservation.key, session_handle=handle["session"], startup_complete=True,
                    startup_revision=reservation.startup_revision,
                )
            else:
                if handle.get("session"):
                    queue.request_spawn_release(
                        reservation.key,
                        session_handle=handle["session"],
                        detail=handle.get("error"),
                    )
                else:
                    queue.fail_spawn(reservation.key, detail=handle.get("error"))
            return {"reserved": False, "reservation": _reservation_dict(queue.get_reservation(reservation.key)),
                    "coordinator_launch": {"ok": ok, **handle}}
        if reserved:
            bus.publish({"type": "spawn.reserved", "reservation": result})
        return {"reserved": reserved, "reservation": result}

    @app.post("/spawn-reservations/{key}/routing-assignment")
    def record_routing_assignment(key: str, body: RoutingAssignmentBody) -> Json:
        assignment, created = _routing_guard(
            lambda: queue.record_routing_assignment(key, body.model_dump())
        )
        result = asdict(assignment)
        if created:
            bus.publish({"type": "routing.assigned", "assignment": result})
        return {"created": created, "assignment": result}

    @app.post("/routing-assignments/{assignment_id}/transition")
    def transition_routing_assignment(
        assignment_id: str,
        body: RoutingTransitionBody,
    ) -> Json:
        assignment, changed = _routing_guard(
            lambda: queue.transition_routing_assignment(
                assignment_id,
                body.event_type,
                body.actor_role,
                terminal_disposition=body.terminal_disposition,
                reason_code=body.reason_code,
                worker_session_ref=body.worker_session_ref,
            )
        )
        result = asdict(assignment)
        if changed:
            bus.publish({"type": "routing.transitioned", "assignment": result})
        return {"changed": changed, "assignment": result}

    @app.post("/routing-assignments/{assignment_id}/billing-ref")
    def record_routing_billing_ref(
        assignment_id: str,
        body: RoutingBillingRefBody,
    ) -> Json:
        try:
            created = queue.record_routing_billing_ref(
                assignment_id,
                body.event_id,
                body.provider,
                body.provider_billing_event_ref,
                body.actor_role,
                occurred_at=body.occurred_at,
            )
        except TaskError as exc:
            msg = str(exc)
            status = 404 if msg.startswith("no such") else 409
            raise HTTPException(status_code=status, detail=msg) from exc
        if created:
            bus.publish({
                "type": "routing.billing_linked",
                "assignment_id": assignment_id,
                "event_id": body.event_id,
            })
        return {"created": created, "assignment_id": assignment_id}

    @app.get("/routing-assignments")
    def list_routing_assignments(
        task_id: str | None = None,
        limit: int = 100,
    ) -> list[Json]:
        return [
            asdict(assignment)
            for assignment in queue.list_routing_assignments(
                task_id=task_id,
                limit=limit,
            )
        ]

    @app.get("/routing-assignments/{assignment_id}/events")
    def get_routing_assignment_events(assignment_id: str) -> list[Json]:
        try:
            return queue.routing_assignment_events(assignment_id)
        except TaskError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/routing-assignments/{assignment_id}")
    def get_routing_assignment(assignment_id: str) -> Json:
        assignment = queue.get_routing_assignment(assignment_id)
        if assignment is None:
            raise HTTPException(status_code=404, detail="no such routing assignment")
        return asdict(assignment)

    @app.post("/spawn-reservations/{key}/spawned")
    def record_spawn(key: str, body: RecordSpawnBody) -> Json:
        if body.ordinary_redrive is not None and body.session_info is not None:
            raise HTTPException(status_code=409, detail="redrive cannot replace original startup evidence")
        session_info = body.session_info
        if session_info is not None:
            from .ordinary_bridge import record_session_info
            _reservation_guard(lambda: record_session_info(queue, key, session_info))
        reservation = queue.get_reservation(key)
        task = queue.get(reservation.task_id) if reservation else None
        if task and task.source == "ci-repair":
            from .ci_repair_spawn import reservation_authorized
            with queue._connect() as conn:
                if not reservation_authorized(conn, task, task.origin_ref, transition={
                    "phase": "spawned", "session_handle": body.session_handle,
                }):
                    raise HTTPException(status_code=403, detail="CI repair spawned identity not independently verified")
        result = _reservation_guard(
            lambda: queue.record_spawn(
                key, session_handle=body.session_handle, worktree=body.worktree,
                startup_complete=body.startup_complete,
                startup_revision=body.startup_revision,
                ordinary_redrive=body.ordinary_redrive,
            )
        )
        bus.publish({"type": "spawn.spawned", "reservation": result})
        return result

    @app.post("/spawn-reservations/{key}/placement-decision")
    def record_placement_decision(key: str, body: dict[str, Any] = Body(...)) -> Json:
        try:
            result = _record_placement(queue, key, body)
        except TaskError as exc:
            msg = str(exc)
            raise HTTPException(status_code=404 if msg.startswith("no such reservation") else 422,
                                detail=msg) from exc
        if result["recorded"]:
            bus.publish({"type": "spawn.placement_decision", **result})
        return result

    @app.post("/spawn-reservations/{key}/startup-fence")
    def fence_spawn_startup(key: str, body: FenceSpawnStartupBody) -> Json:
        result = _reservation_guard(
            lambda: queue.fence_spawn_startup(key, startup_revision=body.startup_revision)
        )
        bus.publish({"type": "spawn.startup_fenced", "reservation": result})
        return result

    @app.post("/spawn-reservations/{key}/claim-cooling")
    def claim_spawn_cooling(key: str, body: ClaimSpawnCoolingBody) -> Json:
        result = _reservation_guard(lambda: queue.claim_spawn_cooling(
            key, startup_revision=body.startup_revision,
            session_handle=body.session_handle, state=body.state, body_gone=body.body_gone,
        ))
        bus.publish({"type": "spawn.cooling_claimed", "reservation": result})
        return result

    from .ordinary_bridge import register_routes
    register_routes(app, queue, bus)
    from .restricted_delivery import register_routes as register_restricted_routes
    register_restricted_routes(
        app, queue, bus, control_token, authenticated_ingress=restricted_ingress_authenticated,
    )
    @app.post("/spawn-reservations/{key}/allocation")
    def record_spawn_allocation(key: str, body: RecordSpawnAllocationBody) -> Json:
        result = _reservation_guard(lambda: queue.record_spawn_allocation(
            key, body.project, worktree_writer_requirement=body.worktree_writer_requirement,
            cohort_transport=body.cohort_transport,
        ))
        bus.publish({"type": "spawn.allocation_bound", "reservation": result})
        return result

    @app.post("/spawn-reservations/{key}/worktree")
    def record_spawn_worktree(key: str, body: RecordSpawnWorktreeBody) -> Json:
        optional: Json = {}
        if body.creation_nonce is not None:
            optional["creation_nonce"] = body.creation_nonce
        if body.pool_creation_nonce is not None:
            optional["pool_creation_nonce"] = body.pool_creation_nonce
        if body.worktree_writer_requirement is not None:
            optional["worktree_writer_requirement"] = body.worktree_writer_requirement
        result = _reservation_guard(
            lambda: queue.record_spawn_worktree(
                key,
                body.worktree,
                ownership=body.ownership,
                creating_host=body.creating_host,
                execution_machine=body.execution_machine,
                driver=body.driver,
                allocation_project=body.allocation_project,
                worktree_path=body.worktree_path,
                **optional,
            )
        )
        bus.publish({"type": "spawn.worktree_recorded", "reservation": result})
        return result

    @app.post("/spawn-reservations/{key}/release")
    def request_spawn_release(key: str, body: RequestSpawnReleaseBody) -> Json:
        result = _reservation_guard(
            lambda: queue.request_spawn_release(key, **body.model_dump())
        )
        bus.publish({"type": "spawn.release_requested", "reservation": result})
        return result

    @app.post("/spawn-reservations/{key}/retire")
    def retire_spawn(key: str, body: RetireSpawnBody) -> Json:
        abandoned: list[Any] = []

        def retire() -> SpawnReservation:
            reservation, task = queue.retire_spawn_outcome(
                key,
                exact_absence=body.exact_absence,
                detail=body.detail,
                conclusion_state=body.conclusion_state,
                conclusion_detail=body.conclusion_detail,
            )
            if task is not None:
                abandoned.append(task)
            return reservation

        result = _reservation_guard(retire)
        bus.publish({"type": "spawn.retired", "reservation": result})
        if abandoned:
            from .coordinator_relevance import publish_task_transition
            from .queue_common import CompletionOutcome

            publish_task_transition(queue, bus, CompletionOutcome(abandoned[0], "task.abandoned"))
        return result

    @app.post("/spawn-reservations/{key}/fail")
    def fail_spawn(key: str, body: FailSpawnBody) -> Json:
        result = _reservation_guard(
            lambda: queue.fail_spawn(
                key,
                detail=body.detail,
                conclusion_state=body.conclusion_state,
                conclusion_detail=body.conclusion_detail,
                claim_token=body.claim_token,
                force=body.force,
                confirmed_absent=body.confirmed_absent,
                release_requested=body.release_requested,
            )
        )
        bus.publish({"type": "spawn.failed", "reservation": result})
        return result

    @app.post("/spawn-reservations/{key}/defer")
    def defer_spawn(key: str, body: DeferSpawnBody) -> Json:
        result = _reservation_guard(lambda: queue.defer_spawn(
            key, detail=body.detail,
            **({"expected_generation": body.expected_generation}
               if body.expected_generation is not None else {}),
            startup_revision=body.startup_revision, cooling_token=body.cooling_token,
        ))
        bus.publish({"type": "spawn.deferred", "reservation": result})
        return result

    @app.post("/spawn-reservations/{key}/cold")
    def record_cold(key: str, body: RecordColdBody = RecordColdBody()) -> Json:
        result = _reservation_guard(
            lambda: queue.record_cold(
                key, release_exclusive=body.release_exclusive,
                startup_revision=body.startup_revision,
                cooling_token=body.cooling_token,
            )
        )
        bus.publish({"type": "spawn.cold", "reservation": result})
        return result

    @app.post("/spawn-reservations/{key}/settle")
    def settle_spawn(key: str, body: ReservationDetailBody) -> Json:
        result = _reservation_guard(
            lambda: queue.settle_spawn(
                key,
                detail=body.detail,
                conclusion_state=body.conclusion_state,
                conclusion_detail=body.conclusion_detail,
                claim_token=body.claim_token,
                release_requested=body.release_requested,
            )
        )
        bus.publish({"type": "spawn.settled", "reservation": result})
        return result

    @app.post("/spawn-reservations/{key}/conclusion")
    def record_spawn_conclusion(key: str, body: RecordConclusionBody) -> Json:
        if not body.conclusion_state or body.conclusion_detail is None:
            raise HTTPException(
                status_code=400,
                detail="conclusion_state and conclusion_detail are required",
            )
        result = _reservation_guard(
            lambda: queue.record_spawn_conclusion(
                key,
                conclusion_state=body.conclusion_state or "",
                conclusion_detail=body.conclusion_detail or "",
                detail=body.detail,
                claim_token=body.claim_token,
                claimant_machine=body.claimant_machine,
            )
        )
        bus.publish({"type": "spawn.conclusion", "reservation": result})
        return result

    @app.post("/spawn-reservations/{key}/conclusion/claim")
    def claim_spawn_conclusion_retry(key: str, body: ClaimConclusionBody | None = None) -> Json:
        body = body if body is not None else ClaimConclusionBody()
        try:
            reservation, claimed, claim_token = (
                queue.claim_spawn_conclusion_retry(key, claimant_machine=body.claimant_machine)
            )
        except TaskError as exc:
            msg = str(exc)
            status = 404 if msg.startswith("no such reservation") else 409
            raise HTTPException(status_code=status, detail=msg) from exc
        result = {
            "claimed": claimed,
            "claim_token": claim_token,
            "reservation": _reservation_dict(reservation),
        }
        bus.publish({"type": "spawn.conclusion_claimed", **result})
        return result

    @app.post("/spawn-reservations/{key}/conclusion/rearm-claim-held")
    def rearm_claim_held_conclusion(key: str, body: RearmClaimHeldConclusionBody) -> Json:
        result = _reservation_guard(
            lambda: queue.rearm_claim_held_conclusion(
                key,
                expected_detail=body.expected_detail,
                claimant_machine=body.claimant_machine,
            )
        )
        bus.publish({"type": "spawn.conclusion", "reservation": result})
        return result

    @app.post("/spawn-reservations/{key}/conclusion/validate")
    def validate_spawn_conclusion_claim(
        key: str,
        body: ValidateConclusionClaimBody,
    ) -> Json:
        result = _reservation_guard(
            lambda: queue.validate_spawn_conclusion_claim(
                key,
                body.claim_token,
                claimant_machine=body.claimant_machine,
            )
        )
        return result

    @app.post("/spawn-reservations/tasks/{task_id}/rearm")
    def rearm_spawn(task_id: str, body: RearmSpawnBody) -> Json:
        try:
            result = queue.rearm_spawn(
                task_id,
                permitted=body.permitted,
                reason=body.reason,
                min_failures=body.min_failures,
            )
        except TaskError as exc:
            msg = str(exc)
            status = 404 if msg.startswith("no such task") else 409
            raise HTTPException(status_code=status, detail=msg) from exc
        bus.publish({"type": "spawn.rearmed", "rearm": result})
        return result

    @app.get("/spawn-reservations")
    def list_reservations(
        response: Response,
        task_id: str | None = None,
        state: str | None = None,
        repo: str | None = None,
        label: str | None = None,
        conclusion_state: str | None = None,
        native_release_pending: bool | None = None,
        pool_accountable: bool = False,
        pool_registration_id: str | None = None,
        pool_machine: str | None = None,
        pool_env: str | None = None,
        resume_requested: bool | None = None,
        task_status: str | None = None,
        latest_only: bool = False,
        limit: int = 200,
    ) -> list[Json]:
        instance = None
        if any(value is not None for value in (pool_registration_id, pool_machine, pool_env)):
            from .pool_instances import PoolDefinitionError, pool_instance_identity
            try:
                instance = pool_instance_identity({
                    "registration_id": pool_registration_id, "machine": pool_machine, "env": pool_env,
                })
            except PoolDefinitionError as exc:
                raise HTTPException(422, detail=str(exc)) from exc
            response.headers["X-Dispatch-Pool-Instance"] = "pool-instance/v1"
        states = (
            [s.strip() for s in state.split(",") if s.strip()] if state else None
        )
        task_statuses = (
            [s.strip() for s in task_status.split(",") if s.strip()]
            if task_status
            else None
        )
        if native_release_pending is not None:
            response.headers["X-Dispatch-Reservation-Query"] = "native-release-pending/v1"
        if pool_accountable:
            response.headers["X-Dispatch-Pool-Accountability"] = "pool-accountable/v1"
        return [
            {**_reservation_dict(r), **({"pool_accountable": True} if pool_accountable else {})}
            for r in cast(Iterable[SpawnReservation], queue.list_reservations(
                task_id=task_id,
                state=states,
                repo=repo,
                label=label,
                conclusion_state=conclusion_state,
                native_release_pending=native_release_pending,
                pool_accountable=pool_accountable,
                pool_instance=instance,
                resume_requested=resume_requested,
                task_status=task_statuses,
                latest_only=latest_only,
                limit=limit,
            ))
        ]

    @app.get("/spawn-reservations/{key}")
    def get_reservation(key: str) -> Json:
        reservation = queue.get_reservation(key)
        if reservation is None:
            raise HTTPException(status_code=404, detail="no such reservation")
        from .ordinary_bridge import legacy_bound
        from .ordinary_agent_storage import reservation_native_facts
        return {
            **_reservation_dict(reservation),
            "legacy_acquisition": legacy_bound(queue, reservation.task_id, reservation.worktree),
            **reservation_native_facts(queue, key),
        }
