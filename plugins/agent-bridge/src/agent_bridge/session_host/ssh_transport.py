"""Far-side Session Host transport for POSIX machine-mesh SSH targets.

A mesh SSH target (``SpawnTarget(type="ssh", host=<alias>)``) can host its
Session Host on the far machine instead of the bridge machine, exactly like a
CodeSpace or trusted container: :class:`CodeSpaceSpawner` ships the bundle,
launches it detached under ``setsid nohup``, reads the Host's authority file,
and dials it through a dedicated ``ssh -N -L`` forward. This module supplies
the boundary-specific pieces for the ``"ssh"`` boundary:

* :class:`MeshSshTransport` -- a :class:`RemoteTransport` over ssh-manager,
  resolving the alias through the same ``ssh -G`` profile the mesh launch uses.
* :func:`far_side_ssh_supported` -- whether a target can use a far-side Host.
* :func:`plan_ssh_auth_hooks` -- maps auth hooks onto Session Host relay
  supervisors and child environment.
* :func:`build_ssh_spawner` / :func:`ssh_spawner_from_endpoint` -- launch-time
  and restart-time spawner construction.

Lifetime: neither the launch nor the forward depends on the bridge's
ControlMaster. The Host is started with ``setsid nohup ... &`` and survives the
launching channel; the ``-L`` forward and credential-relay supervisors run as
their own ``ssh -N`` processes with multiplexing forced off
(``ControlMaster=no``, ``ControlPath=none``). The transport's master only
carries short control commands (bundle copy, preflight, launch, authority
reads), so closing it -- or restarting the bridge -- leaves the Host running
and reattachable from its endpoint descriptor.

Stop and recovery never signal a far-side PID (see :mod:`.ssh_spawner`):
explicit stop asks the Host to terminate its child over a nonce-authenticated
attach and verifies exit with a read-only probe; anything uncertain is
reported as inconclusive and keeps the record and target ownership.
"""

from __future__ import annotations

import asyncio
import posixpath
import shlex
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from remote_login_shell import POSIX_LOGIN_SHELLS
from ssh_manager import ConnectionManager, SSHConfig, SSHProfileSource, get_default_manager

from .endpoints import ssh_config_from_endpoint

if TYPE_CHECKING:
    from ..spawn_target import SpawnTarget
    from .ssh_spawner import MeshSshSpawner

#: Per-user bundle/log directory below the remote home. Mesh machines can be
#: multi-user, so a shared ``/tmp`` directory would let another local account
#: block or replace the bundle this bridge then executes.
REMOTE_DIR_SUFFIX = ".cache/agent-bridge/session-host"
_KEY_PREFIX = "session-host-ssh:"
_WINDOWS_SHELLS = frozenset({"pwsh", "powershell", "cmd"})


