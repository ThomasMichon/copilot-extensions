"""Reconcile compatible host observations before applying consumer filters."""

from __future__ import annotations

from typing import Any

from .bridge_native_activity import TURN_OBSERVATION_FIELDS


def merge_rows(rows: list[dict[str, Any]]) -> tuple[dict[str, Any], bool]:
    """Prefer positive current evidence without turning history into ownership."""
    ordered = sorted(rows, key=lambda row: str((row.get("route") or {}).get("host") or ""))
    qualified = [row for row in ordered if type(row.get("active")) is bool]
    active = [row for row in qualified if row["active"]] or qualified or [
        row
        for row in ordered
        if row.get("live") is True
        or row.get("control") == "registered"
        or row.get("control_reason") == "identity_ambiguous"
    ]
    active.extend(
        row for row in ordered
        if row.get("control_reason") == "identity_ambiguous" and row not in active
    )
    current_ids = {
        value
        for row in active
        for value in [
            row.get("session_id"),
            *(
                row.get("observed_session_ids", [])
                if row.get("control_reason") == "identity_ambiguous"
                else []
            ),
        ]
        if isinstance(value, str) and value
    }
    conflict = len(current_ids) > 1 or any(
        row.get("control_reason") == "identity_ambiguous" for row in active
    )
    retained_ids = {
        row["session_id"]
        for row in ordered
        if isinstance(row.get("session_id"), str) and row["session_id"]
    }
    native = (
        next(iter(current_ids))
        if len(current_ids) == 1
        else (next(iter(retained_ids)) if not active and len(retained_ids) == 1 else None)
    )
    candidates = active or ordered
    if native:
        candidates = [row for row in ordered if row.get("session_id") == native] or candidates
    primary = max(
        candidates,
        key=lambda row: (
            row.get("control") == "registered",
            row.get("live") is True,
            (row.get("route") or {}).get("kind") == "live",
        ),
    )
    merged = dict(primary)
    workspaces = {row["worktree_id"] for row in ordered if row.get("worktree_id")}
    if not merged.get("worktree_id") and len(workspaces) == 1:
        # Managed-only projections infer "worktree"; the worktree source is authoritative.
        workspace = max(
            (row for row in ordered if row.get("worktree_id")),
            key=lambda row: "worktrees" in (row.get("sources") or []),
        )
        merged["worktree_id"] = workspace["worktree_id"]
        if workspace.get("location_kind"):
            merged["location_kind"] = workspace["location_kind"]
    # Control routing and execution metadata can come from different owners.
    managed = [
        row for row in ordered
        if native and not conflict and row.get("session_id") == native
        and (row.get("managed_session_id") or row.get("retained_managed_session_id"))
        and row.get("hosting") not in (None, "unknown")
    ]
    if managed:
        execution = max(
            managed,
            key=lambda row: (bool(row.get("managed_session_id")), row.get("live") is True),
        )
        if "hosting" in execution:
            merged["hosting"] = execution["hosting"]
            if "hosting_reason" in execution:
                merged["hosting_reason"] = execution["hosting_reason"]
            elif "hosting_reason" in merged:
                merged["hosting_reason"] = None
        for field in ("transport", "transport_host"):
            if field in execution:
                merged[field] = execution[field]
    ambiguous = conflict or (not active and len(retained_ids) > 1)
    live = (
        True
        if any(row.get("live") is True for row in ordered)
        else (None if any(row.get("live") is None for row in ordered) else False)
    )
    merged.update(
        session_id=None if conflict else native,
        live=live,
        status="running" if live else "dormant" if live is False else "retained",
        session_count=max(
            (
                row.get("session_count", 0)
                for row in ordered
                if type(row.get("session_count", 0)) is int
            ),
            default=0,
        ),
        sources=list(
            dict.fromkeys(source for row in ordered for source in row.get("sources", []))
        ),
        observed_session_ids=sorted(current_ids if active else retained_ids),
        identity_aliases=sorted(
            {
                value
                for row in ordered
                if (
                    (native and not conflict and row.get("session_id") == native)
                    or (ambiguous and row in candidates)
                )
                for value in [
                    row.get("managed_session_id"),
                    row.get("registered_session_id"),
                    row.get("retained_managed_session_id"),
                    *(
                        row["identity_aliases"]
                        if isinstance(row.get("identity_aliases"), list)
                        else []
                    ),
                ]
                if isinstance(value, str) and value
            }
        ),
    )
    exact_live = [
        row for row in ordered
        if native and not ambiguous and row.get("live") is True and row.get("session_id") == native
    ]
    merged.update(_merge_turn(exact_live, primary))
    if any("active" in row for row in ordered):
        matching = [row for row in ordered if native and row.get("session_id") == native]
        activity = {row["active"] for row in matching if type(row.get("active")) is bool}
        unknown_reasons = [
            row["activity_reason"] for row in matching
            if row.get("active") is None and isinstance(row.get("activity_reason"), str)
        ]
        conflicted = len(activity) > 1 or "native_activity_conflict" in unknown_reasons
        confirmed = (
            next(iter(activity)) if len(activity) == 1 and not ambiguous and not conflicted
            else None
        )
        merged["active"] = confirmed
        merged["activity_reason"] = (
            None if confirmed is True
            else next((
                row.get("activity_reason") for row in matching if row.get("active") is False
            ), "process-exited") if confirmed is False
            else "native_activity_conflict" if conflicted
            else "native_identity_unconfirmed" if ambiguous or native is None
            else next(iter(unknown_reasons), "native_process_unconfirmed")
        )
    routes = []
    for row in ordered:
        route = row.get("route")
        if isinstance(route, dict) and route not in routes:
            routes.append(dict(route))
    if routes:
        merged["routes"] = routes
    if conflict:
        merged.update(
            control="unavailable",
            control_reason="identity_ambiguous",
            managed_session_id=None,
            registered_session_id=None,
        )
        merged["route"] = {
            **(primary.get("route") or {}),
            "handle": merged["handle"],
            "kind": merged.get("location_kind", "worktree"),
        }
    elif not active and len(retained_ids) > 1:
        merged.update(
            control="unavailable",
            control_reason="retained_head_unknown",
            managed_session_id=None,
            registered_session_id=None,
            retained_managed_session_id=None,
        )
    return merged, conflict


def _merge_turn(exact_live: list[dict[str, Any]], primary: dict[str, Any]) -> dict[str, Any]:
    projected: dict[str, Any] = dict.fromkeys(TURN_OBSERVATION_FIELDS)
    if not exact_live:
        return projected
    observed = [row for row in exact_live if row.get("turn_state_source") in {"registration", "managed", "mux"}]
    source = max(
        observed,
        key=lambda row: (row.get("turn_state_source") != "mux",
                         str(row.get("last_activity_at") or "")),
        default=primary if primary in exact_live else {},
    )
    projected.update({key: source.get(key) for key in projected if key != "undelivered_inbox_depth"})
    depths = [
        row["undelivered_inbox_depth"] for row in (primary, *exact_live)
        if row in exact_live and type(row.get("undelivered_inbox_depth")) is int
    ]
    if depths:
        projected["undelivered_inbox_depth"] = depths[0]
    return projected
