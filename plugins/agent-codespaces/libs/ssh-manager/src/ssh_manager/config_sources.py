"""Pluggable SSH configuration sources.

Each ConfigSource provides SSH connection parameters for a specific type
of target (static machine, CodeSpace, etc.). The ConnectionManager uses
these to establish and refresh ControlMaster connections.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from typing import Iterator, Mapping, Protocol, Sequence, runtime_checkable

from .process import redirected_ssh_env


@dataclass(frozen=True)
class SSHConfig:
    """SSH connection parameters produced by a ConfigSource."""

    host_alias: str  # SSH target name (e.g., "borealis", "cs.fluffy-parakeet.org/repo")
    hostname: str | None = None  # resolved hostname (if different from alias)
    user: str | None = None
    port: int | None = None
    identity_file: str | None = None
    proxy_command: str | None = None
    config_file: str | None = None  # path to SSH config file (for -F flag)
    extra_options: dict[str, str] = field(default_factory=dict)
    effective_config: tuple[tuple[str, str], ...] = field(
        default_factory=tuple,
        repr=False,
    )
    # Environment pinned by the config source (e.g. a CodeSpace's owning gh
    # account via GH_TOKEN). Every SSH subprocess for this target must use it:
    # on Windows the ProxyCommand child (``gh cs ssh --stdio``) inherits it, and
    # falling back to the ambient account 404s when that account doesn't own
    # the CodeSpace. Never part of identity, equality or repr (it may hold a token).
    process_env: Mapping[str, str] | None = field(
        default=None, compare=False, repr=False, hash=False,
    )

    @property
    def ssh_target(self) -> str:
        """The SSH target string (user@host or just host)."""
        if self.user:
            return f"{self.user}@{self.host_alias}"
        return self.host_alias

    @property
    def connection_identity(self) -> str:
        """Stable normalized key for the complete connection configuration.

        Used by ConnectionManager to determine if an existing master
        connection matches the requested configuration. The digest includes
        every SSH-routing input but does not expose paths, proxy commands, or
        option values when used as an internal registry key.
        """
        def _path(value: str | None) -> str:
            if not value:
                return ""
            return os.path.normcase(os.path.normpath(os.path.expanduser(value)))

        normalized: object
        if self.effective_config:
            normalized = self.effective_config
        else:
            normalized = {
                "config_file": _path(self.config_file),
                "extra_options": sorted(
                    (str(key).strip().casefold(), str(value).strip())
                    for key, value in self.extra_options.items()
                ),
                "host": (self.hostname or self.host_alias).strip().casefold(),
                "identity_file": _path(self.identity_file),
                "port": int(self.port or 22),
                "proxy_command": (self.proxy_command or "").strip(),
                "user": (self.user or "").strip(),
            }
        encoded = json.dumps(
            normalized, ensure_ascii=True, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


def ssh_option(config: SSHConfig, name: str) -> str | None:
    """Read one declared SSH option with command-line option precedence."""
    for key, value in config.extra_options.items():
        if key.casefold() == name.casefold():
            return str(value)
    for key, value in config.effective_config:
        if key.casefold() == name.casefold():
            return str(value)
    return None


@runtime_checkable
class ConfigSource(Protocol):
    """Protocol for pluggable SSH config providers.

    Implementations provide SSH configuration for a specific target type.
    The ConnectionManager calls get_ssh_config() to obtain connection
    parameters and refresh() when reconnection is needed (e.g., after
    a CodeSpace restart refreshes its SSH config).
    """

    def get_ssh_config(self) -> SSHConfig:
        """Return SSH config for this source's target."""
        ...

    def refresh(self) -> SSHConfig:
        """Re-generate config (e.g., after target restart).

        May perform expensive operations like shelling out to `gh`.
        Called on reconnect, not on every command.
        """
        ...


class SSHProfileResolutionError(RuntimeError):
    """OpenSSH could not resolve the selected profile's effective configuration."""


def _no_window_flags() -> int:
    if sys.platform == "win32":
        return subprocess.CREATE_NO_WINDOW
    return 0


# ssh(1) options that take a value, either attached or as the next word.
_SSH_VALUE_OPTIONS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")


def client_options(args: Sequence[str]) -> Iterator[tuple[str, str | None]]:
    """Each option flag of an ``ssh`` command line, with its value if it takes one.

    ``args`` follows the executable. Like OpenSSH, options are read before the
    destination and again after it, up to the first remote-command word,
    unless ``--`` preceded the destination; a ``--`` after the destination also
    ends them. An option taking a value consumes the rest of its word or the
    next word (``None`` when the command line ends first), so a value is never
    read as a flag.
    """
    index, destination_seen = 0, False
    while index < len(args):
        word = args[index]
        index += 1
        if word == "--":
            return
        if not word.startswith("-") or word == "-":
            if destination_seen:
                return
            destination_seen = True
            continue
        for offset, flag in enumerate(word[1:], start=1):
            if flag not in _SSH_VALUE_OPTIONS:
                yield flag, None
                continue
            value: str | None = word[offset + 1:]
            if not value:
                value = args[index] if index < len(args) else None
                index += 1
            yield flag, value
            break


def _requests_config_dump(options: Sequence[str]) -> bool:
    """Whether the client options already include ``-G``, alone or combined."""
    return any(flag == "G" for flag, _value in client_options(options))