class MeshSshTransport:
    """OpenSSH :class:`RemoteTransport` into one machine-mesh SSH alias."""

    boundary = "ssh"

    def __init__(
        self,
        host_alias: str,
        *,
        user: str | None = None,
        port: int | None = None,
        config_file: str | None = None,
        reverse_forwards: Iterable[str] | None = None,
        manager: ConnectionManager | None = None,
        source: Any | None = None,
    ) -> None:
        if not host_alias:
            raise ValueError("mesh SSH Session Host requires a host alias")
        self._config = SSHConfig(
            host_alias=host_alias, user=user, port=port, config_file=config_file,
        )
        self._source = source or SSHProfileSource(
            host_alias=host_alias, user=user, port=port, config_file=config_file,
        )
        self._manager = manager or get_default_manager()
        # A key distinct from the interactive mesh path's alias key: sharing it
        # would make ensure_connected tear down that master's -R forwards. The
        # complete connection identity (port, config file, ...) keeps two
        # transports for the same alias but different machines off one master.
        self._key = _transport_key(self._config)
        self._reverse_forwards = list(reverse_forwards or [])
        self._home_dir: str | None = None
        #: Launch directory, recorded in the endpoint for restart-time spawners.
        self.remote_dir: str | None = None

    @property
    def host_alias(self) -> str:
        return self._config.host_alias

    async def run(
        self,
        command: str,
        *,
        timeout: float = 60.0,
        input_bytes: bytes | None = None,
    ) -> tuple[int, str, str]:
        """Run ``command`` on the far side; raises when the host is unreachable."""
        # ensure_connected is idempotent and replaces a dead master, so a
        # long-lived recovery transport keeps working across master loss.
        await self._manager.ensure_connected(self._key, self._source, [])
        result = await self._manager.exec_command(
            self._key, command, timeout=timeout, input_bytes=input_bytes,
        )
        return result.exit_code, result.stdout, result.stderr

    async def run_script(
        self, script: str, *, timeout: float = 60.0,
    ) -> tuple[int, str, str]:
        """Run a POSIX shell script fed over stdin rather than argv."""
        return await self.run("sh -s", timeout=timeout, input_bytes=script.encode())

    async def path_exists(self, remote_path: str) -> bool:
        _rc, out, _err = await self.run(
            f"test -f {shlex.quote(remote_path)} && echo __EXISTS__ || true",
            timeout=30.0,
        )
        return "__EXISTS__" in (out or "")

    async def home_dir(self) -> str:
        if self._home_dir is not None:
            return self._home_dir
        rc, out, err = await self.run('printf "%s" "$HOME"', timeout=30.0)
        home = (out or "").strip()
        if rc != 0 or not home.startswith("/"):
            raise RuntimeError(
                f"Could not resolve remote home for {self.host_alias}: {err or out}"
            )
        self._home_dir = home
        self._pin_resolved_user()
        return home

    def _pin_resolved_user(self) -> None:
        """Record the ``ssh -G`` login user in the endpoint configuration.

        The routing is unchanged (OpenSSH already resolves that user); pinning
        it keeps a restarted bridge's endpoint on the same login.
        """
        if self._config.user:
            return
        resolved = getattr(self._source.get_ssh_config(), "effective_config", ())
        user = next((value for key, value in resolved if key == "user"), None)
        if user:
            self._config = replace(self._config, user=user)

    async def push_file(self, local_path: str, remote_path: str) -> None:
        """Atomically install ``local_path`` as a private (0600) far-side file."""
        parent = shlex.quote(posixpath.dirname(remote_path))
        temporary = shlex.quote(f"{remote_path}.tmp.")
        command = (
            f"umask 077 && mkdir -p {parent} && chmod 700 {parent} && "
            f"tmp={temporary}$$ && cat > \"$tmp\" && chmod 600 \"$tmp\" && "
            f"mv -f \"$tmp\" {shlex.quote(remote_path)} || "
            "{ rc=$?; rm -f \"$tmp\"; exit $rc; }"
        )
        payload = await asyncio.to_thread(Path(local_path).read_bytes)
        rc, out, err = await self.run(command, timeout=180.0, input_bytes=payload)
        if rc != 0:
            raise RuntimeError(
                f"mesh Session Host bundle copy to {self.host_alias} failed "
                f"(rc={rc}): {err or out}"
            )

    def ssh_config(self) -> SSHConfig:
        """Alias-level config; each ``ssh -N`` forward resolves the profile itself."""
        return self._config

    def endpoint_extra(self) -> dict[str, Any]:
        extra: dict[str, Any] = {"mesh_host": self.host_alias}
        if self.remote_dir:
            extra["remote_dir"] = self.remote_dir
        return extra

    def reverse_forwards(self) -> list[str]:
        return list(self._reverse_forwards)


def _shell(target: SpawnTarget) -> str:
    return (getattr(target, "ssh_shell", None) or "bash").strip().lower()


def far_side_ssh_supported(target: SpawnTarget) -> bool:
    """Whether ``target`` can run its Session Host on the far machine.

    True only for an unelevated ``ssh`` target with a host alias whose remote
    shell is a documented POSIX login shell, and whose auth hooks can all ride
    credential-relay supervisors. Windows shells, unknown shells, elevated
    targets and other target kinds keep a bridge-machine Host.
    """
    if getattr(target, "type", None) != "ssh" or not getattr(target, "host", None):
        return False
    if getattr(target, "elevated", False):
        return False
    if getattr(target, "codespace", None) or getattr(target, "container", None):
        return False
    shell = _shell(target)
    if shell in _WINDOWS_SHELLS or shell not in POSIX_LOGIN_SHELLS:
        return False
    return not any(
        _forwards_non_relay_port(hook) for hook in getattr(target, "auth_hooks", None) or []
    )


