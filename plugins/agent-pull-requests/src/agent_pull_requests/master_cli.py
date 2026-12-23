"""CLI subcommands and helpers for upstream-master federation."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .master_federation import (
    MasterClient,
    MasterConfig,
    MasterUnavailableError,
    discover_master_config,
    federated_fetch,
)
from .watch_contract import PRSnapshot


def resolve_client(
    *, explicit: str | Path | None = None, state_root: Path | None = None,
) -> MasterClient | None:
    config = discover_master_config(explicit=explicit, state_root=state_root)
    return None if config is None else MasterClient(config)


def resolve_client_for_args(
    args: argparse.Namespace, *, state_root: Path | None = None,
) -> MasterClient | None:
    from .watch_storage import state_dir

    explicit = getattr(args, "master_config", None)
    root = None if explicit is not None else (
        state_root if state_root is not None else state_dir()
    )
    return resolve_client(explicit=explicit, state_root=root)


def status_from_master(
    repo: str,
    number: int,
    *,
    explicit: str | Path | None = None,
    state_root: Path | None = None,
    client: MasterClient | None = None,
    expected_provider: str | None = None,
) -> dict[str, Any] | None:
    """Return master-backed status if configured and covering repo; raise on master failure."""
    active = client if client is not None else resolve_client(
        explicit=explicit, state_root=state_root,
    )
    if active is None:
        return None
    if not active.covers(repo):
        return None
    _, status = active.fetch_pr(repo, number, expected_provider=expected_provider)
    return status


def installation_state_root(invocation: Any) -> Path | None:
    fresh = getattr(invocation, "fresh_installation", None)
    return None if fresh is None else cast_path(fresh().state_root)


def cast_path(value: Any) -> Path | None:
    return value if isinstance(value, Path) else None


def status_from_args(
    args: argparse.Namespace,
    *,
    state_root: Path | None = None,
    client: MasterClient | None = None,
) -> dict[str, Any] | None:
    active = client if client is not None else resolve_client_for_args(args, state_root=state_root)
    if active is None:
        return None
    return status_from_master(
        args.repo, args.number, client=active, expected_provider=getattr(args, "provider", None),
    )


def effective_master_config_path(
    *, explicit: str | Path | None = None, state_root: Path | None = None,
) -> str | None:
    from .master_federation import load_master_config, resolve_master_config_path

    path = resolve_master_config_path(explicit=explicit, state_root=state_root)
    if path is None:
        return None
    load_master_config(path)
    return str(path.resolve())


def standalone_github_snapshot(repo: str, number: int) -> PRSnapshot:
    from .protocol_drivers import standalone_bound_fetch

    return standalone_bound_fetch(repo, number, "github", "")


def select_daemon_github_fetch(
    current: Callable[[str, int], PRSnapshot],
    legacy_default: Callable[[str, int], PRSnapshot],
) -> tuple[Callable[[str, int], PRSnapshot], Callable[[str, int], PRSnapshot] | None]:
    """Return ``(fetch, bound_fallback)`` using the standalone driver unless monkeypatched."""
    if current is not legacy_default:
        return current, current
    return standalone_github_snapshot, None


def serve_governed(
    invocation: Any,
    args: argparse.Namespace,
    *,
    fetch: Callable[[str, int], PRSnapshot] | None = None,
    native_fetch: Callable[[str, int, str], PRSnapshot],
) -> int:
    from .protocol_drivers import standalone_bound_fetch
    from .watch_entry import ensure, serve_passive

    if getattr(args, "passive_instance", None):
        state_root = installation_state_root(invocation)
        effective = effective_master_config_path(state_root=state_root)
        effective_fetch: Callable[[str, int], PRSnapshot] = (
            fetch
            if fetch is not None
            else (lambda repo, number: standalone_bound_fetch(repo, number, "github", ""))
        )
        wrapped = wrap_daemon_fetch(effective_fetch, state_root=state_root)
        bound = wrap_daemon_bound_fetch(
            None if fetch in (None, standalone_github_snapshot) else fetch,
            state_root=state_root,
        )
        return serve_passive(
            invocation, args, fetch=wrapped, native_fetch=native_fetch,
            bound_fetch=bound, master_config=effective,
        )
    ensure(invocation, poll_interval=args.poll_interval)
    return 0


def wrap_daemon_fetch(
    fallback_fetch: Callable[[str, int], PRSnapshot],
    *,
    explicit: str | Path | None = None,
    state_root: Path | None = None,
) -> Callable[[str, int], PRSnapshot]:
    client = resolve_client(explicit=explicit, state_root=state_root)
    if client is None:
        return fallback_fetch
    return federated_fetch(client, fallback_fetch)


def _master_binding_matches(
    client: MasterClient,
    repo: str,
    expected_proto: str,
    norm_api: str,
    *,
    deadline_override: float | None = None,
) -> bool:
    """Return True iff the upstream master serves ``repo`` at the exact provider and endpoint."""
    from .dynamic_subscriptions import _normalize_api_base
    from .repo_config import normalize_protocol
    from .repository_contract import endpoint_matches

    scoped = client.for_repo(repo) if hasattr(client, "for_repo") else client
    target = (
        scoped.resolve_target(repo, deadline_override=deadline_override)
        if deadline_override is not None
        else scoped.resolve_target(repo)
    )
    if target is None:
        return False
    binding = (
        scoped._binding(target, deadline_override=deadline_override)
        if deadline_override is not None
        else scoped._binding(target)
    )
    if binding.repo.casefold() != repo.casefold():
        return False
    if normalize_protocol(binding.provider) != expected_proto:
        return False
    bound_endpoint = _normalize_api_base(binding.endpoint)
    if expected_proto == "github" and not norm_api:
        return bound_endpoint in {"", "https://github.com", "https://api.github.com"}
    if not bound_endpoint or not norm_api:
        return False
    return bound_endpoint == norm_api or endpoint_matches(expected_proto, bound_endpoint, norm_api)


def wrap_daemon_bound_fetch(
    fallback_github_fetch: Callable[[str, int], PRSnapshot] | None = None,
    *,
    explicit: str | Path | None = None,
    state_root: Path | None = None,
) -> Callable[[str, int, str, str], PRSnapshot]:
    """Return an exact provider/endpoint-checked fetcher for dynamic PR subscriptions.

    Routing precedence:
    1. Configured federated master when its binding matches ``(repo, protocol, api_base)``
       (falls back to direct forge polling with bounded outage backoff on availability/503
       errors; security and integrity errors remain fail-closed).
    2. Optional ``fallback_github_fetch`` for public github.com (``api_base == ""``).
    3. Standalone in-process protocol drivers (GitHub/GHE, Gitea, Azure DevOps) —
       never falling back to ``agent-worktrees`` PR commands.
    """
    from .dynamic_subscriptions import _normalize_api_base
    from .protocol_drivers import standalone_bound_fetch, standalone_supports_binding
    from .repo_config import normalize_protocol
    from .standalone_subscriptions import (
        _MASTER_OUTAGE_BACKOFF_CODES,
        _active_master_outage,
        _record_master_outage,
        master_fallback_code,
    )

    client = resolve_client(explicit=explicit, state_root=state_root)

    def _supports_binding(repo: str, protocol: str, api_base: str) -> bool:
        expected_proto = normalize_protocol(protocol)
        if expected_proto is None:
            return False
        try:
            norm_api = _normalize_api_base(api_base)
        except ValueError:
            return False
        if client is not None:
            scoped: MasterClient | None = None
            try:
                scoped = client.for_repo(repo) if hasattr(client, "for_repo") else client
                if _active_master_outage(scoped) is None and _master_binding_matches(
                    scoped, repo, expected_proto, norm_api,
                ):
                    return True
            except MasterUnavailableError as exc:
                if (
                    scoped is not None
                    and master_fallback_code(exc) is not None
                    and exc.code in _MASTER_OUTAGE_BACKOFF_CODES
                ):
                    _record_master_outage(scoped, exc)
            except (ValueError, OSError):
                pass
        return standalone_supports_binding(expected_proto, norm_api)

    def _bound_fetch(repo: str, number: int, protocol: str, api_base: str) -> PRSnapshot:
        expected_proto = normalize_protocol(protocol)
        if expected_proto is None:
            raise ValueError(f"unsupported protocol: {protocol!r}")
        norm_api = _normalize_api_base(api_base)
        if client is not None:
            scoped: MasterClient | None = None
            try:
                scoped = client.for_repo(repo) if hasattr(client, "for_repo") else client
                if _active_master_outage(scoped) is None and _master_binding_matches(
                    scoped, repo, expected_proto, norm_api,
                ):
                    snap, _status = scoped.fetch_pr(repo, number, expected_provider=expected_proto)
                    if snap.provider and normalize_protocol(snap.provider) != expected_proto:
                        raise ValueError(
                            f"master snapshot provider mismatch: expected {expected_proto!r}, got {snap.provider!r}"
                        )
                    return snap
            except MasterUnavailableError as exc:
                if master_fallback_code(exc) is None:
                    raise
                if scoped is not None and exc.code in _MASTER_OUTAGE_BACKOFF_CODES:
                    _record_master_outage(scoped, exc)
        if expected_proto == "github" and not norm_api and fallback_github_fetch is not None:
            snap = fallback_github_fetch(repo, number)
            if snap.provider and normalize_protocol(snap.provider) != "github":
                raise ValueError(
                    f"fallback snapshot provider mismatch: expected 'github', got {snap.provider!r}"
                )
            return snap
        if standalone_supports_binding(expected_proto, norm_api):
            return standalone_bound_fetch(repo, number, expected_proto, norm_api)
        raise ValueError(
            f"unsupported provider binding for polling: protocol={expected_proto!r}, api_base={norm_api!r}"
        )

    setattr(_bound_fetch, "supports_binding", _supports_binding)
    return _bound_fetch


def _require_client(
    args: argparse.Namespace, *, state_root: Path | None = None,
) -> MasterClient:
    from .watch_storage import state_dir

    explicit = getattr(args, "master_config", None)
    root = None if explicit is not None else (
        state_root if state_root is not None else state_dir()
    )
    config: MasterConfig | None = discover_master_config(explicit=explicit, state_root=root)
    if config is None:
        raise MasterUnavailableError(
            "master_not_configured",
            "pass --master-config PATH, set AGENT_PULL_REQUESTS_MASTER_CONFIG, "
            "or place master.json in state dir",
        )
    return MasterClient(config)


def _emit(args: argparse.Namespace, payload: dict[str, Any], *, code: int = 0) -> int:
    if getattr(args, "json", False) or code == 0:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        detail = payload.get("error", "unavailable")
        print(f"agent-pull-requests master: {detail}", file=sys.stderr)
    return code


def run_master_command(
    args: argparse.Namespace, *, state_root: Path | None = None,
) -> int:
    try:
        client = _require_client(args, state_root=state_root)
        sub = args.master_command
        if sub == "health":
            return _emit(args, client.health())
        if sub == "query":
            req: dict[str, Any] = {}
            if args.number is not None:
                req["number"] = args.number
            else:
                if args.after is not None:
                    req["after"] = args.after
                if args.limit is not None:
                    req["limit"] = args.limit
            if args.exclude_author:
                req["exclude_authors"] = list(args.exclude_author)
            return _emit(args, client.query(args.target, req))
        if sub == "worklists":
            req = {"role": args.role, "max_age_seconds": args.max_age_seconds}
            if args.reviewer:
                req["reviewer"] = args.reviewer
            if args.after is not None:
                req["after"] = args.after
            if args.limit is not None:
                req["limit"] = args.limit
            if args.cursor:
                req["cursor"] = args.cursor
            if args.exclude_author:
                req["exclude_authors"] = list(args.exclude_author)
            return _emit(args, client.worklists(args.target, req))
        if sub == "next-actions":
            req = {"reviewer": args.reviewer, "max_age_seconds": args.max_age_seconds}
            if args.after is not None:
                req["after"] = args.after
            if args.limit is not None:
                req["limit"] = args.limit
            if args.cursor:
                req["cursor"] = args.cursor
            if args.exclude_author:
                req["exclude_authors"] = list(args.exclude_author)
            return _emit(args, client.next_actions(args.target, req))
        if sub == "audit":
            req = {"number": args.number, "max_age_seconds": args.max_age_seconds}
            if args.reviewer:
                req["reviewer"] = args.reviewer
            return _emit(args, client.audit(args.target, req))
        if sub == "subscribe":
            req = {"request_id": args.request_id, "ttl": args.ttl}
            if args.after is not None:
                req["after"] = args.after
            if args.exclude_author:
                req["exclude_authors"] = list(args.exclude_author)
            return _emit(args, client.subscribe(args.target, req))
        if sub == "inspect-request":
            return _emit(args, client.inspect_request(args.target, {"request_id": args.request_id}))
        if sub == "inspect":
            return _emit(args, client.inspect(args.target, {"registration_id": args.registration_id}))
        if sub == "events":
            req = {"registration_id": args.registration_id}
            if args.after is not None:
                req["after"] = args.after
            if args.limit is not None:
                req["limit"] = args.limit
            return _emit(args, client.events(args.target, req))
        if sub == "acknowledge":
            return _emit(args, client.acknowledge(
                args.target, {"registration_id": args.registration_id, "event_id": args.event_id},
            ))
        if sub == "cancel":
            return _emit(args, client.cancel(args.target, {"registration_id": args.registration_id}))
        if sub == "emit-reviewer":
            from .master_emitter import (
                ReviewerEmitterConfig,
                collect_reviewer_batch,
                steer_retained_tasks,
            )

            emitter_cfg = ReviewerEmitterConfig(
                target=args.target,
                reviewer=args.reviewer,
                task_label=args.task_label,
                dispatch_repo=args.dispatch_repo,
                max_age_seconds=args.max_age_seconds,
                change_ref=args.change_ref,
                expected_repo=args.repo,
                expected_provider=args.provider,
                expected_endpoint=args.endpoint,
                expected_account=args.account,
                expected_namespace=args.namespace,
            )
            batch = collect_reviewer_batch(client, emitter_cfg)
            steered = 0
            if args.dispatch_command is not None:
                from .watch_storage import state_dir

                state_file = (
                    Path(args.steer_state_file)
                    if args.steer_state_file
                    else state_dir() / "emitter-steer-state.json"
                )
                steered = steer_retained_tasks(
                    batch.tasks,
                    dispatch_command=Path(args.dispatch_command),
                    freshness_check=batch.assert_fresh,
                    state_path=state_file,
                )
            batch.assert_fresh()
            print(
                f"pr_reviewer_emitter tasks={len(batch.tasks)} "
                f"unavailable={batch.unavailable_count} steered={steered}",
                file=sys.stderr,
            )
            print(json.dumps(batch.tasks, allow_nan=False))
            return 0
        raise MasterUnavailableError("master_unknown_command", str(sub))
    except (MasterUnavailableError, ValueError, OSError) as exc:
        if getattr(args, "master_command", None) == "emit-reviewer":
            print("pr_reviewer_emitter_unavailable", file=sys.stderr)
            return 2
        return _emit(args, {"error": str(exc)}, code=2)


def _cmd_master(args: argparse.Namespace) -> int:
    return run_master_command(args)


def add_parser(subparsers: Any) -> None:
    master = subparsers.add_parser(
        "master",
        help="read cached PR state, worklists, and next-actions from an upstream master",
    )
    master_sub = master.add_subparsers(dest="master_command", required=True)
    cfg_help = "absolute path to master federation JSON config"

    health = master_sub.add_parser(
        "health", help="inspect upstream master health and monitored repositories",
    )
    health.add_argument("--master-config", default=None, help=cfg_help)
    health.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    health.set_defaults(handler=_cmd_master)

    query = master_sub.add_parser("query", help="query cached PR state from the upstream master")
    query.add_argument("--target", required=True, help="configured master target slug")
    query.add_argument("--number", type=int, default=None, help="single PR number")
    query.add_argument("--after", type=int, default=None, help="pagination cursor PR number")
    query.add_argument("--limit", type=int, default=None, help="maximum PR entries per page")
    query.add_argument(
        "--exclude-author", action="append", default=None,
        help="exclude PRs authored by this forge login (repeatable)",
    )
    query.add_argument("--master-config", default=None, help=cfg_help)
    query.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    query.set_defaults(handler=_cmd_master)

    worklists = master_sub.add_parser(
        "worklists", help="read reviewer or author worklists from the upstream master",
    )
    worklists.add_argument("--target", required=True, help="configured master target slug")
    worklists.add_argument("--role", choices=("reviewer", "author"), default="reviewer")
    worklists.add_argument("--reviewer", default=None, help="reviewer actor login")
    worklists.add_argument("--after", type=int, default=None, help="pagination offset")
    worklists.add_argument("--limit", type=int, default=None, help="maximum items per page")
    worklists.add_argument("--cursor", default=None, help="projection cursor for pagination")
    worklists.add_argument("--max-age-seconds", type=int, default=1800)
    worklists.add_argument(
        "--exclude-author", action="append", default=None,
        help="exclude PRs authored by this forge login (repeatable)",
    )
    worklists.add_argument("--master-config", default=None, help=cfg_help)
    worklists.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    worklists.set_defaults(handler=_cmd_master)

    next_actions = master_sub.add_parser(
        "next-actions", help="read reviewer next-actions from the upstream master",
    )
    next_actions.add_argument("--target", required=True, help="configured master target slug")
    next_actions.add_argument("--reviewer", required=True, help="reviewer actor login")
    next_actions.add_argument("--after", type=int, default=None, help="pagination offset")
    next_actions.add_argument("--limit", type=int, default=None, help="maximum actions per page")
    next_actions.add_argument("--cursor", default=None, help="projection cursor for pagination")
    next_actions.add_argument("--max-age-seconds", type=int, default=1800)
    next_actions.add_argument(
        "--exclude-author", action="append", default=None,
        help="exclude PRs authored by this forge login (repeatable)",
    )
    next_actions.add_argument("--master-config", default=None, help=cfg_help)
    next_actions.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    next_actions.set_defaults(handler=_cmd_master)

    audit = master_sub.add_parser(
        "audit", help="read single-PR audit evidence from the upstream master",
    )
    audit.add_argument("--target", required=True, help="configured master target slug")
    audit.add_argument("--number", type=int, required=True, help="PR number")
    audit.add_argument("--reviewer", default=None, help="reviewer actor login")
    audit.add_argument("--max-age-seconds", type=int, default=1800)
    audit.add_argument("--master-config", default=None, help=cfg_help)
    audit.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    audit.set_defaults(handler=_cmd_master)

    subscribe = master_sub.add_parser(
        "subscribe", help="create or reconcile a continuing subscription on the upstream master",
    )
    subscribe.add_argument("--target", required=True, help="configured master target slug")
    subscribe.add_argument("--request-id", required=True, help="idempotent original request ID")
    subscribe.add_argument("--ttl", type=int, default=3600, help="subscription TTL in seconds")
    subscribe.add_argument("--after", type=int, default=None, help="optional resume cursor")
    subscribe.add_argument(
        "--exclude-author", action="append", default=None,
        help="exclude PRs authored by this forge login (repeatable)",
    )
    subscribe.add_argument("--master-config", default=None, help=cfg_help)
    subscribe.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    subscribe.set_defaults(handler=_cmd_master)

    inspect_req = master_sub.add_parser(
        "inspect-request", help="inspect an original subscription request by request ID",
    )
    inspect_req.add_argument("--target", required=True, help="configured master target slug")
    inspect_req.add_argument("--request-id", required=True, help="original subscription request ID")
    inspect_req.add_argument("--master-config", default=None, help=cfg_help)
    inspect_req.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    inspect_req.set_defaults(handler=_cmd_master)

    inspect_sub = master_sub.add_parser(
        "inspect", help="inspect a continuing subscription by registration ID",
    )
    inspect_sub.add_argument("--target", required=True, help="configured master target slug")
    inspect_sub.add_argument("--registration-id", required=True, help="subscription registration ID")
    inspect_sub.add_argument("--master-config", default=None, help=cfg_help)
    inspect_sub.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    inspect_sub.set_defaults(handler=_cmd_master)

    events_sub = master_sub.add_parser(
        "events", help="read pending events for a continuing subscription",
    )
    events_sub.add_argument("--target", required=True, help="configured master target slug")
    events_sub.add_argument("--registration-id", required=True, help="subscription registration ID")
    events_sub.add_argument("--after", type=int, default=None, help="optional admitted event cursor")
    events_sub.add_argument("--limit", type=int, default=None, help="maximum events per page")
    events_sub.add_argument("--master-config", default=None, help=cfg_help)
    events_sub.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    events_sub.set_defaults(handler=_cmd_master)

    ack_sub = master_sub.add_parser(
        "acknowledge", help="acknowledge a delivered subscription event",
    )
    ack_sub.add_argument("--target", required=True, help="configured master target slug")
    ack_sub.add_argument("--registration-id", required=True, help="subscription registration ID")
    ack_sub.add_argument("--event-id", required=True, help="delivered event ID to acknowledge")
    ack_sub.add_argument("--master-config", default=None, help=cfg_help)
    ack_sub.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    ack_sub.set_defaults(handler=_cmd_master)

    cancel_sub = master_sub.add_parser(
        "cancel", help="cancel a continuing subscription",
    )
    cancel_sub.add_argument("--target", required=True, help="configured master target slug")
    cancel_sub.add_argument("--registration-id", required=True, help="subscription registration ID")
    cancel_sub.add_argument("--master-config", default=None, help=cfg_help)
    cancel_sub.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    cancel_sub.set_defaults(handler=_cmd_master)

    emit_rev = master_sub.add_parser(
        "emit-reviewer",
        help="emit fail-closed agent-dispatch reviewer task JSON from the upstream master",
    )
    emit_rev.add_argument("--target", required=True, help="configured master target slug")
    emit_rev.add_argument("--reviewer", required=True, help="reviewer actor login")
    emit_rev.add_argument("--task-label", required=True, help="dispatch worker task label")
    emit_rev.add_argument(
        "--dispatch-repo", required=True,
        help="canonical agent-dispatch lane remote (host/owner/repo; PR repo goes in target_repo)",
    )
    emit_rev.add_argument("--max-age-seconds", type=int, default=1800)
    emit_rev.add_argument(
        "--change-ref", default=None, help="optional owner/repo#N side-load scope",
    )
    emit_rev.add_argument("--repo", default=None, help="optional expected owner/repo assertion")
    emit_rev.add_argument(
        "--provider", choices=("github", "gitea", "azure-devops"), default=None,
        help="optional expected forge provider assertion",
    )
    emit_rev.add_argument("--endpoint", default=None, help="optional expected HTTPS endpoint")
    emit_rev.add_argument("--account", default=None, help="optional expected observer account")
    emit_rev.add_argument("--namespace", default=None, help="optional expected cache namespace")
    emit_rev.add_argument(
        "--dispatch-command", default=None,
        help="optional absolute agent-dispatch CLI path to steer/wake suspended retained tasks",
    )
    emit_rev.add_argument(
        "--steer-state-file", default=None,
        help="optional absolute JSON cache file for unchanged retained-task steering revisions",
    )
    emit_rev.add_argument("--master-config", default=None, help=cfg_help)
    emit_rev.set_defaults(handler=_cmd_master)
