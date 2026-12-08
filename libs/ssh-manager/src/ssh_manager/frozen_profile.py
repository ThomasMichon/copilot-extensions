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
A frozen config is marked: :func:`freeze_ssh_config` records the store
directory it wrote the file to (``SSHConfig.frozen_store``), and only a
marked config is treated as frozen (:func:`is_frozen_config`), never one whose
``-F`` merely looks like a stored file. Every ``ssh`` process started for a
marked config passes :func:`require_frozen_argv` on its final command line,
which refuses a proxy, ``Match``, ``Include``, tunnel device, backgrounding
(``-f``) or second ``-F`` added there, and a ``-F`` that is no longer the
stored file. That check reads the recorded store, never the home directory.

The file is written from the parsed ``(keyword, value)`` pairs and must
resolve back to exactly the same view; anything that does not survive that
round trip is refused rather than run differently.

The store is one fixed per-user directory, ``~/.ssh-manager/frozen`` under the
real home directory, with no override. OpenSSH reopens the file by path, so
every directory on that path must be one no other account can replace: owned
by this account or root, and not group or world writable unless sticky; none
may be a symbolic link. Freezing is refused on Windows, where the POSIX modes
do not make the store private, until the store's access control lists are
checked.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from .config_sources import (
    SSHConfig,
    SSHProfileResolutionError,
    client_options,
    resolve_effective_config,
)
from .process import redirected_ssh_env

#: Resolved keywords that open a forward; a frozen profile carries none.
FORWARD_KEYWORDS = frozenset({"localforward", "remoteforward", "dynamicforward"})
#: Resolved keywords whose route runs other programs or ssh clients.
PROXY_KEYWORDS = frozenset({"proxyjump", "proxycommand"})
#: Keywords ``ssh -G`` prints as one unquoted path or socket; written back
#: quoted when the value holds whitespace. List keywords (``UserKnownHostsFile``
#: and the like) print their entries space-joined and are written verbatim.
QUOTED_KEYWORDS = frozenset({
    "certificatefile", "controlpath", "identityagent", "identityfile",
    "pkcs11provider", "revokedhostkeys", "securitykeyprovider", "xauthlocation",
})
_STORE_NAME = re.compile(r"[0-9a-f]{64}\.conf")
#: A ``-o`` option a frozen route accepts: a bare keyword, then ``=`` or
#: whitespace, then its value. Quoting or escaping the keyword (which OpenSSH
#: would undo) is refused rather than read differently from OpenSSH.
_OPTION = re.compile(r"\s*([A-Za-z0-9]+)(?:\s*=\s*|\s+)(.*)", re.DOTALL)


class UnsupportedSSHRouteError(SSHProfileResolutionError):
    """The profile routes through a proxy or tunnel device: it cannot be frozen."""


class UnsupportedSSHPlatformError(UnsupportedSSHRouteError):
    """Frozen profiles are refused on Windows until the store is ACL-checked."""


class SSHProfileForwardingError(SSHProfileResolutionError):
    """The profile adds forwarding, which a frozen profile never carries."""


def frozen_dir() -> Path:
    """The fixed per-user store, ``~/.ssh-manager/frozen`` under the real home."""
    return Path(os.path.realpath(Path.home())) / ".ssh-manager" / "frozen"


def is_frozen_config(config: SSHConfig) -> bool:
    """Whether ``config`` is a frozen profile, marked by :func:`freeze_ssh_config`.

    Decided by the marker (``SSHConfig.frozen_store``) alone: an ordinary
    config whose ``-F`` is merely named like a stored file is not one, and a
    frozen config whose ``-F`` was replaced still is (and
    :func:`require_frozen_argv` refuses it).
    """
    return config.frozen_store is not None


