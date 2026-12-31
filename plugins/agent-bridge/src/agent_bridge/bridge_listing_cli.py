"""Project-scoped read-only Bridge listing and exact inspection."""

from __future__ import annotations

import argparse
import sys
from typing import Any


def _format_peer_mismatch(mismatch: dict[str, Any]) -> str:
    reason = mismatch.get("reason")
    missing = mismatch.get("missing_capabilities")
    parts: list[str] = []
    if isinstance(reason, str) and reason:
        parts.append(reason)
    required = mismatch.get("required_version")
    hosting = mismatch.get("hosting_version")
    if type(required) is int and type(hosting) is int:
        parts.append(f"hosting protocol {hosting} < required {required}")
    elif type(required) is int:
        parts.append(f"required protocol {required}")
    if isinstance(missing, list) and missing:
        names = [str(item) for item in missing if isinstance(item, str) and item]
        if names:
            parts.append(f"missing capabilities ({', '.join(names)})")
    return "; ".join(parts) or "version_or_capability_mismatch"


def _scope(args: argparse.Namespace) -> dict[str, Any]:
    from . import __main__ as core

    all_projects = getattr(args, "all_projects", False) or (
        getattr(args, "fleet", False) and not getattr(args, "project", None)
    )
    project = None if all_projects else core._sender_repo()
    if not project and not all_projects:
        raise SystemExit(
            "Cannot determine the current project from the working directory; "
            "use --project REPO before the verb (list, show and potential-targets also "
            "accept it after the verb) or --all-projects. "
            "Project names appear in the 'project' field of 'list --all-projects --json'."
        )
    return {
        "project": project,
        "machine": getattr(args, "machine", None),
        "namespace": getattr(args, "namespace", None),
        "all_projects": all_projects,
    }


def command(args: argparse.Namespace) -> None:
    from . import __main__ as core
    from .cli_ensure import resolve_ensure

    scope: dict[str, Any] = {
        **_scope(args),
        "status": getattr(args, "status", None),
        "live": getattr(args, "live", False),
    }
    hosts = getattr(args, "hosts", None)
    if hosts:
        scope["hosts"] = hosts
    if getattr(args, "active", False):
        scope["active"] = True
    if getattr(args, "fleet", False):
        scope["fleet"] = True
    if getattr(args, "excluded_hosts", None):
        scope["excluded_hosts"] = args.excluded_hosts
    if getattr(args, "archived", False):
        scope["archived"] = True
    if getattr(args, "transport", None):
        scope["transport"] = args.transport
    result = core._get_client(ensure=resolve_ensure(args, default=False)).list_bridges(**scope)
    worktree_id = getattr(args, "worktree_id", None)
    if worktree_id:
        result = {
            **result,
            "bridges": [row for row in result["bridges"] if row.get("worktree_id") == worktree_id],
            **({"unlisted_live": [
                candidate for candidate in result["unlisted_live"]
                if candidate.get("worktree_id") == worktree_id
            ]} if "unlisted_live" in result else {}),
        }
    if args.json:
        core._json_out(result)
        return
    cross_project = scope.get("project") is None
    for row in result["bridges"]:
        route = row.get("route") or {}
        handle = route.get("host") or row.get("machine") or "unknown-host"
        disposition = row.get("disposition") or {}
        activity = (
            disposition.get("activity") or disposition.get("summary") or row.get("title") or ""
        )
        project = f" project={row.get('project') or 'unknown'}" if cross_project else ""
        hosting = row.get("hosting", "unknown")
        if hosting_reason := row.get("hosting_reason"):
            hosting = f"{hosting}({hosting_reason})"
        turn = _display_turn(row)
        waiting = _display_wait(row)
        print(
            f"{handle}/{row['handle']} [{row['status']}] "
            f"{hosting}/{row.get('transport', 'unknown')} "
            f"control={row['control']}{project} turn={turn} waiting={waiting}"
            f"{' archived' if row.get('archived') else ''} {activity}".rstrip()
        )
    candidates = result.get("unlisted_live", [])
    for candidate in candidates:
        host = candidate["host"] or "unknown-host"
        print(
            f"[WARN] unlisted-live {host}/{candidate['handle']}: "
            f"{candidate['activity_reason']}",
            file=sys.stderr,
        )
    for host, evidence in sorted(result.get("unreachable_hosts", {}).items()):
        print(
            f"[WARN] Bridge host {host} unreachable: {evidence['reason']} "
            f"(last seen: {evidence['last_seen'] or 'unknown'}).",
            file=sys.stderr,
        )
    for host, evidence in sorted(((result.get("sources") or {}).get("hosts") or {}).items()):
        if not isinstance(evidence, dict):
            continue
        mismatch = evidence.get("peer_mismatch")
        reason = evidence.get("reason")
        if isinstance(mismatch, dict):
            detail = _format_peer_mismatch(mismatch)
        elif reason in ("unsupported_operation", "unsupported_version"):
            detail = reason
        elif evidence.get("availability") == "available":
            missing_caps: list[str] = []
            if evidence.get("identity_complete") is False:
                missing_caps.append("bridge_inventory_v2")
            if scope.get("active") and evidence.get("activity_reason") == "native_activity_unsupported":
                missing_caps.append("bridge_activity")
            detail = (
                f"missing capabilities ({', '.join(missing_caps)})"
                if missing_caps
                else ""
            )
        else:
            detail = ""
        if detail:
            print(
                f"[WARN] Bridge host {host} version/capability mismatch: {detail} "
                f"(inspect 'agent-bridge status' or run 'worktree-manager update' on {host}).",
                file=sys.stderr,
            )
    if excluded_hosts := result.get("excluded_hosts"):
        print(f"[INFO] Excluded Bridge hosts: {', '.join(excluded_hosts)}.", file=sys.stderr)
    if result.get("fleet_summary", {}).get("discovery_complete") is False:
        print("[WARN] Declared fleet discovery is incomplete; inspect JSON source evidence.",
              file=sys.stderr)
    if (
        not result["bridges"] and not candidates and not cross_project
        and result.get("complete_strict", result["complete"])
    ):
        print(
            f"[INFO] No bridges matched project {scope['project']!r} with these filters. "
            "Drop --project and use --all-projects (or --fleet) to see other projects "
            "and their names.",
            file=sys.stderr,
        )
    if not result["complete"]:
        print("[WARN] Bridge inventory is incomplete; inspect JSON source evidence.", file=sys.stderr)


