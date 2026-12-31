"""Read-only conversation projection over the existing Bridge inventory owners."""

from __future__ import annotations

import ntpath
import posixpath
from typing import Any

from .bridge_native_activity import (
    native_activity, observed_native_sessions, recorded_native_sessions, registry_activity, turn_activity,
    unlisted_live_candidate,
    workspace_native_identities,
)

CAPABILITY = "bridge_inventory"
_TERMINAL = {"stopped", "ended", "failed", "expired", "taken-over", "closed"}


class BridgeSelectionError(ValueError):
    """An exact conversation selector is absent, ambiguous or unconfirmed."""

    def __init__(self, status: int, reason: str) -> None:
        self.status = status
        self.reason = reason
        super().__init__(reason)


def match_bridges(report: dict[str, Any], handle: str) -> list[dict[str, Any]]:
    """Return every projected conversation row matching an exact selector."""
    keys = (
        "handle",
        "worktree_id",
        "session_id",
        "managed_session_id",
        "registered_session_id",
        "retained_managed_session_id",
    )
    return [
        row
        for row in report["bridges"]
        if any(row.get(key) == handle for key in keys)
        or any(
            isinstance(row.get(key), list) and handle in row[key]
            for key in ("observed_session_ids", "identity_aliases")
        )
    ]


def select_bridge(report: dict[str, Any], handle: str) -> dict[str, Any]:
    """Select one projected conversation, never a profile or potential placement."""
    if not isinstance(handle, str) or not handle.strip():
        raise BridgeSelectionError(400, "invalid_bridge_selector")
    matches = match_bridges(report, handle)
    if len(matches) > 1 or any(
        row.get("control_reason") in ("identity_ambiguous", "retained_head_unknown")
        for row in matches
    ):
        raise BridgeSelectionError(409, "ambiguous_bridge_selector")
    if not matches:
        if not report.get("complete_strict", report["complete"]):
            raise BridgeSelectionError(503, "bridge_inventory_incomplete")
        raise BridgeSelectionError(404, "bridge_not_found")
    return {
        "version": 1,
        "bridge": matches[0],
        "sources": report["sources"],
        "complete": report["complete"],
    }


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _scope_path(value: str | None) -> str | None:
    if value is None:
        return None
    if ntpath.splitdrive(value)[0] or "\\" in value:
        return ntpath.normcase(ntpath.normpath(value))
    return posixpath.normpath(value)


def _identity(target: dict[str, Any]) -> tuple[str | None, str | None, str | None, str | None]:
    kind = target.get("kind")
    row = (
        target.get("worktree")
        if kind == "worktree"
        else (target.get("session") if kind == "managed" else target.get("registration"))
    )
    row = row if isinstance(row, dict) else {}
    project = _text(target.get("project")) or _text(row.get("project"))
    machine = _text(row.get("machine"))
    workspace = _text(row.get("id" if kind == "worktree" else "worktree_id"))
    directory = _text(
        row.get("path" if kind == "worktree" else ("target_dir" if kind == "managed" else "cwd"))
    )
    return project, machine, workspace, directory


def _native(item: dict[str, Any]) -> str | None:
    row = item.get("session") or item.get("registration") or item.get("worktree") or {}
    if item.get("kind") == "worktree":
        observed = recorded_native_sessions(row)
        if observed:
            return next(iter(observed)) if len(observed) == 1 else None
    if item.get("kind") == "managed":
        native = _text(row.get("acp_session_id"))
        durable = _text(row.get("durable_session_id"))
        return native or (durable if durable != row.get("session_id") else None)
    return _text(row.get("durable_session_id")) or _text(
        row.get(
            "session_id" if item.get("kind") == "live" else "acp_session_id",
        )
    ) or (_text(row.get("last_session_id")) if item.get("kind") == "worktree" else None)


def _scope_machine(value: str | None) -> str | None:
    return value.casefold() if value is not None else None


