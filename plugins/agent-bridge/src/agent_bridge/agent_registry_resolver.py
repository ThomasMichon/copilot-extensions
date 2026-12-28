"""AgentResolver implementation extracted from the registry composition root."""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from dropin_registry import WarningTracker
from machine_transport import AmbiguousMachineError, find_machine_entry

from .agent_registry_common import (
    AgentConfig,
    AmbiguousAgentError,
    parse_worktree_capability,
)
from .agent_registry_discovery import DiscoveryResult, _ProviderDiscoveryMixin
from .agent_registry_locality import _LocalTransportMixin
from .agent_registry_namespace import NamespaceResolver
from .cold_store_sources import ColdStoreProviderRegistry
from .hosting_policy import (
    require_namespace_hosting, resolve_elevated_relay, resolve_namespace_with_plugins,
)
from .provider_sources import ProviderManifest
from .remote_acp_catalog import RemoteAcpCatalog, reconcile_remote_rows
from .remote_acp_config import is_remote_address
from .ssh_command_guard import refuse_unless_codespace
from .topology import MachineConfig, SshEnvironment
from .transport import PluginRef, SpawnTarget

log = logging.getLogger("agent-bridge")


class AgentResolver(_ProviderDiscoveryMixin, _LocalTransportMixin):
    """Resolves agent names to SpawnTargets using topology + registry."""

    def __init__(
        self,
        agents: dict[str, AgentConfig],
        machines: dict[str, MachineConfig],
        *,
        topology_errors: list[str] | None = None,
        topology_warnings: list[str] | None = None,
        local_execution_space: str | None = None,
        resolved_local_identity: tuple[str | None, str] | None = None,
        inventory_sources: dict[str, AgentConfig] | None = None,
        repository_inventory_unavailable: bool = False,
    ) -> None:
        from . import agent_registry as compat

        self._agents = agents
        self.inventory_sources = dict(inventory_sources or {})
        self.repository_inventory_unavailable = repository_inventory_unavailable
        self.remote_acp_catalog: RemoteAcpCatalog | None = None
        self._machines = machines
        self._topology_errors = list(topology_errors or [])
        self._topology_warnings = list(topology_warnings or [])
        self._namespace_resolvers: dict[str, NamespaceResolver] = {}
        self._last_incomplete_namespaces: list[str] = []
        self._provider_scan_ts: float = 0.0
        self._provider_scan_ttl: float = 10.0
        self._provider_entries: dict[str, ProviderManifest] = {}
        self._provider_manifests: dict[str, ProviderManifest] = {}
        self._provider_namespaces: set[str] = set()
        self._provider_warning_tracker = WarningTracker()
        #: Monotonically bumped by every successful, applied
        #: :meth:`_apply_provider_report` call -- shared across *every*
        #: caller (the daemon-side cache, the dispatch-task route,
        #: ``resolve_async()``), not just one cache instance. Rejects an
        #: in-flight scan that captured an older generation from applying
        #: its now-stale report over a newer one -- see
        #: :meth:`_apply_provider_report`.
        self._apply_generation: int = 0
        #: In-flight count of ``scan_provider_registry()`` attempts for the
        #: current generation -- see :meth:`_scan_provider_report`.
        self._scan_attempts_in_flight: int = 0
        #: Guards ``_scan_attempts_in_flight`` and the generation-check/
        #: stamp decision -- ``_scan_provider_report`` runs both on the
        #: event loop thread and on a daemon worker thread (via the
        #: cache's ``_run_in_daemon_thread``), so the counter's plain
        #: ``+=``/``-=`` is a genuine cross-thread race without it. Never
        #: held across the slow ``scan_provider_registry()`` call itself.
        self._scan_lock = threading.Lock()
        self.cold_store = ColdStoreProviderRegistry()
        self._alias_index: dict[str, tuple[MachineConfig, SshEnvironment]] = {}
        self._ambiguous_ssh_aliases: set[str] = set()
        for machine in machines.values():
            for env in machine.ssh_environments:
                if not env.alias:
                    continue
                if not isinstance(env.alias, str):
                    log.warning("Ignoring non-string SSH alias on machine '%s'", machine.key)
                    continue
                alias = env.alias.lower()
                if alias in self._alias_index:
                    self._ambiguous_ssh_aliases.add(alias)
                    log.warning(
                        "Duplicate SSH alias '%s' (machines '%s' and '%s')",
                        env.alias,
                        self._alias_index[alias][0].key,
                        machine.key,
                    )
                else:
                    self._alias_index[alias] = (machine, env)

        self._agent_alias_index: dict[str, str | None] = {}
        for canonical, config in agents.items():
            for alias in [canonical, *config.aliases]:
                alias_key = alias.casefold()
                existing = self._agent_alias_index.get(alias_key)
                if existing is None and alias_key in self._agent_alias_index:
                    continue
                if existing is not None and existing != canonical:
                    self._agent_alias_index[alias_key] = None
                    warning = (
                        f"agent alias {alias!r} is ambiguous between "
                        f"{existing!r} and {canonical!r}"
                    )
                    self._topology_warnings.append(warning)
                    log.warning(warning)
                else:
                    self._agent_alias_index[alias_key] = canonical

        self._local_machine: MachineConfig | None
        self._local_platform: str
        if resolved_local_identity is not None:
            key, platform = resolved_local_identity
            if (
                local_execution_space is not None
                or platform != compat._detect_platform()
                or (key is not None and key not in machines)
                or (key is not None and machines[key].execution_platform
                    and machines[key].execution_platform != platform)
            ):
                raise ValueError("resolved local identity does not match this execution space")
            self._local_machine = machines[key] if key is not None else None
            self._local_platform = platform
        else:
            self._local_machine, self._local_platform = (
                compat._detect_local_machine(machines, local_execution_space)
                if local_execution_space is not None else compat._detect_local_machine(machines)
            )

    @property
    def agents(self) -> dict[str, AgentConfig]:
        return self._agents

    @property
    def machines(self) -> dict[str, MachineConfig]:
        return self._machines

    @property
    def topology_errors(self) -> list[str]:
        return list(self._topology_errors)

    @property
    def topology_warnings(self) -> list[str]:
        return [
            *self._topology_warnings,
            *(self.remote_acp_catalog.errors if self.remote_acp_catalog else []),
        ]

    @property
    def incomplete_namespaces(self) -> list[str]:
        """Namespace prefixes (e.g. ``codespace``) whose resolver timed out
        or raised on the MOST RECENT :meth:`list_agents_async` call -- those
        namespaces' agents are silently absent from that listing, not
        confirmed gone. A ``--stream``/``--subscribe`` consumer must not
        treat their absence as a real removal."""
        return [
            *self._last_incomplete_namespaces,
            *(["remote-acp"] if self.remote_acp_catalog and self.remote_acp_catalog.errors
              and "remote-acp" not in self._last_incomplete_namespaces else []),
        ]

    def canonical_agent_name(self, name: str) -> str | None:
        """Resolve an exact, case-insensitive, or declared static alias."""
        if name in self._agents:
            return name
        return self._agent_alias_index.get(name.casefold())

    def get_agent_config(self, name: str) -> AgentConfig | None:
        canonical = self.canonical_agent_name(name)
        return self._agents.get(canonical) if canonical else None

    def machine_key_for_agent(self, config: AgentConfig) -> str | None:
        """Return the normalized topology key hosting ``config``."""
        if config.host:
            try:
                machine, _env = self._resolve_machine(config.host, config.ssh_environment)
                return machine.key
            except ValueError:
                return None
        if config.auto_discovered and self._local_machine:
            return self._local_machine.key
        return None

    def register_namespace_resolver(self, resolver: NamespaceResolver) -> None:
        """Register a namespace resolver for prefixed agent names."""
        prefix = resolver.prefix
        if prefix in self._namespace_resolvers:
            raise ValueError(f"Namespace resolver for '{prefix}:' already registered")
        self._namespace_resolvers[prefix] = resolver
        log.info("Registered namespace resolver: %s:", prefix)

    def unregister_namespace_resolver(self, prefix: str) -> bool:
        """Remove a namespace resolver. Returns True if it existed."""
        removed = self._namespace_resolvers.pop(prefix, None)
        if removed:
            log.info("Unregistered namespace resolver: %s:", prefix)
        return removed is not None

    @property
    def namespace_resolvers(self) -> dict[str, NamespaceResolver]:
        """Read-only view of registered namespace resolvers."""
        return dict(self._namespace_resolvers)

    def _parse_namespaced_agent(
        self, agent_name: str,
    ) -> tuple[str, str] | None:
        """Split ``prefix:name`` into ``(prefix, name)``."""
        if ":" not in agent_name:
            return None
        prefix, _, name = agent_name.partition(":")
        if prefix in self._namespace_resolvers and name:
            return prefix, name
        return None

    def _resolve_machine(
        self, host: str, ssh_environment: str | None = None,
    ) -> tuple[MachineConfig, SshEnvironment | None]:
        """Resolve shared identities while preserving SSH-alias environment binding."""
        machine = self._machines.get(host)
        if machine is None:
            machine = find_machine_entry(self._machines, host, reject_ambiguous=True)
        # Keys keep their historical precedence over environment aliases.
        if machine and machine.key.lower() == host.lower():
            if (
                machine.legacy_key == machine.key and ssh_environment in {"windows", "wsl"}
                and machine.execution_platform != ssh_environment
            ):
                sibling = find_machine_entry(
                    self._machines, host, reject_ambiguous=True,
                    execution_platform=ssh_environment,
                )
                if sibling is not None and sibling.legacy_key == machine.legacy_key:
                    return sibling, None
            return machine, None
        if host.lower() in self._ambiguous_ssh_aliases:
            raise AmbiguousMachineError(f"SSH alias '{host}' is ambiguous in topology")
        entry = self._alias_index.get(host.lower())
        if entry:
            alias_machine, matched_env = entry
            if machine and machine is not alias_machine:
                raise AmbiguousMachineError(f"Machine '{host}' is ambiguous in topology")
            machine = alias_machine
            if machine.execution_platform and not machine.legacy_key:
                raise ValueError("independent execution-space targeting requires its registered key")
            if ssh_environment and ssh_environment != matched_env.name:
                raise ValueError(
                    f"Host '{host}' resolved via SSH alias to machine "
                    f"'{machine.key}' environment '{matched_env.name}', "
                    f"but agent config specifies ssh_environment="
                    f"'{ssh_environment}' (conflict)"
                )
            return machine, matched_env
        if machine:
            return machine, None
        raise ValueError(f"Machine '{host}' not found by key or SSH alias in topology")

    def resolve_ssh_environment(
        self, host: str, ssh_environment: str | None = None,
    ) -> tuple[MachineConfig, SshEnvironment]:
        """Resolve a topology machine key or SSH alias to one exact environment."""
        machine, forced_env = self._resolve_machine(host, ssh_environment)
        environment = forced_env or machine.get_ssh_env(ssh_environment)
        if environment is None:
            raise ValueError(f"Machine '{machine.key}' has no SSH environment")
        return machine, environment

    def resolve(self, agent_name: str) -> SpawnTarget:
        """Resolve an agent name to a SpawnTarget (sync path)."""
        if is_remote_address(agent_name):
            return self._resolve_remote(agent_name)
        ns = self._parse_namespaced_agent(agent_name)
        if ns:
            raise ValueError(
                f"Agent '{agent_name}' uses namespace '{ns[0]}:' -- "
                "use resolve_async() for namespaced agents"
            )
        return self._resolve_static(agent_name)

    async def refresh_provider_resolvers_async(self, *, force: bool = False) -> DiscoveryResult:
        if not force and (time.monotonic() - self._provider_scan_ts) < self._provider_scan_ttl:
            return DiscoveryResult(ok=True)
        outcome = await asyncio.to_thread(self._scan_provider_report, force=force)
        return outcome if isinstance(outcome, DiscoveryResult) else self._apply_provider_report(*outcome)

    async def resolve_async(
        self, agent_name: str, sender_repo: str | None = None,
        *, activate: bool = False, allow_elevation: bool = True,
    ) -> SpawnTarget:
        """Resolve an agent name to a SpawnTarget (async path)."""
        from . import agent_registry as compat

        resolver: NamespaceResolver | None
        if is_remote_address(agent_name):
            return await asyncio.to_thread(self._resolve_remote, agent_name, sender_repo)
        await self.refresh_provider_resolvers_async()
        ns = self._parse_namespaced_agent(agent_name)
        if ns:
            prefix, name = ns
            if prefix == "admin" and not allow_elevation:
                raise ValueError("This request does not support elevated targets")
            resolver = self._namespace_resolvers[prefix]
            log.info("Resolving namespaced agent %s:%s via %s resolver", prefix, name, prefix)
            reference = await self._require_namespace_hosting(prefix, name, activate=activate)
            if reference is not None:
                return reference
            await resolver.ensure_ready(name)
            return await self._resolve_with_plugins(resolver, name)

        repo, venue = compat._split_repo_venue(agent_name)
        if repo is not None:
            static_name = self.canonical_agent_name(agent_name)
            if static_name:
                return await self._resolve_bare(static_name, allow_elevation=allow_elevation)
            return await self._resolve_venue_bound(
                repo, venue, activate=activate, allow_elevation=allow_elevation,
            )

        candidates = await self._gather_bare_candidates(agent_name)
        if len(candidates) > 1:
            raise AmbiguousAgentError(
                agent_name,
                [qualified for qualified, _, _ in candidates],
            )
        if len(candidates) == 1:
            _, resolver, resolve_name = candidates[0]
            if resolver is None:
                cfg = self._agents.get(resolve_name)
                if (
                    sender_repo
                    and cfg is not None
                    and cfg.derived
                    and cfg.host
                    and sender_repo != cfg.project
                ):
                    log.info(
                        "Bare machine venue '%s' -> sender repo '%s' "
                        "(venue-default-else-sender)",
                        resolve_name,
                        sender_repo,
                    )
                    return await self._resolve_venue_bound(
                        sender_repo, resolve_name, activate=activate, allow_elevation=allow_elevation,
                    )
                return await self._resolve_bare(agent_name, allow_elevation=allow_elevation)
            reference = await self._require_namespace_hosting(
                resolver.prefix, resolve_name, activate=activate,
            )
            if reference is not None:
                return reference
            await resolver.ensure_ready(resolve_name)
            return await self._resolve_with_plugins(resolver, resolve_name)

        return self._resolve_static(agent_name)

    def _resolve_remote(self, address: str, project: str | None = None) -> SpawnTarget:
        if self.remote_acp_catalog is None:
            raise ValueError("Remote ACP target policy unavailable")
        _name, spec = self.remote_acp_catalog.resolve(address, project=project)
        return SpawnTarget(type="remote-acp", cwd="/", remote_acp=spec.model_dump(mode="json"))

    async def _require_namespace_hosting(
        self, prefix: str, name: str, *, repo: str | None = None, repo_remote: str | None = None,
        activate: bool = False,
    ) -> SpawnTarget | None:
        return await require_namespace_hosting(
            self, prefix, name, repo=repo, repo_remote=repo_remote, activate=activate,
        )

    async def _resolve_venue_bound(
        self, repo: str, venue: str,
        *, activate: bool = False, allow_elevation: bool = True,
    ) -> SpawnTarget:
        """Resolve ``<repo>@<venue>``: the venue, bound to run ``<repo>``."""
        from . import agent_registry as compat

        resolver: NamespaceResolver | None
        repo_remote = compat.resolve_repo_remote(repo)
        ns = self._parse_namespaced_agent(venue)
        if ns:
            prefix, name = ns
            if prefix == "admin" and not allow_elevation:
                raise ValueError("This request does not support elevated targets")
            resolver = self._namespace_resolvers[prefix]
            reference = await self._require_namespace_hosting(
                prefix, name, repo=repo, repo_remote=repo_remote, activate=activate,
            )
            if reference is not None:
                return reference
            await resolver.ensure_ready(name)
            return await self._resolve_with_plugins(
                resolver,
                name,
                repo=repo,
                repo_remote=repo_remote,
            )

        candidates = await self._gather_bare_candidates(venue)
        if len(candidates) > 1:
            raise AmbiguousAgentError(venue, [qualified for qualified, _, _ in candidates])
        if len(candidates) == 1:
            _, resolver, resolve_name = candidates[0]
            if resolver is None:
                target = await self._resolve_bare(venue, allow_elevation=allow_elevation)
                return self._bind_repo(target, repo, venue)
            reference = await self._require_namespace_hosting(
                resolver.prefix, resolve_name, repo=repo, repo_remote=repo_remote, activate=activate,
            )
            if reference is not None:
                return reference
            await resolver.ensure_ready(resolve_name)
            return await self._resolve_with_plugins(
                resolver,
                resolve_name,
                repo=repo,
                repo_remote=repo_remote,
            )

        target = self._resolve_static(venue)
        return self._bind_repo(target, repo, venue)

    def _bind_repo(self, target: SpawnTarget, repo: str, venue: str) -> SpawnTarget:
        """Rebind a machine/local venue target to run ``<repo>``'s binstub.

        ``target`` was resolved via ``_resolve_static(venue)`` against
        *venue*'s own default project, so a local-loopback target's
        ``copilot_args`` already has that default project's own-plugin and
        related-plugin ``--plugin-dir`` args appended (the ``type="ssh"``
        branches never add them -- that's Phase 2 work). Rather than trying
        to strip that suffix back out of ``target.copilot_args`` (which
        requires re-resolving the exact same plugin args a second time and
        trusting they come back byte-identical -- a changed setting or a
        transient resolution failure between the two calls would silently
        leave the default project's plugins attached alongside the
        requested repo's), rebuild ``copilot_args`` from
        ``old_config.copilot_args`` -- the stable, already-known **base**
        before any plugin resolution was ever appended -- plus a single
        fresh resolution for the final bound ``repo``. A genuine remote-SSH
        target's ``copilot_args`` (its explicitly configured values) is
        left completely untouched -- it never had plugin args appended in
        the first place. ``target.cwd`` is the venue's own checkout, not
        the bound repo's -- it is only a valid anchor fallback for the
        final resolution when ``repo`` IS that same default project (no
        actual project change, just re-confirming the same one); for any
        other ``repo`` it must not be passed at all, or a different,
        unrelated project would silently resolve the venue's own
        checkout's plugins as if they belonged to it.
        """
        if target.type == "local":
            import dataclasses

            canonical = self.canonical_agent_name(venue)
            old_config = self._agents.get(canonical) if canonical else None
            base_args = (
                list(old_config.copilot_args)
                if old_config is not None
                else list(target.copilot_args)
            )
            cwd_fallback = (
                target.cwd
                if old_config is not None and repo == old_config.project
                else None
            )
            copilot_args = (
                base_args
                + self._own_plugin_args(repo, cwd_fallback)
                + self._related_plugin_args(repo)
            )
            return dataclasses.replace(
                target, project=repo, copilot_args=copilot_args,
                static_plugin_args={
                    "base": base_args, "automatic": copilot_args[len(base_args):],
                },
            )
        if target.type == "ssh":
            import dataclasses

            return dataclasses.replace(target, project=repo)
        raise ValueError(
            f"Cross-repo dispatch '{repo}@{venue}' is not supported for this "
            "venue (it hosts its own repo/checkout)."
        )

    async def _resolve_with_plugins(
        self,
        resolver: NamespaceResolver,
        name: str,
        repo: str | None = None,
        repo_remote: str | None = None,
    ) -> SpawnTarget:
        """Resolve via a namespace resolver, injecting related-repo plugins."""
        return await resolve_namespace_with_plugins(
            self, resolver, name, repo=repo, repo_remote=repo_remote,
        )

    async def _call_resolver(
        self,
        resolver: NamespaceResolver,
        name: str,
        *,
        extra_plugins: list[PluginRef],
        repo: str | None,
        repo_remote: str | None = None,
    ) -> SpawnTarget:
        """Invoke ``resolver.resolve`` passing only the kwargs it accepts."""
        signature = inspect.signature(resolver.resolve)
        kwargs: dict[str, Any] = {}
        if extra_plugins and "extra_plugins" in signature.parameters:
            kwargs["extra_plugins"] = extra_plugins
        if repo is not None:
            if "repo" not in signature.parameters:
                raise ValueError(
                    f"Cross-repo dispatch (repo='{repo}') is not supported by "
                    f"the '{getattr(resolver, 'prefix', '?')}:' resolver."
                )
            kwargs["repo"] = repo
        if repo_remote is not None and "repo_remote" in signature.parameters:
            kwargs["repo_remote"] = repo_remote
        return await resolver.resolve(name, **kwargs)

    async def _related_plugins_for(
        self, resolver: NamespaceResolver, name: str,
    ) -> list[PluginRef]:
        """Related-repo plugins to inject for a dispatch target, or ``[]``."""
        try:
            repo = await self._resolver_target_repo(resolver, name)
            if not repo:
                return []
            from .related_plugins import related_plugins_for_repo

            refs = related_plugins_for_repo(repo)
            if refs:
                log.info(
                    "Injecting %d related-repo plugin(s) for %s (repo=%s): %s",
                    len(refs),
                    name,
                    repo,
                    [ref.source for ref in refs],
                )
            return refs
        except Exception as exc:  # pragma: no cover - defensive
            log.debug("related-repo plugin sourcing failed for %s: %s", name, exc)
            return []

    async def _resolver_target_repo(
        self, resolver: NamespaceResolver, name: str,
    ) -> str | None:
        """Best-effort workspace repo for a resolved target."""
        fn = getattr(resolver, "target_repo", None)
        if fn is None:
            return None
        result = fn(name)
        if inspect.isawaitable(result):
            result = await result
        return result if isinstance(result, str) and result.strip() else None

    async def _resolve_bare(
        self, agent_name: str, *, allow_elevation: bool = True,
    ) -> SpawnTarget:
        """Resolve a bare static/provider agent, routing elevated ones."""
        canonical = self.canonical_agent_name(agent_name) or agent_name
        config = self._agents.get(canonical)
        if config is not None and config.requires_admin and not allow_elevation:
            raise ValueError("This request does not support elevated targets")
        relay = await self._maybe_elevated_relay(canonical)
        if relay is not None:
            return relay
        target = self._resolve_static(canonical)
        if config is not None and config.requires_admin:
            from . import elevated

            if elevated.is_process_elevated():
                return replace(
                    target, elevated=True,
                    local_plugin_preparation=target.type == "local" and target.static_plugin_args is not None,
                )
        return target

    async def _maybe_elevated_relay(
        self, agent_name: str,
    ) -> SpawnTarget | None:
        """Return a sub-daemon relay target for an elevated agent, else None."""
        return await resolve_elevated_relay(self, agent_name)

    async def _gather_bare_candidates(
        self, name: str,
    ) -> list[tuple[str, NamespaceResolver | None, str]]:
        """Find every agent a bare name matches, across static + namespaces."""
        candidates: list[tuple[str, NamespaceResolver | None, str]] = []
        static_name = self.canonical_agent_name(name)
        if static_name:
            candidates.append((static_name, None, static_name))

        lower_name = name.lower()
        for prefix, resolver in self._namespace_resolvers.items():
            if not getattr(resolver, "bare_addressable", True):
                continue
            try:
                infos = await resolver.list()
            except Exception:
                log.warning(
                    "Namespace resolver '%s' failed to list during bare-name "
                    "resolution of '%s'",
                    prefix,
                    name,
                    exc_info=True,
                )
                continue
            for info in infos:
                names = [info.name, *getattr(info, "aliases", [])]
                if any(candidate and candidate.lower() == lower_name for candidate in names):
                    candidates.append((f"{prefix}:{info.name}", resolver, info.name))

        return candidates

    def _own_plugin_args(self, project: str | None, cwd: str | None = None) -> list[str]:
        """``--plugin-dir`` args for the launching repo's own enabled plugins."""
        try:
            from pathlib import Path as _Path

            from .related_plugins import _registry_anchor
            from .repo_own_plugins import repo_plugin_dir_args

            anchor = None
            if project:
                anchor = _registry_anchor(project)
            if anchor is None and cwd:
                anchor = _Path(cwd)
            return repo_plugin_dir_args(anchor)
        except Exception as exc:  # pragma: no cover - defensive
            log.debug("own-plugin arg staging failed: %s", exc)
            return []

    def _related_plugin_args(self, project: str | None) -> list[str]:
        """``--plugin-dir`` args for control-repo-declared related plugins.

        The local-loopback counterpart of ``extra_plugins`` staging for a
        namespace-resolved (``codespace:``/``container:``) target: resolves
        ``related_plugins_for_repo`` against the launching repo's own project
        name, since a local-loopback target shares this machine's filesystem
        and needs no remote staging.
        """
        try:
            from .repo_own_plugins import related_plugin_dir_args

            return related_plugin_dir_args(project)
        except Exception as exc:  # pragma: no cover - defensive
            log.debug("related-plugin arg resolution failed: %s", exc)
            return []

    def _resolve_static(self, agent_name: str) -> SpawnTarget:
        """Resolve via the static / auto-discovered registry."""
        canonical = self.canonical_agent_name(agent_name)
        config = self._agents.get(canonical) if canonical else None
        if not config:
            raise KeyError(f"Agent '{agent_name}' not found in registry")

        if config.managed:
            raise ValueError(
                f"Agent '{agent_name}' is managed (non-spawnable) -- "
                "it cannot be started via agent-bridge transport"
            )

        if config.spawn_command:
            refuse_unless_codespace(config.spawn_command, config.codespace, agent=agent_name)
            return SpawnTarget(
                type="command",
                spawn_command=config.spawn_command,
                codespace=config.codespace,
                env=config.env,
                mcp_servers=config.mcp_servers,
            )

        if not config.host:
            automatic = (
                self._own_plugin_args(config.project, config.cwd)
                + self._related_plugin_args(config.project)
            )
            return SpawnTarget(
                type="local",
                cwd=config.cwd,
                copilot_path=config.copilot_path,
                copilot_args=[*config.copilot_args, *automatic],
                static_plugin_args={"base": list(config.copilot_args), "automatic": automatic},
                local_plugin_preparation=not config.requires_admin,
                env=config.env,
                project=config.project,
                mcp_servers=config.mcp_servers,
                execution_space_key=(
                    self._local_machine.key
                    if self._local_machine and self._local_machine.execution_platform else None
                ),
            )

        machine, alias_env = self._resolve_machine(config.host, config.ssh_environment)
        ssh_env: SshEnvironment | None
        if alias_env:
            ssh_env = alias_env
            if not config.project:
                posix_shells = {"bash", "sh", "zsh", "dash", "fish"}
                if ssh_env.shell not in posix_shells:
                    raise ValueError(
                        f"Agent '{agent_name}' resolved via SSH alias "
                        f"'{config.host}' to environment '{ssh_env.name}' "
                        f"(shell={ssh_env.shell}), but non-binstub SSH "
                        "targets require a POSIX-compatible shell"
                    )
        elif config.project:
            ssh_env = machine.get_ssh_env(config.ssh_environment)
        else:
            ssh_env = machine.get_spawnable_ssh_env(config.ssh_environment)

        if (
            ssh_env
            and self._local_machine
            and machine.key == self._local_machine.key
            and ssh_env.name == self._local_platform
        ):
            log.info(
                "Loopback detected for agent '%s' (machine '%s', env '%s') "
                "-- spawning locally instead of SSH",
                agent_name,
                machine.key,
                ssh_env.name,
            )
            import getpass

            automatic = (
                self._own_plugin_args(config.project, config.cwd)
                + self._related_plugin_args(config.project)
            )
            # Match the actual SSH target's environment-first precedence below.
            # An unset login can still come from SSH alias configuration, so it
            # does not prove the same execution account.
            user = ssh_env.user or config.ssh_user
            return SpawnTarget(
                type="local",
                cwd=config.cwd,
                copilot_path=config.copilot_path,
                copilot_args=[*config.copilot_args, *automatic],
                static_plugin_args={"base": list(config.copilot_args), "automatic": automatic},
                local_plugin_preparation=(
                    not config.requires_admin and user is not None and user == getpass.getuser()
                ),
                env=config.env,
                project=config.project,
                mcp_servers=config.mcp_servers,
                execution_space_key=machine.key if machine.execution_platform else None,
            )

        if not machine.ssh_ready:
            raise ValueError(
                f"Machine '{machine.key}' is not marked as SSH-ready "
                "in the topology (inter-machine SSH is unavailable; only "
                "local loopback dispatch works)"
            )

        if not ssh_env:
            available = [env.name for env in machine.ssh_environments]
            if config.project:
                raise ValueError(
                    f"No SSH environment "
                    f"{repr(config.ssh_environment) + ' ' if config.ssh_environment else ''}"
                    f"for agent '{agent_name}' on '{machine.key}'. "
                    f"Available: {available}"
                )
            posix = [
                env.name
                for env in machine.ssh_environments
                if env.shell in {"bash", "sh", "zsh", "dash", "fish"}
            ]
            raise ValueError(
                f"No suitable SSH environment for agent '{agent_name}' on "
                f"'{machine.key}'. Available: {available}, "
                f"POSIX-compatible: {posix}. "
                "Non-binstub SSH targets require a POSIX-compatible shell."
            )

        auth_hook_dicts = [
            {
                "name": hook.name,
                "local_port": hook.local_port,
                "remote_port": hook.remote_port,
                "env": hook.env,
            }
            for hook in machine.auth_hooks
        ]
        return SpawnTarget(
            type="ssh",
            cwd=config.cwd,
            host=ssh_env.alias,
            user=ssh_env.user or config.ssh_user,
            copilot_path=config.copilot_path,
            copilot_args=config.copilot_args,
            static_plugin_args=(
                {"base": list(config.copilot_args), "automatic": []}
                if not config.requires_admin else None
            ),
            env=config.env,
            project=config.project,
            ssh_shell=ssh_env.shell,
            auth_hooks=auth_hook_dicts,
            mcp_servers=config.mcp_servers,
            execution_space_key=machine.key if machine.execution_platform else None,
        )

    def _is_local_loopback_agent(self, config: AgentConfig) -> bool:
        """True when this agent dispatches via local loopback rather than SSH."""
        if not config.host or not self._local_machine:
            return False
        try:
            machine, forced_env = self._resolve_machine(config.host, config.ssh_environment)
        except ValueError:
            return False
        environment = forced_env or (
            machine.get_ssh_env(config.ssh_environment)
            if config.project
            else machine.get_spawnable_ssh_env(config.ssh_environment)
        )
        return bool(
            machine.key == self._local_machine.key
            and environment
            and environment.name == self._local_platform
        )

    def _agent_to_dict(self, config: AgentConfig) -> dict[str, Any]:
        """Convert an AgentConfig to API-ready dict."""
        spawnable = not config.managed and config.spawnable_as_target
        if config.spawn_command:
            target_type = "command"
        elif config.host and not self._is_local_loopback_agent(config):
            target_type = "ssh"
        else:
            target_type = "local"
        return {
            "name": config.name,
            "display_name": config.display_name or config.name,
            "aliases": list(config.aliases),
            "description": config.description or "",
            "icon": config.icon,
            "managed": config.managed,
            "spawnable_as_target": config.spawnable_as_target,
            "spawnable": spawnable,
            "target_type": target_type,
            "host": config.host or "",
            "machine_key": self.machine_key_for_agent(config),
            "ssh_user": config.ssh_user,
            "ssh_environment": config.ssh_environment,
            "cwd": config.cwd,
            "copilot_path": config.copilot_path,
            "copilot_args": config.copilot_args,
            "worktree_root": config.worktree_root,
            "env": config.env or {},
            "project": config.project,
            "auto_discovered": config.auto_discovered,
            "derived": config.derived,
            "provider": config.provider,
            "worktree_discovery": bool(config.worktree_discovery),
            "supports_worktrees": parse_worktree_capability(config.supports_worktrees),
        }

    async def scan_namespace_async(self, prefix: str) -> list[dict[str, Any]]:
        """Scan one namespace resolver, bounded by
        ``AGENT_BRIDGE_NAMESPACE_LIST_RESOLVER_TIMEOUT``, returning the same
        agent-dict shape ``list_agents_async`` publishes. Raises
        (``asyncio.TimeoutError`` or whatever the resolver itself raises) on
        failure -- the caller decides how to treat that: ``list_agents_async``
        marks the namespace incomplete for *that* call;
        :class:`AgentRosterCache` (3b) marks its cache entry ``FAILED`` and
        retains whatever last-known-good rows it already had, internally."""
        from . import agent_registry as compat

        resolver = self._namespace_resolvers[prefix]
        resolver_timeout = compat._namespace_list_resolver_timeout()
        list_kwargs: dict[str, Any] = {}
        if resolver_timeout > 0:
            params: Mapping[str, inspect.Parameter]
            try:
                params = inspect.signature(resolver.list).parameters
            except (TypeError, ValueError):
                params = {}
            if "timeout" in params:
                list_kwargs["timeout"] = resolver_timeout
        coro = resolver.list(**list_kwargs)
        if resolver_timeout <= 0:
            agents = await coro
        else:
            agents = await asyncio.wait_for(coro, timeout=resolver_timeout)
        return [self._format_namespace_agent(prefix, agent, resolver) for agent in agents]

    def _format_namespace_agent(
        self, prefix: str, agent: Any, resolver: NamespaceResolver,
    ) -> dict[str, Any]:
        return {
            "name": f"{prefix}:{agent.name}",
            "display_name": agent.display_name or agent.name,
            "description": agent.description,
            "icon": agent.icon,
            "aliases": [f"{prefix}:{alias}" for alias in getattr(agent, "aliases", [])],
            "managed": False,
            "spawnable_as_target": True,
            "spawnable": True,
            "target_type": "command",
            "host": "",
            "ssh_user": None,
            "ssh_environment": None,
            "cwd": None,
            "copilot_path": None,
            "copilot_args": [],
            "worktree_root": None,
            "env": {},
            "project": None,
            "auto_discovered": False,
            "provider": prefix,
            "bare_addressable": getattr(resolver, "bare_addressable", True),
            "state": agent.state,
            "supports_worktrees": parse_worktree_capability(
                getattr(agent, "supports_worktrees", None),
            ),
        }

    def list_agents(self, *, project: str | None = None) -> list[dict[str, Any]]:
        """List all agents with metadata for the API."""
        result = []
        for config in self._agents.values():
            if not config.spawnable_as_target:
                continue
            result.append(self._agent_to_dict(config))
        if self.remote_acp_catalog is not None:
            result.extend(self.remote_acp_catalog.rows(project, refresh=False))
        return result

    async def list_agents_async(self, *, project: str | None = None) -> list[dict[str, Any]]:
        """List all agents including namespace-resolved agents.

        A direct, uncached per-call scan of every registered namespace
        resolver -- the pre-3b shape, still used by any caller that doesn't
        go through :class:`AgentRosterCache` (e.g. the daemon's own
        pre-topology-ready placeholder resolver, or a test that exercises
        the resolver directly)."""
        await self.refresh_provider_resolvers_async()
        catalog = self.remote_acp_catalog
        remote_report = getattr(catalog, "contribution_report", None)
        result = (
            await asyncio.to_thread(self.list_agents) if project is None
            else await asyncio.to_thread(self.list_agents, project=project)
        )
        prefixes = list(self._namespace_resolvers.keys())

        listings = await asyncio.gather(
            *(self.scan_namespace_async(prefix) for prefix in prefixes),
            return_exceptions=True,
        )
        incomplete_namespaces: list[str] = []
        for prefix, listing in zip(prefixes, listings):
            if isinstance(listing, asyncio.TimeoutError):
                log.warning(
                    "Namespace resolver '%s' timed out listing agents "
                    "(AGENT_BRIDGE_NAMESPACE_LIST_RESOLVER_TIMEOUT) -- dropped "
                    "from this listing, not blocking the rest",
                    prefix,
                )
                incomplete_namespaces.append(prefix)
                continue
            if isinstance(listing, BaseException):
                log.warning(
                    "Namespace resolver '%s' failed to list agents",
                    prefix,
                    exc_info=listing,
                )
                incomplete_namespaces.append(prefix)
                continue
            result.extend(listing)
        result, remote_changed = reconcile_remote_rows(
            result, catalog, remote_report, self.remote_acp_catalog,
        )
        if remote_changed and "remote-acp" not in incomplete_namespaces:
            incomplete_namespaces.append("remote-acp")
        self._last_incomplete_namespaces = incomplete_namespaces
        return result
