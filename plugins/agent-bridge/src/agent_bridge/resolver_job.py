"""Windows Job containment for the ``agent-worktrees resolve`` child.

The resolver is spawned suspended, put in a kill-on-close Job, then resumed,
so every descendant (wrapper shells, Python, git) is in the Job from the
start (a resolver that can't be contained is not run). Cancelling a
resolve closes the Job, which kills the whole tree even
after the direct child (or an intermediate wrapper) has already exited. A
resolve that finishes normally releases the Job without killing anything,
so descendants it meant to leave running are not affected.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
from typing import Any

log = logging.getLogger("agent-bridge")

# Jobs whose kill-on-close flag could not be cleared; held so closing them
# can't kill descendants of a resolve that finished normally.
_RETAINED: list[Any] = []


def suspended_flag() -> int:
    """Extra creation flag for the resolver spawn (Windows: suspended)."""
    if sys.platform != "win32":
        return 0
    import agent_procutil

    return int(agent_procutil._CREATE_SUSPENDED)


def contain(proc: Any) -> Any | None:
    """Assign a suspended resolver to a kill-on-close Job, then resume it.

    Returns the Job handle (None off Windows). Containment is mandatory: if
    the Job can't be assigned, the never-resumed child is killed and this
    raises, because an uncontained resolver's descendants could not be
    cleaned up after cancellation. The caller must reap the child.
    """
    pid = getattr(proc, "pid", None)
    if sys.platform != "win32" or type(pid) is not int:
        return None
    import agent_procutil

    job = agent_procutil._assign_suspended_to_kill_on_close_job(pid)
    if job is None:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        raise RuntimeError(
            f"Windows Job containment unavailable for worktree resolver pid={pid}"
        )
    if not agent_procutil._resume_suspended_process(pid):
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        job.close()
        raise RuntimeError(f"failed to resume worktree resolver pid={pid}")
    return job


def release(job: Any) -> None:
    """Close the Job without killing processes still in it."""
    if sys.platform != "win32":
        return
    try:
        import ctypes

        import agent_procutil

        kernel32 = agent_procutil._kernel32()
        agent_procutil._configure_job_api(kernel32)
        info = agent_procutil._build_job_extended_limit_info()()
        info.BasicLimitInformation.LimitFlags = agent_procutil._JOB_OBJECT_LIMIT_BREAKAWAY_OK
        if not kernel32.SetInformationJobObject(
            job.handle,
            agent_procutil._JobObjectExtendedLimitInformation,
            ctypes.byref(info),
            ctypes.sizeof(info),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
    except Exception:
        log.warning("Could not release worktree resolver Job; retaining it", exc_info=True)
        _RETAINED.append(job)
        return
    job.close()


def birth(proc: Any) -> str | None:
    """POSIX: the resolver group leader's birth identity, taken at spawn.

    A later group kill is verified against it (see
    ``local_cache_refresh._kill_tree``). Windows uses a Job instead.
    """
    if sys.platform == "win32":
        return None
    try:
        from .local_cache_refresh import _process_start_time

        return _process_start_time(proc.pid)
    except Exception:
        return None


async def kill(proc: Any, identity: str | None, job: Any | None) -> None:
    """Kill an unfinished ``agent-worktrees resolve`` and all its descendants.

    Runs even when the direct child already exited: a descendant (e.g. git)
    holding the output pipes keeps ``communicate()`` pending after that.
    """
    if sys.platform == "win32":
        if job is not None:
            job.close()  # kill-on-close: ends every process in the Job
        elif proc.returncode is None:
            # Never contained (e.g. a test double); best effort by PID.
            from .procgroup import terminate_windows_tree

            await terminate_windows_tree(proc, grace=0.0)
    else:
        from .local_cache_refresh import _kill_tree as _kill_group

        # Identity-verified group kill; the resolver leads its own group.
        await _kill_group(proc, None, identity)
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), 5)