def freeze_ssh_config(
    config: SSHConfig,
    *,
    timeout: float | None,
    ssh_executable: str | None = None,
    resolved: tuple[tuple[str, str], ...] | None = None,
) -> SSHConfig:
    """``config`` resolved once, pinned to a private ``-F`` file and marked frozen.

    ``resolved`` is ``config``'s own ``ssh -G`` view when the caller already
    has it (``SSHProfileSource`` resolves exactly that command line): it is
    vetted and stored instead of resolving the profile again, so what the
    caller read and what runs come from one evaluation. Either way the stored
    file must resolve back to exactly that view.

    Raises :class:`UnsupportedSSHPlatformError` on Windows before running
    anything, :class:`UnsupportedSSHRouteError` for a ``ProxyJump``,
    ``ProxyCommand`` (the config's own ``proxy_command`` included) or tunnel
    device, :class:`SSHProfileForwardingError` when the resolved view opens
    any forward, and :class:`SSHProfileResolutionError` when OpenSSH cannot
    resolve it, the file cannot be stored privately or does not resolve back
    to the same view. ``timeout`` bounds the whole freeze: its ``ssh -G``
    runs share it, and running out raises ``subprocess.TimeoutExpired``.
    Messages are value-free except the resolver's own (``ssh -G`` stderr, and
    the command line a timeout carries), which callers redact.
    """
    if sys.platform == "win32":
        raise UnsupportedSSHPlatformError(
            "frozen ssh profiles are unsupported on Windows until the store is ACL-checked"
        )
    if _selects_proxy(config.proxy_command):
        raise UnsupportedSSHRouteError("the ssh config sets a proxy command")
    deadline = None if timeout is None else time.monotonic() + timeout
    ssh = ssh_executable or shutil.which("ssh")
    if not ssh:
        raise SSHProfileResolutionError("OpenSSH client executable `ssh` is not available")
    env = redirected_ssh_env(config.process_env, windows=False)
    if resolved is None:
        resolved = resolve_effective_config(_argv(ssh, config), env=env, timeout=timeout)
    _require_frozen_route(resolved)
    text = "".join(_line(key, value) for key, value in resolved)
    try:
        path = _store(text)
    except OSError:
        path = None
    if path is None:
        # Raised outside the handler: the OSError names local paths.
        raise SSHProfileResolutionError("the frozen ssh profile could not be stored privately")
    remaining = None if deadline is None else deadline - time.monotonic()
    if remaining is not None and remaining <= 0:
        raise subprocess.TimeoutExpired("ssh -G", timeout or 0.0)
    frozen = replace(
        config, config_file=str(path), effective_config=resolved,
        frozen_store=str(path.parent),
    )
    if resolve_effective_config(_argv(ssh, frozen), env=env, timeout=remaining) != resolved:
        raise SSHProfileResolutionError("the frozen ssh profile does not resolve the same way")
    return frozen


def require_frozen_argv(args: Sequence[str], config: SSHConfig) -> None:
    """Refuse a final ``ssh`` command line that could leave ``config``'s frozen view.

    ``args`` starts with the executable. ``config`` must be marked frozen
    (:func:`is_frozen_config`) with its ``-F`` still a stored file in the
    store it was frozen into, and set no proxy command. The command line must
    name that file as its only ``-F`` and add no ``ProxyJump``/``ProxyCommand``
    (``-J`` included) other than ``none``, no ``Match`` or ``Include``, no
    tunnel device (``-w``, ``Tunnel``) and no backgrounding (``-f``,
    ``ForkAfterAuthentication``); every ``-o`` must be a bare keyword and its
    value. Options are read as OpenSSH reads them, after the destination too
    (:func:`~.config_sources.client_options`). Only the recorded store is
    compared, so this touches no file system. Raises a value-free
    :class:`UnsupportedSSHRouteError`.
    """
    if not _stored(config):
        raise UnsupportedSSHRouteError("the ssh command does not run a frozen profile")
    if _selects_proxy(config.proxy_command):
        raise UnsupportedSSHRouteError("the ssh config sets a proxy command")
    files: list[str | None] = []
    for flag, value in client_options(list(args[1:])):
        if flag == "F":
            files.append(value)
        elif flag == "w" or (flag == "J" and _selects_proxy(value or "")):
            raise UnsupportedSSHRouteError("the ssh command adds a proxy or tunnel")
        elif flag == "f":
            raise UnsupportedSSHRouteError("the ssh command runs in the background")
        elif flag == "o":
            _require_frozen_option(value or "")
    if files != [config.config_file]:
        raise UnsupportedSSHRouteError("the ssh command does not run only its frozen profile")


def _stored(config: SSHConfig) -> bool:
    """Whether ``config`` is marked frozen and its ``-F`` is still a stored file."""
    if config.frozen_store is None or not config.config_file:
        return False
    path = Path(config.config_file)
    return (
        path.parent == Path(config.frozen_store)
        and _STORE_NAME.fullmatch(path.name) is not None
    )


def _require_frozen_option(option: str) -> None:
    match = _OPTION.fullmatch(option)
    if match is None:
        raise UnsupportedSSHRouteError("the ssh command adds an option it cannot vet")
    key, value = match[1].casefold(), match[2].strip()
    if key in ("match", "include"):
        raise UnsupportedSSHRouteError("the ssh command adds configuration")
    if key in PROXY_KEYWORDS and _selects_proxy(value):
        raise UnsupportedSSHRouteError("the ssh command adds a proxy or tunnel")
    if key == "tunnel" and value.casefold() not in ("no", "false"):
        raise UnsupportedSSHRouteError("the ssh command adds a proxy or tunnel")
    if key == "forkafterauthentication" and value.casefold() not in ("no", "false"):
        raise UnsupportedSSHRouteError("the ssh command runs in the background")


