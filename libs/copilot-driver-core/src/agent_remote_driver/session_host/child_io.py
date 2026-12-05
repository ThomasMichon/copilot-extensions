"""Host-only child launch options a launcher can opt into.

A Session Host normally starts its child with the Host's environment plus the
launch overlay and discards the child's stderr. A transport launcher (an
``ssh`` client or a provider command) needs two more controls, passed through
the Host's environment and removed before the child starts:

* ``CHILD_ENV_UNSET_ENV`` -- a JSON list of inherited variable names the child
  must not receive (for example the launcher's own virtualenv variables).
* ``CHILD_STDERR_LOG_ENV`` -- a private file that receives the newest
  ``STDERR_LOG_LIMIT`` bytes of the child's stderr, so its diagnostics stay
  readable without ever blocking the child or growing without bound.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys

CHILD_ENV_UNSET_ENV = "AGENT_REMOTE_DRIVER_CHILD_ENV_UNSET"
CHILD_STDERR_LOG_ENV = "AGENT_REMOTE_DRIVER_CHILD_STDERR_LOG"
STDERR_LOG_LIMIT = 64 * 1024
_DRAINS: set[asyncio.Task[None]] = set()


def _env_key(name: str) -> str:
    return name.casefold() if sys.platform == "win32" else name


def take_child_options(env: dict[str, str]) -> str | None:
    """Apply and remove the Host-only options in ``env``; return the stderr log path."""
    raw = env.pop(CHILD_ENV_UNSET_ENV, None)
    stderr_log = env.pop(CHILD_STDERR_LOG_ENV, None) or None
    if raw:
        try:
            names = json.loads(raw)
        except ValueError:
            names = None
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError("Child environment unset list must be a JSON list of names")
        unset = {_env_key(name) for name in names}
        for key in [key for key in env if _env_key(key) in unset]:
            del env[key]
    return stderr_log


def stderr_mode(stderr_log: str | None) -> int:
    return asyncio.subprocess.PIPE if stderr_log else asyncio.subprocess.DEVNULL


def _write_log(path: str, data: bytes) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as handle:
        handle.write(data)


async def _drain(stream: asyncio.StreamReader, path: str, limit: int) -> None:
    tail = bytearray()
    while chunk := await stream.read(8192):
        tail += chunk
        del tail[:max(0, len(tail) - limit)]
        # Keep draining even when the log is unwritable: a full stderr pipe
        # would otherwise stall the child.
        with contextlib.suppress(OSError):
            _write_log(path, bytes(tail))


def capture_stderr(
    process: asyncio.subprocess.Process, stderr_log: str | None, limit: int = STDERR_LOG_LIMIT,
) -> asyncio.subprocess.Process:
    """Drain ``process``'s stderr into ``stderr_log`` when one was requested."""
    if stderr_log and process.stderr is not None:
        with contextlib.suppress(OSError):
            _write_log(stderr_log, b"")
        task = asyncio.get_running_loop().create_task(_drain(process.stderr, stderr_log, limit))
        _DRAINS.add(task)
        task.add_done_callback(_DRAINS.discard)
    return process


def stderr_tail(stderr_log: str | None, lines: int = 10) -> str:
    """The last ``lines`` lines of a child stderr log ("" when absent)."""
    if not stderr_log:
        return ""
    try:
        with open(stderr_log, "rb") as handle:
            data = handle.read()
    except OSError:
        return ""
    text = data.decode("utf-8", errors="replace").rstrip()
    return "\n".join(text.splitlines()[-lines:]) if text else ""
