"""Producer for the session-state lattice **bridge-lock** (#4272).

A bridge-owned Copilot session runs with ``cwd=home`` (it is not launched inside
the worktree), so it is invisible to the worktree picker's mux + registered-
session scans -- the #1416 blind spot. This module marks such a session's
liveness as a small file the picker reads cheaply: it shells to
``agent-worktrees session-lock write`` (the same binstub agent-bridge already
uses for ``resolve`` / ``head-session``), which drops a provable-liveness
``bridge.lock`` -- keyed on the Copilot child's pid + start-time and carrying the
bound worktree id -- beside Copilot's own ``inuse.<pid>.lock``. Removal is
local and bound to the captured launch (:func:`remove_owned`), never to the
session id alone, so it cannot clear a replacement launch's lock.

Best-effort throughout: never raises into the session flow, and a **missed
removal is harmless** -- the lock is provable-liveness, so a reader ignores it the
moment the child pid dies (a future ``doctor`` sweep tidies stale files).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
from pathlib import Path

from agent_procutil import no_window_flags

from .agent_registry import _agent_worktrees_bin

log = logging.getLogger(__name__)

# The CLI just writes/removes a tiny file -- fast. Bound the wait so a wedged
# binstub can never stall a session launch.
_TIMEOUT_S = 8.0


def _child_env() -> dict[str, str]:
    """Scrub our venv markers so the binstub runs in its own interpreter -- the
    same guard ``worktree_head`` / ``agent_registry`` use before shelling out."""
    return {
        k: v
        for k, v in os.environ.items()
        if k not in ("VIRTUAL_ENV", "PYTHONHOME", "__PYVENV_LAUNCHER__", "PYTHONPATH")
    }


def _creationflags() -> int:
    return no_window_flags()


async def write(session_id: str, worktree_id: str | None, child_pid: int | None) -> None:
    """Mark a bridge-owned session ACTIVE for the picker (async, best-effort).

    No-ops unless all three are present (a remote/far-side child has no local
    pid to prove, and an unattributed session has nothing to mark). Awaits the
    short CLI so the write is durable before the session is announced, but never
    raises -- a missing binstub / non-zero exit / timeout is swallowed.
    """
    if not (session_id and worktree_id and child_pid):
        return
    exe = _agent_worktrees_bin()
    if not exe:
        log.debug("agent-worktrees binstub not found -- bridge-lock write skipped")
        return
    argv = [
        exe, "session-lock", "write",
        "--session", session_id,
        "--worktree", worktree_id,
        "--pid", str(child_pid),
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=_child_env(),
            creationflags=_creationflags(),
        )
        await asyncio.wait_for(proc.wait(), timeout=_TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 -- best-effort, never break a launch
        log.debug("bridge-lock write failed for %s: %s", session_id, exc)


def _lock_path(session_id: str) -> Path:
    """The ``bridge.lock`` path ``agent-worktrees session-lock`` writes for a session."""
    if platform.system() == "Windows":
        home = os.environ.get("USERPROFILE", str(Path.home()))
    else:
        home = str(Path.home())
    return Path(home) / ".copilot" / "session-state" / session_id / "bridge.lock"


def remove_owned(
    session_id: str, child_pid: int | None, child_start: str | None = None,
) -> bool:
    """Clear a session's bridge-lock only while it still names the captured child.

    The lock is keyed by session id, so a removal bound to the session alone
    could delete the lock a replacement launch of the same session has
    written since. This removal is synchronous and local: it reads the lock,
    unlinks it only when it carries this session, the captured launch's child
    pid and (when both are known) that child's start-time token, and
    re-checks that the file was not rewritten in between. Returns whether a
    lock was removed; never raises.
    """
    if not (session_id and child_pid):
        return False
    path = _lock_path(session_id)
    try:
        before = path.stat()
        payload = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(payload, dict)
            or payload.get("session_id") != session_id
            or payload.get("pid") != child_pid
        ):
            return False
        recorded = payload.get("start_time")
        if child_start and recorded and recorded != child_start:
            return False
        after = path.stat()
        if (before.st_ino, before.st_mtime_ns) != (after.st_ino, after.st_mtime_ns):
            return False
        path.unlink()
    except (OSError, ValueError):
        return False
    return True
