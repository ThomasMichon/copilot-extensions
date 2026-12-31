"""Mechanical coordinator extraction for registry and lease routes.

This module exists only to keep ``coordinator.py`` under the module-size
baseline. The route bodies were moved verbatim from that file with no intended
behavior change.
"""

from __future__ import annotations

from typing import Any

from dataclasses import asdict
import secrets

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, FiniteFloat

from .control_authority import ControlTokenLike, as_control_authority
from .coordinator_auth import current_control_or_503
from .coordinator_pool_catalog import register_pool_catalog_routes
from .coordinator_pool_source import CoordinatorPoolSource
from .coordinator_relevance import register_relevance_routes
from .registrar_discovery import RegistrarSources
from .registrations import RegistrationKind
from .queue import TaskQueue
from .queue_records import TaskError


class ScheduleLeaseBody(BaseModel):
    holder: str
    holder_session: str | None = None
    ttl: float | None = None


class ReleaseLeaseBody(BaseModel):
    holder: str
    force: bool = False


class ObservedReleaseLeaseBody(BaseModel):
    holder: str
    expected_renewed_at: FiniteFloat


class AcquireResourceReservationBody(BaseModel):
    key: str
    owner: str
    ttl: float
    token: str | None = None


class BindResourceReservationBody(BaseModel):
    key: str
    owner: str
    token: str
    task_id: str


class ReleaseResourceReservationBody(BaseModel):
    key: str
    owner: str
    token: str


class RegistrationBody(BaseModel):
    kind: str
    spec: dict[str, Any]
    id: str | None = None
    machine: str | None = None
    env: str = "default"


class RegistrationStatusBody(BaseModel):
    status: str


def _bearer_credential(authorization: str) -> str | None:
    parts = authorization.split(None, 1)
    if len(parts) != 2 or parts[0].casefold() != "bearer" or not parts[1]:
        return None
    return parts[1]


