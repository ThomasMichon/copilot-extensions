"""Session-start and worktree-read targeting helpers for ``agent-bridge``."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from types import ModuleType
from typing import Any, cast


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def _resolve_read_target(client: Any, target: str) -> tuple[str | None, str | None]:
    from .client import BridgeClientError

    get_session = getattr(client, "get_session", None)
    if get_session is not None:
        try:
            session = get_session(target)
        except BridgeClientError as exc:
            if exc.status != 404:
                raise
        else:
            if session:
                return target, None

    worktree_session_id = _resolve_read_worktree_session(client, target)
    if worktree_session_id:
        return worktree_session_id, target
    return target, None


def _session_status_name(session: dict[str, Any]) -> str:
    status = session.get("status")
    if hasattr(status, "value"):
        status = getattr(status, "value")
    return str(status or "").lower()


def _resolve_read_worktree_session(
    client: Any,
    worktree_id: str,
    *,
    exclude_session_id: str | None = None,
    project: str | None = None,
    owner: str | None = None,
    target_dir: str | None = None,
    requested_worktree_id: str | None = None,
    creating_agent: bool = False,
    standalone_target: bool = False,
    owner_projects: dict[str, str] | None = None,
) -> str | None:
    from .target_resolution_cli import resolve_workspace

    scope: dict[str, Any] = {}
    if project is not None:
        scope["project"] = project
    if owner is not None:
        scope["owner"] = owner
    if target_dir is not None:
        scope["target_dir"] = target_dir
    if requested_worktree_id is not None:
        scope["worktree_id"] = requested_worktree_id
    if creating_agent:
        scope["creating_agent"] = True
    if standalone_target:
        scope["standalone_target"] = True
    if owner_projects:
        scope["owner_projects"] = owner_projects
    hydrated = resolve_workspace(
        client, worktree_id, exclude_session_id=exclude_session_id, **scope,
    )
    if hydrated is not None:
        session_id = hydrated["session_id"]
        return session_id if session_id != exclude_session_id else None
    list_sessions = getattr(client, "list_sessions", None)
    if list_sessions is None:
        return None
    try:
        sessions = list_sessions()
    except Exception:
        return None

    fallback: str | None = None
    for session in sessions:
        session_id = str(session.get("session_id") or "")
        if not session_id or session.get("worktree_id") != worktree_id:
            continue
        if project is not None and session.get("project") != project:
            continue
        if exclude_session_id and session_id == exclude_session_id:
            continue
        if _session_status_name(session) in {"created", "starting", "running", "idle"}:
            return session_id
        if fallback is None:
            fallback = session_id
    return fallback


def _wait_for_worktree_read_target(
    client: Any,
    target: str,
    *,
    prior_session_id: str | None = None,
    require_successor: bool = False,
    grace_s: float | None = None,
) -> str | None:
    import time

    core = _core()
    if grace_s is None:
        grace_s = core._STREAM_404_GRACE_S
    deadline = time.monotonic() + max(0.0, grace_s)
    while True:
        session_id = _resolve_read_worktree_session(
            client,
            target,
            exclude_session_id=(prior_session_id if require_successor else None),
        )
        if session_id:
            return session_id
        if time.monotonic() >= deadline:
            return None
        client.refresh_endpoint()
        time.sleep(core._RECONNECT_BACKOFF)


def _report_unavailable_read_target(target: str) -> None:
    print(
        f"\n[RETRY] Session {target} is not currently registered (the bridge "
        "may be mid-restart); if it exists it is preserved and resumable -- "
        "re-run shortly.",
        file=sys.stderr,
    )


def _reuse_existing(client: Any, session: dict[str, Any], agent_name: str) -> str:
    core = _core()
    sid = session.get("session_id", "")
    name = session.get("name", "")
    turns = session.get("turn_count", 0)
    status = session.get("status", "")
    if status == "stopped":
        print(f"[>] Resuming stopped session {sid} ({name})...")
        try:
            client.resume_session(sid, request_timeout=core._startup_request_timeout(resume=True))
        except Exception:
            pass
    print(f"[>] Reusing session {sid} ({name}) for '{agent_name}' ({turns} prior turn(s))")
    return cast(str, sid)


def _await_coming_up_settled(client: Any, session: dict[str, Any]) -> dict[str, Any]:
    import time as _time

    core = _core()
    if session.get("status", "") not in core._COMING_UP_STATES:
        return session
    sid = session.get("session_id", "")
    name = session.get("name", "")
    print(f"[>] Session {sid} ({name}) is coming up; waiting for it to be ready...")
    deadline = _time.monotonic() + core._COMING_UP_SETTLE_TIMEOUT
    while True:
        try:
            refreshed = client.get_session(sid)
        except Exception:
            refreshed = None
        if refreshed:
            session = refreshed
            if session.get("status", "") not in core._COMING_UP_STATES:
                return session
        if _time.monotonic() >= deadline:
            return session
        _time.sleep(core._COMING_UP_POLL_INTERVAL)


def _find_caller_session(client: Any, agent_name: str, caller_id: str | None) -> dict[str, Any] | None:
    core = _core()
    try:
        sessions = client.list_sessions()
    except Exception:
        return None
    for s in sessions:
        if (
            s.get("agent_name") == agent_name
            and s.get("caller_id") == caller_id
            and s.get("status", "") in core._REUSABLE_SESSION_STATES
            and (s.get("status", "") != "stopped" or bool(s.get("acp_session_id")))
            and not s.get("read_only", False)
        ):
            return cast(dict[str, Any], s)
    return None


def _sender_repo_for_target(
    agent_name: str, *, agent_inventory: list[dict[str, Any]] | None = None,
) -> str | None:
    """Derive a preference only for targets whose resolver consumes it."""
    from .remote_acp_config import is_remote_address

    if is_remote_address(agent_name):
        return cast(str | None, _core()._sender_repo())
    repo, separator, venue = agent_name.partition("@")
    if separator and repo.strip() and venue.strip():
        return None
    if agent_inventory is not None:
        from .session_targeting_cli import _match_agents

        inventory = agent_inventory
        names = _match_agents(agent_name, inventory)
        matches = [
            item for item in inventory
            if isinstance(item, dict) and item.get("name") in names
        ]
        if len(matches) > 1:
            # The resolver rejects ambiguity before it considers a preference.
            return None
        if len(matches) == 1:
            entry = matches[0]
            if ("derived" in entry and not entry["derived"]) or (
                "host" in entry and not entry["host"]
            ):
                return None
            if entry.get("derived") and entry.get("host"):
                return cast(str | None, _core()._sender_repo())
    if ":" in agent_name:
        # A namespaced provider owns its target; an unlisted namespace remains
        # directly resolvable even when provider enumeration is incomplete.
        return None
    return cast(str | None, _core()._sender_repo())


def _read_agent_inventory(client: Any) -> list[dict[str, Any]]:
    from .client import BridgeClientError

    list_agents = getattr(client, "list_agents", None)
    if list_agents is None:
        return []
    try:
        return cast(list[dict[str, Any]], list_agents())
    except BridgeClientError as exc:
        print(
            f"[WARN] Agent roster unavailable (HTTP {exc.status}); "
            "trying direct resolution for the requested target.",
            file=sys.stderr,
        )
        return []


@dataclass(frozen=True)
class _SenderPreference:
    agent_name: str
    project: str | None


def _prepare_sender_preference(
    client: Any, agent_name: str, *, agent_inventory: list[dict[str, Any]] | None = None,
) -> _SenderPreference:
    from .remote_acp_config import is_remote_address
    from .container_fleet_context import is_container_target

    if is_remote_address(agent_name):
        return _SenderPreference(agent_name, _core()._sender_repo())
    if is_container_target(agent_name):
        scope = _core()._worktrees_get("session-scope-id")
        # Managed worktrees already send their owner reference. An ambient
        # default project outside an anchor must not select a different fleet.
        project = _core()._worktrees_get("project") if scope and scope.startswith("anchor-") else None
        return _SenderPreference(agent_name, project if project and scope == f"anchor-{project}" else None)
    repo, separator, venue = agent_name.partition("@")
    if separator and repo.strip() and venue.strip():
        return _SenderPreference(agent_name, None)
    inventory = (
        _read_agent_inventory(client) if agent_inventory is None else agent_inventory
    )
    return _SenderPreference(
        agent_name, _sender_repo_for_target(agent_name, agent_inventory=inventory),
    )


@dataclass(frozen=True)
class _CallerContext:
    agent_name: str
    caller_id: str | None
    session_id: str | None
    owner_ref: str | None


def _prepare_caller_context(client: Any, agent_name: str, caller_id: str | None) -> _CallerContext:
    from .client import BridgeClientError
    from .protocol import REMOTE_ACP_OWNERSHIP_PROTOCOL_VERSION
    from .remote_acp_config import is_remote_address

    core = _core()
    caller = caller_id if caller_id is not None else core._get_caller_id()
    owner = None
    if is_remote_address(agent_name):
        from .relationship_authority import RelationshipRefused, canonical_owner

        owner = core._worktrees_get("owner-ref")
        if caller and not owner:
            raise BridgeClientError(422, "Managed remote request has no qualified host owner")
        if owner is not None:
            try:
                canonical_owner(owner)
            except RelationshipRefused as exc:
                raise BridgeClientError(422, str(exc)) from exc
            if not client.daemon_supports(REMOTE_ACP_OWNERSHIP_PROTOCOL_VERSION):
                raise BridgeClientError(426, "daemon does not support retained remote host ownership")
    return _CallerContext(agent_name, caller, core._get_caller_session_id(), owner)


def _start_agent_session(
    client: Any,
    agent_name: str,
    *,
    force_new: bool = False,
    refuse_on_conflict: bool = False,
    force: bool = False,
    model: str | None = None,
    effort: str | None = None,
    charter: str | None = None,
    target_dir: str | None = None,
    subdir: str | None = None,
    plugin_policy: str | None = None,
    worktree_id: str | None = None,
    agent_inventory: list[dict[str, Any]] | None = None,
    sender_preference: _SenderPreference | None = None,
    caller_id: str | None = None,
    caller_context: _CallerContext | None = None,
    anchor_direct: bool = False,
    anchor_break_glass: str | None = None,
    _conflict_retried: bool = False,
) -> str:
    core = _core()
    from .client import BridgeClientError
    from .protocol import REMOTE_ACP_TARGETS_PROTOCOL_VERSION
    from .remote_acp_config import is_remote_address
    from .session_targeting_cli import _AgentSessionConflict, _busy_session_message

    if sender_preference is not None and sender_preference.agent_name != agent_name:
        print("[FAIL] Prepared sender preference belongs to a different target.", file=sys.stderr)
        raise SystemExit(2)
    if caller_context is None:
        caller_context = _prepare_caller_context(client, agent_name, caller_id)
    elif caller_context.agent_name != agent_name or (
        caller_id is not None and caller_context.caller_id != caller_id
    ):
        print("[FAIL] Prepared caller context belongs to a different request.", file=sys.stderr)
        raise SystemExit(2)
    caller_id = caller_context.caller_id
    caller_owner_ref = caller_context.owner_ref

    daemon_reuse = is_remote_address(agent_name) and (
        not agent_name.startswith("remote-acp:")
        or client.daemon_supports(REMOTE_ACP_TARGETS_PROTOCOL_VERSION)
    )
    # Older named-target daemons predate binding-aware caller reuse.
    if not force_new and not daemon_reuse:
        existing = _find_caller_session(client, agent_name, caller_id)
        if existing is not None:
            existing = _await_coming_up_settled(client, existing)
            settled = existing.get("status", "")
            if settled not in core._REUSABLE_SESSION_STATES:
                pass
            elif settled == "running":
                sid = existing.get("session_id", "")
                if not force:
                    print(_busy_session_message(client, sid, agent_name, caller_id), file=sys.stderr)
                    sys.exit(core._SEND_BUSY_EXIT)
                if sender_preference is None:
                    sender_preference = _prepare_sender_preference(
                        client, agent_name, agent_inventory=agent_inventory,
                    )
                print(f"[>] --force: ending busy session {sid} to take over...")
                try:
                    client.end_session(sid)
                except Exception:
                    pass
            else:
                return _reuse_existing(client, existing, agent_name)

    if sender_preference is None:
        sender_preference = _prepare_sender_preference(
            client, agent_name, agent_inventory=agent_inventory,
        )
    print(f"[>] Starting session for agent '{agent_name}'...")
    try:
        resp = client.start_session(
            agent=agent_name,
            charter=charter,
            target_dir=target_dir,
            **({"subdir": subdir} if subdir is not None else {}),
            **({"plugin_policy": plugin_policy} if plugin_policy is not None else {}),
            caller_id=caller_id,
            caller_session_id=caller_context.session_id,
            sender_repo=sender_preference.project,
            force_new=force_new,
            caller_owner_ref=caller_owner_ref if is_remote_address(agent_name) else core._worktrees_get("owner-ref"),
            worktree_id=worktree_id,
            model=model,
            effort=effort,
            request_timeout=core._startup_request_timeout(),
            **({"anchor_direct": True, "anchor_break_glass": anchor_break_glass}
               if anchor_direct or anchor_break_glass is not None else {}),
        )
    except BridgeClientError as exc:
        if _render_head_guard_refusal(exc):
            sys.exit(core._SEND_BUSY_EXIT)
        existing_sid = _conflict_session_id(exc)
        if existing_sid:
            if refuse_on_conflict:
                raise _AgentSessionConflict(agent_name, existing_sid) from exc
            try:
                session = client.get_session(existing_sid)
            except Exception:
                raise exc from None
            session.setdefault("session_id", existing_sid)
            session = _await_coming_up_settled(client, session)
            settled_status = session.get("status", "")
            if not settled_status or settled_status in core._COMING_UP_STATES:
                raise exc from None
            if settled_status not in core._REUSABLE_SESSION_STATES:
                if _conflict_retried:
                    raise exc from None
                try:
                    client.end_session(existing_sid)
                except BridgeClientError as end_exc:
                    if end_exc.status != 404:
                        raise
                return _start_agent_session(
                    client,
                    agent_name,
                    force_new=force_new,
                    refuse_on_conflict=refuse_on_conflict,
                    force=False,
                    model=model,
                    effort=effort,
                    charter=charter,
                    target_dir=target_dir,
                    subdir=subdir,
                    plugin_policy=plugin_policy,
                    worktree_id=worktree_id,
                    agent_inventory=agent_inventory,
                    sender_preference=sender_preference,
                    caller_id=caller_id,
                    caller_context=caller_context,
                    anchor_direct=anchor_direct,
                    anchor_break_glass=anchor_break_glass,
                    _conflict_retried=True,
                )
            if settled_status == "running":
                if not force:
                    print(_busy_session_message(client, existing_sid, agent_name, caller_id), file=sys.stderr)
                    sys.exit(core._SEND_BUSY_EXIT)
                if _conflict_retried:
                    raise exc from None
                print(f"[>] --force: ending busy session {existing_sid} to take over...")
                try:
                    client.end_session(existing_sid)
                except BridgeClientError as end_exc:
                    if end_exc.status != 404:
                        raise
                return _start_agent_session(
                    client,
                    agent_name,
                    force_new=force_new,
                    refuse_on_conflict=refuse_on_conflict,
                    force=False,
                    model=model,
                    effort=effort,
                    charter=charter,
                    target_dir=target_dir,
                    subdir=subdir,
                    plugin_policy=plugin_policy,
                    worktree_id=worktree_id,
                    agent_inventory=agent_inventory,
                    sender_preference=sender_preference,
                    caller_id=caller_id,
                    caller_context=caller_context,
                    anchor_direct=anchor_direct,
                    anchor_break_glass=anchor_break_glass,
                    _conflict_retried=True,
                )
            return _reuse_existing(client, session, agent_name)
        raise
    sid = resp.get("session_id", "")
    name = resp.get("name", "")
    print(f"[>] Session {sid} ({name}) created")
    timeouts = core._phased_timeouts()
    start_timeout = timeouts.codespace_boot if agent_name.startswith("codespace:") else timeouts.session_start
    core._wait_for_idle(client, sid, timeout=start_timeout)
    return cast(str, sid)


def _render_head_guard_refusal(exc: Any) -> bool:
    if getattr(exc, "status", None) != 409:
        return False
    detail = getattr(exc, "detail", None)
    if not isinstance(detail, dict) or detail.get("reason") not in ("worktree_head_active", "worktree_head_pending"):
        return False
    wt = detail.get("worktree_id", "?")
    print(f"[BLOCKED] {detail.get('message', f'Worktree {wt} is occupied.')}", file=sys.stderr)
    for choice in detail.get("choices", []):
        tag = " (preferred)" if choice.get("preferred") else ""
        print(f"  - {choice.get('action')}{tag}: {choice.get('description', '')}", file=sys.stderr)
    override = detail.get("override", f"agent-bridge resume {wt} --force")
    print(f"  Take-over: {override}", file=sys.stderr)
    return True


def _conflict_session_id(exc: Any) -> str | None:
    if getattr(exc, "status", None) != 409:
        return None
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict) and detail.get("error") == "session_conflict":
        return detail.get("existing_session_id")
    return None


def _wait_for_idle(client: Any, session_id: str, timeout: float = 30.0) -> None:
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session = client.get_session(session_id)
        status = session.get("status", "")
        if status == "idle":
            return
        if status in ("failed", "ended", "stopped"):
            detail = _session_failure_detail(client, session_id)
            suffix = f": {detail}" if detail else ""
            print(f"[FAIL] Session {session_id} entered {status}{suffix}", file=sys.stderr)
            sys.exit(1)
        time.sleep(0.5)
    print(f"[FAIL] Timed out waiting for session {session_id} to become idle", file=sys.stderr)
    sys.exit(1)


def _session_failure_detail(client: Any, session_id: str) -> str | None:
    try:
        events = client.read_range(session_id)
    except Exception:
        return None
    for event in reversed(events):
        data = event.get("data") or {}
        if event.get("event") == "connect_failed":
            message = str(data.get("message") or "").strip()
            stage = data.get("stage")
            stage_name = str(data.get("stage_name") or "").strip()
            if message and stage is not None and stage_name:
                return f"[stage {stage}/{stage_name}] {message}"
            if message:
                return message
        if event.get("event") == "error":
            message = str(data.get("message") or "").strip()
            if message:
                return message
    return None


def _resolve_target_scope(
    client: Any,
    target: str,
    *,
    force_new: bool = False,
    project: str | None = None,
    target_dir: str | None = None,
    worktree_id: str | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
    """Derive explicit project/owner scope for workspace-completeness checks."""
    core = _core()
    explicit_project = project or getattr(core, "_PROJECT_OVERRIDE", None)
    if not (force_new or explicit_project or target_dir is not None or worktree_id is not None):
        return {}, None
    from .session_targeting_cli import _match_agents

    agents = _read_agent_inventory(client)
    owner_projects = {
        a["name"]: a["project"]
        for a in agents
        if isinstance(a, dict)
        and isinstance(a.get("name"), str) and a["name"]
        and isinstance(a.get("project"), str) and a["project"]
    }
    matched_names = _match_agents(target, agents) if agents else []
    scope: dict[str, Any] = {}
    if owner_projects:
        scope["owner_projects"] = owner_projects
    if target_dir is not None:
        scope["target_dir"] = target_dir
    if worktree_id is not None:
        scope["requested_worktree_id"] = worktree_id
    if len(matched_names) == 1:
        matched_name = matched_names[0]
        entry = next((a for a in agents if isinstance(a, dict) and a.get("name") == matched_name), {})
        entry_project = entry.get("project") if isinstance(entry.get("project"), str) and entry.get("project") else None
        resolved_project = explicit_project or entry_project
        if resolved_project:
            scope["project"] = resolved_project
        if matched_name:
            scope["owner"] = matched_name
        if force_new:
            scope["creating_agent"] = True
            if resolved_project is None and worktree_id is None:
                scope["standalone_target"] = True
    else:
        if explicit_project:
            scope["project"] = explicit_project
        if force_new:
            scope["creating_agent"] = True
            if explicit_project is None and worktree_id is None and target_dir is not None:
                scope["standalone_target"] = True
    return scope, agents


def validate_anchor_create_args(args: Any) -> tuple[bool, str | None]:
    """Validate ``--anchor`` and ``--break-glass`` CLI combinations for ``create``."""
    anchor_direct = bool(getattr(args, "anchor_direct", False))
    anchor_break_glass = getattr(args, "anchor_break_glass", None)
    if anchor_direct and anchor_break_glass is None:
        print("[FAIL] --anchor requires --break-glass (direct-anchor or additional-anchor)", file=sys.stderr)
        sys.exit(2)
    if anchor_break_glass is not None and not anchor_direct:
        print("[FAIL] --break-glass requires explicit --anchor selection", file=sys.stderr)
        sys.exit(2)
    if anchor_direct and (
        getattr(args, "cli", False)
        or getattr(args, "creation_key", None) is not None
        or getattr(args, "provider_instance", False)
    ):
        print("[FAIL] --anchor cannot combine with --cli, --creation-key, or --provider-instance", file=sys.stderr)
        sys.exit(2)
    return anchor_direct, anchor_break_glass

