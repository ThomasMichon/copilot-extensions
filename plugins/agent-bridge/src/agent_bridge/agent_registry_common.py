"""Shared agent-registry constants and value types."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, TypeVar

if TYPE_CHECKING:
    from .agent_registry_discovery import DiscoveryResult

_T = TypeVar("_T")
_PROVIDER_REFRESH_TIMEOUT = 15.0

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


@dataclass
class _ProviderRefreshState:
    task: asyncio.Task[DiscoveryResult] | None = None
    started_at: float = 0.0
    generation: int = 0


async def _run_provider_scan_in_daemon_thread(
    fn: Callable[..., _T], /, *args: Any, **kwargs: Any,
) -> _T:
    """Run a provider scan on a single-use daemon thread so hangs never occupy the pool."""
    loop = asyncio.get_running_loop()
    future: asyncio.Future[_T] = loop.create_future()

    def _deliver_result(value: _T) -> None:
        if not future.done():
            future.set_result(value)

    def _deliver_error(exc: BaseException) -> None:
        if not future.done():
            future.set_exception(exc)

    def _worker() -> None:
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:
            try:
                loop.call_soon_threadsafe(_deliver_error, exc)
            except RuntimeError:
                pass
        else:
            try:
                loop.call_soon_threadsafe(_deliver_result, result)
            except RuntimeError:
                pass

    threading.Thread(target=_worker, daemon=True, name="bridge-provider-scan").start()
    return await future


async def coalesced_provider_refresh(
    resolver: Any, *, force: bool = False,
) -> DiscoveryResult:
    """Coalesce non-forced provider scans with bounded waits and hung-scan recovery."""
    from .agent_registry_discovery import DiscoveryResult

    if not force and (time.monotonic() - resolver._provider_scan_ts) < resolver._provider_scan_ttl:
        return DiscoveryResult(ok=True)

    timeout = float(getattr(resolver, "_provider_refresh_timeout", _PROVIDER_REFRESH_TIMEOUT))
    state: _ProviderRefreshState | None = getattr(resolver, "_provider_refresh_state", None)
    if state is None:
        state = _ProviderRefreshState()
        resolver._provider_refresh_state = state

    async def _execute_scan(forced: bool, expected_generation: int) -> DiscoveryResult:
        outcome = await _run_provider_scan_in_daemon_thread(
            resolver._scan_provider_report, force=forced,
        )
        if state.generation != expected_generation:
            return DiscoveryResult(ok=False, raised=True)
        if isinstance(outcome, DiscoveryResult):
            return outcome
        applied: DiscoveryResult = resolver._apply_provider_report(*outcome)
        return applied

    if force:
        state.generation += 1
        my_gen = state.generation
        state.task = None
        try:
            return await asyncio.wait_for(_execute_scan(True, my_gen), timeout=timeout)
        except (TimeoutError, asyncio.TimeoutError):
            if state.generation == my_gen:
                state.generation += 1
            return DiscoveryResult(ok=False, raised=True)

    loop = asyncio.get_running_loop()
    now = time.monotonic()
    task = state.task
    hung = task is not None and not task.done() and (now - state.started_at) >= timeout
    if task is None or task.done() or task.get_loop() is not loop or hung:
        state.generation += 1
        my_gen = state.generation

        async def _shared() -> DiscoveryResult:
            try:
                return await _execute_scan(False, my_gen)
            finally:
                if state.task is current:
                    state.task = None

        current: asyncio.Task[DiscoveryResult] = asyncio.create_task(_shared())
        state.task = current
        state.started_at = now
        current.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        task = current

    remaining = max(0.0, timeout - (time.monotonic() - state.started_at))
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
    except (TimeoutError, asyncio.TimeoutError):
        if state.task is task:
            state.generation += 1
            state.task = None
        return DiscoveryResult(ok=False, raised=True)