def show(args: argparse.Namespace) -> None:
    """Inspect one conversation through the same inventory and project scope as list."""
    from . import __main__ as core
    from .bridge_cli_resolution import project_is_explicit, resolve_cli_bridge
    from .cli_ensure import resolve_ensure

    scope = _scope(args)
    hosts = getattr(args, "hosts", None) or None
    client = core._get_client(ensure=resolve_ensure(args, default=False))
    result = resolve_cli_bridge(
        client,
        args.target,
        scope=scope,
        hosts=hosts,
        observe_activity=True,
        project_inferred=not scope.get("all_projects") and not project_is_explicit(args, core),
    )
    if args.json:
        core._json_out(result)
        return
    row = result["bridge"]
    route = row.get("route") or {}
    host = route.get("host") or row.get("machine") or "unknown-host"
    print(f"{host}/{row['handle']} [{row['status']}] control={row['control']}")
    for key in ("session_id", "hosting", "hosting_reason", "transport", "directory", "title",
                "turn_state_source", "last_activity_at", "undelivered_inbox_depth"):
        if row.get(key) is not None:
            print(f"  {key}: {row[key]}")
    print(f"  turn_state: {_display_turn(row)}")
    print(f"  waiting: {_display_wait(row)}")
    if not result["complete"]:
        print(
            "[WARN] Bridge inventory is incomplete; inspect JSON source evidence.", file=sys.stderr
        )


def _display_turn(row: dict[str, Any]) -> str:
    turn = row.get("turn_state")
    if row.get("turn_state_source") in ("registry", "managed", "mux") and isinstance(turn, str):
        return turn
    return "unknown"


def _display_wait(row: dict[str, Any]) -> str:
    state = row.get("waiting")
    return "yes" if state is True else "no" if state is False else "unknown"


