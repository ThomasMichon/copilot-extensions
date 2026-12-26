"""Agent registry -- parse agent configs and resolve to spawn targets."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from configuration_context import RepositoryContextRequired

from .agent_registry_common import (
    AgentConfig,
    AgentRegistryLoadError,
    AmbiguousAgentError,
    NamespaceAgentInfo,
    _NAMESPACE_LIST_DEFAULT_TTL,
    _NAMESPACE_LIST_OFF,
    _NAMESPACE_LIST_RESOLVER_DEFAULT_TIMEOUT,
    _NAMESPACE_LIST_RESOLVER_TIMEOUT_ENV,
    _NAMESPACE_LIST_TTL_ENV,
    _PROJECTS_YAML_DEFAULT,
    _REPOS_YAML_DEFAULT,
    _normalize_repo_basename,
)
from .agent_registry_namespace import (
    CliNamespaceResolver,
    NamespaceResolver,
    RestrictedCliNamespaceResolver,
    _NS_BAD_STATE_EXIT,
    _NS_NOT_FOUND_EXIT,
)
from .agent_registry_relay import (
    FileTokenAuthorizer,
    FileTokenValidator,
    _apply_relay_profile,
    _register_provider_relay,
    _relay_profile_via_cli,
    _relay_source_by_name,
    register_credential_sources,
)
from .agent_registry_resolver import AgentResolver
from .agent_registry_topology import (
    _effective_spawn_defaults as _effective_spawn_defaults_impl,
    _enrich_local_agents as _enrich_local_agents_impl,
    _find_covering_agent as _find_covering_agent_impl,
    _load_related_entries as _load_related_entries_impl,
    _match_machine_shortname as _match_machine_shortname_impl,
    _short_machine_agent_name as _short_machine_agent_name_impl,
    _split_repo_venue as _split_repo_venue_impl,
    derive_topology_agents as _derive_topology_agents_impl,
    discover_local_agents as _discover_local_agents_impl,
    infer_control_plane_project as _infer_control_plane_project_impl,
    load_agent_registry as _load_agent_registry_impl,
    load_elevated_projects as _load_elevated_projects_impl,
    load_local_repos as _load_local_repos_impl,
    parse_agent_registry as _parse_agent_registry_impl,
)
from .topology import MachineConfig, SshEnvironment
from .transport import PluginRef, SpawnTarget

log = logging.getLogger("agent-bridge")

def parse_agent_registry(*args: Any, **kwargs: Any) -> dict[str, AgentConfig]:
    """Compatibility wrapper for the historical root import path."""
    return _parse_agent_registry_impl(*args, **kwargs)


def load_agent_registry(*args: Any, **kwargs: Any) -> dict[str, AgentConfig]:
    """Compatibility wrapper for the historical root import path."""
    return _load_agent_registry_impl(*args, **kwargs)


def discover_local_agents(*args: Any, **kwargs: Any) -> dict[str, AgentConfig]:
    """Compatibility wrapper for the historical root import path."""
    return _discover_local_agents_impl(*args, **kwargs)


def load_elevated_projects(*args: Any, **kwargs: Any) -> set[str]:
    """Compatibility wrapper for the historical root import path."""
    return _load_elevated_projects_impl(*args, **kwargs)


def _enrich_local_agents(*args: Any, **kwargs: Any) -> None:
    """Compatibility wrapper for the historical root import path."""
    return _enrich_local_agents_impl(*args, **kwargs)


def _find_covering_agent(*args: Any, **kwargs: Any) -> str | None:
    """Compatibility wrapper for the historical root import path."""
    return _find_covering_agent_impl(*args, **kwargs)


def _short_machine_agent_name(*args: Any, **kwargs: Any) -> str:
    """Compatibility wrapper for the historical root import path."""
    return _short_machine_agent_name_impl(*args, **kwargs)


def _match_machine_shortname(*args: Any, **kwargs: Any) -> MachineConfig | None:
    """Compatibility wrapper for the historical root import path."""
    return _match_machine_shortname_impl(*args, **kwargs)


def _split_repo_venue(*args: Any, **kwargs: Any) -> tuple[str | None, str]:
    """Compatibility wrapper for the historical root import path."""
    return _split_repo_venue_impl(*args, **kwargs)


def _load_related_entries(*args: Any, **kwargs: Any) -> list[tuple[str, list[str], str]]:
    """Compatibility wrapper for the historical root import path."""
    return _load_related_entries_impl(*args, **kwargs)


def load_local_repos(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
    """Compatibility wrapper for the historical root import path."""
    return _load_local_repos_impl(*args, **kwargs)


def infer_control_plane_project(*args: Any, **kwargs: Any) -> str | None:
    """Compatibility wrapper for the historical root import path."""
    return _infer_control_plane_project_impl(*args, **kwargs)


def derive_topology_agents(*args: Any, **kwargs: Any) -> dict[str, AgentConfig]:
    """Compatibility wrapper for the historical root import path."""
    return _derive_topology_agents_impl(*args, **kwargs)


def _effective_spawn_defaults(*args: Any, **kwargs: Any) -> tuple[list[str], dict[str, str]]:
    """Compatibility wrapper for the historical root import path."""
    return _effective_spawn_defaults_impl(*args, **kwargs)


def _namespace_list_resolver_timeout() -> float:
    """Resolve the per-resolver ``list()`` timeout from the environment."""
    raw = str(os.environ.get(_NAMESPACE_LIST_RESOLVER_TIMEOUT_ENV, "")).strip().lower()
    if raw in _NAMESPACE_LIST_OFF:
        return 0.0
    if not raw:
        return _NAMESPACE_LIST_RESOLVER_DEFAULT_TIMEOUT
    try:
        value = float(raw)
        return value if value > 0 else 0.0
    except ValueError:
        return _NAMESPACE_LIST_RESOLVER_DEFAULT_TIMEOUT


def _namespace_list_ttl() -> float:
    """Resolve the namespace-list cache TTL from the environment."""
    raw = str(os.environ.get(_NAMESPACE_LIST_TTL_ENV, "")).strip().lower()
    if raw in _NAMESPACE_LIST_OFF:
        return 0.0
    if not raw:
        return _NAMESPACE_LIST_DEFAULT_TTL
    try:
        value = float(raw)
        return value if value > 0 else 0.0
    except ValueError:
        return _NAMESPACE_LIST_DEFAULT_TTL


def _detect_platform() -> str:
    """Detect the local platform: 'windows', 'wsl', or 'linux'."""
    if sys.platform == "win32":
        return "windows"
    try:
        with open("/proc/version") as handle:
            if "microsoft" in handle.read().lower():
                return "wsl"
    except OSError:
        pass
    return "linux"


def _observed_hostnames(hostname: str) -> list[str]:
    """The OS hostname, then its first DNS label (e.g. ``host.local`` -> ``host``)."""
    names = [hostname]
    short = hostname.split(".", 1)[0]
    if short and short.casefold() != hostname.casefold():
        names.append(short)
    return names


def _detect_local_machine(
    machines: dict[str, MachineConfig],
    local_execution_space: str | None = None,
) -> tuple[MachineConfig | None, str]:
    """Match the local hostname to a machine in topology.

    The full OS hostname is tried first; its first DNS label is a fallback only
    when the full spelling matches nothing, so an mDNS/FQDN hostname such as
    ``box.local`` still finds a registry entry keyed ``box``.
    """
    import socket

    from machine_transport import (
        AmbiguousMachineError, entry_physical_host, find_machine_entry,
        is_local_machine,
    )

    hostname = socket.gethostname()
    spellings = _observed_hostnames(hostname)
    platform = _detect_platform()
    scoped = any(machine.execution_platform for machine in machines.values())
    if local_execution_space is not None:
        selected = machines.get(local_execution_space)
        if selected is None:
            raise ValueError("local_execution_space does not name a canonical registered key")
        if scoped and not selected.execution_platform:
            raise ValueError("local_execution_space must select a registered execution space in a scoped topology")
        if selected.execution_platform and selected.execution_platform != platform:
            raise ValueError("local_execution_space does not match this daemon's execution platform")
        return selected, platform
    if scoped:
        families: set[str] = set()
        observed = hostname.casefold()
        for spelling in spellings:
            observed = spelling.casefold()
            families = {
                entry_physical_host(entry).casefold()
                for entry in machines.values()
                if observed == (entry.hostname or entry_physical_host(entry)).casefold()
            }
            if families:
                spellings = [spelling]
                break
        candidates = [
            entry for entry in machines.values()
            if entry.execution_platform == platform
            and entry_physical_host(entry).casefold() in families
            and (not entry.hostname or entry.hostname.casefold() == observed)
        ]
        if len(candidates) > 1:
            raise AmbiguousMachineError(
                f"Observed hostname {hostname!r} has ambiguous {platform} entries; "
                "configure local_execution_space"
            )
        if candidates:
            return candidates[0], platform
        machines = {
            key: entry for key, entry in machines.items()
            if not entry.execution_platform
            and entry_physical_host(entry).casefold() in families
            and (not entry.hostname or entry.hostname.casefold() == observed)
        }

    for index, spelling in enumerate(spellings):
        try:
            machine_config = find_machine_entry(machines, spelling, reject_ambiguous=True)
        except ValueError as exc:
            log.error("Cannot determine local machine: %s", exc)
            return None, platform
        if machine_config is None:
            continue
        declared = machine_config.hostname.casefold()
        if index and declared and declared not in {hostname.casefold(), spelling.casefold()}:
            continue  # A fallback label never claims an entry declaring another host.
        if is_local_machine(
            machine_config.key, config_machine="", load_entries=lambda: machines,
            real_hostname=spelling,
        ):
            return machine_config, platform
        return None, platform
    return None, platform


def resolve_repo_remote(repo: str) -> str | None:
    """Resolve a logical repo name to its git remote URL."""
    try:
        import yaml
    except ImportError:
        log.debug("pyyaml not available -- cannot resolve repo remote")
        return None

    from .install_paths import worktrees_registry_dir

    override = os.environ.get("AGENT_WORKTREES_REPOS_YAML")
    repos_path = (
        Path(override).expanduser()
        if override
        else worktrees_registry_dir() / "repos.yaml"
    )
    if not repos_path.exists():
        log.debug("repos.yaml not found at %s -- no repo remote", repos_path)
        return None

    try:
        data = yaml.safe_load(repos_path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        log.warning("Failed to parse repos.yaml at %s: %s", repos_path, exc)
        return None

    repos = data.get("repos")
    if not isinstance(repos, dict):
        return None

    entry = repos.get(repo)
    if not isinstance(entry, dict):
        want = _normalize_repo_basename(repo)
        for key, value in repos.items():
            if not isinstance(value, dict):
                continue
            if _normalize_repo_basename(str(key)) == want:
                entry = value
                break
    if not isinstance(entry, dict):
        log.debug("repo '%s' not in repos registry %s", repo, repos_path)
        return None

    remote = entry.get("remote")
    return str(remote) if isinstance(remote, str) and remote.strip() else None


def _agent_worktrees_bin() -> str | None:
    """Resolve the local ``agent-worktrees`` binstub, or None."""
    exe = shutil.which("agent-worktrees")  # marketplace-isolation: allow legacy-compatibility
    if exe:
        return exe
    base = Path.home() / ".local" / "bin"
    candidates = ("agent-worktrees.cmd", "agent-worktrees") if os.name == "nt" else ("agent-worktrees",)
    for candidate in candidates:
        path = base / candidate
        if path.exists():
            return str(path)
    return None


@dataclass(frozen=True)
class _ResolverInputs:
    config: Any
    local_repos: list[dict[str, Any]]


def build_resolver(cfg: Any) -> AgentResolver | None:
    """Build an AgentResolver from config profiles + local discovery."""
    prepared = cfg if isinstance(cfg, _ResolverInputs) else None
    if prepared is not None:
        cfg = prepared.config
    from .topology import (
        TopologyLoadError,
        load_control_plane_project,
        load_machines_yaml,
    )

    all_machines: dict[str, MachineConfig] = {}
    all_agents: dict[str, AgentConfig] = {}
    topology_errors: list[str] = []
    loaded_profiles = []

    for profile_name, profile in cfg.topologies.items():
        if not profile.machines_yaml:
            if profile.agents_config:
                agents_path = Path(profile.agents_config).expanduser()
                try:
                    all_agents.update(load_agent_registry(agents_path, strict=True))
                except AgentRegistryLoadError as exc:
                    topology_errors.append(f"{profile_name}: {exc}")
            else:
                topology_errors.append(
                    f"{profile_name}: no machines_yaml or agents_config configured"
                )
            continue
        try:
            machines = load_machines_yaml(profile.machines_yaml, strict=True)
        except TopologyLoadError as exc:
            topology_errors.append(f"{profile_name}: {exc}")
            continue
        for key, entry in machines.items():
            previous = all_machines.get(key)
            if previous and previous.execution_platform != entry.execution_platform:
                raise TopologyLoadError(
                    f"{profile_name}: execution-space key {key!r} has conflicting platforms"
                )
        all_machines.update(machines)
        loaded_profiles.append((profile_name, profile, machines))

    if any(entry.execution_platform for entry in all_machines.values()):
        folded: dict[str, str] = {}
        for key in all_machines:
            previous_key = folded.setdefault(key.casefold(), key)
            if previous_key != key:
                raise TopologyLoadError(
                    "execution-space keys must be unique without regard to case "
                    f"across topology profiles: {previous_key!r}, {key!r}"
                )

    from .execution_identity import resolve_execution_space

    selector = resolve_execution_space(cfg, all_machines)
    combined_local, local_platform = _detect_local_machine(all_machines, selector)
    local_key = combined_local.key if combined_local else None
    local_identity = (local_key, local_platform)
    local_repos = prepared.local_repos if prepared is not None else load_local_repos()
    for profile_name, profile, machines in loaded_profiles:
        if profile.agents_config:
            agents_path = Path(profile.agents_config).expanduser()
            try:
                all_agents.update(load_agent_registry(agents_path, strict=True))
            except AgentRegistryLoadError as exc:
                topology_errors.append(f"{profile_name}: {exc}")
        cp_project = load_control_plane_project(profile.machines_yaml)
        cp_source = "machines.yaml"
        if not cp_project:
            cp_project = infer_control_plane_project(local_repos, profile.machines_yaml)
            cp_source = "repos.yaml (agent flag)"
        if cp_project:
            log.info("Control-plane project '%s' (from %s)", cp_project, cp_source)
        repo_root = Path(profile.machines_yaml).expanduser().resolve().parent
        related = _load_related_entries(repo_root)
        local_machine = machines.get(local_key) if local_key is not None else None
        from .config import load_repo_bridge_config, _repo_config_layers

        try:
            repo_cfg = load_repo_bridge_config(repo_root)
        except RepositoryContextRequired:
            # A machines.yaml outside any adopted repository has no repository
            # configuration to honor. Report it instead of failing every resolver
            # build, which left the daemon never topology-ready.
            if _repo_config_layers(repo_root):
                raise
            topology_errors.append(
                f"{profile_name}: {repo_root} is not inside an adopted repository; "
                "repository bridge configuration was skipped. Adopt a machines.yaml "
                "kept in its repository."
            )
            repo_cfg = None
        eff_copilot_args, eff_env = _effective_spawn_defaults(profile, repo_cfg)
        derived = derive_topology_agents(
            machines,
            cp_project,
            related,
            local_machine,
            local_platform,
            local_repos,
            load_elevated_projects(),
            default_copilot_args=eff_copilot_args,
            default_env=eff_env,
        )
        for name, agent in derived.items():
            all_agents.setdefault(name, agent)

    discovered = discover_local_agents()
    if discovered and all_machines:
        _enrich_local_agents(
            discovered, all_machines, resolved_local_identity=local_identity,
        )
    for name, agent in discovered.items():
        if name in all_agents:
            log.debug(
                "Skipping auto-discovered agent '%s' -- explicit entry exists",
                name,
            )
            continue
        covering = _find_covering_agent(
            agent, all_agents, all_machines, resolved_local_identity=local_identity,
        )
        if covering:
            log.info(
                "Suppressing auto-discovered agent '%s' -- registry agent "
                "'%s' covers this project on the local machine",
                name,
                covering,
            )
        else:
            all_agents[name] = agent

    from .agent_registry_topology import local_inventory_sources

    resolver = (
        AgentResolver(
            all_agents,
            all_machines,
            topology_errors=topology_errors,
            resolved_local_identity=local_identity,
        )
        if all_machines or all_agents or topology_errors else None
    )
    inventory_sources = local_inventory_sources(
        local_repos, local_platform, all_agents, resolver=resolver,
    )
    if resolver is None and inventory_sources:
        resolver = AgentResolver({}, {}, resolved_local_identity=local_identity)
    if resolver is not None:
        resolver.inventory_sources = inventory_sources
        log.info(
            "Resolver built: %d machines, %d agents (%d derived, %d auto-discovered)",
            len(all_machines),
            len(all_agents),
            sum(1 for agent in all_agents.values() if agent.derived),
            sum(1 for agent in all_agents.values() if agent.auto_discovered),
        )
        _register_namespace_resolvers(resolver)
        return resolver

    log.info("No topology profiles or local agents found")
    return None


def daemon_resolver(cfg: Any) -> AgentResolver:
    """Resolver for the long-running daemon -- ALWAYS returns one."""
    from .local_session_catalog import read_repository_inventory

    if cfg is None:
        from .models import ServiceConfig

        cfg = ServiceConfig()
    inventory_error = False
    try:
        repos = read_repository_inventory()
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        log.warning("Local repository inventory unavailable: %s", type(error).__name__)
        repos = []
        inventory_error = True
    resolver = build_resolver(_ResolverInputs(cfg, repos))
    if resolver is None:
        resolver = AgentResolver({}, {})
        _register_namespace_resolvers(resolver)
    resolver.repository_inventory_unavailable = inventory_error
    from .remote_acp_catalog import RemoteAcpCatalog
    from .remote_acp_auth import RemoteCredentialPolicy

    resolver.remote_acp_catalog = RemoteAcpCatalog(
        cfg.remote_acp, bindings=cfg.remote_acp_bindings,
        check_auth=RemoteCredentialPolicy(cfg.remote_acp_auth_sources).bind,
    )
    resolver.remote_acp_catalog.apply(resolver.remote_acp_catalog.discover())
    return resolver


def _register_namespace_resolvers(resolver: AgentResolver) -> None:
    """Register namespace resolvers: declarative providers + built-in ``admin:``."""
    resolver.refresh_provider_resolvers(force=True)
    try:
        from .admin_resolver import AdminResolver

        resolver.register_namespace_resolver(cast(NamespaceResolver, AdminResolver(resolver)))
        log.info("Registered admin: namespace resolver")
    except Exception:
        log.warning(
            "Failed to register admin: namespace resolver",
            exc_info=True,
        )


__all__ = [
    "AgentConfig",
    "AgentRegistryLoadError",
    "AgentResolver",
    "AmbiguousAgentError",
    "CliNamespaceResolver",
    "FileTokenAuthorizer",
    "FileTokenValidator",
    "NamespaceAgentInfo",
    "NamespaceResolver",
    "PluginRef",
    "RestrictedCliNamespaceResolver",
    "SpawnTarget",
    "SshEnvironment",
    "_NS_BAD_STATE_EXIT",
    "_NS_NOT_FOUND_EXIT",
    "_NAMESPACE_LIST_DEFAULT_TTL",
    "_NAMESPACE_LIST_OFF",
    "_NAMESPACE_LIST_RESOLVER_DEFAULT_TIMEOUT",
    "_NAMESPACE_LIST_RESOLVER_TIMEOUT_ENV",
    "_NAMESPACE_LIST_TTL_ENV",
    "_PROJECTS_YAML_DEFAULT",
    "_REPOS_YAML_DEFAULT",
    "_agent_worktrees_bin",
    "_apply_relay_profile",
    "_detect_local_machine",
    "_detect_platform",
    "_effective_spawn_defaults",
    "_enrich_local_agents",
    "_find_covering_agent",
    "_load_related_entries",
    "_match_machine_shortname",
    "_namespace_list_resolver_timeout",
    "_namespace_list_ttl",
    "_normalize_repo_basename",
    "_register_provider_relay",
    "_register_namespace_resolvers",
    "_relay_profile_via_cli",
    "_relay_source_by_name",
    "_short_machine_agent_name",
    "_split_repo_venue",
    "build_resolver",
    "daemon_resolver",
    "derive_topology_agents",
    "discover_local_agents",
    "infer_control_plane_project",
    "load_agent_registry",
    "load_elevated_projects",
    "load_local_repos",
    "MachineConfig",
    "parse_agent_registry",
    "register_credential_sources",
    "resolve_repo_remote",
]
