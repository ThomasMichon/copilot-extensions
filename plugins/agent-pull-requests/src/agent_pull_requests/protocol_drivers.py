"""Standalone protocol driver registry and WatchDaemon bound-fetch adapter.

Dispatches GitHub (github.com + GHE), Gitea, and Azure DevOps directly through
in-process drivers owned by ``agent-pull-requests`` with zero fallback to
``agent-worktrees`` PR commands.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from .dynamic_subscriptions import _normalize_api_base
from .protocol_azure_devops import AzureDevOpsProtocolDriver
from .protocol_base import (
    ProtocolError,
    PRProtocolDriver,
    ResolvedToken,
    validate_endpoint_url,
)
from .protocol_gitea import GiteaProtocolDriver
from .protocol_github import GitHubProtocolDriver
from .repo_config import (
    Perspective,
    Protocol,
    ResolvedRepoConfig,
    normalize_protocol,
    resolve_repo_config,
)
from .watch_contract import PRSnapshot

_DRIVERS: dict[Protocol, PRProtocolDriver] = {
    "github": GitHubProtocolDriver(),
    "gitea": GiteaProtocolDriver(),
    "azure-devops": AzureDevOpsProtocolDriver(),
}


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


def _config_for_binding(
    repo: str,
    protocol: Protocol,
    api_base: str,
    *,
    cwd: Path | None = None,
    home: Path | None = None,
    worktrees_home: Path | None = None,
) -> ResolvedRepoConfig:
    """Resolve repo credentials/policy for ``(repo, protocol, api_base)`` without endpoint drift."""
    norm_api = _normalize_api_base(api_base)
    try:
        resolved = resolve_repo_config(
            repo=repo,
            protocol=protocol,
            api_base=norm_api,
            cwd=cwd,
            home=home,
            worktrees_home=worktrees_home,
        )
        # Never inherit another forge's token_command/token_env if api_base differed.
        resolved_api = _normalize_api_base(resolved.api_base)
        if resolved.protocol != protocol or (norm_api and resolved_api and resolved_api != norm_api):
            return ResolvedRepoConfig(
                repo=repo, protocol=protocol, perspective="author", api_base=norm_api,
            )
        return replace(resolved, protocol=protocol, api_base=norm_api)
    except ValueError:
        return ResolvedRepoConfig(
            repo=repo, protocol=protocol, perspective="author", api_base=norm_api,
        )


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
    snap = driver.get_snapshot(repo, number, config=config, token=token)
    if snap.provider and normalize_protocol(snap.provider) != norm_proto:
        raise ValueError(
            f"standalone snapshot provider mismatch: expected {norm_proto!r}, got {snap.provider!r}"
        )
    return snap


__all__ = [
    "get_protocol_driver",
    "resolve_driver_and_config",
    "standalone_bound_fetch",
    "standalone_supports_binding",
]
