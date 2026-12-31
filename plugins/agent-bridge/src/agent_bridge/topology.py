"""Topology -- parse machines.yaml into typed machine configs.

Reads the multi-machine system's machine topology from machines.yaml and provides
typed access to machine metadata, SSH environments, and readiness state.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from machine_transport import ControlPlaneError, known_environment_label, load_control_plane, normalize_machine_entries
from machine_transport import parse_machines_yaml as parse_machine_entries

log = logging.getLogger("agent-bridge")


class TopologyLoadError(ValueError):
    """A configured topology file is missing or invalid."""


@dataclass
class AuthHook:
    """A connection-time auth forwarding hook.

    Declares a local service port to reverse-forward over SSH,
    environment variables to inject into the remote session, and
    (optionally) scripts to deploy on first connect.
    """

    name: str
    local_port: int
    remote_port: int | None = None  # defaults to local_port
    env: dict[str, str] = field(default_factory=dict)

    @property
    def effective_remote_port(self) -> int:
        return self.remote_port or self.local_port

    def port_forward_arg(self) -> str:
        """Return the SSH -R argument for this hook."""
        return f"-R {self.effective_remote_port}:localhost:{self.local_port}"


@dataclass
class SshEnvironment:
    """A single SSH environment on a machine (e.g. windows, wsl, linux)."""

    name: str
    alias: str
    port: int = 22
    user: str | None = None
    shell: str = "bash"


@dataclass
class MachineConfig:
    """Parsed machine entry from machines.yaml."""

    key: str
    display_name: str
    environment: str = ""
    # Raw OS hostname (COMPUTERNAME) when it differs from ``key`` -- lets a
    # machine be keyed by a stable friendly name while self-detecting on a box
    # whose COMPUTERNAME can't be renamed. Empty means ``key`` is the hostname.
    hostname: str = ""
    role: str = ""
    description: str = ""
    capabilities: list[str] = field(default_factory=list)
    field_terminal: bool = False
    ssh_environments: list[SshEnvironment] = field(default_factory=list)
    ssh_ip: str | None = None
    ssh_ready: bool = False
    auth_hooks: list[AuthHook] = field(default_factory=list)
    alias: str = ""
    execution_platform: str = ""
    physical_host: str = ""
    compatibility_aliases: tuple[str, ...] = ()
    legacy_key: str = ""

    def get_ssh_env(self, env_name: str | None = None) -> SshEnvironment | None:
        """Get an SSH environment by name, or the first available one."""
        if not self.ssh_environments:
            return None
        if env_name:
            return next(
                (e for e in self.ssh_environments if e.name == env_name), None
            )
        # Default: prefer wsl > linux > first available
        for preferred in ("wsl", "linux"):
            env = next(
                (e for e in self.ssh_environments if e.name == preferred), None
            )
            if env:
                return env
        return self.ssh_environments[0]

    def get_spawnable_ssh_env(self, env_name: str | None = None) -> SshEnvironment | None:
        """Get an SSH environment suitable for agent spawning.

        Phase 2 restricts to POSIX shells (bash, sh, zsh). PowerShell
        targets require different remote command construction.
        """
        POSIX_SHELLS = {"bash", "sh", "zsh", "dash", "fish"}
        if env_name:
            env = self.get_ssh_env(env_name)
            if env and env.shell in POSIX_SHELLS:
                return env
            return None
        # Auto-select: first POSIX-shell environment
        for preferred in ("wsl", "linux"):
            env = next(
                (e for e in self.ssh_environments
                 if e.name == preferred and e.shell in POSIX_SHELLS),
                None,
            )
            if env:
                return env
        return next(
            (e for e in self.ssh_environments if e.shell in POSIX_SHELLS), None
        )


def parse_machines_yaml(
    data: dict[str, Any], *, normalize: bool = False,
) -> dict[str, MachineConfig]:
    """Parse raw machines.yaml data into typed MachineConfig objects."""
    machines: dict[str, MachineConfig] = {}
    try:
        entries = parse_machine_entries(
            data, default_ssh_alias_to_key=not normalize, default_ssh_shell="bash",
            keep_unnamed_environments=True, preserve_environment_values=True,
        )
        if normalize:
            entries = normalize_machine_entries(entries)
    except ValueError as exc:
        raise TopologyLoadError(str(exc)) from exc
    metadata = {str(key): value for key, value in data.get("machines", {}).items()}
    for entry in entries.values():
        key = entry.key
        # Shared identities are normalized; Bridge-only metadata stays at the edge.
        mdata = metadata[entry.legacy_key or key]
        ssh_block = mdata.get("ssh") or {}
        source_profiles = [
            env for env in (ssh_block.get("environments") or []) if isinstance(env, dict)
        ]
        if entry.legacy_key:
            source_profiles = [
                env for env in source_profiles
                if known_environment_label(env.get("name")) == entry.execution_platform
            ]
        ssh_envs = [
            SshEnvironment(
                name=env.name,
                alias=key if normalize and "alias" not in source else env.alias,
                port=env.port, user=env.user, shell=env.shell,
            )
            for env, source in zip(entry.ssh_environments, source_profiles, strict=True)
        ]

        # Parse auth hooks
        auth_hooks: list[AuthHook] = []
        auth_block = mdata.get("auth", {})
        for hook_data in auth_block.get("hooks", []):
            auth_hooks.append(AuthHook(
                name=hook_data.get("name", ""),
                local_port=hook_data.get("local_port", 0),
                remote_port=hook_data.get("remote_port"),
                env={str(k): str(v) for k, v in hook_data.get("env", {}).items()},
            ))

        machines[key] = MachineConfig(
            key=key,
            display_name=entry.display_name,
            environment=entry.environment,
            hostname=entry.hostname,
            alias=entry.alias,
            role=entry.role,
            description=entry.description,
            capabilities=entry.capabilities,
            field_terminal=bool(mdata.get("field_terminal", False)),
            ssh_environments=ssh_envs,
            ssh_ip=ssh_block.get("ip"),
            ssh_ready=entry.ssh_ready,
            auth_hooks=auth_hooks,
            execution_platform=entry.execution_platform,
            physical_host=entry.physical_host,
            compatibility_aliases=entry.compatibility_aliases,
            legacy_key=entry.legacy_key,
        )

    return machines


_PLAIN_POWERSHELL_ARGUMENT = re.compile(r"[A-Za-z0-9_./\\:][A-Za-z0-9_./\\:-]*")


def _shell_argument(value: str, *, windows: bool) -> str:
    """Quote ``value`` as one argument: PowerShell single quotes on Windows, else POSIX."""
    if not windows:
        return shlex.quote(value)
    if _PLAIN_POWERSHELL_ARGUMENT.fullmatch(value):
        return value
    return "'" + value.replace("'", "''") + "'"


def retired_machines_yaml_hint(
    path: str | Path, profile: str | None = None, *, windows: bool | None = None,
) -> str:
    """Explain how to replace a saved path to a retired ``.github/machines.yaml``.

    Returns an empty string for any other path. Bridge profiles store the absolute
    path chosen at adoption, so moving the file leaves the saved path dangling.
    The suggested re-adopt command is quoted for the local shell: PowerShell when
    ``windows`` (default: this host is Windows), otherwise a POSIX shell.
    """
    p = Path(path).expanduser()
    if p.name != "machines.yaml" or p.parent.name != ".github":
        return ""
    if windows is None:
        windows = os.name == "nt"
    repo = p.parent.parent
    target = repo / ".agent-worktrees" / "machines.yaml"  # marketplace-isolation: allow registry
    repo_arg = _shell_argument(repo.as_posix(), windows=windows)
    profile_arg = _shell_argument(profile, windows=windows) if profile else "<profile>"
    return (
        f"; .github/machines.yaml is no longer supported. Move the file to "
        f"{target.as_posix()}, then re-adopt the profile with `agent-bridge config adopt "
        f"--repo {repo_arg} --profile {profile_arg}` (re-adoption "
        "replaces the profile, so re-apply any default_copilot_args, default_env or "
        "agents_config it set) or change the profile's machines_yaml in the agent-bridge "
        "config.yaml to the new path"
    )


def load_machines_yaml(
    path: str | Path, *, strict: bool = False,
) -> dict[str, MachineConfig]:
    """Load and parse a machines.yaml file."""
    p = Path(path).expanduser()
    if not p.exists():
        message = f"machines.yaml not found at {p}{retired_machines_yaml_hint(p)}"
        if strict:
            raise TopologyLoadError(message)
        log.warning(message)
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
        machines = parse_machines_yaml(data, normalize=True)
        log.info("Loaded %d machines from %s", len(machines), p)
        return machines
    except (OSError, yaml.YAMLError, AttributeError, TypeError, ValueError) as exc:
        message = f"failed to parse machines.yaml at {p}: {exc}"
        if strict:
            raise TopologyLoadError(message) from exc
        log.error(message)
        return {}


def load_control_plane_project(path: str | Path) -> str | None:
    """Select only the executable harness, retaining legacy declarations."""
    p = Path(path).expanduser()
    if not p.exists():
        return None
    try:
        declaration = load_control_plane(p)
    except ControlPlaneError as exc:
        raise TopologyLoadError(str(exc)) from exc
    return declaration.harness if declaration else None