def resolve_effective_config(
    argv: Sequence[str],
    *,
    env: Mapping[str, str] | None,
    timeout: float | None,
    cwd: str | None = None,
) -> tuple[tuple[str, str], ...]:
    """The configuration OpenSSH resolves for a complete client ``argv``.

    ``argv`` is the client's own command line -- executable, options,
    destination and any remote command; ``ssh -G`` prints the configuration
    that exact invocation would use, without connecting. Keys are lowercased.
    Raises :class:`SSHProfileResolutionError` when OpenSSH cannot resolve it.
    """
    if not argv:
        raise SSHProfileResolutionError("No SSH client command line to resolve")
    if _requests_config_dump(argv[1:]):
        raise SSHProfileResolutionError(
            "The SSH client command line to resolve already requests -G"
        )
    proc = subprocess.run(
        [argv[0], "-G", *argv[1:]],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
        env=env,
        timeout=timeout,
        cwd=cwd,
        creationflags=_no_window_flags(),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip()
        raise SSHProfileResolutionError(
            detail or f"ssh -G exited {proc.returncode}"
        )

    resolved: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        key, separator, value = line.partition(" ")
        if not separator or key.casefold() == "host":
            continue
        resolved.append((key.casefold(), value.strip()))
    if not resolved:
        raise SSHProfileResolutionError("ssh -G returned no effective configuration")
    return tuple(resolved)


class SSHProfileSource:
    """ConfigSource that reads from the local SSH config.

    For static machines defined in ~/.ssh/config. The host_alias is
    the SSH config Host entry (e.g., "borealis", "atlas-core-wsl").
    All connection details (hostname, user, port, key, proxy) are
    resolved by OpenSSH from the config file.
    ``resolve_timeout`` optionally bounds the local ``ssh -G`` subprocess;
    omitted callers retain the existing unbounded configuration-read policy.
    ``ssh_executable`` and ``resolve_cwd`` bind that read to the actual
    transport's selected client and local working directory.
    ``resolve_args`` preserves complete native arguments for a configuration
    reselection instead of reconstructing their profile semantics.
    """

    def __init__(
        self,
        host_alias: str,
        user: str | None = None,
        port: int | None = None,
        config_file: str | None = None,
        resolve_timeout: float | None = None,
        ssh_executable: str | None = None,
        resolve_cwd: str | None = None,
        process_env: Mapping[str, str] | None = None,
        resolve_args: Sequence[str] | None = None,
        low_integrity: bool = False,
    ) -> None:
        if type(low_integrity) is not bool:
            raise ValueError("low_integrity must be a boolean")
        self._host_alias = host_alias
        self._user = user
        self._port = port
        self._config_file = config_file
        self._ssh_executable = ssh_executable
        self._resolve_timeout = resolve_timeout
        self._resolve_cwd = resolve_cwd
        self._process_env = process_env
        self._resolve_args = tuple(resolve_args) if resolve_args is not None else None
        self._low_integrity = low_integrity
        self._cached_config: SSHConfig | None = None
        self._cache_lock = threading.Lock()

    def get_ssh_config(self) -> SSHConfig:
        if self._low_integrity:
            raise NotImplementedError(
                "low_integrity SSHProfileSource requires get_ssh_config_async()"
            )
        with self._cache_lock:
            if self._cached_config is None:
                self._cached_config = SSHConfig(
                    host_alias=self._host_alias,
                    user=self._user,
                    port=self._port,
                    config_file=self._config_file,
                    effective_config=self._resolve_effective_config(),
                    process_env=self._process_env,
                )
            return self._cached_config

    def refresh(self) -> SSHConfig:
        # Static profiles don't change -- just return current config
        return self.get_ssh_config()

    async def get_ssh_config_async(self) -> SSHConfig:
        """Resolve a fresh snapshot with cancellation-joined native probe custody."""
        from .profile_probe import capture

        argv = self._resolution_arguments()
        if _requests_config_dump(argv[1:]):
            raise SSHProfileResolutionError(
                "The SSH client command line to resolve already requests -G"
            )
        if self._low_integrity:
            result = await capture(
                [argv[0], "-G", *argv[1:]], timeout=self._resolve_timeout,
                cwd=self._resolve_cwd, environment=self._process_env,
                low_integrity=True,
            )
        else:
            result = await capture(
                [argv[0], "-G", *argv[1:]], timeout=self._resolve_timeout,
                cwd=self._resolve_cwd, environment=self._process_env,
            )
        return SSHConfig(
            host_alias=self._host_alias, user=self._user, port=self._port,
            config_file=self._config_file, process_env=self._process_env,
            effective_config=self._parse_effective_config(result),
        )

    def _resolution_arguments(self) -> list[str]:
        ssh = self._ssh_executable or shutil.which("ssh")
        if not ssh:
            raise SSHProfileResolutionError("OpenSSH client executable `ssh` is not available")
        args = [ssh]
        if self._resolve_args is not None:
            args.extend(self._resolve_args)
        else:
            if self._config_file:
                args.extend(["-F", self._config_file])
            if self._port:
                args.extend(["-p", str(self._port)])
            if self._user:
                args.extend(["-l", self._user])
            args.append(self._host_alias)
        return args

    def _resolve_effective_config(self) -> tuple[tuple[str, str], ...]:
        """Resolve the routing identity OpenSSH will actually use."""
        return resolve_effective_config(
            self._resolution_arguments(),
            env=redirected_ssh_env(self._process_env, windows=sys.platform == "win32"),
            timeout=self._resolve_timeout,
            cwd=self._resolve_cwd,
        )

    @staticmethod
    def _parse_effective_config(proc: subprocess.CompletedProcess[str]) -> tuple[tuple[str, str], ...]:
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip()
            raise SSHProfileResolutionError(
                detail or f"ssh -G exited {proc.returncode}"
            )

        resolved: list[tuple[str, str]] = []
        for line in proc.stdout.splitlines():
            key, separator, value = line.partition(" ")
            if not separator or key.casefold() == "host":
                continue
            resolved.append((key.casefold(), value.strip()))
        if not resolved:
            raise SSHProfileResolutionError("ssh -G returned no effective configuration")
        return tuple(resolved)
