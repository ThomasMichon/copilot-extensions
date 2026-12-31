"""Attach read-side activity only to currently confirmed owner identities."""

from __future__ import annotations

from collections.abc import Callable
import sqlite3
import time
from typing import Any

from .bridge_native_activity import recorded_native_sessions, turn_activity
from .bridge_observations import local_machine
from .db_core import live_session_is_fresh
from .models import LiveSessionInfo
from .mux_activity_observer import (
    LocalMuxActivityObserver, MuxActivity, MuxKey, mux_key, registration_mux_key, registration_process,
)
from .registry_inbox_counts import registry_inbox_depths
from .status_schema import MAX_SUBSCRIPTIONS


def _owner_current(evidence: Any) -> bool:
    return isinstance(evidence, dict) and (
        evidence.get("observation_valid") is True or (
            evidence.get("freshness") == "fresh" and evidence.get("completeness") == "complete"
        )
    )


def _worktree_candidate(item: dict[str, Any], host: str | None) -> MuxKey | None:
    row = item.get("worktree") or {}
    machine = row.get("machine")
    if (
        not host or not isinstance(machine, str) or host.casefold() != machine.casefold()
        or row.get("mux_session") is not True or not _owner_current(item.get("observation"))
    ):
        return None
    sessions = recorded_native_sessions(row)
    return mux_key(next(iter(sessions)), row.get("id")) if len(sessions) == 1 else None


def _watchers(db: Any) -> set[str]:
    try:
        rows = db.execute_read(
            "SELECT watcher FROM bridge_status_subscriptions LIMIT ?", (MAX_SUBSCRIPTIONS + 1,),
        )
    except (AttributeError, sqlite3.Error, RuntimeError):
        return set()
    if len(rows) > MAX_SUBSCRIPTIONS:
        return set()
    return {row["watcher"] for row in rows}


def _generation(row: dict[str, Any]) -> tuple[Any, ...]:
    return tuple(row.get(key) for key in (
        "session_id", "worktree_id", "machine", "pid", "process_started_at", "registered_at", "cwd", "venue",
    ))


async def _mux_observations(
    state: Any, rows: dict[str, dict[str, Any]], worktrees: set[MuxKey],
    *, focused: bool = False,
) -> dict[MuxKey, MuxActivity]:
    observer = getattr(state, "mux_activity_observer", None)
    if not isinstance(observer, LocalMuxActivityObserver):
        return {}
    host = local_machine(getattr(state, "resolver", None))
    registrations = {
        key: pin for row in rows.values()
        if (key := registration_mux_key(row, host)) is not None
        and (pin := registration_process(row)) is not None
    }
    # A workspace never lends its candidate to a known stale/foreign
    # registration. It can independently qualify an unregistered conversation.
    picks = set(registrations) | {key for key in worktrees if key[0] not in rows}
    if not picks:
        return {}
    result = await observer.observe(picks, registrations=registrations, focused=focused)
    if not registrations.keys() & result.keys():
        return result
    try:
        current = {row["session_id"]: row for row in state.db.list_live_sessions(include_dead=False)}
    except (AttributeError, sqlite3.Error, RuntimeError):
        current = {}
    return {
        key: activity for key, activity in result.items()
        if key not in registrations or (
            (row := current.get(key[0])) is not None and registration_mux_key(row, host) == key
            and _generation(row) == _generation(rows[key[0]])
        )
    }


async def annotate_inventory_activity(
    state: Any, targets: list[dict[str, Any]], rows: dict[str, dict[str, Any]],
    *, activity_focus: str | None = None,
) -> None:
    host = local_machine(getattr(state, "resolver", None))
    candidates = [
        (item, key) for item in targets
        if item.get("kind") == "worktree" and (key := _worktree_candidate(item, host)) is not None
    ]
    if activity_focus is not None:
        from .bridge_inventory import _native

        aliases = {
            sid for item in targets
            if item.get("kind") == "managed" and item.get("handle") == activity_focus
            and (sid := _native(item)) is not None
        }
        candidates = [(item, key) for item, key in candidates if activity_focus in key or key[0] in aliases]
        subjects = {
            sid: raw for sid, raw in rows.items()
            if sid == activity_focus or sid in aliases or raw.get("worktree_id") == activity_focus
        }
    else:
        subjects = rows
    observed = await _mux_observations(state, subjects, {key for _, key in candidates}, focused=activity_focus is not None)
    for item, key in candidates:
        if key[0] not in rows and (activity := observed.get(key)) is not None:
            item["mux_activity"] = {"session_id": key[0], **activity.activity()}
    watchers = _watchers(getattr(state, "db", None)) if rows else set()
    now = time.time()
    for item in targets:
        sid = item.get("handle")
        if item.get("kind") != "live" or not isinstance(sid, str) or (raw := rows.get(sid)) is None:
            continue
        if live_session_is_fresh(raw, now) and raw["session_id"] in watchers:
            item["registration"]["waiting"] = True
        key = mux_key(raw["session_id"], raw.get("worktree_id"))
        if key is not None and (activity := observed.get(key)) is not None:
            item["mux_activity"] = {"session_id": key[0], **activity.activity()}


async def read_live_infos(
    state: Any, rows: list[dict[str, Any]],
    to_info: Callable[[dict[str, Any], int | None], LiveSessionInfo],
) -> list[LiveSessionInfo]:
    depths = registry_inbox_depths(state.db, rows)
    mux = await _mux_observations(state, {row["session_id"]: row for row in rows}, set(), focused=len(rows) == 1)
    watchers = _watchers(state.db) if rows else set()
    now = time.time()
    infos = []
    for row in rows:
        sid = row["session_id"]
        info = to_info(row, depths.get(sid))
        if not live_session_is_fresh(row, now):
            infos.append(info)
            continue
        key = mux_key(sid, row.get("worktree_id"))
        obs = mux.get(key) if key is not None else None
        updates: dict[str, Any] = {"waiting": True} if sid in watchers else {}
        if obs is not None:
            selected = turn_activity(info.model_dump(), obs.activity())
            if selected["turn_state_source"] == "mux":
                updates.update(obs.activity())
        infos.append(info.model_copy(update=updates) if updates else info)
    return infos
