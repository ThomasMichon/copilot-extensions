"""Standalone protocol driver registry and WatchDaemon bound-fetch adapter.

Dispatches GitHub (github.com + GHE), Gitea, and Azure DevOps directly through
in-process drivers owned by ``agent-pull-requests`` with zero fallback to
``agent-worktrees`` PR commands.
"""

from __future__ import annotations

import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any

from .dynamic_subscriptions import _normalize_api_base
from .github_rest_budget import RestBudgetExceededError, RestLane
from .protocol_azure_devops import AzureDevOpsProtocolDriver
from .protocol_base import (
    ProtocolError,
    PRProtocolDriver,
    ResolvedToken,
    resolve_driver_token,
    validate_endpoint_url,
)
from .protocol_gitea import GiteaProtocolDriver
from .protocol_github import GitHubProtocolDriver
from .repo_config import (
    Perspective,
    Protocol,
    ResolvedRepoConfig,
    _home_dir,
    _iter_registered_repos,
    _resolve_worktrees_root,
    normalize_protocol,
    resolve_repo_config,
)
from .repo_config_matching import api_bases_match as _api_bases_match
from .watch_contract import PRSnapshot

_DRIVERS: dict[Protocol, PRProtocolDriver] = {
    "github": GitHubProtocolDriver(),
    "gitea": GiteaProtocolDriver(),
    "azure-devops": AzureDevOpsProtocolDriver(),
}

DEFAULT_CONFIG_CACHE_TTL_S = 60.0
DEFAULT_TOKEN_CACHE_TTL_S = 60.0
DEFAULT_TOKEN_FAILURE_BACKOFF_S = 5.0

_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE: dict[tuple[str, str, str, str, str, str], tuple[float, ResolvedRepoConfig]] = {}
_TOKEN_CACHE: dict[tuple[str, str, str, str, str, str, str], tuple[float, ResolvedToken]] = {}
_TOKEN_FAILURE_BACKOFF: dict[tuple[str, str, str, str, str, str, str], tuple[float, str]] = {}
_KEY_LOCKS: dict[tuple[object, ...], threading.Lock] = {}


def _lock_for_key(key: tuple[object, ...]) -> threading.Lock:
    with _CACHE_LOCK:
        lock = _KEY_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _KEY_LOCKS[key] = lock
        return lock


def _github_driver() -> GitHubProtocolDriver:
    driver = _DRIVERS["github"]
    if not isinstance(driver, GitHubProtocolDriver):
        raise TypeError("registered github driver is not GitHubProtocolDriver")
    return driver


def github_rest_budget_status() -> dict[str, Any]:
    """Return honest process-local GitHub REST budget and ETag cache status."""
    return _github_driver().rest_budget.status()


def clear_binding_caches() -> None:
    """Clear shared standalone binding config, credential, and related-inventory caches."""
    from .repo_config_related import clear_related_inventory_cache

    with _CACHE_LOCK:
        _CONFIG_CACHE.clear()
        _TOKEN_CACHE.clear()
        _TOKEN_FAILURE_BACKOFF.clear()
        _KEY_LOCKS.clear()
    _github_driver().rest_budget.reset()
    clear_related_inventory_cache()


def get_protocol_driver(protocol: str) -> PRProtocolDriver:
    """Return the standalone in-process driver for ``protocol``."""
    norm = normalize_protocol(protocol)
    if norm is None or norm not in _DRIVERS:
        raise ProtocolError(f"unsupported protocol: {protocol!r}")
    return _DRIVERS[norm]


def standalone_supports_binding(protocol: str, api_base: str = "") -> bool:
    """Return True iff the standalone in-process drivers can poll ``(protocol, api_base)``."""
    norm_proto = normalize_protocol(protocol)
    if norm_proto is None or norm_proto not in _DRIVERS:
        return False
    try:
        norm_api = _normalize_api_base(api_base)
    except ValueError:
        return False
    if norm_proto == "github":
        if not norm_api:
            return True
        try:
            validate_endpoint_url(norm_api if "://" in norm_api else f"https://{norm_api}")
        except ProtocolError:
            return False
        return True
    if not norm_api:
        return False
    try:
        validate_endpoint_url(norm_api)
    except ProtocolError:
        return False
    return True


