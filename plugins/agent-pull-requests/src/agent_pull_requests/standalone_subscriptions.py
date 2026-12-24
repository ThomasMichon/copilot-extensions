"""Automatic dynamic subscription enrollment, cache reads, and retirement for standalone verbs.

Routes through the running ``WatchDaemon`` when reachable so live background
pollers start/stop immediately, and persists directly to ``DynamicSubscriptionStore``
on disk when no daemon is currently running (never spawning orphaned daemons on
one-off invocations and never falling back to ``agent-worktrees``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
import time
from typing import Any
import weakref

from .dynamic_subscriptions import (
    DEFAULT_PR_MAX_STALENESS_SECONDS,
    DEFAULT_TEMP_IDLE_TTL_SECONDS,
    DynamicSubscriptionStore,
    Scope,
    _normalize_api_base,
)
from .repo_config import Perspective, ResolvedRepoConfig
from .watch_contract import PRSnapshot
from .watch_storage import state_dir

WatchRequest = Callable[..., dict[str, Any]]


def resolve_state_root(invocation: Any = None, explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    from .master_cli import installation_state_root

    return installation_state_root(invocation) or state_dir()


def daemon_recorded_master_id(resp: Any, master_sub_id: str | None) -> bool:
    """Return True iff daemon response succeeded and recorded ``master_sub_id`` when provided."""
    if not isinstance(resp, dict) or resp.get("error"):
        return False
    if master_sub_id is None:
        return True
    sub = resp.get("subscription")
    if not isinstance(sub, dict):
        return False
    return (
        sub.get("subscription_id") == master_sub_id
        or sub.get("master_subscription_id") == master_sub_id
    )


def _try_daemon(
    watch_request: WatchRequest | None,
    kind: str,
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    if watch_request is None:
        return None
    try:
        resp = watch_request(kind, payload, boot_wait_s=0.0, boot=False)
    except Exception:
        return None
    if isinstance(resp, dict) and resp.get("ok") is True and not resp.get("error"):
        return resp
    return None


def _try_master_subscription(
    operation: str,
    payload: dict[str, Any],
    *,
    state_root: Path,
    master_config: str | Path | None = None,
    master_client: Any = None,
) -> tuple[bool, dict[str, Any] | None, str]:
    """Push dynamic subscription intent upstream when a federated master is configured.

    Returns ``(federated, master_result, error_detail)``. When no ``master.json`` is
    configured, returns ``(False, None, "")`` with zero network I/O so standalone
    behavior is completely unchanged.
    """
    from .master_cli import resolve_client
    from .master_federation import MasterUnavailableError

    if master_client is not None:
        client = master_client
    else:
        try:
            client = resolve_client(explicit=master_config, state_root=state_root)
        except (ValueError, OSError) as exc:
            return False, None, str(exc)
    if client is None:
        return False, None, ""
    outage = _active_master_outage(client)
    if outage is not None:
        return False, None, str(outage)
    scoped: Any = None
    try:
        repo_val = payload.get("repo")
        if isinstance(repo_val, str) and repo_val.strip() and hasattr(client, "for_repo"):
            scoped = client.for_repo(repo_val.strip())
        else:
            scoped = client
        scoped_outage = _active_master_outage(scoped)
        if scoped_outage is not None:
            return False, None, str(scoped_outage)
        if not scoped.supports_dynamic_subscriptions():
            return False, None, ""
        if operation == "ensure":
            return True, scoped.ensure_subscription(payload), ""
        if operation == "retire":
            return True, scoped.retire_subscription(payload), ""
        if operation == "observe":
            return True, scoped.observe_subscription(payload), ""
    except MasterUnavailableError as exc:
        if scoped is not None and exc.code in _MASTER_OUTAGE_BACKOFF_CODES:
            _record_master_outage(scoped, exc)
        return False, None, str(exc)
    except (ValueError, OSError) as exc:
        return False, None, str(exc)
    return False, None, ""


def _has_active_pr_subscription(
    store: DynamicSubscriptionStore,
    *,
    repo: str,
    number: int,
    config: ResolvedRepoConfig,
    perspective: Perspective | None = None,
) -> dict[str, Any] | None:
    norm_api = _normalize_api_base(config.api_base)
    subs = store.list_subscriptions(
        scope="pr",
        repo=repo,
        protocol=config.protocol,
        api_base=norm_api,
        perspective=perspective,
        include_retired=False,
    )
    for sub in subs:
        if sub.get("number") == number and sub.get("state") == "active":
            return sub
    return None


def ensure_subscription_for_verb(
    *,
    scope: Scope,
    repo: str,
    number: int | None,
    config: ResolvedRepoConfig,
    perspective: Perspective | None = None,
    subscriber_id: str = "",
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    master_config: str | Path | None = None,
    master_client: Any = None,
) -> dict[str, Any]:
    """Ensure a dynamic subscription is recorded via WatchDaemon (if up) or local store."""
    eff_perspective: Perspective = perspective or config.perspective
    norm_api = _normalize_api_base(config.api_base)
    root = resolve_state_root(explicit=state_root)
    payload: dict[str, Any] = {
        "scope": scope,
        "repo": repo,
        "number": number,
        "protocol": config.protocol,
        "perspective": eff_perspective,
        "api_base": norm_api,
        "subscriber_id": subscriber_id,
        "idle_ttl_seconds": DEFAULT_TEMP_IDLE_TTL_SECONDS,
        "max_staleness_seconds": DEFAULT_PR_MAX_STALENESS_SECONDS,
    }
    federated, master_res, fed_err = _try_master_subscription(
        "ensure", payload, state_root=root, master_config=master_config, master_client=master_client,
    )
    master_sub = master_res.get("subscription") if (federated and isinstance(master_res, dict)) else None
    master_sub_id = (
        str(master_sub["subscription_id"])
        if isinstance(master_sub, dict) and isinstance(master_sub.get("subscription_id"), str) and master_sub["subscription_id"]
        else None
    )
    local_payload = {**payload, **({"subscription_id": master_sub_id} if master_sub_id else {})}
    daemon_resp = _try_daemon(watch_request, "ensure_subscription", local_payload)
    if daemon_resp is not None and daemon_recorded_master_id(daemon_resp, master_sub_id):
        local_resp = dict(daemon_resp)
    else:
        store = DynamicSubscriptionStore(state_root=root, persist=True)
        result = store.ensure(
            scope=scope,
            repo=repo,
            protocol=config.protocol,
            perspective=eff_perspective,
            number=number,
            api_base=norm_api,
            subscriber_id=subscriber_id,
            idle_ttl_seconds=DEFAULT_TEMP_IDLE_TTL_SECONDS,
            max_staleness_seconds=DEFAULT_PR_MAX_STALENESS_SECONDS,
            subscription_id=master_sub_id,
        )
        local_resp = {"ok": True, **result}
    if federated and master_res is not None:
        local_resp["federated"] = True
        local_resp["master_subscription"] = master_sub
        if isinstance(master_sub, dict):
            # Expose the authoritative upstream subscription descriptor/ID to callers
            # (create/ready/nudge) so subsequent federated cancellations use the master ID.
            local_resp["subscription"] = dict(master_sub)
    elif fed_err:
        local_resp["federated"] = False
        local_resp["federation_error"] = fed_err
    return local_resp


def notify_master_refresh_hint(
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    master_config: str | Path | None = None,
    master_client: Any = None,
    timeout_seconds: float = 3.0,
) -> bool:
    """Best-effort post-write refresh-hint to a covering federated master.

    Never raises or obscures an already-confirmed PR write. Returns True iff the
    configured master covers the exact ``(repo, protocol, api_base)`` binding,
    advertises ``agent-pull-requests.refresh-hint/v1``, and accepted the hint.
    """
    if type(number) is not int or number < 1:
        return False
    from .master_cli import _master_binding_matches, resolve_client
    from .master_federation import MasterUnavailableError
    from .pr_state_cache_ops import invalidate_pr_state_cache

    root = resolve_state_root(explicit=state_root)
    invalidate_pr_state_cache(
        repo, number, config=config, watch_request=watch_request, state_root=root,
    )
    if master_client is not None:
        client = master_client
    else:
        try:
            client = resolve_client(explicit=master_config, state_root=root)
        except (ValueError, OSError):
            return False
    if client is None:
        return False
    if _active_master_outage(client) is not None:
        return False
    scoped: Any = None
    try:
        norm_api = _normalize_api_base(config.api_base)
        scoped = client.for_repo(repo) if hasattr(client, "for_repo") else client
        if _active_master_outage(scoped) is not None:
            return False
        mono = getattr(scoped, "_monotonic", None)
        now_mono = float(mono()) if callable(mono) else time.monotonic()
        deadline = now_mono + max(0.5, float(timeout_seconds))
        if not _master_binding_matches(
            scoped, repo, config.protocol, norm_api, deadline_override=deadline,
        ):
            return False
        target = scoped.resolve_target(repo, deadline_override=deadline)
        if target is None:
            return False
        binding = scoped._binding(target, deadline_override=deadline)
        if not getattr(binding, "refresh_hint_supported", False):
            return False
        scoped.refresh_hint(target, number, deadline_override=deadline)
        return True
    except MasterUnavailableError as exc:
        if scoped is not None and exc.code in _MASTER_OUTAGE_BACKOFF_CODES:
            _record_master_outage(scoped, exc)
        return False
    except (ValueError, OSError):
        return False


def enroll_for_read(
    repo: str,
    number: int | None,
    *,
    config: ResolvedRepoConfig,
    perspective: Perspective | None = None,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    master_config: str | Path | None = None,
    master_client: Any = None,
) -> dict[str, Any]:
    """Enroll subscription intent for a read/one-off command.

    - Reviewer-perspective single-PR reads enroll a lifetime ``scope="pr"``
      (``perspective="reviewer"``) subscription until merge/close/abandon.
    - Other one-off reads (repo-level or PR-level) enroll/refresh a ``scope="temp"``
      subscription (while preserving and syncing any already-active ``scope="pr"``
      lifetime subscription upstream).
    """
    eff_perspective: Perspective = perspective or config.perspective
    if number is not None and eff_perspective == "reviewer":
        return ensure_subscription_for_verb(
            scope="pr",
            repo=repo,
            number=number,
            config=config,
            perspective="reviewer",
            watch_request=watch_request,
            state_root=state_root,
            master_config=master_config,
            master_client=master_client,
        )
    if number is not None:
        root = resolve_state_root(explicit=state_root)
        store = DynamicSubscriptionStore(state_root=root, persist=True)
        existing_pr = _has_active_pr_subscription(store, repo=repo, number=number, config=config)
        if existing_pr is not None:
            sync_payload: dict[str, Any] = {
                "scope": "pr",
                "repo": str(existing_pr.get("repo") or repo),
                "number": number,
                "protocol": str(existing_pr.get("protocol") or config.protocol),
                "perspective": str(existing_pr.get("perspective") or eff_perspective),
                "api_base": str(existing_pr.get("api_base") or _normalize_api_base(config.api_base)),
                "subscriber_id": str(existing_pr.get("subscriber_id") or ""),
                "idle_ttl_seconds": int(existing_pr.get("idle_ttl_seconds") or DEFAULT_TEMP_IDLE_TTL_SECONDS),
                "max_staleness_seconds": int(existing_pr.get("max_staleness_seconds") or DEFAULT_PR_MAX_STALENESS_SECONDS),
            }
            out: dict[str, Any] = {"ok": True, "created": False, "subscription": existing_pr}
            federated, master_res, fed_err = _try_master_subscription(
                "ensure", sync_payload, state_root=root, master_config=master_config, master_client=master_client,
            )
            if federated and master_res is not None:
                master_sub = master_res.get("subscription")
                master_sub_id = (
                    str(master_sub["subscription_id"])
                    if isinstance(master_sub, dict) and isinstance(master_sub.get("subscription_id"), str) and master_sub["subscription_id"]
                    else None
                )
                if master_sub_id is not None:
                    store.ensure(
                        scope="pr",
                        repo=sync_payload["repo"],
                        protocol=sync_payload["protocol"],
                        perspective=sync_payload["perspective"],
                        number=number,
                        api_base=sync_payload["api_base"],
                        subscriber_id=sync_payload["subscriber_id"],
                        idle_ttl_seconds=sync_payload["idle_ttl_seconds"],
                        max_staleness_seconds=sync_payload["max_staleness_seconds"],
                        subscription_id=master_sub_id,
                    )
                out["federated"] = True
                out["master_subscription"] = master_sub
                if isinstance(master_sub, dict):
                    out["subscription"] = dict(master_sub)
            elif fed_err:
                out["federated"] = False
                out["federation_error"] = fed_err
            return out
    return ensure_subscription_for_verb(
        scope="temp",
        repo=repo,
        number=number,
        config=config,
        perspective=eff_perspective,
        watch_request=watch_request,
        state_root=state_root,
        master_config=master_config,
        master_client=master_client,
    )


def enroll_for_author_lifecycle(
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    subscriber_id: str = "",
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    master_config: str | Path | None = None,
    master_client: Any = None,
) -> dict[str, Any]:
    """Enroll a single-PR lifetime subscription for author-side operations (create/ready/nudge/auto-merge)."""
    return ensure_subscription_for_verb(
        scope="pr",
        repo=repo,
        number=number,
        config=config,
        perspective="author",
        subscriber_id=subscriber_id,
        watch_request=watch_request,
        state_root=state_root,
        master_config=master_config,
        master_client=master_client,
    )


def enroll_for_review_lifecycle(
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    subscriber_id: str = "",
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    master_config: str | Path | None = None,
    master_client: Any = None,
) -> dict[str, Any]:
    """Enroll a single-PR lifetime subscription for review-side tasks until merge/close/abandon."""
    return ensure_subscription_for_verb(
        scope="pr",
        repo=repo,
        number=number,
        config=config,
        perspective="reviewer",
        subscriber_id=subscriber_id,
        watch_request=watch_request,
        state_root=state_root,
        master_config=master_config,
        master_client=master_client,
    )


def observe_snapshot(
    repo: str,
    number: int,
    snapshot: PRSnapshot,
    *,
    config: ResolvedRepoConfig,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    master_config: str | Path | None = None,
    master_client: Any = None,
) -> list[dict[str, Any]]:
    """Record an observed snapshot and auto-retire subscriptions with accurate terminal state."""
    norm_api = _normalize_api_base(config.api_base)
    root = resolve_state_root(explicit=state_root)
    store = DynamicSubscriptionStore(state_root=root, persist=True)
    # Record snapshot FIRST while entries are active so terminal state ("merged"/"closed")
    # and last_snapshot are preserved rather than overwritten as "abandoned".
    retired = store.observe_snapshot(
        repo, number, snapshot, protocol=config.protocol, api_base=norm_api,
    )
    # Always forward authoritative PR observations upstream so open-PR activity refreshes
    # last_activity_at (preventing premature staleness) and terminal snapshots retire cleanly.
    observe_payload: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "protocol": config.protocol,
        "api_base": norm_api,
        "snapshot": {
            "pr_state": snapshot.pr_state,
            "merged": bool(snapshot.merged),
            "head_sha": snapshot.head_sha,
            "mergeable": snapshot.mergeable,
            "review_decision": snapshot.review_decision,
            "checks_state": snapshot.checks_state,
            "updated_at": snapshot.updated_at,
            "provider": snapshot.provider or config.protocol,
        },
    }
    _try_master_subscription(
        "observe", observe_payload, state_root=root, master_config=master_config, master_client=master_client,
    )
    if snapshot.merged or snapshot.pr_state == "closed":
        if watch_request is not None:
            _try_daemon(
                watch_request,
                "retire_subscription",
                {
                    "repo": repo,
                    "number": number,
                    "protocol": config.protocol,
                    "api_base": norm_api,
                },
            )
    return retired


def retire_for_pr(
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    perspective: Perspective | None = None,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
    master_config: str | Path | None = None,
    master_client: Any = None,
) -> list[dict[str, Any]]:
    """Retire active dynamic subscriptions for ``(repo, number)`` on abandon/close/merge."""
    norm_api = _normalize_api_base(config.api_base)
    root = resolve_state_root(explicit=state_root)
    payload: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "protocol": config.protocol,
        "api_base": norm_api,
    }
    if perspective is not None:
        payload["perspective"] = perspective
    _try_master_subscription(
        "retire", payload, state_root=root, master_config=master_config, master_client=master_client,
    )
    daemon_resp = _try_daemon(watch_request, "retire_subscription", payload)
    if daemon_resp is not None:
        retired = daemon_resp.get("retired")
        return [item for item in retired if isinstance(item, dict)] if isinstance(retired, list) else []
    store = DynamicSubscriptionStore(state_root=root, persist=True)
    return store.abandon_pr(
        repo, number, protocol=config.protocol, api_base=norm_api, perspective=perspective,
    )


def read_cached_snapshot(
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    perspective: Perspective | None = None,
    ensure_temp: bool = True,
    fetch_on_miss: bool = False,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> dict[str, Any] | None:
    """Read a cached snapshot from the running WatchDaemon or local subscription store."""
    norm_api = _normalize_api_base(config.api_base)
    eff_perspective: Perspective = perspective or config.perspective
    payload: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "protocol": config.protocol,
        "api_base": norm_api,
        "perspective": eff_perspective,
        "ensure_temp": ensure_temp,
        "fetch_on_miss": fetch_on_miss,
    }
    daemon_resp = _try_daemon(watch_request, "cached_snapshot", payload)
    if daemon_resp is not None and isinstance(daemon_resp.get("snapshot"), dict):
        return daemon_resp
    root = resolve_state_root(explicit=state_root)
    store = DynamicSubscriptionStore(state_root=root, persist=True)
    cached = store.cached_snapshot(repo, number, protocol=config.protocol, api_base=norm_api)
    if cached is not None and isinstance(cached.get("snapshot"), dict):
        if ensure_temp or cached.get("scope") == "temp":
            store.touch_temp(repo, number, protocol=config.protocol, api_base=norm_api)
        return {"ok": True, "hit": True, **cached}
    return None


MASTER_OUTAGE_BACKOFF_SECONDS = 30.0
_MASTER_OUTAGE_BACKOFF_CODES = frozenset({
    "master_unreachable",
    "master_timeout",
    "master_http_error",
    "master_credential_unavailable",
})
_CLIENT_OUTAGES: weakref.WeakKeyDictionary[Any, tuple[float, Any]] = weakref.WeakKeyDictionary()


def _client_now(client: Any) -> float:
    mono = getattr(client, "_monotonic", None)
    return float(mono()) if callable(mono) else time.monotonic()


def _record_master_outage(client: Any, exc: Any, *, backoff_seconds: float = MASTER_OUTAGE_BACKOFF_SECONDS) -> None:
    if client is None:
        return
    try:
        _CLIENT_OUTAGES[client] = (_client_now(client) + max(0.0, float(backoff_seconds)), exc)
    except TypeError:
        pass


def _active_master_outage(client: Any) -> Any | None:
    if client is None:
        return None
    try:
        entry = _CLIENT_OUTAGES.get(client)
    except TypeError:
        return None
    if entry is None:
        return None
    expires_at, exc = entry
    if _client_now(client) < expires_at:
        return exc
    try:
        _CLIENT_OUTAGES.pop(client, None)
    except TypeError:
        pass
    return None


MASTER_FALLBACK_ERROR_CODES = frozenset({
    "master_unreachable",
    "master_timeout",
    "master_http_error",
    "master_inventory_incomplete",
    "master_inventory_stale",
    "master_pr_not_found",
    "master_pr_stale",
    "master_pr_observation_error",
    "master_pr_facts_unavailable",
    "master_credential_unavailable",
    "master_target_unconfigured",
})


def master_fallback_code(exc: BaseException) -> str | None:
    """Return error code when a federated-master failure permits direct forge fallback.

    Security and integrity errors (identity mismatch, refused redirect, invalid or
    oversize response) remain fail-closed and return ``None``.
    """
    from .master_federation import MasterUnavailableError

    if isinstance(exc, MasterUnavailableError) and exc.code in MASTER_FALLBACK_ERROR_CODES:
        return exc.code
    return None


def refine_config_from_master(
    args: Any, repo: str, config: ResolvedRepoConfig, *, state_root: Path,
) -> tuple[ResolvedRepoConfig, Any]:
    """Adopt or verify an unbound/inferred target's provider/endpoint from a covering federated master."""
    from contextlib import suppress

    from .master_cli import resolve_client_for_args
    from .master_federation import MasterUnavailableError
    from .repo_config import normalize_protocol
    from .repository_contract import endpoint_matches

    try:
        client = resolve_client_for_args(args, state_root=state_root)
    except MasterUnavailableError as exc:
        if master_fallback_code(exc) is None or not config.binding_concrete:
            raise
        return config, None
    except (ValueError, OSError):
        if not config.binding_concrete:
            raise
        return config, None
    if client is None:
        return config, None
    def _handle_outage(exc: Any, *clients: Any) -> tuple[ResolvedRepoConfig, Any]:
        if master_fallback_code(exc) is None:
            raise exc
        if exc.code in _MASTER_OUTAGE_BACKOFF_CODES:
            for item in clients:
                _record_master_outage(item, exc)
        if not config.binding_concrete:
            raise MasterUnavailableError(
                exc.code,
                f"{exc}; target {repo!r} has no concrete local binding — "
                "pass explicit --protocol/--api-base or bind the repository locally",
                retryable=getattr(exc, "retryable", False),
                refresh_hint_sent=getattr(exc, "refresh_hint_sent", False),
            ) from exc
        return config, clients[-1]

    existing_outage = _active_master_outage(client)
    if existing_outage is not None:
        return _handle_outage(existing_outage, client)
    try:
        scoped = client.for_repo(repo) if hasattr(client, "for_repo") else client
    except MasterUnavailableError as exc:
        return _handle_outage(exc, client)
    except (ValueError, OSError):
        if not config.binding_concrete:
            raise
        return config, client
    explicit_proto = normalize_protocol(getattr(args, "protocol", None))
    explicit_api_raw = str(getattr(args, "api_base", None) or "").strip()
    try:
        explicit_api = _normalize_api_base(explicit_api_raw) if explicit_api_raw else ""
    except ValueError:
        explicit_api = ""

    # Already concretely bound from local config (not merely inferred): nothing to refine.
    if config.binding_concrete and config.source != "inferred":
        return config, scoped

    scoped_outage = _active_master_outage(scoped)
    if scoped_outage is not None:
        return _handle_outage(scoped_outage, scoped)
    try:
        target = scoped.resolve_target(repo)
    except MasterUnavailableError as exc:
        return _handle_outage(exc, scoped)
    except (ValueError, OSError):
        if not config.binding_concrete:
            raise
        return config, scoped
    if target is None:
        return config, scoped

    # Prime discovery metadata before caching per-target capabilities so subsequent
    # supports_dynamic_subscriptions() checks do not clear scoped._bindings.
    with suppress(MasterUnavailableError, ValueError, OSError):
        scoped.supports_dynamic_subscriptions()
    try:
        binding = scoped._binding(target)
    except MasterUnavailableError as exc:
        return _handle_outage(exc, scoped)
    except (ValueError, OSError):
        if not config.binding_concrete:
            raise
        return config, scoped

    if hasattr(binding, "repo"):
        bound_repo = str(getattr(binding, "repo", "") or "").strip()
        if not bound_repo or bound_repo.casefold() != repo.casefold():
            raise MasterUnavailableError(
                "master_identity_mismatch",
                f"expected {repo!r}, got {bound_repo!r}",
            )

    proto = normalize_protocol(getattr(binding, "provider", None))
    if proto is None:
        raise MasterUnavailableError(
            "master_identity_mismatch",
            f"unsupported or missing master provider {getattr(binding, 'provider', None)!r} for {repo!r}",
        )
    raw_ep = _normalize_api_base(getattr(binding, "endpoint", "") or "")
    if not raw_ep:
        raise MasterUnavailableError(
            "master_identity_mismatch",
            f"missing master endpoint for {repo!r} (provider={proto!r})",
        )
    norm_ep = "" if (proto == "github" and raw_ep in {"https://github.com", "https://api.github.com"}) else raw_ep

    # Treat both explicit CLI flags and already-concrete inferred bindings (such as a
    # checkout remote or an ADO org/Project/repo slug) as constraints before promoting.
    # A concrete public github.com binding carries api_base="" and must remain pinned to
    # public GitHub rather than being redirected to a GitHub Enterprise master.
    config_api = _normalize_api_base(config.api_base) if config.api_base else ""
    if config.protocol == "github" and config_api in {"https://github.com", "https://api.github.com"}:
        config_api = ""
    concrete_public_github = (
        config.binding_concrete
        and config.protocol == "github"
        and not config_api
        and explicit_proto is None
        and not explicit_api
    )
    constrained_proto = explicit_proto or (config.protocol if config.binding_concrete else None)
    constrained_api = explicit_api or (config_api if config.binding_concrete else "")

    if constrained_proto is not None and constrained_proto != proto:
        return config, scoped
    if concrete_public_github and norm_ep:
        return config, scoped
    if constrained_api:
        if proto == "github" and not norm_ep:
            if constrained_api not in {"https://github.com", "https://api.github.com"}:
                return config, scoped
        elif not norm_ep or (
            constrained_api != norm_ep and not endpoint_matches(proto, norm_ep, constrained_api)
        ):
            return config, scoped

    effective_api = constrained_api or norm_ep
    if proto == "github" and effective_api in {"https://github.com", "https://api.github.com"}:
        effective_api = ""
    changed = proto != config.protocol or effective_api != _normalize_api_base(config.api_base)
    return replace(
        config,
        protocol=proto,
        api_base=effective_api,
        source="master",
        binding_concrete=True,
        token_command="" if (changed or config.source == "inferred") else config.token_command,
        token_env="" if (changed or config.source == "inferred") else config.token_env,
    ), scoped


