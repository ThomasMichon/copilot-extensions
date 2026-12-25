"""Control-plane and poller bridge connecting DynamicSubscriptionStore to WatchDaemon."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from .dynamic_subscriptions import (
    DEFAULT_PR_MAX_STALENESS_SECONDS,
    DEFAULT_REPO_TTL_SECONDS,
    DEFAULT_TEMP_IDLE_TTL_SECONDS,
    DynamicSubscriptionStore,
    Scope,
    _normalize_api_base,
)
from .repo_config import normalize_perspective, normalize_protocol
from .watch_contract import PRSnapshot
from .watch_registry import WatchKey

BoundFetch = Callable[[str, int, str, str], PRSnapshot]

DYNAMIC_KINDS = frozenset({
    "ensure_subscription",
    "retire_subscription",
    "list_subscriptions",
    "cached_snapshot",
    "pr_cache_get",
    "pr_cache_put",
    "pr_cache_invalidate",
})
DYNAMIC_MUTATION_KINDS = frozenset({
    "ensure_subscription",
    "retire_subscription",
    "cached_snapshot",
    "pr_cache_put",
    "pr_cache_invalidate",
})


def has_dynamic_pr_demand(store: DynamicSubscriptionStore, key: WatchKey) -> bool:
    """Read-only check whether any active dynamic subscription matches ``key``'s exact binding."""
    if key.worktrees_command or not key.protocol:
        return False
    repo_cf = key.repo.casefold()
    norm_api = _normalize_api_base(key.api_base)
    return any(
        r.casefold() == repo_cf
        and n == key.number
        and proto == key.protocol
        and api == norm_api
        for r, n, proto, api in store.active_pr_targets()
    )


def _supports_polling_binding(
    repo: str,
    protocol: str,
    api_base: str,
    *,
    bound_fetch: BoundFetch | None,
) -> bool:
    norm_api = _normalize_api_base(api_base)
    if bound_fetch is not None:
        checker = getattr(bound_fetch, "supports_binding", None)
        if callable(checker):
            return bool(checker(repo, protocol, norm_api))
        return True
    # Without an explicit bound_fetch (or federated master wrapper), the default
    # WatchDaemon fetcher only speaks public GitHub.
    return protocol == "github" and not norm_api


def verify_snapshot_provider(snap: PRSnapshot, expected_protocol: str) -> PRSnapshot:
    """Reject snapshots whose reported provider conflicts with the subscription's protocol."""
    if snap.provider:
        observed = normalize_protocol(snap.provider)
        if observed != expected_protocol:
            raise ValueError(
                f"provider mismatch for subscription: expected {expected_protocol!r}, got {snap.provider!r}"
            )
    return snap


def poll_dynamic_key(
    key: WatchKey,
    *,
    fetch: Callable[[str, int], PRSnapshot],
    bound_fetch: BoundFetch | None,
) -> PRSnapshot:
    """Fetch and provider-validate one snapshot for a dynamic WatchKey."""
    if bound_fetch is not None:
        return verify_snapshot_provider(
            bound_fetch(key.repo, key.number, key.protocol, key.api_base),
            key.protocol,
        )
    if key.protocol != "github" or key.api_base:
        raise ValueError("unsupported provider binding for standalone polling")
    return verify_snapshot_provider(fetch(key.repo, key.number), key.protocol)


def _fetch_for_binding(
    repo: str,
    number: int,
    protocol: str,
    api_base: str,
    *,
    fetch: Callable[[str, int], PRSnapshot],
    bound_fetch: BoundFetch | None,
) -> PRSnapshot:
    if bound_fetch is not None:
        return verify_snapshot_provider(bound_fetch(repo, number, protocol, api_base), protocol)
    if protocol == "github" and not _normalize_api_base(api_base):
        return verify_snapshot_provider(fetch(repo, number), protocol)
    raise ValueError(
        f"unsupported provider binding for standalone polling: protocol={protocol!r}, api_base={api_base!r}"
    )


