"""Deprecated no-op compatibility routes for retired routing-assignment provenance.

Older independently installed clients may still call the routing-assignment
routes. During the declared deprecation window these routes keep answering
with the previous response keys instead of 404. They validate the old request
bodies, store nothing, publish no events, and mark every response as retired.
Remove this module and its registration only after the sunset date below.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import FastAPI, Response
from pydantic import BaseModel, ConfigDict, FiniteFloat

Json = dict[str, Any]

RETIRED_CONTRACT: Final = "routing-assignment-provenance/v1"
DEPRECATED_ON: Final = "2026-12-08"
SUNSET_ON: Final = "2027-03-08"
# RFC 9745 structured date and RFC 8594 HTTP-date for the values above.
DEPRECATION_HEADER: Final = "@1796688000"
SUNSET_HEADER: Final = "Mon, 08 Mar 2027 00:00:00 GMT"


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


def deprecation_notice() -> dict[str, str]:
    return {
        "contract": RETIRED_CONTRACT,
        "status": "retired",
        "behavior": "no-op: nothing is stored and no event is published",
        "deprecated": DEPRECATED_ON,
        "sunset": SUNSET_ON,
        "migration": "Stop calling these routes. There is no replacement.",
    }


def _mark(response: Response) -> None:
    response.headers["Deprecation"] = DEPRECATION_HEADER
    response.headers["Sunset"] = SUNSET_HEADER


def register_retired_routing_routes(app: FastAPI) -> None:
    @app.post("/spawn-reservations/{key}/routing-assignment")
    def record_routing_assignment(key: str, body: RoutingAssignmentBody, response: Response) -> Json:
        _mark(response)
        return {"created": False, "assignment": None, "retired": True, "deprecation": deprecation_notice()}

    @app.post("/routing-assignments/{assignment_id}/transition")
    def transition_routing_assignment(
        assignment_id: str, body: RoutingTransitionBody, response: Response,
    ) -> Json:
        _mark(response)
        return {"changed": False, "assignment": None, "retired": True, "deprecation": deprecation_notice()}

    @app.post("/routing-assignments/{assignment_id}/billing-ref")
    def record_routing_billing_ref(
        assignment_id: str, body: RoutingBillingRefBody, response: Response,
    ) -> Json:
        _mark(response)
        return {
            "created": False, "assignment_id": assignment_id,
            "retired": True, "deprecation": deprecation_notice(),
        }

    @app.get("/routing-assignments")
    def list_routing_assignments(
        response: Response, task_id: str | None = None, limit: int = 100,
    ) -> list[Json]:
        _mark(response)
        return []

    @app.get("/routing-assignments/{assignment_id}/events")
    def get_routing_assignment_events(assignment_id: str, response: Response) -> list[Json]:
        _mark(response)
        return []

    @app.get("/routing-assignments/{assignment_id}")
    def get_routing_assignment(assignment_id: str, response: Response) -> Json:
        _mark(response)
        return {"assignment_id": assignment_id, "retired": True, "deprecation": deprecation_notice()}