def register_registry_routes(
    app: FastAPI,
    queue: TaskQueue,
    *,
    control_token: ControlTokenLike = None,
    cohort_source: CoordinatorPoolSource | None = None,
    relevance_sources: RegistrarSources | None = None,
) -> None:
    register_pool_catalog_routes(
        app, queue, control_token=control_token, cohort_source=cohort_source,
    )
    register_relevance_routes(app, queue, control_token=control_token, sources=relevance_sources)

    # -- schedule registry ---------------------------------------------------

    @app.post("/schedules")
    def register_schedule(entry: dict[str, Any]) -> dict[str, Any]:
        """Register (or upsert) a recurring schedule. 400 on a malformed entry."""
        try:
            return asdict(queue.register_schedule(entry))
        except TaskError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/schedules")
    def list_schedules(include_paused: bool = True) -> list[dict[str, Any]]:
        return [asdict(r) for r in queue.list_schedules(include_paused=include_paused)]

    @app.get("/schedules/{sid}")
    def get_schedule(sid: str) -> dict[str, Any]:
        rec = queue.get_schedule(sid)
        if rec is None:
            raise HTTPException(status_code=404, detail="no such schedule")
        return asdict(rec)

    @app.delete("/schedules/{sid}")
    def remove_schedule(sid: str) -> dict[str, Any]:
        if not queue.remove_schedule(sid):
            raise HTTPException(status_code=404, detail="no such schedule")
        return {"removed": True, "id": sid}

    @app.post("/schedules/{sid}/pause")
    def pause_schedule(sid: str) -> dict[str, Any]:
        try:
            return asdict(queue.set_schedule_paused(sid, True))
        except TaskError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/schedules/{sid}/resume")
    def resume_schedule(sid: str) -> dict[str, Any]:
        try:
            return asdict(queue.set_schedule_paused(sid, False))
        except TaskError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # -- supervisor registrations --------------------------------------------

    @app.post("/registrations/pool-definition")
    def register_pool_registration(request: Request, body: RegistrationBody) -> dict[str, Any]:
        """Version-1 lossless direct definition; old providers have no write route."""
        if body.kind != RegistrationKind.SUPERVISED_LANE or "pool_definition" not in body.spec:
            raise HTTPException(status_code=400, detail="a supervised lane pool definition is required")
        return register_registration(request, body)

    @app.post("/registrations")
    def register_registration(request: Request, body: RegistrationBody) -> dict[str, Any]:
        """Register (or upsert) a supervision unit; return its handle. 400 on a
        malformed kind/spec."""
        if body.kind == RegistrationKind.EVALUATOR:
            from .local_control_ipc import LOCAL_OS_PEER_SCOPE_KEY, LocalOSPeer
            from .task_scope import TASK_SCOPE_HEADER

            peer = request.scope.get(LOCAL_OS_PEER_SCOPE_KEY)
            local_peer_ok = (
                isinstance(peer, LocalOSPeer)
                and peer.authenticated
                and "authorization" not in request.headers
                and TASK_SCOPE_HEADER not in request.headers
            )
            if not local_peer_ok:
                control = current_control_or_503(as_control_authority(control_token))
                if control is None:
                    raise HTTPException(
                        status_code=503,
                        detail={
                            "code": "producer_control_unavailable",
                            "operation": "register",
                            "reason": "control_authority_not_configured",
                            "message": (
                                "evaluator registrations require a configured control token"
                            ),
                            "retryable": False,
                        },
                    )
                credential = _bearer_credential(request.headers.get("authorization", ""))
                if credential is None or not secrets.compare_digest(credential, control):
                    raise HTTPException(
                        status_code=403,
                        detail={
                            "code": "producer_control_forbidden",
                            "operation": "register",
                            "reason": "invalid_control_authority",
                            "message": (
                                "invalid or missing control bearer for evaluator registration"
                            ),
                            "retryable": False,
                        },
                    )
        try:
            return asdict(
                queue.register_registration(
                    body.kind,
                    body.spec,
                    reg_id=body.id,
                    machine=body.machine,
                    env=body.env,
                )
            )
        except TaskError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/registrations")
    def list_registrations(
        kind: str | None = None,
        machine: str | None = None,
        env: str | None = None,
        include_paused: bool = True,
    ) -> list[dict[str, Any]]:
        return [
            asdict(r)
            for r in queue.list_registrations(
                kind=kind, machine=machine, env=env, include_paused=include_paused
            )
        ]

    @app.get("/registrations/{rid}")
    def get_registration(rid: str) -> dict[str, Any]:
        rec = queue.get_registration(rid)
        if rec is None:
            raise HTTPException(status_code=404, detail="no such registration")
        return asdict(rec)

    @app.delete("/registrations/{rid}")
    def remove_registration(rid: str) -> dict[str, Any]:
        if not queue.remove_registration(rid):
            raise HTTPException(status_code=404, detail="no such registration")
        return {"removed": True, "id": rid}

    @app.post("/registrations/{rid}/status")
    def set_registration_status(rid: str, body: RegistrationStatusBody) -> dict[str, Any]:
        try:
            return asdict(queue.set_registration_status(rid, body.status))
        except TaskError as exc:
            code = 404 if str(exc).startswith("no such registration") else 400
            raise HTTPException(status_code=code, detail=str(exc)) from exc

    # -- schedule job-leases -------------------------------------------------

    @app.post("/schedule-leases/{scope}/acquire")
    def acquire_lease(scope: str, body: ScheduleLeaseBody) -> dict[str, Any]:
        lease, granted = queue.acquire_schedule_lease(
            scope, body.holder, holder_session=body.holder_session, ttl=body.ttl
        )
        return {"granted": granted, "lease": asdict(lease)}

    @app.post("/schedule-leases/{scope}/release")
    def release_lease(scope: str, body: ReleaseLeaseBody) -> dict[str, Any]:
        try:
            released = queue.release_schedule_lease(scope, body.holder, force=body.force)
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"released": released, "scope": scope}

    @app.post("/schedule-leases/{scope}/release-observed")
    def release_observed_lease(scope: str, body: ObservedReleaseLeaseBody) -> dict[str, Any]:
        try:
            released = queue.release_schedule_lease(
                scope, body.holder, expected_renewed_at=body.expected_renewed_at,
            )
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"released": released, "scope": scope}

    @app.get("/schedule-leases")
    def list_leases() -> list[dict[str, Any]]:
        return [asdict(lease) for lease in queue.list_schedule_leases()]

    @app.get("/schedule-leases/{scope}")
    def get_lease(scope: str) -> dict[str, Any] | None:
        lease = queue.get_schedule_lease(scope)
        return asdict(lease) if lease else None

    # -- external producer resource reservations ----------------------------

    @app.post("/resource-reservations/acquire")
    def acquire_resource_reservation(
        body: AcquireResourceReservationBody,
    ) -> dict[str, Any]:
        try:
            reservation, granted = queue.acquire_resource_reservation(
                body.key, body.owner, ttl=body.ttl, token=body.token
            )
        except TaskError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        payload = asdict(reservation)
        if not granted:
            payload.pop("token", None)
        return {"granted": granted, "reservation": payload}

    @app.post("/resource-reservations/bind")
    def bind_resource_reservation(body: BindResourceReservationBody) -> dict[str, Any]:
        try:
            return asdict(
                queue.bind_resource_reservation(
                    body.key, body.owner, body.token, body.task_id
                )
            )
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/resource-reservations/release")
    def release_resource_reservation(
        body: ReleaseResourceReservationBody,
    ) -> dict[str, Any]:
        try:
            released = queue.release_resource_reservation(
                body.key, body.owner, body.token
            )
        except TaskError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"released": released, "key": body.key}

    @app.get("/resource-reservations")
    def list_resource_reservations(
        owner_prefix: str | None = None,
        task_id: str | None = None,
    ) -> list[dict[str, Any]]:
        return [
            asdict(reservation)
            for reservation in queue.list_resource_reservations(
                owner_prefix=owner_prefix, task_id=task_id
            )
        ]