def handle_dynamic_request(
    kind: str,
    payload: dict[str, Any],
    *,
    store: DynamicSubscriptionStore,
    ensure_poller: Callable[[WatchKey], None],
    fetch: Callable[[str, int], PRSnapshot],
    bound_fetch: BoundFetch | None = None,
) -> dict[str, Any]:
    """Execute one dynamic-subscription control-plane request on ``WatchDaemon``."""
    try:
        if kind in {"pr_cache_get", "pr_cache_put", "pr_cache_invalidate"}:
            if not getattr(store, "_persist", False):
                return {"ok": False, "error": "pr cache disabled on non-persistent daemon"}
            from .pr_state_cache import handle_daemon_cache_request

            return handle_daemon_cache_request(
                kind, payload, state_root=getattr(store, "_state_root", None),
            )
        if kind == "ensure_subscription":
            scope_raw = payload.get("scope", "pr" if payload.get("number") else "repo")
            if scope_raw not in {"temp", "pr", "repo"}:
                raise ValueError(f"invalid scope: {scope_raw!r}")
            scope: Scope = scope_raw
            repo = payload.get("repo")
            if not isinstance(repo, str) or not repo.strip():
                raise ValueError("repo is required")
            protocol = normalize_protocol(payload.get("protocol", "github"))
            if protocol is None:
                raise ValueError(f"invalid protocol: {payload.get('protocol')!r}")
            perspective = normalize_perspective(payload.get("perspective", "author"))
            if perspective is None:
                raise ValueError(f"invalid perspective: {payload.get('perspective')!r}")
            number = payload.get("number")
            if number is not None and (type(number) is not int or number <= 0):
                raise ValueError("number must be a positive integer")
            api_base = payload.get("api_base", "")
            if not isinstance(api_base, str):
                raise ValueError("api_base must be a string")
            norm_api = _normalize_api_base(api_base)
            if number is not None and not _supports_polling_binding(
                repo.strip(), protocol, norm_api, bound_fetch=bound_fetch,
            ):
                raise ValueError(
                    f"unsupported provider binding for polling: protocol={protocol!r}, api_base={norm_api!r}"
                )
            subscriber_id = payload.get("subscriber_id", "")
            if not isinstance(subscriber_id, str):
                raise ValueError("subscriber_id must be a string")
            raw_sub_id = payload.get("subscription_id")
            if raw_sub_id is not None and not isinstance(raw_sub_id, str):
                raise ValueError("subscription_id must be a string")
            result = store.ensure(
                scope=scope,
                repo=repo.strip(),
                protocol=protocol,
                perspective=perspective,
                number=number,
                api_base=norm_api,
                subscriber_id=subscriber_id,
                filter_intent=payload.get("filter_intent"),
                idle_ttl_seconds=payload.get("idle_ttl_seconds", DEFAULT_TEMP_IDLE_TTL_SECONDS),
                max_staleness_seconds=payload.get(
                    "max_staleness_seconds", DEFAULT_PR_MAX_STALENESS_SECONDS,
                ),
                ttl_seconds=payload.get("ttl_seconds", DEFAULT_REPO_TTL_SECONDS),
                subscription_id=raw_sub_id,
            )
            sub = result["subscription"]
            if sub["number"] is not None:
                ensure_poller(WatchKey(
                    repo=sub["repo"], number=sub["number"],
                    protocol=sub["protocol"], api_base=sub["api_base"],
                ))
            return {"ok": True, **result}

        if kind == "retire_subscription":
            sub_id = payload.get("subscription_id")
            if isinstance(sub_id, str) and sub_id.strip():
                cancelled = store.cancel(sub_id.strip())
                return {
                    "ok": cancelled is not None,
                    "retired": [cancelled] if cancelled is not None else [],
                }
            repo = payload.get("repo")
            number = payload.get("number")
            if not isinstance(repo, str) or not repo.strip() or type(number) is not int or number <= 0:
                raise ValueError("retire_subscription requires subscription_id or (repo, positive number)")
            persp_raw = payload.get("perspective")
            persp = normalize_perspective(persp_raw) if persp_raw is not None else None
            if persp_raw is not None and persp is None:
                raise ValueError(f"invalid perspective: {persp_raw!r}")
            proto_raw = payload.get("protocol")
            proto = normalize_protocol(proto_raw) if proto_raw is not None else None
            if proto_raw is not None and proto is None:
                raise ValueError(f"invalid protocol: {proto_raw!r}")
            api_raw = payload.get("api_base")
            if api_raw is not None and not isinstance(api_raw, str):
                raise ValueError("api_base must be a string")
            retired = store.abandon_pr(
                repo.strip(), number,
                protocol=proto, api_base=api_raw, perspective=persp,
            )
            return {"ok": bool(retired), "retired": retired}

        if kind == "list_subscriptions":
            scope_filter = payload.get("scope")
            validated_scope: Scope | None = None
            if scope_filter is not None:
                if scope_filter not in {"temp", "pr", "repo"}:
                    raise ValueError(f"invalid scope filter: {scope_filter!r}")
                validated_scope = scope_filter
            persp_raw = payload.get("perspective")
            validated_persp = normalize_perspective(persp_raw) if persp_raw is not None else None
            if persp_raw is not None and validated_persp is None:
                raise ValueError(f"invalid perspective filter: {persp_raw!r}")
            proto_raw = payload.get("protocol")
            validated_proto = normalize_protocol(proto_raw) if proto_raw is not None else None
            if proto_raw is not None and validated_proto is None:
                raise ValueError(f"invalid protocol filter: {proto_raw!r}")
            api_filter = payload.get("api_base")
            if api_filter is not None and not isinstance(api_filter, str):
                raise ValueError("api_base filter must be a string")
            repo_filter = payload.get("repo")
            if repo_filter is not None and not isinstance(repo_filter, str):
                raise ValueError("repo filter must be a string")
            include_retired = bool(payload.get("include_retired", False))
            subs = store.list_subscriptions(
                scope=validated_scope,
                perspective=validated_persp,
                repo=repo_filter,
                protocol=validated_proto,
                api_base=api_filter,
                include_retired=include_retired,
            )
            return {
                "ok": True,
                "subscriptions": subs,
                "active_pr_targets": [
                    {"repo": r, "number": n, "protocol": p, "api_base": a}
                    for r, n, p, a in store.active_pr_targets()
                ],
                "active_repo_targets": store.active_repo_targets(),
            }

        if kind == "cached_snapshot":
            repo = payload.get("repo")
            number = payload.get("number")
            if not isinstance(repo, str) or not repo.strip() or type(number) is not int or number <= 0:
                raise ValueError("cached_snapshot requires repo and positive number")
            proto_raw = payload.get("protocol")
            proto = normalize_protocol(proto_raw) if proto_raw is not None else "github"
            if proto is None:
                raise ValueError(f"invalid protocol: {proto_raw!r}")
            api_raw = payload.get("api_base", "")
            if not isinstance(api_raw, str):
                raise ValueError("api_base must be a string")
            exact_api = _normalize_api_base(api_raw)
            cached = store.cached_snapshot(repo.strip(), number, protocol=proto, api_base=exact_api)
            if cached is not None:
                if payload.get("ensure_temp", False) or cached.get("scope") == "temp":
                    store.touch_temp(repo.strip(), number, protocol=proto, api_base=exact_api)
                return {"ok": True, "hit": True, **cached}
            if not payload.get("ensure_temp", False):
                return {"ok": True, "hit": False, "snapshot": None}
            if not _supports_polling_binding(
                repo.strip(), proto, exact_api, bound_fetch=bound_fetch,
            ):
                raise ValueError(
                    f"unsupported provider binding for polling: protocol={proto!r}, api_base={exact_api!r}"
                )
            perspective = normalize_perspective(payload.get("perspective", "author"))
            if perspective is None:
                raise ValueError(f"invalid perspective: {payload.get('perspective')!r}")
            enrolled = store.ensure(
                scope="temp",
                repo=repo.strip(),
                protocol=proto,
                perspective=perspective,
                number=number,
                api_base=exact_api,
                idle_ttl_seconds=payload.get("idle_ttl_seconds", DEFAULT_TEMP_IDLE_TTL_SECONDS),
            )
            key = WatchKey(
                repo=repo.strip(), number=number, protocol=proto, api_base=exact_api,
            )
            if payload.get("fetch_on_miss", True):
                try:
                    snap = _fetch_for_binding(
                        repo.strip(), number, proto, exact_api,
                        fetch=fetch, bound_fetch=bound_fetch,
                    )
                except Exception as exc:
                    # Keep the enrolled temp subscription alive and schedule background retries.
                    ensure_poller(key)
                    return {
                        "ok": False,
                        "hit": False,
                        "enrolled": True,
                        "subscription": enrolled["subscription"],
                        "error": str(exc),
                    }
                retired = store.observe_snapshot(
                    repo.strip(), number, snap, protocol=proto, api_base=exact_api,
                )
                fresh = store.cached_snapshot(
                    repo.strip(), number, protocol=proto, api_base=exact_api,
                )
                if not retired:
                    ensure_poller(key)
                if fresh is not None:
                    return {"ok": True, "hit": False, "enrolled": True, **fresh}
                return {
                    "ok": True,
                    "hit": False,
                    "enrolled": True,
                    "retired": retired,
                    "snapshot": {
                        "pr_state": snap.pr_state,
                        "merged": snap.merged,
                        "head_sha": snap.head_sha,
                        "mergeable": snap.mergeable,
                        "review_decision": snap.review_decision,
                        "checks_state": snap.checks_state,
                        "updated_at": snap.updated_at,
                        "provider": snap.provider,
                    },
                }
            ensure_poller(key)
            return {
                "ok": True,
                "hit": False,
                "enrolled": True,
                "subscription": enrolled["subscription"],
                "snapshot": None,
            }
    except (ValueError, RuntimeError, OSError, PermissionError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": False, "error": f"unknown dynamic subscription kind {kind!r}"}
