"""Read static profile and workspace transports without launch-plugin discovery."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .agent_registry import AgentResolver
    from .agent_registry_common import AgentConfig
    from .topology import MachineConfig, SshEnvironment


def _resolved(
    resolver: AgentResolver, config: AgentConfig,
) -> tuple[str, str | None, MachineConfig | None, SshEnvironment | None] | None:
    if config.managed or config.spawn_command:
        return None
    if not config.host or resolver._is_local_loopback_agent(config):
        return "local", None, getattr(resolver, "_local_machine", None), None
    environment: SshEnvironment | None
    try:
        if config.project:
            machine, environment = resolver.resolve_ssh_environment(
                config.host, config.ssh_environment,
            )
        else:
            machine, environment = resolver._resolve_machine(config.host, config.ssh_environment)
            if environment is not None:
                if environment.shell not in {"bash", "sh", "zsh", "dash", "fish"}:
                    return None
            else:
                environment = machine.get_spawnable_ssh_env(config.ssh_environment)
    except (KeyError, ValueError):
        return None
    if environment is None:
        return None
    return "ssh", environment.alias, machine, environment


def configured_identity(
    resolver: AgentResolver, config: AgentConfig,
) -> tuple[str, str | None] | None:
    """Read a loaded source's transport without workspace or route admission."""
    selected = _resolved(resolver, config)
    return (selected[0], selected[1]) if selected is not None else None


def configured_binding(resolver: AgentResolver, config: AgentConfig) -> tuple[object, ...] | None:
    """Keep the loaded execution-space, endpoint and effective login binding private."""
    selected = _resolved(resolver, config)
    if selected is None:
        return None
    kind, host, machine, environment = selected
    if kind == "local":
        return kind, getattr(machine, "key", None), getattr(resolver, "_local_platform", None)
    if machine is None or environment is None:
        return None
    return (
        kind, machine.key, environment.name, host, environment.user or config.ssh_user,
        environment.port, environment.shell,
    )


def profile_identity(resolver: AgentResolver, owner: str) -> tuple[str, str | None] | None:
    """Retain configured identity independently of workspace and route admission."""
    config = resolver.agents.get(owner)
    return configured_identity(resolver, config) if config is not None else None


def assignment_transport(resolver: AgentResolver, owner: str) -> dict[str, str | None] | None:
    """Compare retained login scope internally; projection omits these transport fields."""
    config = resolver.agents.get(owner)
    selected = _resolved(resolver, config) if config is not None else None
    if selected is None or config is None:
        return None
    environment = selected[3]
    return {
        "type": selected[0], "host": selected[1],
        "user": (environment.user or config.ssh_user) if environment is not None else None,
    }


def identity(resolver: AgentResolver, owner: str) -> tuple[str, str | None] | None:
    """Keep the workspace contract's project eligibility and route-readiness gates."""
    config = resolver.agents.get(owner)
    if config is None or not config.project:
        return None
    selected = _resolved(resolver, config)
    if selected is None:
        return None
    machine = selected[2]
    ready = selected[0] == "local" or machine is not None and machine.ssh_ready
    return (selected[0], selected[1]) if ready else None