def fetch_from_master_if_covered(
    args: Any, repo: str, number: int, config: ResolvedRepoConfig,
    *, state_root: Path, client: Any = None,
) -> tuple[PRSnapshot, dict[str, Any]] | None:
    """Fetch PR state from the configured federated master when it covers ``repo``."""
    from .master_cli import _master_binding_matches, resolve_client_for_args
    from .master_federation import MasterUnavailableError

    active = client if client is not None else resolve_client_for_args(args, state_root=state_root)
    if active is None:
        return None
    outage = _active_master_outage(active)
    if outage is not None:
        raise outage
    root_client = active
    try:
        if hasattr(active, "for_repo"):
            active = active.for_repo(repo)
        scoped_outage = _active_master_outage(active)
        if scoped_outage is not None:
            raise scoped_outage
        has_binding = config.binding_concrete or bool(getattr(args, "protocol", None) or getattr(args, "api_base", None))
        if has_binding:
            if not _master_binding_matches(active, repo, config.protocol, config.api_base):
                return None
            return active.fetch_pr(repo, number, expected_provider=config.protocol)
        if not active.covers(repo):
            return None
        return active.fetch_pr(repo, number, expected_provider=None)
    except MasterUnavailableError as exc:
        if exc.code in _MASTER_OUTAGE_BACKOFF_CODES:
            _record_master_outage(root_client, exc)
            _record_master_outage(active, exc)
        raise
