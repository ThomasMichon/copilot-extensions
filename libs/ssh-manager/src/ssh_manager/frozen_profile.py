"""Frozen SSH profiles: one vetted ``ssh -G`` view that every process runs.

OpenSSH evaluates its configuration again whenever an ``ssh`` process starts:
a ``Match exec`` block, an ``Include`` or an edit to ``~/.ssh/config`` can
change what a later process does after a caller has checked it. A ProxyJump
hop is worse: it runs a separate ``ssh`` client that reads the profile on its
own, beyond any option the outer command line sets.

:func:`freeze_ssh_config` resolves a config's complete client command line
once (``ssh -G``), refuses a route that cannot be held to that view (a
``ProxyJump``, a ``ProxyCommand`` or a tunnel device) or that adds any
forwarding, writes the resolved options to a private file and returns the
config with that file as its ``-F``. With ``-F``, OpenSSH reads neither
``~/.ssh/config`` nor the system configuration, so the vetted options are the
ones that run: nothing is evaluated again. Command-line ``-o`` options still
win over the file, so a caller's own control, keepalive and forward options
keep their meaning; forwards are added on the command line, never by the file.

The file is written from the parsed ``(keyword, value)`` pairs and must
resolve back to exactly the same view; anything that does not survive that
round trip is refused rather than run differently.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import sys
from dataclasses import replace
from pathlib import Path

from .config_sources import SSHConfig, SSHProfileResolutionError, resolve_effective_config
from .process import redirected_ssh_env

#: Overrides where frozen profiles live (default ``~/.ssh-manager/frozen``).
FROZEN_DIR_ENV = "SSH_MANAGER_FROZEN_DIR"
#: Resolved keywords that open a forward; a frozen profile carries none.
FORWARD_KEYWORDS = frozenset({"localforward", "remoteforward", "dynamicforward"})
#: Resolved keywords whose route runs other programs or ssh clients.
PROXY_KEYWORDS = frozenset({"proxyjump", "proxycommand"})


class UnsupportedSSHRouteError(SSHProfileResolutionError):
    """The profile routes through a proxy or tunnel device: it cannot be frozen."""


class SSHProfileForwardingError(SSHProfileResolutionError):
    """The profile adds forwarding, which a frozen profile never carries."""


def frozen_dir() -> Path:
    override = os.environ.get(FROZEN_DIR_ENV, "").strip()
    return Path(override) if override else Path.home() / ".ssh-manager" / "frozen"


def freeze_ssh_config(
    config: SSHConfig, *, timeout: float | None, ssh_executable: str | None = None,
) -> SSHConfig:
    """``config`` resolved once and pinned to a private ``-F`` file.

    Raises :class:`UnsupportedSSHRouteError` for a ``ProxyJump``,
    ``ProxyCommand`` or tunnel device, :class:`SSHProfileForwardingError` when
    the resolved view opens any forward, and
    :class:`SSHProfileResolutionError` when OpenSSH cannot resolve it, the
    file cannot be stored privately or does not resolve back to the same
    view. Messages are value-free except the resolver's own (``ssh -G``
    stderr), which callers redact.
    """
    ssh = ssh_executable or shutil.which("ssh")
    if not ssh:
        raise SSHProfileResolutionError("OpenSSH client executable `ssh` is not available")
    env = redirected_ssh_env(config.process_env, windows=sys.platform == "win32")
    resolved = resolve_effective_config(_argv(ssh, config), env=env, timeout=timeout)
    _require_frozen_route(resolved)
    try:
        path = _store("".join(f"{key} {value}\n" for key, value in resolved))
    except OSError:
        path = None
    if path is None:
        # Raised outside the handler: the OSError names local paths.
        raise SSHProfileResolutionError("the frozen ssh profile could not be stored privately")
    frozen = replace(config, config_file=str(path), effective_config=resolved)
    if resolve_effective_config(_argv(ssh, frozen), env=env, timeout=timeout) != resolved:
        raise SSHProfileResolutionError("the frozen ssh profile does not resolve the same way")
    return frozen


def _argv(ssh: str, config: SSHConfig) -> list[str]:
    args = [ssh]
    if config.config_file:
        args += ["-F", config.config_file]
    if config.port:
        args += ["-p", str(config.port)]
    if config.identity_file:
        args += ["-i", config.identity_file]
    for key, value in config.extra_options.items():
        args += ["-o", f"{key}={value}"]
    args.append(config.ssh_target)
    return args


def _require_frozen_route(resolved: tuple[tuple[str, str], ...]) -> None:
    keys = {key for key, _value in resolved}
    values = dict(resolved)
    if any(values.get(key, "none").casefold() != "none" for key in PROXY_KEYWORDS & keys):
        raise UnsupportedSSHRouteError("the ssh profile routes through a proxy")
    if values.get("tunnel", "false").casefold() not in ("false", "no"):
        raise UnsupportedSSHRouteError("the ssh profile requests a tunnel device")
    if FORWARD_KEYWORDS & keys:
        raise SSHProfileForwardingError("the ssh profile adds forwarding")


def _store(text: str) -> Path:
    """Write ``text`` once, user-only, named by its digest; reuse a verified copy."""
    data = text.encode("utf-8")
    directory = frozen_dir()
    directory.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        # Opened without following a link, so the mode set and checked is the
        # directory's own.
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fchmod(fd, 0o700)
            _require_private(fd, dir_expected=True)
        finally:
            os.close(fd)
    path = directory / f"{hashlib.sha256(data).hexdigest()}.conf"
    if _matches(path, data):
        return path
    temp = directory / f".{path.name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(temp, flags | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temp, path)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    if not _matches(path, data):
        raise PermissionError("the frozen ssh profile was replaced")
    return path


def _matches(path: Path, data: bytes) -> bool:
    """Whether ``path`` is our own private regular file holding exactly ``data``."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as handle:
        if sys.platform != "win32":
            _require_private(handle.fileno(), dir_expected=False)
        return handle.read(len(data) + 1) == data


def _require_private(fd: int, *, dir_expected: bool) -> None:
    if sys.platform == "win32":
        return
    status = os.fstat(fd)
    kind = stat.S_ISDIR if dir_expected else stat.S_ISREG
    if not kind(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
        # An OSError: :func:`freeze_ssh_config` reports it value-free.
        raise PermissionError("the frozen ssh profile store is not private")
