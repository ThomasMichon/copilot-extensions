"""Consume target inventory without turning discovery into native execution."""

from __future__ import annotations

from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, cast

from .client import BridgeClientError, BridgeConnectionError
from .discovery_sources import incomplete_owner_sources, named_sources


class HydrationOutcomeUnknown(SystemExit):
    """A CLI terminal boundary, including through enclosing reconnect loops."""

    def __init__(self, target: str) -> None:
        self.reason = "workspace_hydration_unconfirmed"
        super().__init__(
            f"[HELD] {self.reason} for {target!r}; inspect its metadata owner. "
            "The hydration request was not replayed."
        )


def _source_project(
    name: str, observation: Any, owner_projects: dict[str, str] | None,
) -> str | None:
    if isinstance(observation, dict):
        observed = observation.get("project")
        if isinstance(observed, str) and observed:
            return observed
    if owner_projects:
        mapped = owner_projects.get(name)
        if isinstance(mapped, str) and mapped:
            return mapped
    return None


def _require_complete(
    discovery: Any,
    *,
    project: str | None = None,
    owner: str | None = None,
    standalone_target: bool = False,
    owner_projects: dict[str, str] | None = None,
) -> None:
    if not isinstance(discovery, dict) or discovery.get("availability") == "unavailable":
        raise BridgeClientError(
            503, {
                "reason": "target_inventory_incomplete",
                "detail": "Discovery cannot exclude another workspace owner",
                **incomplete_owner_sources(discovery),
            },
        )
    if discovery.get("completeness") == "complete":
        return
    if project is None and owner is None and not standalone_target:
        raise BridgeClientError(
            503, {
                "reason": "target_inventory_incomplete",
                "detail": "Discovery cannot exclude another workspace owner",
                **incomplete_owner_sources(discovery),
            },
        )
    if (
        (discovery.get("repository_inventory") or {}).get("availability") == "unavailable"
        or (discovery.get("bridge_sessions") or {}).get("availability") == "unavailable"
    ):
        raise BridgeClientError(
            503, {
                "reason": "target_inventory_incomplete",
                "detail": "Discovery cannot exclude another workspace owner",
                **incomplete_owner_sources(discovery),
            },
        )
    if standalone_target and project is None:
        return
    per_owner = discovery.get("sources")
    if not isinstance(per_owner, dict) or not per_owner:
        if standalone_target:
            return
        raise BridgeClientError(
            503, {
                "reason": "target_inventory_incomplete",
                "detail": "Discovery cannot exclude another workspace owner",
                **incomplete_owner_sources(discovery),
            },
        )
    matched = False
    incomplete: list[tuple[str, Any]] = []
    for name, obs in per_owner.items():
        src_project = _source_project(name, obs, owner_projects)
        if owner is not None and name == owner:
            matched = True
        elif project is not None and src_project == project:
            matched = True
        elif project is not None and src_project is not None:
            continue
        elif owner is not None and project is None and owner in per_owner and src_project is not None:
            continue
        if not isinstance(obs, dict) or obs.get("completeness") != "complete":
            incomplete.append((name, obs))
    if incomplete:
        raise BridgeClientError(
            503, {
                "reason": "target_inventory_incomplete",
                "detail": "Discovery cannot exclude another workspace owner",
                **named_sources(incomplete),
            },
        )
    if not matched and not standalone_target:
        raise BridgeClientError(
            503, {
                "reason": "target_inventory_incomplete",
                "detail": "Discovery cannot exclude another workspace owner",
                **incomplete_owner_sources(discovery),
            },
        )


def _explicit_provider(target: str) -> bool:
    """Provider/venue forms cannot be Worktrees IDs; their owner still admits them."""
    namespace, colon, name = target.partition(":")
    project, at, venue = target.partition("@")
    return bool(namespace.strip() and colon and name.strip() or project.strip() and at and venue.strip())