def potential_targets(args: argparse.Namespace) -> None:
    """Potential placements are not conversation handles or allocation permission."""
    from . import __main__ as core
    from .cli_ensure import resolve_ensure

    scope = _scope(args)
    result = core._get_client(ensure=resolve_ensure(args, default=False)).list_potential_targets(**scope)
    if args.json:
        core._json_out(result)
        return
    for row in result["targets"]:
        allocation = row["allocation"]
        print(
            f"{row.get('machine') or 'unknown-host'}/{row['handle']} [{row['kind']}] "
            f"assignment={row['assignment']['status']} "
            f"allocation={allocation['behavior']} admission={allocation['admission']}"
        )
    if not result["complete"]:
        print(
            "[WARN] Potential placement inventory is incomplete; inspect JSON source evidence.",
            file=sys.stderr,
        )


_SCOPE_EPILOG = """\
Scope: by default only the project that owns the current working directory.
  --project REPO      another project, without changing directories
                      (accepted before or after the verb)
  --all-projects      every project known to this Bridge host
  --fleet             (list only) every declared machine and venue; spans
                      all projects unless --project is also given
Discover names without prior knowledge: run 'list --all-projects --json' (or
'list --fleet --json') and read each row's 'project', 'machine' and
'namespace'. A namespace is the hosting venue kind, for example local,
container or codespace. With fleet coverage, 'complete' applies only to
reachable hosts; inspect 'unreachable_hosts' separately. An empty partial
result cannot establish absence.
"""


def _add_scope_arguments(parser: argparse.ArgumentParser) -> None:
    from .cli_ensure import add_ensure_arguments

    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="Output in JSON format")
    add_ensure_arguments(parser, suppress_default=True)
    parser.add_argument(
        "--project", "-p", dest="project", metavar="REPO", default=argparse.SUPPRESS,
        help="Scope to project REPO instead of the current directory's project",
    )
    parser.add_argument(
        "--all-projects", action="store_true",
        help="Include every project, not only the current one",
    )
    parser.add_argument("--machine", help="Filter the conversation's machine")
    parser.add_argument(
        "--namespace",
        help="Filter the venue namespace, for example local, container or codespace",
    )


def register(sub: argparse._SubParsersAction[Any]) -> None:
    placements = sub.add_parser(
        "potential-targets",
        help="List cached potential placements, without discovery or allocation",
        allow_abbrev=False, epilog=_SCOPE_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_scope_arguments(placements)
    placements.set_defaults(func=potential_targets)
    parser = sub.add_parser(
        "list", help="List CLI and ACP conversations, including dormant workspaces",
        description="List conversations without starting Bridge. The current project is the default scope. "
        "Use --active only when you need confirmed native process activity.",
        epilog=_SCOPE_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    _add_scope_arguments(parser)
    parser.add_argument("--status", choices=("running", "dormant", "retained"),
                        help="Filter the conversation status")
    parser.add_argument("--live", action="store_true",
                        help="Only conversations confirmed live (live: true; unknown is excluded)")
    parser.add_argument(
        "--active", action="store_true",
        help="Only conversations with confirmed native Copilot process activity",
    )
    parser.add_argument(
        "--fleet", action="store_true",
        help="Read declared machine and venue sources; defaults to all projects",
    )
    parser.add_argument(
        "--archived", action="store_true",
        help="Read archived worktree history from owners (local coordinator only)",
    )
    parser.add_argument(
        "--exclude-host", dest="excluded_hosts", action="append",
        help="Do not contact this declared host; retain explicit excluded-source evidence",
    )
    parser.add_argument(
        "--host",
        dest="hosts",
        action="append",
        help="Read this configured Bridge host (repeatable)",
    )
    parser.add_argument(
        "--transport",
        choices=("auto", "federation", "ssh"),
        default=None,
        help="Fleet/host read transport: auto (default), federation (Hub reflection), or ssh",
    )
    parser.set_defaults(func=command)
    inspection = sub.add_parser(
        "show", help="Inspect one bridge by exact workspace, native or managed identity",
        description="Inspect a single conversation from list in the same project and host scope. "
        "Conflicting matches refuse; incomplete inventory is not proof of absence.",
        epilog=_SCOPE_EPILOG, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    inspection.add_argument("target", help="Exact workspace handle, native CLI/ACP session ID, or exposed alias")
    _add_scope_arguments(inspection)
    inspection.add_argument(
        "--host",
        dest="hosts",
        action="append",
        help="Read this configured Bridge host (repeatable)",
    )
    inspection.set_defaults(func=show)
