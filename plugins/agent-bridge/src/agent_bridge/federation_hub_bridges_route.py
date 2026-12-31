"""Caller-authenticated Hub route for projected fleet Bridge inventory."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from .federation_hub_routes import _hub_store, _require_caller_auth

bridges_router = APIRouter()


@bridges_router.get("/api/v1/federation/inventory-freshness")
async def inventory_freshness_snapshot(request: Request) -> dict[str, Any]:
    _require_caller_auth(request)
    return _hub_store(request.app).inventory_freshness()


@bridges_router.get("/api/v1/bridges")
async def list_bridges(
    request: Request,
    project: str | None = None,
    machine: str | None = None,
    namespace: str | None = None,
    status: str | None = None,
    live: bool = False,
    active: bool = False,
    fleet: bool = False,
    coverage: bool = False,
    local_only: bool = False,
    hosts: str | None = None,
    excluded_hosts: str | None = None,
    exclude_spoke_id: str | None = None,
    expected_hosts: str | None = None,
) -> JSONResponse:
    _require_caller_auth(request)
    if local_only:
        raise HTTPException(
            status_code=400, detail="local_only is not supported on a zero-agent federation hub"
        )
    if fleet and hosts is not None:
        raise HTTPException(status_code=400, detail="fleet conflicts with explicit hosts")
    void_flags = (fleet, coverage)
    del void_flags
    store = _hub_store(request.app)
    selected_hosts = [h.strip() for h in hosts.split(",") if h.strip()] if hosts else []
    report = store.project_bridges_fleet(
        project=project,
        machine=machine,
        namespace=namespace,
        status=status,
        live=live,
        active=active,
        excluded_hosts=excluded_hosts.split(",") if excluded_hosts else (),
        exclude_spoke_id=exclude_spoke_id,
        expected_hosts=(
            selected_hosts
            if selected_hosts
            else (expected_hosts.split(",") if expected_hosts else ())
        ),
        only_hosts=selected_hosts or None,
    )
    feed = report.get("federation_feed") or {}
    return JSONResponse(
        content=report,
        headers={
            "X-Agent-Bridge-Hub-Epoch": str(feed.get("hub_epoch") or store.hub_epoch),
            "X-Agent-Bridge-Fleet-Cursor": str(feed.get("cursor", 0)),
        },
    )