def _legacy_resolution(client: Any, target: str) -> None:
    if any(session.get("worktree_id") == target for session in client.list_sessions()):
        return
    if _explicit_provider(target):
        return
    read = getattr(client, "list_worktrees_for_render", None)
    result = read() if read is not None else {}
    _require_complete(result.get("discovery"))
    if any(
        entry.get("id") == target for entries in result.get("groups", {}).values()
        for entry in entries
    ):
        raise BridgeClientError(
            426, "Known workspace requires target_inventory and "
            "worktree_metadata_hydration support; no session was started",
        )


def _same_workspace(session: Any, target: str, item: dict[str, Any]) -> bool:
    return bool(
        isinstance(session, dict) and session.get("worktree_id") == target
        and session.get("agent_name") == item["owner"]
        and session.get("project") == item["project"]
        and session.get("target_dir") == item["worktree"].get("path")
    )


def _managed_projection(client: Any, target: str, item: dict[str, Any]) -> dict[str, Any] | None:
    session_id = item["worktree"].get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return None
    try:
        session = client.get_session(session_id)
    except BridgeClientError as exc:
        if exc.status == 404:
            return None
        raise
    if not (
        isinstance(session, dict) and session.get("session_id") == session_id
        and _same_workspace(session, target, item)
    ):
        raise BridgeClientError(
            409, {"reason": "workspace_projection_changed", "detail": "The projected managed owner changed"},
        )
    return session


def _successor(
    client: Any, target: str, item: dict[str, Any], predecessor: dict[str, Any],
) -> dict[str, Any]:
    """Choose a live qualified alternative, never older inactive history."""
    transport = predecessor.get("target_type"), predecessor.get("target_host")
    candidates = [
        session for session in client.list_sessions()
        if _same_workspace(session, target, item)
        and isinstance(session.get("session_id"), str) and session["session_id"]
        and session["session_id"] != predecessor["session_id"]
        and (session.get("target_type"), session.get("target_host")) == transport
        and session.get("status") in {"created", "starting", "running", "idle"}
    ]
    for candidate in candidates:
        selected = {
            **item, "worktree": {**item["worktree"], "session_id": candidate["session_id"]},
        }
        current = _managed_projection(client, target, selected)
        if current is not None and (current.get("target_type"), current.get("target_host")) == transport:
            return current
    return predecessor


def _hydrate(client: Any, target: str, *, project: str | None = None) -> dict[str, Any]:
    try:
        if project is not None:
            return cast(dict[str, Any], client.hydrate_worktree(target, project=project))
        return cast(dict[str, Any], client.hydrate_worktree(target))
    except BridgeClientError as exc:
        if exc.status < 500:
            raise
        if isinstance(exc.detail, dict) and exc.detail.get("reason"):
            raise SystemExit(
                f"[HELD] {exc.detail['reason']} for {target!r}; "
                "inspect its metadata owner. The request was not replayed."
            ) from exc
        raise HydrationOutcomeUnknown(target) from exc
    except (BridgeConnectionError, HTTPException, OSError, ValueError) as exc:
        raise HydrationOutcomeUnknown(target) from exc


def _standalone_host_blocks_resolution(
    result: dict[str, Any], *, creating_agent: bool,
) -> bool:
    """Fail closed on failed standalone-host observations for unscoped handles.

    Positively absent or available standalone host sources never block. A failed
    observation still blocks unscoped handle resolution (where a live collision
    cannot be ruled out), while explicit agent-profile creation is not blocked
    unless a live target matched the handle directly (already refused with 409).
    """
    observation = result["sources"].get("standalone_session_host")
    if not isinstance(observation, dict) or observation.get("availability") != "unavailable":
        return False
    return not creating_agent