def _forwards_non_relay_port(hook: Mapping[str, Any]) -> bool:
    from ..transport import RELAY_HOOK_NAME

    return bool(hook.get("local_port")) and hook.get("name") != RELAY_HOOK_NAME


def ssh_remote_child_argv(command: str, target: SpawnTarget) -> list[str]:
    """Wrap the mesh child command in the target's POSIX login shell."""
    shell = _shell(target)
    if shell not in POSIX_LOGIN_SHELLS:
        raise ValueError(f"far-side SSH Session Host does not support shell {shell!r}")
    return [shell, "-lc", command]


@dataclass(frozen=True)
class SshAuthPlan:
    """How resolved auth hooks map onto a far-side Session Host launch."""

    reverse_forwards: tuple[str, ...] = ()
    env: Mapping[str, str] | None = None
    dead_ports: tuple[int, ...] = ()
    unsupported_hooks: tuple[str, ...] = ()


def plan_ssh_auth_hooks(
    hooks: Iterable[Mapping[str, Any]],
    *,
    port_alive: Callable[[int], bool] | None = None,
) -> SshAuthPlan:
    """Map effective auth hooks to relay ``-R`` specs plus child environment.

    ``hooks`` should already be resolved to the live relay port (the mesh
    launch's ``_effective_auth_hooks``). Session Host relay supervisors speak
    the credential-relay protocol and bind ``<port>:127.0.0.1:<port>``, so only
    the credential-relay hook with matching ports can ride them; any other
    port-forwarding hook is reported in ``unsupported_hooks`` so the caller
    can keep a bridge-machine Host. Hook environment is returned for the
    caller to embed in the child command, since the Host does not forward the
    spawn ``env``.
    """
    from ..transport import RELAY_HOOK_NAME

    if port_alive is None:
        from ..transport import _check_port_alive
        port_alive = _check_port_alive
    specs: list[str] = []
    env: dict[str, str] = {}
    dead: list[int] = []
    unsupported: list[str] = []
    for hook in hooks:
        name = str(hook.get("name") or "unknown")
        env.update({str(k): str(v) for k, v in (hook.get("env") or {}).items()})
        local_port = int(hook.get("local_port") or 0)
        remote_port = int(hook.get("remote_port") or local_port)
        if not local_port:
            continue
        if name != RELAY_HOOK_NAME or remote_port != local_port:
            unsupported.append(name)
        elif not port_alive(local_port):
            dead.append(local_port)
        else:
            spec = f"{local_port}:127.0.0.1:{local_port}"
            if spec not in specs:
                specs.append(spec)
    return SshAuthPlan(tuple(specs), env, tuple(dead), tuple(unsupported))


def _spawner(
    transport: MeshSshTransport,
    remote_dir: str,
    *,
    ready_timeout: float,
    unexpected_reap_seconds: float,
    active_reap_seconds: float,
    require_relay_ready: bool = False,
    relay_ready_timeout: float | None = None,
) -> MeshSshSpawner:
    from .ssh_spawner import MeshSshSpawner

    return MeshSshSpawner(
        transport,
        remote_dir=remote_dir,
        ready_timeout=ready_timeout,
        unexpected_reap_seconds=unexpected_reap_seconds,
        active_reap_seconds=active_reap_seconds,
        require_relay_ready=require_relay_ready,
        relay_ready_timeout=relay_ready_timeout,
    )