def _selects_proxy(value: str | None) -> bool:
    text = (value or "").strip()
    return bool(text) and text.casefold() != "none"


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
    if any(_selects_proxy(values.get(key)) for key in PROXY_KEYWORDS & keys):
        raise UnsupportedSSHRouteError("the ssh profile routes through a proxy")
    if values.get("tunnel", "false").casefold() not in ("false", "no"):
        raise UnsupportedSSHRouteError("the ssh profile requests a tunnel device")
    if FORWARD_KEYWORDS & keys:
        raise SSHProfileForwardingError("the ssh profile adds forwarding")


def _line(key: str, value: str) -> str:
    """One profile line; a single path holding whitespace is written quoted."""
    if key in QUOTED_KEYWORDS and any(char.isspace() for char in value):
        if any(char in value for char in '"\\\r\n'):
            raise SSHProfileResolutionError("the ssh profile cannot be written back verbatim")
        return f'{key} "{value}"\n'
    return f"{key} {value}\n"


def _store(text: str) -> Path:
    """Write ``text`` once, user-only, named by its digest; reuse a verified copy."""
    if sys.platform == "win32":
        raise UnsupportedSSHPlatformError("the frozen ssh profile store is POSIX-only")
    data = text.encode("utf-8")
    name = f"{hashlib.sha256(data).hexdigest()}.conf"
    directory = frozen_dir()
    fd = _open_store(directory)
    try:
        if _matches(fd, name, data):
            return directory / name
        temp = f".{name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        handle_fd = os.open(temp, flags, 0o600, dir_fd=fd)
        try:
            with os.fdopen(handle_fd, "wb") as handle:
                handle.write(data)
            os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            try:
                os.unlink(temp, dir_fd=fd)
            except FileNotFoundError:
                pass
            raise
        if not _matches(fd, name, data):
            raise PermissionError("the frozen ssh profile was replaced")
        return directory / name
    finally:
        os.close(fd)


def _open_store(directory: Path) -> int:
    """The store directory, opened by walking ``directory`` from ``/``.

    Each component is opened without following a link, so a symbolic link
    anywhere on the path is refused, and every directory above the store must
    be one no other account can replace (:func:`_require_trusted`). Missing
    components are created user-only; one that appears first is opened and
    checked like any other. The store itself is made and checked user-only.
    """
    if sys.platform == "win32":
        raise UnsupportedSSHPlatformError("the frozen ssh profile store is POSIX-only")
    if not directory.is_absolute() or len(directory.parts) < 2:
        raise PermissionError("the frozen ssh profile store is not an absolute path")
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for name in directory.parts[1:]:
            _require_trusted(fd)
            parent = fd
            fd = _open_component(parent, name)
            os.close(parent)
        os.fchmod(fd, 0o700)
        _require_private(fd, dir_expected=True)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_component(parent: int, name: str) -> int:
    if sys.platform == "win32":
        raise UnsupportedSSHPlatformError("the frozen ssh profile store is POSIX-only")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        return os.open(name, flags, dir_fd=parent)
    except FileNotFoundError:
        pass
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    return os.open(name, flags, dir_fd=parent)


def _require_trusted(fd: int) -> None:
    if sys.platform == "win32":
        raise UnsupportedSSHPlatformError("the frozen ssh profile store is POSIX-only")
    status = os.fstat(fd)
    replaceable = status.st_mode & 0o022 and not status.st_mode & stat.S_ISVTX
    if status.st_uid not in (0, os.getuid()) or replaceable:
        # An OSError: :func:`freeze_ssh_config` reports it value-free.
        raise PermissionError("the frozen ssh profile store's path is replaceable")


def _matches(directory: int, name: str, data: bytes) -> bool:
    """Whether ``name`` is our own private regular file holding exactly ``data``.

    Opened without following a link and without blocking, so a FIFO is
    refused as not a regular file rather than waiting for a writer.
    """
    if sys.platform == "win32":
        raise UnsupportedSSHPlatformError("the frozen ssh profile store is POSIX-only")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(name, flags, dir_fd=directory)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as handle:
        _require_private(handle.fileno(), dir_expected=False)
        return handle.read(len(data) + 1) == data


def _require_private(fd: int, *, dir_expected: bool) -> None:
    if sys.platform == "win32":
        raise UnsupportedSSHPlatformError("the frozen ssh profile store is POSIX-only")
    status = os.fstat(fd)
    kind = stat.S_ISDIR if dir_expected else stat.S_ISREG
    if not kind(status.st_mode) or status.st_uid != os.getuid() or status.st_mode & 0o077:
        # An OSError: :func:`freeze_ssh_config` reports it value-free.
        raise PermissionError("the frozen ssh profile store is not private")