def resolve_workspace(
    client: Any,
    target: str,
    *,
    exclude_session_id: str | None = None,
    project: str | None = None,
    owner: str | None = None,
    target_dir: str | None = None,
    worktree_id: str | None = None,
    creating_agent: bool = False,
    standalone_target: bool = False,
    owner_projects: dict[str, str] | None = None,
) -> dict[str, Any] | None:
    """Hydrate a known workspace through its owner, or retain legacy resolution.

    Registration-only targets cannot fall through to profile creation when
    their owning transport failed to resolve them.
    """
    read = getattr(client, "list_targets", None)
    if read is None:
        return None
    try:
        result = read()
    except BridgeClientError as exc:
        if exc.status != 426:
            raise
        _legacy_resolution(client, target)
        return None
    matches = [item for item in result["targets"] if item["handle"] == target]
    workspaces = [item for item in matches if item["kind"] == "worktree"]
    if project is not None and workspaces:
        workspaces = [item for item in workspaces if item.get("project") in {project, None}]
        if not workspaces and not creating_agent:
            raise BridgeClientError(
                404, {
                    "reason": "workspace_project_mismatch",
                    "detail": f"Workspace {target!r} does not belong to project {project!r}",
                },
            )
    if workspaces:
        _require_complete(
            result["sources"].get("worktrees"),
            project=project, owner=owner, owner_projects=owner_projects,
        )
        identities = {
            (item.get("owner"), item.get("project"), item["worktree"].get("path"))
            for item in workspaces
        }
        if len(identities) != 1:
            raise BridgeClientError(
                409, {"reason": "ambiguous_workspace", "detail": "Several workspace owners publish this handle"},
            )
        existing = _managed_projection(client, target, workspaces[0])
        if existing is not None and existing["session_id"] == exclude_session_id:
            return _successor(client, target, workspaces[0], existing)
        return existing if existing is not None else _hydrate(client, target, project=project)
    if any(item["kind"] in {"managed", "live", "session_host"} for item in matches):
        raise BridgeClientError(
            409, {
                "reason": "registered_transport_unavailable",
                "detail": "Target is registered but its owning transport did not resolve; "
                "no replacement session was started",
            },
        )
    if _explicit_provider(target):
        return None
    _require_complete(
        result["sources"].get("worktrees"),
        project=project, owner=owner, standalone_target=standalone_target,
        owner_projects=owner_projects,
    )
    required = ("managed", "session_host", "extension")
    incomplete = [
        (source, observation) for source, observation in result["sources"].items()
        if source not in {"worktrees", "standalone_session_host"} and (
            observation.get("completeness") not in {"complete", None}
            or observation.get("availability") == "unavailable"
            or source in required and observation.get("availability") != "available"
        )
    ] + [
        (source, {"availability": "missing"}) for source in required
        if source not in result["sources"]
    ]
    if _standalone_host_blocks_resolution(result, creating_agent=creating_agent):
        incomplete.append(("standalone_session_host", result["sources"]["standalone_session_host"]))
    if incomplete:
        raise BridgeClientError(
            503, {
                "reason": "target_inventory_incomplete",
                "detail": "Discovery cannot exclude an existing target",
                **named_sources(incomplete),
            },
        )
    return None


