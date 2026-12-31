"""CLI subcommands for unified dynamic PR & whole-repo filter-intent subscriptions."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .dynamic_subscriptions import (
    DEFAULT_PR_MAX_STALENESS_SECONDS,
    DEFAULT_REPO_TTL_SECONDS,
    DEFAULT_TEMP_IDLE_TTL_SECONDS,
    DynamicSubscriptionStore,
    _validate_scope,
)
from .repo_config import resolve_repo_config
from .watch_storage import state_dir

WatchRequest = Callable[..., dict[str, Any]]
StateRootResolver = Callable[[], Path]


def add_dynamic_subscription_parsers(
    subparsers: Any,
    *,
    watch_request: WatchRequest,
    state_root_resolver: StateRootResolver | None = None,
) -> None:
    """Register ``subscribe`` and ``subscriptions`` subcommands on the CLI parser."""
    resolve_root: StateRootResolver = state_root_resolver or state_dir
    sub = subparsers.add_parser(
        "subscribe",
        help="enroll a single-PR lifetime, temporary one-off, or whole-repo filter-intent subscription",
    )
    sub.add_argument("--repo", default=None, help="target owner/repo (inferred from checkout if omitted)")
    sub.add_argument("--number", type=int, default=None, help="PR number (omit for whole-repo subscription)")
    sub.add_argument("--scope", choices=("temp", "pr", "repo"), default=None)
    sub.add_argument("--perspective", choices=("author", "reviewer"), default=None)
    sub.add_argument("--protocol", choices=("github", "gitea", "azure-devops"), default=None)
    sub.add_argument("--api-base", default=None)
    sub.add_argument("--filter", dest="filter_json", default=None, help="pr_filters JSON expression for whole-repo intent")
    sub.add_argument("--subscriber-id", default="", help="caller identity for deduplication/renewal")
    sub.add_argument("--ttl", type=int, default=DEFAULT_REPO_TTL_SECONDS, help="whole-repo subscription TTL (seconds)")
    sub.add_argument("--idle-ttl", type=int, default=DEFAULT_TEMP_IDLE_TTL_SECONDS, help="temp subscription idle TTL (seconds)")
    sub.add_argument(
        "--max-staleness",
        type=int,
        default=DEFAULT_PR_MAX_STALENESS_SECONDS,
        help="single-PR max staleness age without update before retirement (seconds)",
    )
    sub.add_argument("--local-only", action="store_true", help="persist directly to local store without booting daemon or pushing to federated master")
    sub.add_argument("--master-config", default=None, help="optional path to master.json federation config")
    sub.add_argument("--json", action="store_true")
    sub.set_defaults(handler=lambda args: _cmd_subscribe(args, watch_request, resolve_root))

    manage = subparsers.add_parser(
        "subscriptions",
        help="list, cancel, abandon, or inspect resolved per-repo config for dynamic subscriptions",
    )
    manage_sub = manage.add_subparsers(dest="subscriptions_command", required=True)

    ls = manage_sub.add_parser("list", help="list active dynamic subscriptions")
    ls.add_argument("--scope", choices=("temp", "pr", "repo"), default=None)
    ls.add_argument("--perspective", choices=("author", "reviewer"), default=None)
    ls.add_argument("--repo", default=None)
    ls.add_argument("--include-retired", action="store_true")
    ls.add_argument("--local-only", action="store_true")
    ls.add_argument("--master-config", default=None)
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(handler=lambda args: _cmd_list(args, watch_request, resolve_root))

    cancel = manage_sub.add_parser("cancel", help="cancel a dynamic subscription by ID")
    cancel.add_argument("subscription_id")
    cancel.add_argument("--local-only", action="store_true")
    cancel.add_argument("--master-config", default=None)
    cancel.add_argument("--json", action="store_true")
    cancel.set_defaults(handler=lambda args: _cmd_cancel(args, watch_request, resolve_root))

    abandon = manage_sub.add_parser("abandon", help="retire tracked subscriptions for an abandoned PR")
    abandon.add_argument("--repo", required=True)
    abandon.add_argument("--number", required=True, type=int)
    abandon.add_argument("--perspective", choices=("author", "reviewer"), default=None)
    abandon.add_argument("--protocol", choices=("github", "gitea", "azure-devops"), default=None)
    abandon.add_argument("--api-base", default=None)
    abandon.add_argument("--local-only", action="store_true")
    abandon.add_argument("--master-config", default=None)
    abandon.add_argument("--json", action="store_true")
    abandon.set_defaults(handler=lambda args: _cmd_abandon(args, watch_request, resolve_root))

    cfg = manage_sub.add_parser("resolve-config", help="show resolved protocol and perspective from agent-worktrees config")
    cfg.add_argument("--repo", default=None)
    cfg.add_argument("--perspective", choices=("author", "reviewer"), default=None)
    cfg.add_argument("--protocol", choices=("github", "gitea", "azure-devops"), default=None)
    cfg.add_argument("--api-base", default=None)
    cfg.add_argument("--verb", default="")
    cfg.add_argument("--local-only", action="store_true")
    cfg.add_argument("--master-config", default=None)
    cfg.add_argument("--json", action="store_true")
    cfg.set_defaults(handler=lambda args: _cmd_resolve_config(args, resolve_root))


def _emit(payload: dict[str, Any], *, json_mode: bool) -> int:
    ok = bool(payload.get("ok", not payload.get("error")))
    if json_mode:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif not ok:
        print(f"agent-pull-requests: {payload.get('error', 'operation failed')}", file=sys.stderr)
    else:
        print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if ok else 1


def _resolve_master_client(args: argparse.Namespace, state_root: Path) -> Any:
    if bool(getattr(args, "local_only", False)):
        return None
    from .master_cli import resolve_client

    return resolve_client(explicit=getattr(args, "master_config", None), state_root=state_root)


def _subscription_identity(item: dict[str, Any]) -> tuple[str, str, int, str, str, str, str]:
    from .dynamic_subscriptions import _normalize_api_base

    return (
        str(item.get("scope") or ""),
        str(item.get("repo") or "").casefold(),
        int(item.get("number") or 0),
        str(item.get("protocol") or ""),
        _normalize_api_base(item.get("api_base") or ""),
        str(item.get("perspective") or ""),
        str(item.get("subscriber_id") or ""),
    )


def _retire_matching_local(
    root: Path, watch_request: WatchRequest, retired_items: list[Any], fallback_sub_id: str,
) -> list[dict[str, Any]]:
    """Retire local mirror subscriptions matching master-retired entries by full identity."""
    target_keys = {
        _subscription_identity(item)
        for item in retired_items
        if isinstance(item, dict)
    }
    store = DynamicSubscriptionStore(state_root=root, persist=True)
    local_ids: list[str] = []
    for sub in store.list_subscriptions(include_retired=False):
        sid = str(sub.get("subscription_id") or "")
        if sid and (sid == fallback_sub_id or _subscription_identity(sub) in target_keys):
            local_ids.append(sid)
    retired_local: list[dict[str, Any]] = []
    for sid in local_ids:
        resp = watch_request("retire_subscription", {"subscription_id": sid}, boot_wait_s=0.0, boot=False)
        if isinstance(resp, dict) and not resp.get("error"):
            items = resp.get("retired")
            if isinstance(items, list):
                retired_local.extend(i for i in items if isinstance(i, dict))
        else:
            cancelled = store.cancel(sid)
            if cancelled is not None:
                retired_local.append(cancelled)
    return retired_local


def _cmd_subscribe(
    args: argparse.Namespace, watch_request: WatchRequest, resolve_root: StateRootResolver,
) -> int:
    from .master_federation import MasterUnavailableError

    try:
        root = resolve_root()
        resolved = resolve_repo_config(
            args.repo,
            project=getattr(args, "project", None),
            perspective=args.perspective,
            protocol=args.protocol,
            api_base=args.api_base,
        )
        filter_intent: dict[str, Any] | None = None
        if args.filter_json is not None:
            parsed = json.loads(args.filter_json)
            if not isinstance(parsed, dict):
                raise ValueError("--filter must be a JSON object")
            filter_intent = parsed
        raw_scope = args.scope or ("pr" if args.number is not None else "repo")
        scope = _validate_scope(raw_scope)
        client = _resolve_master_client(args, root)
        if client is not None:
            if not resolved.binding_concrete and args.protocol is None and args.api_base is None:
                from .standalone_subscriptions import refine_config_from_master

                resolved, client = refine_config_from_master(args, resolved.repo, resolved, state_root=root)
            elif hasattr(client, "for_repo"):
                client = client.for_repo(resolved.repo)
        payload: dict[str, Any] = {
            "scope": scope,
            "repo": resolved.repo,
            "number": args.number,
            "protocol": resolved.protocol,
            "perspective": resolved.perspective,
            "api_base": resolved.api_base,
            "subscriber_id": args.subscriber_id,
            "filter_intent": filter_intent,
            "ttl_seconds": args.ttl,
            "idle_ttl_seconds": args.idle_ttl,
            "max_staleness_seconds": args.max_staleness,
        }
        federation_note = ""
        if client is not None:
            if client.supports_dynamic_subscriptions():
                master_res = client.ensure_subscription(payload)
                master_sub = master_res.get("subscription") if isinstance(master_res, dict) else None
                master_sub_id = (
                    str(master_sub["subscription_id"])
                    if isinstance(master_sub, dict) and isinstance(master_sub.get("subscription_id"), str)
                    else None
                )
                from .standalone_subscriptions import daemon_recorded_master_id

                local_payload = {**payload, **({"subscription_id": master_sub_id} if master_sub_id else {})}
                daemon_res = watch_request("ensure_subscription", local_payload, boot_wait_s=0.0, boot=False)
                if not daemon_recorded_master_id(daemon_res, master_sub_id):
                    store = DynamicSubscriptionStore(state_root=root, persist=True)
                    store.ensure(
                        scope=scope,
                        repo=resolved.repo,
                        protocol=resolved.protocol,
                        perspective=resolved.perspective,
                        number=args.number,
                        api_base=resolved.api_base,
                        subscriber_id=args.subscriber_id,
                        filter_intent=filter_intent,
                        idle_ttl_seconds=args.idle_ttl,
                        max_staleness_seconds=args.max_staleness,
                        ttl_seconds=args.ttl,
                        subscription_id=master_sub_id,
                    )
                return _emit(
                    {"ok": True, "source": "master", "federated": True, **master_res},
                    json_mode=bool(args.json),
                )
            federation_note = "upstream master does not advertise dynamic_subscriptions"
        if args.local_only:
            store = DynamicSubscriptionStore(state_root=root, persist=True)
            result: dict[str, Any] = {
                "ok": True,
                **store.ensure(
                    scope=scope,
                    repo=resolved.repo,
                    protocol=resolved.protocol,
                    perspective=resolved.perspective,
                    number=args.number,
                    api_base=resolved.api_base,
                    subscriber_id=args.subscriber_id,
                    filter_intent=filter_intent,
                    idle_ttl_seconds=args.idle_ttl,
                    max_staleness_seconds=args.max_staleness,
                    ttl_seconds=args.ttl,
                ),
            }
        else:
            result = watch_request("ensure_subscription", payload)
        if federation_note:
            result = {**result, "federated": False, "federation_note": federation_note}
    except (MasterUnavailableError, ValueError, RuntimeError, OSError) as exc:
        result = {"ok": False, "error": str(exc)}
    return _emit(result, json_mode=bool(args.json))


def _list_all_master_subscriptions(
    client: Any, base_payload: dict[str, Any],
) -> dict[str, Any]:
    """Follow ``has_more`` / ``next_offset`` across all pages from a federated master."""
    all_subs: list[Any] = []
    seen_pr: set[tuple[str, int, str, str]] = set()
    active_pr: list[dict[str, Any]] = []
    grouped_repo: dict[tuple[str, str, str], dict[str, Any]] = {}
    offset = 0
    for _ in range(64):
        page = client.list_subscriptions({**base_payload, "offset": offset})
        subs = page.get("subscriptions") or []
        all_subs.extend(subs)
        for item in page.get("active_pr_targets") or []:
            if not isinstance(item, dict):
                continue
            key = (
                str(item.get("repo") or "").casefold(),
                int(item.get("number") or 0),
                str(item.get("protocol") or ""),
                str(item.get("api_base") or ""),
            )
            if key not in seen_pr:
                seen_pr.add(key)
                active_pr.append(item)
        for item in page.get("active_repo_targets") or []:
            if not isinstance(item, dict):
                continue
            r_key = (
                str(item.get("repo") or "").casefold(),
                str(item.get("protocol") or ""),
                str(item.get("api_base") or ""),
            )
            existing = grouped_repo.get(r_key)
            if existing is None:
                grouped_repo[r_key] = {
                    "repo": item.get("repo"),
                    "protocol": item.get("protocol"),
                    "api_base": item.get("api_base"),
                    "perspectives": list(item.get("perspectives") or []),
                    "filter_revisions": list(item.get("filter_revisions") or []),
                    "subscription_ids": list(item.get("subscription_ids") or []),
                }
            else:
                for field in ("perspectives", "filter_revisions", "subscription_ids"):
                    for val in item.get(field) or []:
                        if val not in existing[field]:
                            existing[field].append(val)
        if not page.get("has_more"):
            break
        nxt = page.get("next_offset")
        if type(nxt) is not int or nxt <= offset:
            break
        offset = nxt
    return {
        "subscriptions": all_subs,
        "active_pr_targets": active_pr,
        "active_repo_targets": list(grouped_repo.values()),
        "total": len(all_subs),
    }


def _cmd_list(
    args: argparse.Namespace, watch_request: WatchRequest, resolve_root: StateRootResolver,
) -> int:
    from .master_federation import MasterUnavailableError

    payload: dict[str, Any] = {
        "scope": args.scope,
        "perspective": args.perspective,
        "repo": args.repo,
        "include_retired": bool(args.include_retired),
    }
    root = resolve_root()
    federation_note = ""
    try:
        client = _resolve_master_client(args, root)
        if client is not None and args.repo and hasattr(client, "for_repo"):
            client = client.for_repo(args.repo)
        if client is not None:
            if client.supports_dynamic_subscriptions():
                master_res = _list_all_master_subscriptions(client, payload)
                return _emit(
                    {"ok": True, "source": "master", "federated": True, **master_res},
                    json_mode=bool(args.json),
                )
            federation_note = "upstream master does not advertise dynamic_subscriptions"
    except (MasterUnavailableError, ValueError, OSError) as exc:
        return _emit({"ok": False, "error": str(exc)}, json_mode=bool(args.json))
    if args.local_only:
        store = DynamicSubscriptionStore(state_root=root, persist=True)
        result: dict[str, Any] = {
            "ok": True,
            "subscriptions": store.list_subscriptions(
                scope=args.scope,
                perspective=args.perspective,
                repo=args.repo,
                include_retired=bool(args.include_retired),
            ),
            "active_pr_targets": [
                {"repo": r, "number": n, "protocol": p, "api_base": a}
                for r, n, p, a in store.active_pr_targets()
            ],
            "active_repo_targets": store.active_repo_targets(),
        }
    else:
        result = watch_request("list_subscriptions", payload, boot_wait_s=0.0, boot=False)
        if result.get("error"):
            store = DynamicSubscriptionStore(state_root=root, persist=True)
            result = {
                "ok": True,
                "source": "disk",
                "subscriptions": store.list_subscriptions(
                    scope=args.scope,
                    perspective=args.perspective,
                    repo=args.repo,
                    include_retired=bool(args.include_retired),
                ),
                "active_pr_targets": [
                    {"repo": r, "number": n, "protocol": p, "api_base": a}
                    for r, n, p, a in store.active_pr_targets()
                ],
                "active_repo_targets": store.active_repo_targets(),
            }
    if federation_note:
        result = {**result, "federated": False, "federation_note": federation_note}
    return _emit(result, json_mode=bool(args.json))


def _cmd_cancel(
    args: argparse.Namespace, watch_request: WatchRequest, resolve_root: StateRootResolver,
) -> int:
    from .master_federation import MasterUnavailableError

    root = resolve_root()
    federation_note = ""
    try:
        client = _resolve_master_client(args, root)
        if client is not None:
            store = DynamicSubscriptionStore(state_root=root, persist=True)
            local_active = next(
                (
                    s for s in store.list_subscriptions(include_retired=False)
                    if s.get("subscription_id") == args.subscription_id
                    or s.get("master_subscription_id") == args.subscription_id
                ),
                None,
            )
            local_match = local_active
            if local_match is None:
                local_match = next(
                    (
                        s for s in store.list_subscriptions(include_retired=True)
                        if s.get("subscription_id") == args.subscription_id
                        or s.get("master_subscription_id") == args.subscription_id
                    ),
                    None,
                )
            local_repo = (
                str(local_match.get("repo") or "").strip()
                if isinstance(local_match, dict)
                else ""
            )
            if local_repo and hasattr(client, "for_repo"):
                client = client.for_repo(local_repo)
            if client.supports_dynamic_subscriptions():
                local_id = (
                    str(local_match["subscription_id"])
                    if isinstance(local_match, dict) and local_match.get("subscription_id")
                    else args.subscription_id
                )
                recorded_master_id = (
                    str(local_match.get("master_subscription_id") or "")
                    if isinstance(local_match, dict)
                    else ""
                )
                # Translate strictly via the recorded local<->master incarnation link, NEVER by
                # selector equality, so retrying cancellation of an old incarnation A can never
                # retire a newer replacement incarnation B with the same selectors.
                upstream_id = recorded_master_id or args.subscription_id
                master_res = client.retire_subscription({"subscription_id": upstream_id})
                retired = master_res.get("retired") or []
                local_retired: list[dict[str, Any]] = []
                if retired:
                    local_retired = _retire_matching_local(root, watch_request, [], local_id)
                elif local_active is not None and recorded_master_id == upstream_id:
                    # Lost-response retry: upstream incarnation `upstream_id` is already absent
                    # from active master subscriptions (retired or pruned), while its exact local
                    # mirror is still lingering -> clean up only that exact local incarnation.
                    still_active = client.list_subscriptions({
                        "subscription_id": upstream_id,
                        "include_retired": False,
                        "include_targets": False,
                        "limit": 1,
                    })
                    if not (still_active.get("subscriptions") or []):
                        local_retired = _retire_matching_local(root, watch_request, [], local_id)
                return _emit(
                    {
                        "ok": bool(retired or local_retired),
                        "source": "master",
                        "federated": True,
                        "retired": retired,
                        **({"local_recovered": local_retired} if local_retired and not retired else {}),
                    },
                    json_mode=bool(args.json),
                )
            federation_note = "upstream master does not advertise dynamic_subscriptions"
    except (MasterUnavailableError, ValueError, OSError) as exc:
        return _emit({"ok": False, "error": str(exc)}, json_mode=bool(args.json))
    if args.local_only:
        store = DynamicSubscriptionStore(state_root=root, persist=True)
        cancelled = store.cancel(args.subscription_id)
        result: dict[str, Any] = {
            "ok": cancelled is not None,
            "retired": [cancelled] if cancelled is not None else [],
        }
    else:
        result = watch_request(
            "retire_subscription",
            {"subscription_id": args.subscription_id},
            boot_wait_s=0.0,
            boot=False,
        )
        if result.get("error"):
            store = DynamicSubscriptionStore(state_root=root, persist=True)
            cancelled = store.cancel(args.subscription_id)
            result = {
                "ok": cancelled is not None,
                "retired": [cancelled] if cancelled is not None else [],
            }
    if federation_note:
        result = {**result, "federated": False, "federation_note": federation_note}
    return _emit(result, json_mode=bool(args.json))


def _cmd_abandon(
    args: argparse.Namespace, watch_request: WatchRequest, resolve_root: StateRootResolver,
) -> int:
    from .master_federation import MasterUnavailableError

    payload: dict[str, Any] = {
        "repo": args.repo,
        "number": args.number,
        "perspective": args.perspective,
        "protocol": args.protocol,
        "api_base": args.api_base,
    }
    root = resolve_root()
    federation_note = ""
    try:
        client = _resolve_master_client(args, root)
        if client is not None and args.repo and hasattr(client, "for_repo"):
            client = client.for_repo(args.repo)
        if client is not None:
            if client.supports_dynamic_subscriptions():
                master_res = client.retire_subscription(payload)
                retired = master_res.get("retired") or []
                daemon_res = watch_request("retire_subscription", payload, boot_wait_s=0.0, boot=False)
                if not isinstance(daemon_res, dict) or daemon_res.get("error"):
                    store = DynamicSubscriptionStore(state_root=root, persist=True)
                    store.abandon_pr(
                        args.repo, args.number,
                        protocol=args.protocol, api_base=args.api_base, perspective=args.perspective,
                    )
                return _emit(
                    {
                        "ok": bool(retired),
                        "source": "master",
                        "federated": True,
                        "retired": retired,
                    },
                    json_mode=bool(args.json),
                )
            federation_note = "upstream master does not advertise dynamic_subscriptions"
    except (MasterUnavailableError, ValueError, OSError) as exc:
        return _emit({"ok": False, "error": str(exc)}, json_mode=bool(args.json))
    if args.local_only:
        store = DynamicSubscriptionStore(state_root=root, persist=True)
        retired = store.abandon_pr(
            args.repo, args.number,
            protocol=args.protocol, api_base=args.api_base, perspective=args.perspective,
        )
        result: dict[str, Any] = {"ok": bool(retired), "retired": retired}
    else:
        result = watch_request("retire_subscription", payload, boot_wait_s=0.0, boot=False)
        if result.get("error"):
            store = DynamicSubscriptionStore(state_root=root, persist=True)
            retired = store.abandon_pr(
                args.repo, args.number,
                protocol=args.protocol, api_base=args.api_base, perspective=args.perspective,
            )
            result = {"ok": bool(retired), "retired": retired}
    if federation_note:
        result = {**result, "federated": False, "federation_note": federation_note}
    return _emit(result, json_mode=bool(args.json))


def _cmd_resolve_config(
    args: argparse.Namespace, resolve_root: StateRootResolver | None = None,
) -> int:
    from .master_federation import MasterUnavailableError
    from .standalone_subscriptions import refine_config_from_master

    try:
        resolved = resolve_repo_config(
            args.repo,
            project=getattr(args, "project", None),
            perspective=args.perspective,
            protocol=args.protocol,
            api_base=args.api_base,
            verb=args.verb,
        )
        if not bool(getattr(args, "local_only", False)):
            root = resolve_root() if resolve_root is not None else state_dir()
            resolved, _ = refine_config_from_master(args, resolved.repo, resolved, state_root=root)
        payload: dict[str, Any] = {"ok": True, **resolved.subscription_descriptor()}
    except (ValueError, OSError, MasterUnavailableError) as exc:
        payload = {"ok": False, "error": str(exc)}
    return _emit(payload, json_mode=bool(args.json))
