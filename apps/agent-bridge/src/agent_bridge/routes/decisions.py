"""Authenticated decision-router endpoints (/api/v1/fleet-snapshot, /api/v1/decisions/*)."""

from __future__ import annotations

import logging
from typing import Any, Literal

from fastapi import APIRouter, FastAPI, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..decision_client import DecisionRpcError, PersistentDecisionClient
from ..decision_config import DecisionRouterConfig
from ..fleet_snapshot import FleetSnapshotProvider
from ..prompt_router import PromptRouter, RouteDecision, ShadowLogWriter

log = logging.getLogger("agent-bridge")

router = APIRouter(tags=["decisions"])


class RoutePromptRequest(BaseModel):
    """Request body for POST /api/v1/decisions/route."""

    prompt: str = Field(..., min_length=1, max_length=16_000)
    mode: Literal["shadow", "route"] = "shadow"
    model: str | None = None


class _DecisionAskFields(BaseModel):
    context: dict[str, Any]
    questions: list[dict[str, Any]] = Field(..., min_length=1, max_length=32)
    model: str | None = None


class RawDecisionAskRequest(_DecisionAskFields):
    """Generic authenticated passthrough for POST /api/v1/decisions/ask."""

    timeout_ms: int | None = Field(default=None, ge=250, le=30_000)


class SingleDecisionAskRequest(_DecisionAskFields):
    """An interactive decision with one attempt and a smaller time budget."""

    timeout_ms: int = Field(default=2500, ge=250, le=2500)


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


def get_shadow_writer(request: Request) -> ShadowLogWriter | None:
    existing = getattr(request.app.state, "decision_shadow_writer", None)
    if isinstance(existing, ShadowLogWriter):
        return existing
    dc = _decision_config(request)
    path = dc.resolved_shadow_log_path()
    if path is None:
        return None
    writer = ShadowLogWriter(path, max_bytes=dc.shadow_log_max_bytes)
    request.app.state.decision_shadow_writer = writer
    return writer


async def close_decision_runtime(app: FastAPI) -> None:
    """Close lazy-started decision client and shadow writer on any app lifespan."""
    targets = [app]
    serving_target = getattr(app, "_serving_target", None)
    if serving_target is not None and serving_target is not app:
        targets.append(serving_target)
    for target in targets:
        state = getattr(target, "state", None)
        if state is None:
            continue
        client = getattr(state, "decision_client", None)
        if client is not None and hasattr(client, "close"):
            state.decision_client = None
            try:
                await client.close()
            except Exception:
                log.warning("Decision client shutdown failed", exc_info=True)
        writer = getattr(state, "decision_shadow_writer", None)
        if isinstance(writer, ShadowLogWriter):
            state.decision_shadow_writer = None
            try:
                writer.close()
            except Exception:
                log.warning("Decision shadow writer shutdown failed", exc_info=True)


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
    dc = _decision_config(request)
    provider = get_snapshot_provider(request)
    snapshot = provider.build_from_app(request.app, max_age_s=dc.snapshot_max_age_s)
    return snapshot.to_dict(detail=detail)


@router.post("/api/v1/decisions/route")
async def route_prompt(
    body: RoutePromptRequest,
    request: Request,
) -> dict[str, Any]:
    """Classify and route a prompt over the live fleet snapshot (fail-closed)."""
    dc = _decision_config(request)
    provider = get_snapshot_provider(request)
    snapshot = provider.build_from_app(request.app, max_age_s=dc.snapshot_max_age_s)
    client = get_decision_client(request)
    router_engine = PromptRouter(client, dc, shadow_writer=get_shadow_writer(request))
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
        raise _decision_http_error(exc) from exc


@router.post("/api/v1/decisions/ask-once")
async def decisions_ask_once(
    body: SingleDecisionAskRequest, request: Request,
) -> dict[str, Any]:
    """Single attempt with no retry or alternate-model fallback."""
    try:
        return await get_decision_client(request).ask_once(
            context=body.context, questions=body.questions, model=body.model,
            timeout_ms=body.timeout_ms,
        )
    except DecisionRpcError as exc:
        raise _decision_http_error(exc) from exc


def _decision_http_error(exc: DecisionRpcError) -> HTTPException:
    status = 429 if exc.kind == "rateLimited" else (
        400 if exc.kind in ("invalidRequest", "tooLarge") else 503
    )
    return HTTPException(
        status_code=status,
        detail={
            "kind": exc.kind,
            "message": str(exc),
            "retry_after_ms": exc.retry_after_ms,
        },
    )