def discover_mux(session: str, pin: str) -> dict[str, Any]:
    """Query the selected runtime's Driver; a mux pin is never a route."""
    from agent_procutil import no_window_kwargs

    observation: dict[str, Any] = {"availability": "unavailable", "route": "unresolved"}
    root = os.environ.get("PSMUX_DATA_DIR", "")
    namespace = os.environ.get("COPILOT_DRIVER_PSMUX_NAMESPACE")
    if not Path(root).is_absolute() or namespace is None or not re.fullmatch(r"\$[0-9]{1,20}:[0-9]{1,20}", pin):
        return {**observation, "reason": "explicit_scope_required"}
    env = dict(os.environ, PSMUX_DATA_DIR=root, COPILOT_DRIVER_PSMUX_NAMESPACE=namespace)
    argv = [sys.executable, "-I", "-B", "-X", "utf8", "-m", "agent_remote_driver.mux_observation"]

    def query(mode: str, payload: bytes) -> tuple[int, dict[str, Any]]:
        child = subprocess.run(
            [*argv, mode], input=payload, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=5, env=env, **no_window_kwargs(),
        )
        if len(child.stdout) > 4096:
            raise ValueError("oversized")
        body = json.loads(child.stdout)
        if not (isinstance(body, dict) and body.get("contract") == "copilot-driver.mux-observation"
                and type(body.get("version")) is int and body["version"] == 1):
            raise ValueError("unsupported")
        return child.returncode, body

    try:
        code, declaration = query("--describe-contract", b"")
        operations = declaration.get("operations")
        if code != 0 or not isinstance(operations, list) or "psmux-observe-pinned" not in operations:
            return {**observation, "reason": "pinned_read_unsupported"}
        code, report = query("--observe", json.dumps({
            "version": 1, "session": session, "expected_incarnation": pin,
        }).encode("utf-8"))
        if not (
            report.get("operation") == "psmux-observe-pinned" and report.get("session") == session
            and report.get("namespace") == namespace and report.get("expected_incarnation") == pin
        ):
            raise ValueError("unconfirmed")
        if code == 0 and report.get("status") == "present" and report.get("incarnation") == pin:
            observation.update(
                availability="observed", session=session, namespace=namespace,
                incarnation=pin, reason="agent_route_unverified",
            )
        elif code == 3 and report.get("status") == "unknown" and report.get("reason") in (
            "different-incarnation", "missing-rendezvous", "changed-rendezvous", "native-query-unavailable",
        ):
            observation["reason"] = report["reason"]
        else:
            raise ValueError("unconfirmed")
    except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
        observation["reason"] = "unconfirmed_owner_report"
    return observation


def collect_target_catalog(
    args: Any, *, include_local: bool = False, ensure: bool | None = None
) -> dict[str, Any]:
    """Collect the typed union catalog across sources before rendering."""
    from . import __main__ as core
    from .cli_ensure import resolve_ensure

    effective_ensure = resolve_ensure(args, default=False if ensure is None else ensure)
    client = core._get_client(ensure=effective_ensure)
    result = client.list_targets(refresh=getattr(args, "refresh", False))
    if include_local:
        from .local_session_catalog import complete_catalog
        result = complete_catalog(client, result)
    status = getattr(args, "status", None)
    if status in {"stopped", "ended", "failed"}:
        targets = list(result["targets"])
        represented = {
            item["session"]["session_id"] for item in targets
            if item["kind"] == "managed" and isinstance(item.get("session"), dict)
        }
        for session in client.list_sessions(status=status):
            if session["session_id"] not in represented:
                targets.append({
                    "kind": "managed", "handle": session["session_id"],
                    "sources": ["managed"], "session": session,
                })
                represented.add(session["session_id"])
        result = {**result, "targets": targets}
    if status:
        selected = []
        for item in result["targets"]:
            value = item.get("session") or item.get("registration") or item.get("worktree") or {}
            if status in {value.get("status"), value.get("turn_state")}:
                selected.append(item)
        result = {**result, "targets": selected}
    if getattr(args, "discover_mux", None):
        result = {**result, "sources": {**result["sources"], "pinned_mux": discover_mux(*args.discover_mux)}}
    return result


def command(args: Any, *, include_local: bool = False, ensure: bool | None = None) -> None:
    """List the typed union, preserving source availability in JSON output."""
    from . import __main__ as core

    result = collect_target_catalog(args, include_local=include_local, ensure=ensure)
    if args.json:
        core._json_out(result)
        return
    for item in result["targets"]:
        print(f"{item['handle']}  [{item['kind']}]")
        if item["kind"] == "worktree":
            workspace = item["worktree"]
            print(f"  Owner: {item['owner']}  Project: {item.get('project') or '-'}")
            print(f"  Path: {workspace.get('path') or '-'}")
    for source, observation in result["sources"].items():
        if source == "pinned_mux" and observation.get("availability") == "observed":
            print(f"[OBSERVED] mux {observation['session']} {observation['incarnation']}; agent route unresolved")
        if observation.get("availability") == "unavailable" or (
            observation.get("completeness") not in {None, "complete"}
        ):
            print(f"[WARN] {source}: {observation}")
