"""Own a Windows proxy broker for an SSH client that another process launches.

On Windows a route through a ``ProxyCommand`` or ``ProxyJump`` needs a
loopback broker owned by the process that launches the SSH client
(:func:`ssh_manager.proxy.create_ssh_subprocess`), so OpenSSH never starts the
proxy program itself. A self-contained client is spawned by another owner --
for example a session host -- that hosts no broker. That owner spawns this
helper instead (see :func:`brokered_command`)::

    <python> -P -m ssh_manager.brokered_launch <spec>

The helper launches the client through ``create_ssh_subprocess`` with the
helper's own stdin, stdout and stderr, so the owner exchanges bytes with the
client exactly as with ``ssh``, and the broker lives in the helper for the
client's whole lifetime. It takes those streams from the inherited operating
system handles rather than from ``sys.stdin`` and ``sys.stdout``, so it also
runs under ``pythonw.exe``, which leaves those ``None`` even when the owner
passes pipes. The helper never writes to stdout. It exits with the
client's status (``128 + N`` for a client ended by signal ``N``). When it is
cancelled, or on POSIX receives SIGTERM, SIGINT or SIGHUP, it stops the
client's process tree and closes the broker before exiting with ``128 + N``.
On Windows the client and every process the broker starts -- ProxyCommand
programs and ProxyJump hops -- must start inside a kill-on-close Job the
helper holds (``require_job``): one whose Job assignment fails is killed
before it runs, so ending the helper always ends them too. Closing the
client's stdin only sends EOF to the remote command; the session ends when
that command exits, so a command that ignores EOF keeps it running. End the
helper to stop the session unconditionally.

The spec carries only the argv and the routing fields of the
:class:`~ssh_manager.config_sources.SSHConfig`. It never carries an
environment -- the helper and its children inherit the owner's -- nor the
broker's capability, which the helper generates. A malformed spec exits 2 and
a launch failure 255, each with a value-free message on stderr; missing
standard input or output also exits 255. The helper needs the
``ssh_manager`` package importable by the given interpreter; ``-P`` keeps the
working directory off ``sys.path``.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import json
import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from . import proxy as _proxy
from .config_sources import SSHConfig
from .process import run_process_cleanup, terminate_ssh_process_tree

_MODULE = "ssh_manager.brokered_launch"
_VERSION = 1
# CreateProcess accepts at most 32,767 characters, the program included.
_MAX_COMMAND_LINE = 32_000
_SPEC_KEYS = frozenset({"version", "argv", "config", "redact"})
_TEXT_FIELDS = ("hostname", "user", "identity_file", "proxy_command", "config_file")
_CONFIG_KEYS = frozenset({"host_alias", "port", "extra_options", *_TEXT_FIELDS})
_STOP_SIGNALS = ("SIGTERM", "SIGINT", "SIGHUP")
# GetStdHandle identifiers for standard input, output and error.
_STD_HANDLES = (-10, -11, -12)


class SpecError(ValueError):
    """A brokered launch spec is malformed; the message never echoes values."""


@dataclass(frozen=True)
class LaunchSpec:
    """The client command line and routing configuration the helper launches."""

    argv: tuple[str, ...]
    config: SSHConfig
    redact: bool = False


def brokered_command(
    argv: Sequence[str], config: SSHConfig, *, python: str, redact: bool = False,
) -> list[str]:
    """The helper command line that launches ``argv`` behind an owned broker.

    ``argv`` is the final client command line (as
    :func:`~ssh_manager.self_contained_launch.self_contained_launch` returns
    it) and ``config`` the configuration it was prepared from; the helper
    re-resolves the route from both, as ``create_ssh_subprocess`` would.
    ``config.process_env`` and ``config.effective_config`` are not carried:
    spawn the helper with the launch's environment and in its working
    directory. ``redact`` selects ``redact_diagnostics`` for the launch.
    Raises ``ValueError``, without echoing values, for an argv or
    configuration the helper would refuse, or a command line longer than
    Windows accepts.
    """
    payload = {
        "version": _VERSION,
        "argv": list(argv),
        "config": {
            "host_alias": config.host_alias,
            "port": config.port,
            "extra_options": dict(config.extra_options),
            **{name: getattr(config, name) for name in _TEXT_FIELDS},
        },
        "redact": redact,
    }
    try:
        encoded = json.dumps(payload, separators=(",", ":")).encode("ascii")
    except (TypeError, ValueError):
        raise SpecError("invalid brokered launch spec") from None
    word = base64.urlsafe_b64encode(encoded).decode("ascii")
    parse_spec(word)
    command = [python, "-P", "-m", _MODULE, word]
    if len(subprocess.list2cmdline(command)) > _MAX_COMMAND_LINE:
        raise ValueError("The brokered SSH launch command line is too long for Windows")
    return command


def parse_spec(word: str) -> LaunchSpec:
    """Decode and strictly validate a spec made by :func:`brokered_command`."""
    try:
        payload = json.loads(base64.b64decode(word, altchars=b"-_", validate=True))
    except (binascii.Error, ValueError):
        raise SpecError("invalid brokered launch spec encoding") from None
    if not isinstance(payload, dict) or set(payload) != _SPEC_KEYS:
        raise SpecError("invalid brokered launch spec")
    version, argv, redact = payload["version"], payload["argv"], payload["redact"]
    if type(version) is not int or version != _VERSION:
        raise SpecError("invalid brokered launch spec version")
    if (
        not isinstance(argv, list) or not argv or not argv[0]
        or not all(isinstance(word, str) and "\0" not in word for word in argv)
    ):
        raise SpecError("invalid brokered launch argv")
    if type(redact) is not bool:
        raise SpecError("invalid brokered launch redaction flag")
    return LaunchSpec(tuple(argv), _config(payload["config"]), redact)


def _config(raw: Any) -> SSHConfig:
    if not isinstance(raw, dict) or not set(raw) <= _CONFIG_KEYS:
        raise SpecError("invalid brokered launch config")
    alias, port = raw.get("host_alias"), raw.get("port")
    options = raw.get("extra_options", {})
    if (
        not isinstance(alias, str) or not alias
        or (port is not None and (type(port) is not int or not 1 <= port <= 65535))
        or not isinstance(options, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in options.items())
    ):
        raise SpecError("invalid brokered launch config")
    text: dict[str, str | None] = {}
    for name in _TEXT_FIELDS:
        value = raw.get(name)
        if value is not None and not isinstance(value, str):
            raise SpecError("invalid brokered launch config")
        text[name] = value
    return SSHConfig(
        alias, hostname=text["hostname"], user=text["user"], port=port,
        identity_file=text["identity_file"], proxy_command=text["proxy_command"],
        config_file=text["config_file"], extra_options=dict(options),
    )


async def run(spec: LaunchSpec, *, stdin: Any = 0, stdout: Any = 1, stderr: Any = 2) -> int:
    """Launch the client behind its broker and return its exit status.

    Explicit stdio descriptors make Windows hand the client exactly these
    handles. Windows Job containment is mandatory for the client and the
    broker's children. On cancellation the client's process tree is stopped
    and the broker closed before ``CancelledError`` propagates.
    """
    process = await _proxy.create_ssh_subprocess(
        *spec.argv, config=spec.config, **_proxy.redaction_kwargs(spec.redact),
        require_job=True, stdin=stdin, stdout=stdout, stderr=stderr,
    )
    try:
        status = await process.wait()
    except BaseException:
        await terminate_ssh_process_tree(process)
        raise
    await run_process_cleanup(process)
    return 128 - status if status < 0 else status


def _inherited_stream(index: int) -> int | None:
    """A private descriptor for inherited standard stream ``index`` (0-2).

    ``None`` when that stream is absent. On Windows the inherited handle is
    duplicated, as ``proxy_client`` does, because ``pythonw.exe`` sets no
    ``sys`` streams and may leave the C runtime descriptors unset. The
    caller closes the descriptor.
    """
    if sys.platform == "win32":
        import ctypes
        import msvcrt
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel.GetStdHandle.restype = wintypes.HANDLE
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        kernel.DuplicateHandle.argtypes = [
            wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
            ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
        ]
        kernel.DuplicateHandle.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel.GetStdHandle(_STD_HANDLES[index] & 0xFFFFFFFF)
        if not handle or handle == ctypes.c_void_p(-1).value:
            return None
        current = kernel.GetCurrentProcess()
        duplicate = wintypes.HANDLE()
        # DUPLICATE_SAME_ACCESS, not inheritable: subprocess makes its own
        # inheritable copy for the client.
        if not kernel.DuplicateHandle(
            current, handle, current, ctypes.byref(duplicate), 0, False, 2,
        ):
            return None
        access = os.O_RDONLY if index == 0 else os.O_WRONLY
        try:
            return msvcrt.open_osfhandle(duplicate.value or 0, os.O_BINARY | access)
        except OSError:
            kernel.CloseHandle(duplicate)
            return None
    else:
        import fcntl

        # Above 2, so a closed standard descriptor is never refilled by
        # another stream's duplicate.
        try:
            return fcntl.fcntl(index, fcntl.F_DUPFD_CLOEXEC, 3)
        except OSError:
            return None


def _report(stderr: int | None, message: str) -> None:
    if stderr is None:
        return
    data = f"ssh-manager brokered launch {message}\n".encode()
    with contextlib.suppress(OSError):
        while data:
            data = data[os.write(stderr, data):]


async def _serve(spec: LaunchSpec, stdin: int, stdout: int, stderr: int | None) -> int:
    current = asyncio.current_task()
    if current is None:
        raise RuntimeError("the brokered launch must run in a task")
    task: asyncio.Task[Any] = current
    loop = asyncio.get_running_loop()
    received: list[int] = []

    def stop(signum: int) -> None:
        if not received:
            received.append(signum)
            task.cancel()

    installed: list[int] = []
    if sys.platform != "win32":
        for name in _STOP_SIGNALS:
            signum = int(getattr(signal, name))
            loop.add_signal_handler(signum, stop, signum)
            installed.append(signum)
    try:
        return await run(
            spec, stdin=stdin, stdout=stdout,
            stderr=subprocess.DEVNULL if stderr is None else stderr,
        )
    except asyncio.CancelledError:
        if not received:
            raise
        return 128 + received[0]
    except Exception as error:  # noqa: BLE001 - reported by type name only
        _report(stderr, f"failed: {type(error).__name__}")
        return 255
    finally:
        for signum in installed:
            loop.remove_signal_handler(signum)


def main(argv: Sequence[str] | None = None) -> int:
    streams = [_inherited_stream(index) for index in range(3)]
    try:
        return _main(argv, *streams)
    finally:
        for descriptor in streams:
            if descriptor is not None:
                with contextlib.suppress(OSError):
                    os.close(descriptor)


def _main(
    argv: Sequence[str] | None, stdin: int | None, stdout: int | None, stderr: int | None,
) -> int:
    words = list(sys.argv[1:] if argv is None else argv)
    if len(words) != 1:
        _report(stderr, "refused: invalid arguments, expected one spec")
        return 2
    try:
        spec = parse_spec(words[0])
    except SpecError as error:
        _report(stderr, f"refused: {error}")
        return 2
    if stdin is None or stdout is None:
        _report(stderr, "failed: standard input or output is unavailable")
        return 255
    return asyncio.run(_serve(spec, stdin, stdout, stderr))


if __name__ == "__main__":
    sys.exit(main())