def _scope_conflicts(first: dict[str, Any], second: dict[str, Any]) -> bool:
    a, b = _identity(first), _identity(second)
    return any(
        x and y and x != y
        for x, y in zip(
            (a[0], _scope_machine(a[1]), a[2], _scope_path(a[3])),
            (b[0], _scope_machine(b[1]), b[2], _scope_path(b[3])),
            strict=True,
        )
    )


def _matches(first: dict[str, Any], second: dict[str, Any]) -> bool:
    if _scope_conflicts(first, second):
        return False
    a, b = _identity(first), _identity(second)
    if a[2] and b[2]:
        return a[2] == b[2]
    native_a, native_b = _native(first), _native(second)
    if (
        first.get("kind") == "worktree" and native_b in workspace_native_identities(first["worktree"])
        or second.get("kind") == "worktree" and native_a in workspace_native_identities(second["worktree"])
    ):
        return True
    if native_a and native_b:
        return native_a == native_b
    return bool(a[1] and b[1] and a[3] and b[3] and (ntpath.isabs(a[3]) or posixpath.isabs(a[3])))


def _sessionless_workspace(item: dict[str, Any]) -> bool:
    return item.get("kind") == "worktree" and not workspace_native_identities(item["worktree"])


def _matches_group(
    item: dict[str, Any], group: list[dict[str, Any]], *, sole_history: bool = False,
) -> bool:
    if any(_scope_conflicts(item, other) for other in group):
        return False
    if _archive_history(item) or any(_archive_history(other) for other in group):
        native = _native(item)
        if not native or any(
            (other_native := _native(other)) and other_native != native
            for other in group
        ):
            return False
        workspace = _identity(item)[2]
        return any(
            _native(other) == native
            or (
                other.get("kind") == "worktree"
                and native in workspace_native_identities(other["worktree"])
            )
            # The owner's only retained conversation covers a workspace whose
            # cached row has no head; distinct conversations never merge here.
            or (
                sole_history and _archive_history(item) and bool(workspace)
                and _sessionless_workspace(other) and _identity(other)[2] == workspace
            )
            for other in group
        )
    if not any(_matches(item, other) for other in group):
        return False
    workspace, native = _identity(item)[2], _native(item)
    if native and any(
        other.get("kind") == "worktree"
        and native in workspace_native_identities(other["worktree"])
        for other in group
    ):
        return True
    return bool(
        not native
        or any(workspace and workspace == _identity(other)[2] for other in group)
        or not any(_native(other) and _native(other) != native for other in group)
    )


def _archive_history(item: dict[str, Any]) -> bool:
    sources = item.get("sources")
    return isinstance(sources, list) and "worktree_history" in sources


