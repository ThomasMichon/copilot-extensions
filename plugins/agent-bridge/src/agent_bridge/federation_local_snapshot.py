"""Bounded observations of the local spoke's snapshot collections."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from .federation_bridge_projection import validate_bridge_inventory_report
from .federation_wire import CollectionStatus

if TYPE_CHECKING:
    from fastapi import FastAPI

log = logging.getLogger("agent-bridge.federation.runtime")
_LOCAL_SNAPSHOT_TIMEOUT_S = 10.0
CollectionRows = list[dict[str, Any]]
CollectionObservation = tuple[CollectionRows, CollectionStatus]


def item_key(row: dict[str, Any], candidates: tuple[str, ...]) -> str | None:
    for field in candidates:
        val = row.get(field)
        if isinstance(val, str) and val:
            return val
    return None


def index_rows(rows: CollectionRows, candidates: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = item_key(row, candidates)
        if key is not None:
            out[key] = row
    return out


async def observe_collection(
    name: str, reader: Callable[[], Awaitable[CollectionRows | CollectionObservation]],
    keys: tuple[str, ...],
) -> CollectionObservation:
    try:
        observed = await asyncio.wait_for(reader(), timeout=_LOCAL_SNAPSHOT_TIMEOUT_S)
        rows, completeness = observed if isinstance(observed, tuple) else (observed, "complete")
        if len(index_rows(rows, keys)) != len(rows):
            raise ValueError("unidentifiable or duplicate snapshot rows")
    except Exception as exc:
        log.debug("Federation collection %s incomplete (%s)", name, type(exc).__name__)
        return [], "incomplete"
    return rows, completeness


async def local_agents(app: FastAPI) -> list[dict[str, Any]]:
    resolver = getattr(app.state, "resolver", None)
    if (
        resolver is None
        or not getattr(app.state, "topology_ready", True)
        or getattr(resolver, "repository_inventory_unavailable", False)
    ):
        raise RuntimeError("local agent roster is not ready")
    rows = []
    for config in resolver.agents.values():
        if config.provider or not config.spawnable_as_target:
            continue
        if config.host and not resolver._is_local_loopback_agent(config):
            continue
        row = dict(resolver._agent_to_dict(config))
        row.pop("env", None)
        rows.append(row)
    return rows


async def local_owned_worktrees(app: FastAPI) -> CollectionObservation:
    from .bridge_observations import local_machine
    from .routes.worktree_refresh import worktree_sources
    from .routes.worktrees import cache_for_app, is_native_local_source

    resolver = app.state.resolver
    machine = local_machine(resolver)
    if not machine or getattr(resolver, "repository_inventory_unavailable", False):
        raise RuntimeError("local worktree ownership is unknown")
    configured = worktree_sources(resolver)
    inventory_only = getattr(resolver, "inventory_sources", None) or {}
    owners = {
        name for name, cfg in configured.items()
        if cfg.project and cfg.worktree_discovery and is_native_local_source(cfg, resolver)
    }
    if not owners:
        return [], "complete"

    cache = cache_for_app(app)
    warm = cache.warm_local_if_stale(owners, transport_free=True)
    if warm is not None:
        await asyncio.shield(warm)
    if app.state.resolver is not resolver or worktree_sources(resolver) != configured:
        raise RuntimeError("local worktree source selection changed")
    groups = cache.get_all()
    observations = cache._refresh.metadata().get("sources", {})
    rows: dict[str, dict[str, Any]] = {}
    completeness: CollectionStatus = "complete"
    for owner in sorted(
        owners, key=lambda name: (name in inventory_only, bool(configured[name].host), name),
    ):
        state = observations.get(owner, {})
        if state.get("completeness") != "complete" or state.get("freshness") != "fresh":
            completeness = "incomplete"
            continue
        for item in groups.get(owner, ()):
            if item.machine != machine:
                raise RuntimeError("local worktree observation changed execution owner")
            row = item.to_dict()
            previous = rows.get(item.id)
            if previous is not None and previous.get("path") != row.get("path"):
                raise RuntimeError("ambiguous local worktree identity")
            rows.setdefault(item.id, {**row, "agent": owner})
    return list(rows.values()), completeness


async def _local_get_json(client: httpx.AsyncClient, path: str) -> Any:
    try:
        resp = await asyncio.wait_for(
            client.get(path, timeout=_LOCAL_SNAPSHOT_TIMEOUT_S),
            timeout=_LOCAL_SNAPSHOT_TIMEOUT_S,
        )
    except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
        raise RuntimeError(f"Local snapshot GET {path} timed out") from exc
    if resp.status_code != 200:
        raise RuntimeError(f"Local snapshot GET {path} returned HTTP {resp.status_code}")
    try:
        return resp.json()
    except ValueError as exc:
        raise RuntimeError(f"Local snapshot GET {path} returned invalid JSON") from exc


async def managed_session_rows(app: FastAPI, client: httpx.AsyncClient) -> CollectionRows:
    deferred = getattr(app.state, "deferred_cold_start", None)
    if deferred is not None and not deferred.loaded:
        raise RuntimeError("local managed session inventory is not loaded")
    sessions_raw = await _local_get_json(client, "/api/v1/sessions")
    if not isinstance(sessions_raw, dict) or not isinstance(sessions_raw.get("sessions"), list):
        raise RuntimeError("Invalid /api/v1/sessions snapshot payload")
    mgr = getattr(app.state, "session_manager", None)
    event_log_map: dict[str, Any] | None = None
    if mgr is not None:
        iter_logs = getattr(mgr, "iter_event_logs", None)
        if callable(iter_logs):
            event_log_map = dict(iter_logs())
    sessions: CollectionRows = []
    for s in sessions_raw["sessions"]:
        if not isinstance(s, dict):
            raise RuntimeError("Invalid managed session snapshot row")
        row = dict(s)
        sid = row.get("session_id") or row.get("id")
        if isinstance(sid, str):
            ev_log = None
            if event_log_map is not None:
                ev_log = event_log_map.get(sid)
            elif mgr is not None:
                sess_obj = mgr.get_session(sid)
                ev_log = getattr(sess_obj, "event_log", None) if sess_obj is not None else None
            if ev_log is not None:
                cid = getattr(ev_log, "continuity_id", None)
                if isinstance(cid, str) and cid:
                    row["continuity_id"] = cid
        sessions.append(row)
    return sessions


async def live_session_rows(app: FastAPI, client: httpx.AsyncClient) -> CollectionRows:
    live_raw = await _local_get_json(client, "/api/v1/live-sessions")
    if not isinstance(live_raw, dict) or not isinstance(live_raw.get("live_sessions"), list):
        raise RuntimeError("Invalid /api/v1/live-sessions snapshot payload")
    live_store = getattr(app.state, "live_event_store", None)
    live_sessions: CollectionRows = []
    for ls in live_raw["live_sessions"]:
        if not isinstance(ls, dict):
            raise RuntimeError("Invalid live session snapshot row")
        row = dict(ls)
        sid = row.get("session_id") or row.get("id")
        if live_store is not None and isinstance(sid, str):
            ev_log = live_store.get(sid)
            if ev_log is not None:
                cid = getattr(ev_log, "continuity_id", None)
                if isinstance(cid, str) and cid:
                    row["continuity_id"] = cid
        live_sessions.append(row)
    return live_sessions


async def local_bridge_inventory(
    client: httpx.AsyncClient,
) -> tuple[dict[str, Any], float, float]:
    """Observe the local spoke's authoritative /api/v1/bridges?local_only=true report.

    Returns ``(validated_report, sample_elapsed_s, sampled_at_mono)``.
    """
    started = time.monotonic()
    raw = await _local_get_json(client, "/api/v1/bridges?local_only=true")
    finished = time.monotonic()
    report = validate_bridge_inventory_report(raw)
    elapsed = max(0.0, finished - started)
    offset = report.get("freshness_sample_offset_s")
    if isinstance(offset, (int, float)) and not isinstance(offset, bool):
        offset_s = float(offset)
        if 0.0 <= offset_s <= elapsed:
            elapsed = max(0.0, elapsed - offset_s)
    return report, elapsed, finished