async def build_ssh_spawner(
    target: SpawnTarget,
    *,
    ready_timeout: float = 120.0,
    unexpected_reap_seconds: float = 60.0,
    active_reap_seconds: float = 0.0,
    reverse_forwards: Iterable[str] | None = None,
    require_relay_ready: bool = False,
    relay_ready_timeout: float | None = None,
    transport: MeshSshTransport | None = None,
) -> MeshSshSpawner:
    """Build the far-side Session Host spawner for a POSIX mesh SSH target.

    Resolves the remote home over SSH (raising ``ConnectionError`` or
    ``TimeoutError`` when the machine is unreachable) so the bundle and logs
    live in a per-user ``0700`` directory. ``reverse_forwards`` are
    credential-relay specs from :func:`plan_ssh_auth_hooks`.
    """
    if not far_side_ssh_supported(target):
        raise ValueError("target does not support a far-side SSH Session Host")
    transport = transport or MeshSshTransport(
        str(target.host), reverse_forwards=reverse_forwards,
    )
    home = await transport.home_dir()
    transport.remote_dir = f"{home.rstrip('/')}/{REMOTE_DIR_SUFFIX}"
    return _spawner(
        transport,
        transport.remote_dir,
        ready_timeout=ready_timeout,
        unexpected_reap_seconds=unexpected_reap_seconds,
        active_reap_seconds=active_reap_seconds,
        require_relay_ready=require_relay_ready,
        relay_ready_timeout=relay_ready_timeout,
    )


def _connection_key(config: SSHConfig) -> str:
    # connection_identity normalizes an unset port to 22, but an unset port
    # lets the SSH profile choose (for example 2222) while an explicit 22
    # overrides it: those can be different machines, so keep them apart.
    port = "profile" if config.port is None else str(int(config.port))
    return f"{config.connection_identity}:port={port}"


def _transport_key(config: SSHConfig) -> str:
    return f"{_KEY_PREFIX}{config.ssh_target}:{_connection_key(config)}"


def _endpoint_connection(endpoint: Mapping[str, Any]) -> dict[str, Any]:
    ssh = endpoint.get("ssh") or {}
    return {
        "user": ssh.get("user"),
        "port": ssh.get("port"),
        "config_file": ssh.get("config_file"),
    }


def ssh_transport_from_endpoint(
    endpoint: Mapping[str, Any], *, manager: ConnectionManager | None = None,
) -> MeshSshTransport:
    """Rebuild the mesh transport recorded in a ``kind="ssh"`` endpoint."""
    if endpoint.get("kind") != "ssh":
        raise ValueError("endpoint is not a mesh SSH Session Host endpoint")
    ssh = endpoint.get("ssh") or {}
    transport = MeshSshTransport(
        str(ssh.get("host_alias") or ""),
        reverse_forwards=[str(spec) for spec in endpoint.get("reverse_forwards") or []],
        manager=manager,
        **_endpoint_connection(endpoint),
    )
    transport.remote_dir = endpoint.get("remote_dir") or None
    return transport


def ssh_recovery_group_key(record: Any) -> str | None:
    """Recovery group for a v2 mesh SSH Host record, else ``None``."""
    endpoint = getattr(record, "endpoint", None) or {}
    if (
        getattr(record, "boundary", None) != "ssh"
        or endpoint.get("kind") != "ssh"
        or not (getattr(record, "extra", None) or {}).get("remote_authority_v2")
        or not (endpoint.get("ssh") or {}).get("host_alias")
        or not endpoint.get("remote_dir")
    ):
        return None
    # Records share an inspecting spawner only when they name the same machine
    # connection (alias, user, raw port selection, config file, ...) and launch
    # directory; grouping by alias alone could classify one Host by another's
    # machine.
    identity = _connection_key(ssh_config_from_endpoint(dict(endpoint)))
    return f"ssh:{identity}:{endpoint['remote_dir']}"


def ssh_spawner_from_endpoint(
    endpoint: Mapping[str, Any],
    *,
    ready_timeout: float = 120.0,
    unexpected_reap_seconds: float = 60.0,
    active_reap_seconds: float = 0.0,
    manager: ConnectionManager | None = None,
) -> MeshSshSpawner:
    """Spawner for restart-time authority inspection of a mesh SSH Host.

    Rebuilt from the endpoint alone (no I/O until used), so a restarted bridge
    can classify, reattach or retire the Host without its original target.
    """
    transport = ssh_transport_from_endpoint(endpoint, manager=manager)
    if not transport.remote_dir:
        raise ValueError("mesh SSH Session Host endpoint lacks its remote_dir")
    return _spawner(
        transport,
        transport.remote_dir,
        ready_timeout=ready_timeout,
        unexpected_reap_seconds=unexpected_reap_seconds,
        active_reap_seconds=active_reap_seconds,
    )
