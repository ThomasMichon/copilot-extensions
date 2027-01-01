"""Producer for the session-state lattice **bridge-lock** (#4272).

A bridge-owned Copilot session runs with ``cwd=home`` (it is not launched inside
the worktree), so it is invisible to the worktree picker's mux + registered-
session scans -- the #1416 blind spot. This module marks such a session's
liveness as a small file the picker reads cheaply: it shells to
``agent-worktrees session-lock write`` (the same binstub agent-bridge already
uses for ``resolve`` / ``head-session``), which drops a provable-liveness
``bridge.lock`` -- keyed on the Copilot child's pid + start-time and carrying the
bound worktree id -- beside Copilot's own ``inuse.<pid>.lock``.

Best-effort throughout: never raises into the session flow. The bridge never
removes the lock when it reaps a launch: the lock is keyed by session id and
can be republished by a replacement launch at any moment (an atomic
``os.replace``), so no unlink from here could be bound to the launch it means
to clear. A **retained stale lock is harmless** -- it is provable-liveness, so
a reader ignores it the moment the recorded child pid (and start time) no
longer match a live process, and a later write for the session replaces it.
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys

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


async def _run_session_lock(action: str, session_id: str, worktree_id: str | None, pid: int | None) -> None:
    if not (session_id and worktree_id and pid):
        return
    exe = _agent_worktrees_bin()
    if not exe:
        log.debug("agent-worktrees binstub not found -- bridge-lock %s skipped", action)
        return
    argv = [
        exe, "session-lock", action,
        "--session", session_id,
        "--worktree", worktree_id,
        "--pid", str(pid),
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
        log.debug("bridge-lock %s failed for %s: %s", action, session_id, exc)


async def reserve(session_id: str, worktree_id: str | None) -> None:
    """Reserve a worktree before spawning a local Windows Bridge child."""
    if sys.platform != "win32":
        return
    await _run_session_lock("reserve", session_id, worktree_id, os.getpid())


async def release(session_id: str, worktree_id: str | None) -> None:
    """Release a local Windows Bridge reservation if spawn failed before write."""
    if sys.platform != "win32":
        return
    await _run_session_lock("release", session_id, worktree_id, os.getpid())


async def write(session_id: str, worktree_id: str | None, child_pid: int | None) -> None:
    """Mark a bridge-owned session ACTIVE for the picker (async, best-effort).

    No-ops unless all three are present (a remote/far-side child has no local
    pid to prove, and an unattributed session has nothing to mark). Awaits the
    short CLI so the write is durable before the session is announced, but never
    raises -- a missing binstub / non-zero exit / timeout is swallowed.
    """
    await _run_session_lock("write", session_id, worktree_id, child_pid)
