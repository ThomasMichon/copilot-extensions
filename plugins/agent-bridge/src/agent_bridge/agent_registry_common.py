"""Shared agent-registry constants and value types."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .agent_registry_discovery import DiscoveryResult

_PROJECTS_YAML_DEFAULT = (
    "~/.agent-worktrees/projects.yaml"  # marketplace-isolation: allow registry
)
_REPOS_YAML_DEFAULT = "~/.agent-worktrees/repos.yaml"  # marketplace-isolation: allow registry

_NAMESPACE_LIST_TTL_ENV = "AGENT_BRIDGE_NAMESPACE_LIST_TTL"
_NAMESPACE_LIST_DEFAULT_TTL = 12.0
_NAMESPACE_LIST_OFF = frozenset({"0", "off", "false", "no"})

_NAMESPACE_LIST_RESOLVER_TIMEOUT_ENV = "AGENT_BRIDGE_NAMESPACE_LIST_RESOLVER_TIMEOUT"
_NAMESPACE_LIST_RESOLVER_DEFAULT_TIMEOUT = 8.0


def _normalize_repo_basename(name: str) -> str:
    """Normalize a repo name/key to its comparable basename."""
    return name.strip().lower().split("/")[-1].replace(".", "-")


def parse_worktree_capability(value: object) -> bool | None:
    if value is None or isinstance(value, bool):
        return value
    raise ValueError("supports_worktrees must be a Boolean or null")


@dataclass
class AgentConfig:
    """Parsed agent configuration from acp-agents.json."""

    name: str
    host: str | None = None
    ssh_user: str | None = None
    ssh_environment: str | None = None
    cwd: str | None = None
    copilot_path: str | None = None
    copilot_args: list[str] = field(default_factory=list)
    managed: bool = False
    description: str | None = None
    display_name: str | None = None
    aliases: list[str] = field(default_factory=list)
    icon: str | None = None
    worktree_root: str | None = None
    env: dict[str, str] = field(default_factory=dict)
    project: str | None = None
    spawnable_as_target: bool = True
    worktree_discovery: bool = True
    setup_script: str | None = None
    auto_discovered: bool = False
    derived: bool = False
    requires_admin: bool = False
    provider: str | None = None
    spawn_command: list[str] | None = None
    codespace: dict[str, Any] | None = None
    mcp_servers: list[dict[str, Any]] = field(default_factory=list)
    supports_worktrees: bool | None = None

    def __post_init__(self) -> None:
        parse_worktree_capability(self.supports_worktrees)


@dataclass
class NamespaceAgentInfo:
    """Lightweight agent info returned by namespace resolvers."""

    name: str
    display_name: str = ""
    description: str = ""
    icon: str | None = None
    state: str = "available"
    aliases: list[str] = field(default_factory=list)
    supports_worktrees: bool | None = None

    def __post_init__(self) -> None:
        parse_worktree_capability(self.supports_worktrees)


class AmbiguousAgentError(Exception):
    """A bare agent name matched more than one agent across namespaces."""

    def __init__(self, name: str, candidates: list[str]) -> None:
        self.name = name
        self.candidates = candidates
        listed = ", ".join(candidates)
        super().__init__(
            f"Agent name '{name}' is ambiguous -- it matches "
            f"{len(candidates)} agents: {listed}. "
            "Qualify it with a namespace (e.g. 'codespace:<name>') or use the "
            "exact name to disambiguate."
        )


class AgentRegistryLoadError(ValueError):
    """A configured explicit agent registry is missing or invalid."""


async def coalesced_provider_refresh(
    resolver: Any, *, force: bool = False,
) -> DiscoveryResult:
    """Coalesce concurrent non-forced provider scans without cancelling peers."""
    from .agent_registry_discovery import DiscoveryResult

    if not force and (time.monotonic() - resolver._provider_scan_ts) < resolver._provider_scan_ttl:
        return DiscoveryResult(ok=True)

    async def _run(forced: bool) -> DiscoveryResult:
        outcome = await asyncio.to_thread(resolver._scan_provider_report, force=forced)
        if isinstance(outcome, DiscoveryResult):
            return outcome
        applied: DiscoveryResult = resolver._apply_provider_report(*outcome)
        return applied

    if force:
        return await _run(True)

    loop = asyncio.get_running_loop()
    task: asyncio.Task[DiscoveryResult] | None = resolver._provider_refresh_task
    if task is None or task.done() or task.get_loop() is not loop:
        async def _shared() -> DiscoveryResult:
            try:
                return await _run(False)
            finally:
                if resolver._provider_refresh_task is current:
                    resolver._provider_refresh_task = None

        current: asyncio.Task[DiscoveryResult] = asyncio.create_task(_shared())
        resolver._provider_refresh_task = current
        current.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        task = current

    return await asyncio.shield(task)
