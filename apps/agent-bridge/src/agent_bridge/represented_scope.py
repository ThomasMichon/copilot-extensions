"""Compose represented identity through the existing passive owner projection."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .bridge_inventory import BridgeSelectionError, project_bridges, select_bridge
from .bridge_observations import local_machine, normalize_targets
from .live_peer_address import LivePeerAddress

if TYPE_CHECKING:
    from .db import Database


def _owner_selection(
    state: Any, handle: str, *, address: LivePeerAddress | None = None,
) -> dict[str, Any] | None:
    from .routes.worktree_refresh import worktree_sources

    resolver = getattr(state, "resolver", None)
    cache = getattr(state, "worktree_discovery_cache", None)
    machine = local_machine(resolver)
    if cache is None or machine is None:
        return None
    configured = worktree_sources(resolver)
    owner_index: dict[str, list[tuple[str, Any]]] = {}
    for name, entries in cache.get_all().items():
        config = configured.get(name)
        if (
            config is None or not config.project or not config.worktree_discovery
            or config.host or config.provider
        ):
            continue
        for entry in entries:
            if entry.machine.casefold() == machine.casefold() and entry.last_session_id:
                for key in {entry.id, entry.last_session_id}:
                    owner_index.setdefault(key, []).append((config.project, entry))
    targets: list[dict[str, Any]] = []
    pending = [handle]
    visited: set[str] = set()
    included: set[tuple[str, int]] = set()
    while pending:
        key = pending.pop()
        if key in visited:
            continue
        visited.add(key)
        for project, entry in owner_index.get(key, []):
            owner = project, id(entry)
            if owner in included:
                continue
            included.add(owner)
            pending.extend((entry.id, entry.last_session_id))
            targets.append({
                "kind": "worktree", "handle": entry.id, "project": project,
                "worktree": {**entry.to_dict(), "machine": machine},
                "sources": ["worktrees"],
            })
    if not targets:
        return None
    owners = list(targets)
    workspaces = {item["worktree"]["id"] for item in owners}
    natives = {item["worktree"]["last_session_id"] for item in owners}
    registrations = {
        row["session_id"]: row
        for workspace in workspaces
        for row in state.db.list_live_sessions(worktree_id=workspace, include_dead=False)
    }
    for native in natives:
        row = state.db.get_live_session_exact(native)
        if row is not None and row["status"] not in {"expired", "taken-over"}:
            registrations[native] = row
    targets.extend({
        "kind": "live", "handle": row["session_id"],
        "registration": row, "sources": ["extension"],
    } for row in registrations.values())
    manager = getattr(state, "session_manager", None)
    if manager is not None:
        for session in manager.list_sessions():
            native = session.acp_session_id
            if session.target.worktree_id not in workspaces and native not in natives:
                continue
            status, _at_rest, liveness = session.public_state()
            targets.append({
                "kind": "managed", "handle": session.session_id, "sources": ["managed"],
                "session": {
                    "session_id": session.session_id, "acp_session_id": native,
                    "durable_session_id": native or session.session_id,
                    "agent_name": session.agent_name, "name": session.name,
                    "target_dir": session.target.cwd, "target_type": session.target.type,
                    "target_host": session.target.host, "project": session.target.project,
                    "worktree_id": session.target.worktree_id,
                    "status": status, "liveness": liveness, "read_only": False,
                },
            })
    normalized = normalize_targets(targets, resolver)
    for item in normalized:
        field = "session" if item["kind"] == "managed" else "registration"
        row = item.get(field)
        if row and (row.get("machine") or "").casefold() == machine.casefold():
            item[field] = {**row, "machine": machine}
    report = project_bridges(
        normalized, {"worktrees": cache._refresh.metadata()},
    )
    if address is not None:
        report["bridges"] = [
            row for row in report["bridges"]
            if (row["project"] or "").casefold() == address.project.casefold()
            and (row["machine"] or "").casefold() == address.machine.casefold()
        ]
    try:
        bridge: dict[str, Any] = select_bridge(report, handle)["bridge"]
    except BridgeSelectionError as exc:
        if exc.status == 409:
            raise
        if address is not None:
            raise BridgeSelectionError(404, "bridge_not_found") from exc
        return None
    if "worktrees" not in bridge["sources"]:
        if address is not None:
            raise BridgeSelectionError(404, "bridge_not_found")
        return None
    heads = {
        item["worktree"]["last_session_id"] for item in owners
        if (
            item["worktree"]["id"], item["project"], item["worktree"]["machine"]
        ) == (bridge["worktree_id"], bridge["project"], bridge["machine"])
    }
    if heads != {bridge["session_id"]}:
        raise BridgeSelectionError(409, "ambiguous_bridge_selector")
    return bridge


def _compose(row: dict[str, Any], bridge: dict[str, Any]) -> dict[str, Any]:
    return {
        **row,
        "repo": bridge["project"],
        **{
            key: row.get(key) or bridge.get(source)
            for key, source in (
                ("machine", "machine"),
                ("worktree_id", "worktree_id"), ("cwd", "directory"),
            )
        },
    }


def registration_scope(state: Any, row: dict[str, Any]) -> dict[str, Any]:
    """Fill absent scope only for an unambiguous exact native owner join."""
    try:
        bridge = _owner_selection(state, row["session_id"])
    except BridgeSelectionError:
        return row
    if bridge is None or bridge["registered_session_id"] != row["session_id"]:
        return row
    return _compose(row, bridge)


def resolve_registration(
    state: Any, handle: str, *, now: float, qualified_peer: bool = False,
) -> dict[str, Any] | None:
    """Keep exact-ID compatibility and fresh handle admission independent."""
    from .db_core import live_session_is_fresh

    db: Database = state.db
    exact = None if qualified_peer else db.get_live_session(handle)
    if exact is not None:
        return registration_scope(state, exact)
    address = LivePeerAddress.parse(handle)
    if qualified_peer and address is None:
        raise ValueError("peer address must be live:<machine>:<project>:<worktree>")
    bridge = _owner_selection(
        state, address.worktree if address else handle, address=address,
    )
    if bridge is not None:
        native = bridge["registered_session_id"]
        row = db.get_live_session(native) if native else None
        if (
            row is None or row["session_id"] != bridge["session_id"]
            or not live_session_is_fresh(row, now)
        ):
            return None
        return _compose(row, bridge)
    row = db.resolve_live_session(handle, now=now, qualified_peer=qualified_peer)
    if row is None and address is not None and _owner_source_unread(state):
        raise BridgeSelectionError(503, "owner_source_unavailable")
    return row


def _owner_source_unread(state: Any) -> bool:
    """An on-demand owner cache that has never completed a read is not absence."""
    cache = getattr(state, "worktree_discovery_cache", None)
    refresh = getattr(cache, "_refresh", None)
    return (
        cache is not None and refresh is not None
        and not refresh.initialized and not cache.get_all()
    )
