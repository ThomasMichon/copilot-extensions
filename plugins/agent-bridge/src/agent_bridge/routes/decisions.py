"""Authenticated decision-router endpoints (/api/v1/fleet-snapshot, /api/v1/decisions/*)."""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..decision_client import DecisionRpcError, PersistentDecisionClient
from ..decision_config import DecisionRouterConfig
from ..fleet_snapshot import FleetSnapshotProvider
from ..prompt_router import PromptRouter, RouteDecision

log = logging.getLogger("agent-bridge")

router = APIRouter(tags=["decisions"])


class RoutePromptRequest(BaseModel):
    """Request body for POST /api/v1/decisions/route."""

    prompt: str = Field(..., min_length=1, max_length=16_000)
    mode: Literal["shadow", "route"] = "shadow"
    model: str | None = None


class RawDecisionAskRequest(BaseModel):
    """Generic authenticated passthrough for POST /api/v1/decisions/ask."""

    context: dict[str, Any]
    questions: list[dict[str, Any]] = Field(..., min_length=1, max_length=32)
    model: str | None = None
    timeout_ms: int | None = Field(default=None, ge=250, le=30_000)


def _decision_config(request: Request) -> DecisionRouterConfig:
    cfg = getattr(request.app.state, "config", None)
    dc = getattr(cfg, "decision_router", None)
    return dc if isinstance(dc, DecisionRouterConfig) else DecisionRouterConfig()


def get_decision_client(request: Request) -> PersistentDecisionClient:
    client = getattr(request.app.state, "decision_client", None)
    if isinstance(client, PersistentDecisionClient):
        return client
    client = PersistentDecisionClient(_decision_config(request))
    request.app.state.decision_client = client
    return client


def get_snapshot_provider(request: Request) -> FleetSnapshotProvider:
    provider = getattr(request.app.state, "fleet_snapshot_provider", None)
    if isinstance(provider, FleetSnapshotProvider):
        return provider
    dc = _decision_config(request)
    provider = FleetSnapshotProvider(enrichment_files=dc.enrichment_files)
    request.app.state.fleet_snapshot_provider = provider
    return provider


@router.get("/api/v1/fleet-snapshot")
async def get_fleet_snapshot(
    request: Request,
    detail: Literal["wave1", "wave2"] = Query(default="wave1"),
) -> dict[str, Any]:
    """Return the current programmatic fleet snapshot without invoking an agent."""
    provider = get_snapshot_provider(request)
    snapshot = provider.build_from_app(request.app)
    return snapshot.to_dict(detail=detail)


@router.post("/api/v1/decisions/route")
async def route_prompt(
    body: RoutePromptRequest,
    request: Request,
) -> dict[str, Any]:
    """Classify and route a prompt over the live fleet snapshot (fail-closed)."""
    dc = _decision_config(request)
    provider = get_snapshot_provider(request)
    snapshot = provider.build_from_app(request.app)
    client = get_decision_client(request)
    router_engine = PromptRouter(client, dc)
    try:
        decision = await router_engine.route(
            body.prompt,
            snapshot,
            mode=body.mode,
            model=body.model,
        )
    except DecisionRpcError as exc:
        log.warning("Decision routing degraded (%s): %s", exc.kind, exc)
        fallback = RouteDecision(
            action="steward-direct",
            ask_type="steward-direct",
            omnibox_outcome="steward-answer",
            gate_reasons=[f"decision_engine_{exc.kind}"],
            tier="degraded",
            waves=0,
            degraded=True,
        )
        return fallback.to_dict()
    return decision.to_dict()


@router.post("/api/v1/decisions/ask")
async def decisions_ask(
    body: RawDecisionAskRequest,
    request: Request,
) -> dict[str, Any]:
    """Authenticated passthrough to the resident persistent `decisions.ask` client."""
    client = get_decision_client(request)
    try:
        return await client.ask(
            context=body.context,
            questions=body.questions,
            model=body.model,
            timeout_ms=body.timeout_ms,
        )
    except DecisionRpcError as exc:
        status = (
            429
            if exc.kind == "rateLimited"
            else (400 if exc.kind in ("invalidRequest", "tooLarge") else 503)
        )
        raise HTTPException(
            status_code=status,
            detail={
                "kind": exc.kind,
                "message": str(exc),
                "retry_after_ms": exc.retry_after_ms,
            },
        ) from exc