def _source_complete(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    if "availability" in value:
        return value["availability"] == "available" and (
            "state" not in value or value["state"] == "within_budget"
        )
    return bool(value.get("completeness") == "complete" and value.get("freshness") == "fresh")


_MUX_HOSTING_PRIORITY = {"orphaned": 3, "dead": 3, "unknown": 2, "live": 1}


def _select_mux_hosting(
    group: list[dict[str, Any]], registration: dict[str, Any],
) -> dict[str, Any] | None:
    """Pick the strictest verified mux-hosting observation for this projected group."""
    reg_obs: dict[str, Any] | None = None
    worktree_observations: list[dict[str, Any]] = []
    for item in group:
        kind = item.get("kind")
        obs = item.get("mux_hosting")
        if not (isinstance(obs, dict) and obs.get("state") in _MUX_HOSTING_PRIORITY):
            continue
        if kind == "live":
            if item.get("registration") is registration:
                reg_obs = obs
        elif kind == "worktree":
            worktree_observations.append(obs)
    if reg_obs is not None:
        selected_mux = reg_obs.get("mux_session")
        observations = [
            reg_obs,
            *(
                obs for obs in worktree_observations
                if not selected_mux or obs.get("mux_session") == selected_mux
            ),
        ]
    elif not registration:
        observations = worktree_observations
    else:
        venue = registration.get("venue")
        if isinstance(venue, dict):
            if venue.get("kind") not in (None, "", "local"):
                return None
            explicit_mux = _text(venue.get("mux_session_name"))
            if explicit_mux is not None:
                worktree_observations = [
                    obs for obs in worktree_observations
                    if obs.get("mux_session") == explicit_mux
                ]
        if not worktree_observations:
            return None
        chosen = max(
            worktree_observations,
            key=lambda obs: _MUX_HOSTING_PRIORITY.get(str(obs.get("state") or ""), 0),
        )
        if chosen.get("state") == "live":
            return {
                "state": "unknown",
                "reason": "mux_host_process_unverified",
                "mux_session": chosen.get("mux_session"),
            }
        return chosen
    if not observations:
        return None
    return max(
        observations,
        key=lambda obs: _MUX_HOSTING_PRIORITY.get(str(obs.get("state") or ""), 0),
    )


def _resolve_hosting(
    mode_session: dict[str, Any],
    host: dict[str, Any],
    metadata: dict[str, Any],
    registration: dict[str, Any],
    mux_obs: dict[str, Any] | None,
    *,
    is_live: bool | None,
) -> tuple[str, str | None]:
    mode = _text(mode_session.get("mode"))
    if mode and mode != "cli":
        return mode, None
    if host:
        return "session_host", None
    if mux_obs is not None:
        state = mux_obs.get("state")
        reason = _text(mux_obs.get("reason"))
        if state == "live":
            return "mux", None
        if state in {"orphaned", "dead"}:
            if is_live is True or bool(registration):
                return "cli", reason or "mux_server_dead"
            return "unknown", reason or "mux_server_dead"
        return "unknown", reason or "mux_verification_unavailable"
    if mode:
        return mode, None
    if metadata.get("mux_session") is True:
        return "mux", None
    if registration:
        return "cli", None
    return "unknown", None


def _project(
    group: list[dict[str, Any]], *, owner_current: bool, include_retained_managed: bool = False,
    include_archived: bool = False,
) -> dict[str, Any] | None:
    workspace = next((item for item in group if item.get("kind") == "worktree"), None)
    history = next((item for item in group if _archive_history(item)), None)
    history_native = _native(history) if history else None
    metadata = workspace["worktree"] if workspace else (history.get("archive_worktree") or {} if history else {})
    if history and history.get("archive_worktree", {}).get("archive_record") is True:
        metadata = {**metadata, "archive_record": True}
    observed_natives = owner_natives = observed_native_sessions(
        metadata, owner_current=owner_current,
    )
    if history_native and owner_natives is not None:
        owner_natives = {history_native} if history_native in owner_natives else set()
    candidates = [item for item in group if item.get("kind") != "worktree"]
    live = [
        item
        for item in candidates
        if (item.get("session", item.get("registration", {})).get("status") not in _TERMINAL)
    ]
    managed_items = [item for item in candidates if item.get("kind") == "managed"]
    retained_input = include_retained_managed and any(
        _native(item) and item["session"].get("status") != "ended"
        and not item["session"].get("read_only", False)
        for item in managed_items
    )
    managed = [item["session"] for item in managed_items]
    registrations = [
        item["registration"]
        for item in live
        if item.get("kind") == "live" and isinstance(item.get("registration"), dict)
        and (not owner_natives or item["registration"].get("session_id") in owner_natives)
    ]
    hosts = [
        item["registration"]
        for item in live
        if (
            item.get("kind") == "session_host"
            or (item.get("kind") == "managed" and "session_host" in item.get("sources", []))
        )
        and isinstance(item.get("registration"), dict)
    ]
    active_managed = [
        item
        for item in managed_items
        if item["session"].get("status") not in _TERMINAL
        and not item["session"].get("read_only", False)
    ]
    identities = {
        value
        for value in [
            *(owner_natives or ()),
            *[_text(row.get("session_id")) for row in registrations],
            *[_native(item) for item in active_managed],
            *[_native(item) for item in live if item.get("kind") == "session_host"],
        ]
        if value
    }
    owner_head = _text(metadata.get("last_session_id"))
    historical = {value for item in managed_items if (value := _native(item))}
    ambiguous = len(identities) > 1 or (not identities and not owner_head and len(historical) > 1)
    native = (
        history_native if history_native
        else next(iter(identities))
        if len(identities) == 1
        else (owner_head or (next(iter(historical)) if len(historical) == 1 else None))
    )
    matching = [item for item in managed_items if _native(item) == native] if native else []
    recorded = [item for item in matching if not _archive_history(item)]
    matching = recorded or matching
    current: dict[str, Any] = next(
        (item["session"] for item in matching if item in active_managed), {}
    )
    if not current and not native and len(active_managed) == 1:
        current = active_managed[0]["session"]
    session = current or (matching[0]["session"] if matching else {})
    registration: dict[str, Any] = next(
        (row for row in registrations if row.get("session_id") == native), {}
    )
    host = hosts[0] if hosts else {}
    progress = registration.get("latest_progress") or session.get("latest_progress") or {}
    progress = progress if isinstance(progress, dict) else {}
    count = metadata.get("session_count")
    count = count if type(count) is int and count >= 0 else 0
    bound_live = metadata.get("session_bound_live") if owner_current else None
    lock_live = metadata.get("session_lock_live") if owner_current else None
    process_live = bool(owner_natives) if owner_natives is not None else (
        bound_live is True or lock_live is True
    )
    if (
        not workspace
        and not live
        and not any(_identity(item)[2] and _native(item) for item in managed_items)
        and not retained_input
        and not (
            include_archived
            and any(_native(item) for item in managed_items)
        )
    ):
        return None
    project, machine, worktree_id, directory = _identity(workspace or group[0])
    for item in group:
        p, m, w, d = _identity(item)
        project, machine = project or p, machine or m
        worktree_id, directory = worktree_id or w, directory or d
    project = project or _text(registration.get("repo"))
    standalone_native = next(
        (_native(item) for item in candidates if item.get("kind") == "session_host"), None
    )
    native = native or standalone_native or _text(metadata.get("acp_session_id"))
    positive = (
        (bool(registrations) and owner_natives != set())
        or any(row.get("liveness") in {"observed", "active", "stalled"} for row in hosts)
        or any(
            row.get("status") not in _TERMINAL
            and (row.get("session_live") is True or row.get("liveness") in {"active", "stalled"})
            for row in managed
        )
        or process_live
    )
    if (
        workspace
        and not count
        and not positive
        and not owner_head
        and not any(_native(item) for item in candidates)
    ):
        return None
    negative = owner_natives == set() or bound_live is False or (
        bool(session)
        and (
            session.get("status") in _TERMINAL
            or (session.get("status") != "starting" and session.get("session_live") is False)
        )
    )
    is_live = True if positive else False if negative else None
    anchor = not worktree_id or metadata.get("kind") in {"anchor", "bare"}
    removed_worktree = not workspace and bool(worktree_id) and owner_current
    active_unconfirmed_managed = bool(active_managed) and is_live is None
    archived = is_live is False and (
        anchor
        or retained_input
        or removed_worktree
        or (include_archived and metadata.get("archive_record") is True)
        or (include_archived and not workspace and bool(native))
    )
    if (
        not include_archived and not retained_input
        and is_live is not True and not active_unconfirmed_managed
        and (anchor or removed_worktree)
    ):
        return None
    status = "running" if is_live else "dormant" if is_live is False else "retained"
    mode_session = current or next(
        (item["session"] for item in matching if item["session"].get("status") not in _TERMINAL),
        session,
    )
    transport = (
        _text(mode_session.get("target_type"))
        or _text(host.get("boundary"))
        or _text(metadata.get("transport"))
        or "unknown"
    )
    name = _text(mode_session.get("agent_name")) or _text(metadata.get("agent_name")) or ""
    venue = registration.get("venue")
    venue = venue if isinstance(venue, dict) else {}
    namespace = name.split(":", 1)[0] if ":" in name else _text(venue.get("kind")) or "local"
    handle = (
        history_native if history_native and not workspace and len(group) == 1
        else worktree_id or _text(group[0].get("handle"))
    )
    controlled = not ambiguous and bool(registration or current)
    # Liveness is per conversation; the activity reason needs the full owner
    # observation so a replaced conversation is not reported as exited.
    active, activity_reason = native_activity(
        native, owner_natives=observed_natives, managed=managed, hosts=hosts, ambiguous=ambiguous,
        observed_local_cli=bool(registration) and any(
            item.get("registration") is registration and item.get("native_process_observed") is True
            for item in live if item.get("kind") == "live"
        ),
    )
    mux_obs = _select_mux_hosting(group, registration)
    hosting, hosting_reason = _resolve_hosting(
        mode_session, host, metadata, registration, mux_obs, is_live=is_live,
    )
    qualified = bool(is_live is True and not ambiguous and native and active is not False
                     and activity_reason != "native_activity_conflict")
    registered = registration if qualified else None
    mux_turns = [
        obs for item in group
        if qualified and (
            item.get("registration") is registration
            or (item is workspace and owner_current and not registration)
        ) and isinstance(obs := item.get("mux_activity"), dict) and obs.get("session_id") == native
    ]
    return {
        "handle": handle,
        "session_id": None if ambiguous else native,
        "managed_session_id": None if ambiguous else _text(current.get("session_id")),
        "registered_session_id": None if ambiguous else _text(registration.get("session_id")),
        "retained_managed_session_id": (_text(session.get("session_id")) if not current else None),
        "observed_session_ids": sorted(identities or (historical if ambiguous else set())),
        "identity_aliases": sorted(
            {
                alias
                for item in managed_items
                if (
                    (native and not ambiguous and _native(item) == native)
                    or (ambiguous and (not identities or item in active_managed))
                )
                if (alias := _text(item["session"].get("session_id")))
            }
        ),
        "worktree_id": worktree_id,
        "project": project,
        "machine": machine,
        "namespace": namespace,
        "directory": directory,
        "location_kind": "worktree" if not anchor else "anchor" if directory else "unknown",
        **({"archived": archived} if include_archived else {}),
        "session_count": max(count, 1 if candidates or process_live or owner_head else 0),
        "status": status,
        "live": is_live,
        "active": active,
        "activity_reason": activity_reason,
        **registry_activity(registered),
        **turn_activity(registered, current if qualified and current.get("acp_session_id") == native else None,
                        *mux_turns),
        "hosting": hosting,
        "hosting_reason": hosting_reason,
        "transport": transport,
        "transport_host": _text(mode_session.get("target_host")),
        "control": "registered" if controlled else "unavailable",
        "control_reason": None
        if controlled
        else "identity_ambiguous"
        if ambiguous
        else (
            "registration_missing"
            if is_live
            else "not_running"
            if is_live is False
            else "liveness_unknown"
        ),
        "title": _text(metadata.get("title")) or _text(session.get("name")),
        "disposition": {
            "follow_up": metadata.get("follow_up"),
            "summary": metadata.get("summary"),
            "activity": metadata.get("activity") or _text(progress.get("summary")),
        },
        "creator_session_id": _text(session.get("caller_session_id")),
        "creator_worktree": _text(session.get("creator_worktree")),
        "caller_worktree": _text(session.get("caller_id")),
        "controller": registration.get("driven_by") or host.get("controller"),
        "sources": list(
            dict.fromkeys(
                source
                for item in group
                for source in item.get(
                    "sources",
                    ["worktrees"] if item.get("kind") == "worktree" else [],
                )
            )
        ),
    }


def project_bridges(
    targets: list[dict[str, Any]],
    sources: dict[str, Any],
    *,
    project: str | None = None,
    machine: str | None = None,
    namespace: str | None = None,
    status: str | None = None,
    live: bool = False,
    active: bool = False,
    include_retained_managed: bool = False,
    include_archived: bool = False,
) -> dict[str, Any]:
    """Keep assignment, liveness and control separate without hydrating metadata."""
    from .bridge_observations import ArchiveEvidence

    groups: list[list[dict[str, Any]]] = []
    workspaces: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    by_workspace: dict[str, list[list[dict[str, Any]]]] = {}
    by_native: dict[str, list[list[dict[str, Any]]]] = {}
    by_path: dict[tuple[str, str], list[list[dict[str, Any]]]] = {}

    def path_key(item: dict[str, Any]) -> tuple[str, str] | None:
        _p, machine, _w, directory = _identity(item)
        if machine and directory and (ntpath.isabs(directory) or posixpath.isabs(directory)):
            normalized = _scope_path(directory)
            if normalized:
                return machine.casefold(), normalized
        return None

    def index(item: dict[str, Any], group: list[dict[str, Any]]) -> None:
        for value, mapping in ((_identity(item)[2], by_workspace), (_native(item), by_native)):
            if value and not any(existing is group for existing in mapping.get(value, [])):
                mapping.setdefault(value, []).append(group)
        if item.get("kind") == "worktree":
            for value in workspace_native_identities(item["worktree"]):
                if not any(existing is group for existing in by_native.get(value, [])):
                    by_native.setdefault(value, []).append(group)
        key = path_key(item)
        if key and not any(existing is group for existing in by_path.get(key, [])):
            by_path.setdefault(key, []).append(group)

    for item in targets:
        if item.get("kind") == "worktree":
            p, m, w, d = _identity(item)
            key = p, _scope_machine(m), w, _scope_path(d)
            if key in workspaces:
                workspaces[key].append(item)
            else:
                group = [item]
                groups.append(group)
                workspaces[key] = group
                index(item, group)
    history_natives: dict[str, set[str]] = {}
    history_items: dict[str, list[dict[str, Any]]] = {}
    for item in targets:
        if _archive_history(item) and (covered := _identity(item)[2]) and (native := _native(item)):
            history_natives.setdefault(covered, set()).add(native)
            history_items.setdefault(covered, []).append(item)
    for item in sorted(
        (item for item in targets if item.get("kind") != "worktree"),
        key=lambda item: (
            _native(item) is None,
            include_archived and not _archive_history(item),
        ),
    ):
        candidates = {
            id(group): group
            for group in [
                *by_workspace.get(_identity(item)[2] or "", []),
                *by_native.get(_native(item) or "", []),
                *by_path.get(path_key(item) or ("", ""), []),
            ]
        }
        sole_history = len(history_natives.get(_identity(item)[2] or "", ())) == 1
        matches = [
            group for group in candidates.values()
            if _matches_group(item, group, sole_history=sole_history)
        ]
        if len(matches) == 1:
            group = matches[0]
            group.append(item)
        else:
            group = [item]
            groups.append(group)
        index(item, group)
    bridges = []
    unlisted_live = []
    activity_complete = True
    for group in groups:
        workspace = next((item for item in group if item.get("kind") == "worktree"), {})
        evidence = (
            (workspace.get("observation") or sources.get("worktrees") or {})
            if workspace
            else next(
                (
                    item["worktree_observation"]
                    for item in group
                    if item.get("worktree_observation")
                ),
                {},
            )
        )
        if isinstance(evidence, ArchiveEvidence):
            evidence = evidence.snapshot()
        owner_current = evidence.get("observation_valid") is True or (
            evidence.get("freshness") == "fresh" and evidence.get("completeness") == "complete"
        )
        row = _project(
            group, owner_current=owner_current, include_retained_managed=include_retained_managed,
            include_archived=include_archived,
        )
        if row is None:
            continue
        # Distinct archived conversations already represent this headless
        # workspace; its sessionless row would only shadow their selectors.
        if (
            len(group) == 1 and _sessionless_workspace(group[0]) and row["live"] is not True
            and any(
                not _scope_conflicts(group[0], other)
                for other in history_items.get(_identity(group[0])[2] or "", ())
            )
        ):
            continue
        if any(
            value is not None and (
                _scope_machine(row[key]) != _scope_machine(value)
                if key == "machine"
                else row[key] != value
            )
            for key, value in (
                ("project", project),
                ("machine", machine),
                ("namespace", namespace),
                ("status", status),
            )
        ):
            continue
        if live and row["live"] is not True:
            continue
        activity_complete = activity_complete and row["active"] is not None
        if active and row["active"] is not True:
            if candidate := unlisted_live_candidate(row):
                unlisted_live.append(candidate)
            continue
        bridges.append(row)
    sources = {
        name: value.snapshot() if isinstance(value, ArchiveEvidence) else value
        for name, value in sources.items()
    }
    return {
        "version": 1,
        "identity_version": 3 if include_retained_managed else 2,
        "activity_version": 1,
        **({"archive_version": 1} if include_archived else {}),
        "activity_complete": activity_complete,
        "bridges": bridges,
        **({"unlisted_live": unlisted_live} if unlisted_live else {}),
        "sources": sources,
        "complete": bool(sources)
        and all(_source_complete(value) for value in sources.values())
        and (not active or activity_complete)
        and not any(row["control_reason"] == "identity_ambiguous" for row in bridges),
    }


async def inventory(
    request: Any, *, local_only: bool = False, transport_free: bool = False,
    activity_focus: str | None = None, **scope: Any,
) -> dict[str, Any]:
    """Project cached discovery and optional owner-backed native history."""
    from . import target_inventory
    from .bridge_observations import local_machine, normalize_targets
    from .routes.sessions import _session_info

    turn_scope: dict[str, Any] = {"activity_focus": activity_focus} if activity_focus is not None else {}
    if scope.get("include_archived") is True:
        catalog = await target_inventory.inventory(
            request, refresh=False, local_only=local_only, include_archived=True,
            archive_project=scope.get("project"), turn_observations=not transport_free, **turn_scope,
        )
    elif local_only:
        catalog = await target_inventory.inventory(
            request, refresh=False, local_only=True, source_freshness=True,
            transport_free=transport_free, turn_observations=not transport_free, **turn_scope,
        )
    else:
        catalog = await target_inventory.inventory(
            request, refresh=False, source_freshness=True, turn_observations=not transport_free, **turn_scope,
        )
    targets = list(catalog["targets"])
    known = {item["handle"] for item in targets if item.get("kind") == "managed"}
    manager = request.app.state.session_manager
    for session in manager.list_sessions():
        if session.session_id not in known:
            info = _session_info(session, manager).model_dump(mode="json")
            observed = getattr(getattr(session, "client", None), "is_running", None)
            info["session_live"] = observed if type(observed) is bool else None
            targets.append(
                {
                    "kind": "managed",
                    "handle": session.session_id,
                    "sources": ["managed"],
                    "session": info,
                }
            )
    resolver = getattr(request.app.state, "resolver", None)
    host = local_machine(resolver)
    targets = normalize_targets(targets, resolver, catalog["sources"].get("worktrees"))
    omitted_advisory = False
    if local_only:
        local_targets = []
        for item in targets:
            if item.get("kind") == "worktree":
                item_machine = _identity(item)[1]
                if host is None or item_machine is None or item_machine.casefold() != host.casefold():
                    continue
                observation = item.get("observation", {})
                if observation.get("authoritative") is False and observation.get("inventory_only") is not True:
                    omitted_advisory = True
                    continue
            local_targets.append(item)
        targets = local_targets
    sources = dict(catalog["sources"])
    if local_only and host is None:
        sources["local_identity"] = {"availability": "unavailable", "reason": "identity_unknown"}
    report = project_bridges(targets, sources, **scope)
    report["host"] = host
    if local_only:
        report["source_freshness_version"] = 1
        report["freshness_sample_offset_s"] = catalog.get("freshness_sample_offset_s")
        report["complete_authoritative"] = report["complete"]
        strict = (
            report["complete"] and not omitted_advisory
            and sources.get("worktrees", {}).get("complete_strict") is not False
        )
        report["complete"] = report["complete_strict"] = strict
    for row in report["bridges"]:
        row["route"] = {
            "host": host,
            "handle": row["registered_session_id"] or row["managed_session_id"] or row["handle"],
            "kind": "live"
            if row["registered_session_id"]
            else ("managed" if row["managed_session_id"] else row["location_kind"]),
        }
    return report