def resolve_driver_and_config(
    repo: str | None = None,
    *,
    protocol: str | None = None,
    perspective: Perspective | str | None = None,
    api_base: str = "",
    project: str | None = None,
    verb: str | None = None,
    cwd: Path | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> tuple[PRProtocolDriver, ResolvedRepoConfig]:
    """Resolve per-repo PR config directly and pair it with its standalone protocol driver."""
    config = resolve_repo_config(
        repo=repo,
        cwd=cwd,
        project=project,
        protocol=protocol,
        perspective=perspective,
        api_base=api_base,
        verb=verb or "",
        home=home,
        worktrees_home=worktrees_home,
    )
    return get_protocol_driver(config.protocol), config


def _resolve_matching_registered_binding(
    repo: str,
    protocol: Protocol,
    norm_api: str,
    *,
    cwd: Path | None,
    home: Path | None,
    worktrees_home: Path | None,
    worktrees_root: Path,
) -> ResolvedRepoConfig | None:
    """Resolve a registered or approved-related project matching ``(repo, protocol, norm_api)`` unambiguously."""
    from .repo_config import (
        _current_platform,
        _find_git_root,
        _known_gitea_hosts,
        _load_project_config,
        _read_git_origin_url,
        parse_remote_slug_and_protocol,
    )
    from .repo_config_matching import _resolve_entry_identity, load_control_plane_related_pr

    eff_home = _home_dir(home)
    wt_root, wt_mode = _resolve_worktrees_root(eff_home, worktrees_home)
    gitea_hosts = _known_gitea_hosts(_load_project_config(wt_root))
    platform = _current_platform()

    checkout = _find_git_root(cwd) if cwd is not None else None
    checkout_remote = _read_git_origin_url(checkout) if checkout is not None else ""
    checkout_slug, checkout_proto, checkout_api = parse_remote_slug_and_protocol(
        checkout_remote, gitea_hosts=gitea_hosts,
    )
    related_pr_map = load_control_plane_related_pr(
        checkout,
        checkout_slug=checkout_slug,
        checkout_proto=checkout_proto,
        checkout_api=checkout_api,
        home=eff_home,
        worktrees_home=wt_root,
        mode=wt_mode,
        gitea_hosts=gitea_hosts,
        platform=platform,
    )

    entries: list[tuple[str, dict[str, Any], bool]] = [
        (name, meta, False) for name, meta in _iter_registered_repos(worktrees_root)
    ]
    seen_entry_names = {name.casefold() for name, _, _ in entries}
    for rel_name in related_pr_map:
        if rel_name.casefold() not in seen_entry_names:
            seen_entry_names.add(rel_name.casefold())
            entries.append((rel_name, {}, True))

    candidates: list[ResolvedRepoConfig] = []
    seen_projects: set[str] = set()
    repo_cf = repo.casefold()
    for proj_name, meta, is_related_only in entries:
        proj_key = proj_name.casefold()
        if proj_key in seen_projects:
            continue
        ident = _resolve_entry_identity(
            proj_name,
            meta,
            repo=repo,
            home=eff_home,
            worktrees_home=wt_root,
            mode=wt_mode,
            gitea_hosts=gitea_hosts,
            platform=platform,
            rel_map=related_pr_map,
        )
        slug_matches = (
            (ident.explicit_repo and ident.explicit_repo.casefold() == repo_cf)
            or (ident.remote_slug and ident.remote_slug.casefold() == repo_cf)
        )
        if not slug_matches:
            continue
        try:
            # Resolve registered projects independently of any ambient checkout (cwd) so a daemon
            # started inside forge A's worktree cannot filter out forge B's registered project;
            # related-only entries honor the active control-plane cwd when present.
            resolved = resolve_repo_config(
                repo=repo,
                project=proj_name,
                cwd=cwd if is_related_only else worktrees_root,
                home=home,
                worktrees_home=worktrees_home,
            )
        except ValueError:
            continue
        if (
            resolved.project.casefold() == proj_key
            and resolved.protocol == protocol
            and _api_bases_match(protocol, _normalize_api_base(resolved.api_base), norm_api)
        ):
            resolved_key = (resolved.project or proj_name).casefold()
            if resolved_key not in seen_projects:
                seen_projects.add(resolved_key)
                seen_projects.add(proj_key)
                candidates.append(replace(resolved, protocol=protocol, api_base=norm_api))
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        names = ", ".join(sorted(item.project for item in candidates if item.project))
        raise ProtocolError(
            f"ambiguous repository {repo!r} matches multiple registered projects ({names}); "
            "disambiguate with --project"
        )
    return None


def _config_for_binding(
    repo: str,
    protocol: Protocol,
    api_base: str,
    *,
    cwd: Path | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
    cache_ttl_s: float = DEFAULT_CONFIG_CACHE_TTL_S,
) -> ResolvedRepoConfig:
    """Resolve repo credentials/policy for ``(repo, protocol, api_base)`` without cross-endpoint leakage.

    Disambiguates multi-server registrations sharing the same slug by checking
    each matching project's genuine configured ``(protocol, api_base)`` BEFORE
    applying subscription overrides. Configured ``token_command`` /
    ``token_env`` are retained ONLY when the original protocol AND endpoint
    match the requested binding exactly, preventing credentials configured for
    forge A from ever being sent to forge B.
    """
    norm_api = _normalize_api_base(api_base)
    eff_home = _home_dir(home)
    eff_wt, _ = _resolve_worktrees_root(eff_home, worktrees_home)
    cache_key = (
        repo.casefold(),
        protocol,
        norm_api,
        str(cwd) if cwd is not None else "",
        str(eff_home),
        str(eff_wt),
    )
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _CONFIG_CACHE.get(cache_key)
        if cached is not None and cached[0] > now:
            return cached[1]

    with _lock_for_key(("cfg", *cache_key)):
        now = time.monotonic()
        with _CACHE_LOCK:
            cached = _CONFIG_CACHE.get(cache_key)
            if cached is not None and cached[0] > now:
                return cached[1]

        bare = ResolvedRepoConfig(
            repo=repo, protocol=protocol, perspective="author", api_base=norm_api,
            source="inferred",
        )
        matched = _resolve_matching_registered_binding(
            repo,
            protocol,
            norm_api,
            cwd=cwd,
            home=home,
            worktrees_home=worktrees_home,
            worktrees_root=eff_wt,
        )
        if matched is not None:
            result = matched
        else:
            try:
                # Resolve WITHOUT protocol or api_base overrides so we verify the
                # repository's genuine configured provider AND endpoint before retaining credentials.
                resolved = resolve_repo_config(
                    repo=repo,
                    cwd=cwd,
                    home=home,
                    worktrees_home=worktrees_home,
                )
                orig_api = _normalize_api_base(resolved.api_base)
                if resolved.protocol != protocol or not _api_bases_match(protocol, orig_api, norm_api):
                    result = bare
                else:
                    result = replace(resolved, protocol=protocol, api_base=norm_api)
            except ValueError as exc:
                if "ambiguous repository" in str(exc):
                    raise ProtocolError(str(exc)) from exc
                result = bare

        with _CACHE_LOCK:
            _CONFIG_CACHE[cache_key] = (time.monotonic() + cache_ttl_s, result)
        return result


def _cached_token_for_config(
    config: ResolvedRepoConfig,
    *,
    home: Path | None = None,
    worktrees_home: Path | None = None,
    cache_ttl_s: float = DEFAULT_TOKEN_CACHE_TTL_S,
    failure_backoff_s: float = DEFAULT_TOKEN_FAILURE_BACKOFF_S,
) -> ResolvedToken:
    eff_home = _home_dir(home)
    eff_wt, _ = _resolve_worktrees_root(eff_home, worktrees_home)
    token_key = (
        config.repo.casefold(),
        config.protocol,
        _normalize_api_base(config.api_base),
        config.token_command,
        config.token_env,
        str(eff_home),
        str(eff_wt),
    )
    now = time.monotonic()
    with _CACHE_LOCK:
        cached = _TOKEN_CACHE.get(token_key)
        if cached is not None and cached[0] > now:
            return cached[1]
        failed = _TOKEN_FAILURE_BACKOFF.get(token_key)
        if failed is not None and failed[0] > now:
            raise ProtocolError(failed[1], transient=True)
    with _lock_for_key(("tok", *token_key)):
        now = time.monotonic()
        with _CACHE_LOCK:
            cached = _TOKEN_CACHE.get(token_key)
            if cached is not None and cached[0] > now:
                return cached[1]
            failed = _TOKEN_FAILURE_BACKOFF.get(token_key)
            if failed is not None and failed[0] > now:
                raise ProtocolError(failed[1], transient=True)
        try:
            tok = resolve_driver_token(config, home=home, worktrees_home=worktrees_home)
        except ProtocolError as exc:
            with _CACHE_LOCK:
                _TOKEN_FAILURE_BACKOFF[token_key] = (time.monotonic() + failure_backoff_s, str(exc))
            raise
        with _CACHE_LOCK:
            _TOKEN_CACHE[token_key] = (time.monotonic() + cache_ttl_s, tok)
            _TOKEN_FAILURE_BACKOFF.pop(token_key, None)
        return tok


def _invalidate_token_for_config(
    config: ResolvedRepoConfig,
    *,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> None:
    eff_home = _home_dir(home)
    eff_wt, _ = _resolve_worktrees_root(eff_home, worktrees_home)
    token_key = (
        config.repo.casefold(),
        config.protocol,
        _normalize_api_base(config.api_base),
        config.token_command,
        config.token_env,
        str(eff_home),
        str(eff_wt),
    )
    with _CACHE_LOCK:
        _TOKEN_CACHE.pop(token_key, None)


def standalone_bound_fetch(
    repo: str,
    number: int,
    protocol: str,
    api_base: str = "",
    *,
    cwd: Path | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
    token: ResolvedToken | None = None,
) -> PRSnapshot:
    """Fetch one provider-verified ``PRSnapshot`` directly via standalone protocol drivers."""
    norm_proto = normalize_protocol(protocol)
    if norm_proto is None or not standalone_supports_binding(norm_proto, api_base):
        raise ValueError(
            f"unsupported provider binding for standalone polling: "
            f"protocol={protocol!r}, api_base={api_base!r}"
        )
    norm_api = _normalize_api_base(api_base)
    config = _config_for_binding(
        repo, norm_proto, norm_api, cwd=cwd, home=home, worktrees_home=worktrees_home,
    )
    driver = get_protocol_driver(norm_proto)
    effective_token = (
        token
        if token is not None
        else _cached_token_for_config(config, home=home, worktrees_home=worktrees_home)
    )
    try:
        snap = driver.get_snapshot(repo, number, config=config, token=effective_token)
    except ProtocolError as exc:
        if (
            token is None
            and exc.http_status in (401, 403)
            and not isinstance(exc, RestBudgetExceededError)
        ):
            _invalidate_token_for_config(config, home=home, worktrees_home=worktrees_home)
        raise
    if snap.provider and normalize_protocol(snap.provider) != norm_proto:
        raise ValueError(
            f"standalone snapshot provider mismatch: expected {norm_proto!r}, got {snap.provider!r}"
        )
    return snap


def standalone_rest_poll_pull(
    repo: str,
    number: int,
    api_base: str = "",
    *,
    cwd: Path | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
    token: ResolvedToken | None = None,
    lane: RestLane = "watch",
) -> dict[str, Any]:
    """Poll one GitHub PR via conditional ETag REST GET using the shared REST budget."""
    if not standalone_supports_binding("github", api_base):
        raise ValueError(
            "unsupported provider binding for standalone GitHub REST polling: "
            f"api_base={api_base!r}"
        )
    norm_api = _normalize_api_base(api_base)
    config = _config_for_binding(
        repo, "github", norm_api, cwd=cwd, home=home, worktrees_home=worktrees_home,
    )
    driver = _github_driver()
    effective_token = (
        token
        if token is not None
        else _cached_token_for_config(config, home=home, worktrees_home=worktrees_home)
    )
    try:
        return driver.poll_pull_rest(repo, number, config=config, token=effective_token, lane=lane)
    except ProtocolError as exc:
        if (
            token is None
            and exc.http_status in (401, 403)
            and not isinstance(exc, RestBudgetExceededError)
        ):
            _invalidate_token_for_config(config, home=home, worktrees_home=worktrees_home)
        raise


__all__ = [
    "clear_binding_caches",
    "get_protocol_driver",
    "github_rest_budget_status",
    "resolve_driver_and_config",
    "standalone_bound_fetch",
    "standalone_rest_poll_pull",
    "standalone_supports_binding",
]
