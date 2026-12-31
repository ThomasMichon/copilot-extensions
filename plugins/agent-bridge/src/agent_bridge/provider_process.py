"""Bounded captured execution for finite provider CLI commands."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
from typing import Any

from agent_procutil import no_window_flags, spawn_sync_in_kill_on_close_job


def run_captured(
    argv: list[str],
    timeout: float,
    *,
    errors: str = "strict",
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
    cwd: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Retain ownership of the command tree until its captured pipes close."""
    from .client_read_budget import ReadDeadlineExpired, remaining

    left = remaining()
    if left is not None:
        timeout = min(timeout, left)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "creationflags": no_window_flags(),
    }
    if env is not None:
        kwargs["env"] = env
    if cwd is not None:
        kwargs["cwd"] = cwd
    if os.name != "nt":
        kwargs["start_new_session"] = True
    proc, job = spawn_sync_in_kill_on_close_job(
        argv,
        require_job=True,
        allow_breakaway=False,
        **kwargs,
    )
    deadline_bound = False
    try:
        left = remaining()
        if left is not None and left <= timeout:
            timeout = left
            deadline_bound = True
        out, err = proc.communicate(input=input_bytes, timeout=timeout)
    except BaseException as exc:
        if job is not None:
            job.close()
            job = None
        elif sys.platform != "win32" and os.name != "nt":
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        proc.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.communicate(timeout=5)
        if isinstance(exc, Exception):
            remaining()
        if deadline_bound and isinstance(exc, subprocess.TimeoutExpired):
            # Wait timers and the coarse Windows monotonic clock can disagree by
            # one tick, so remaining() may still be positive here.
            raise ReadDeadlineExpired("bridge observation deadline expired") from exc
        raise
    finally:
        if job is not None:
            job.close()
    remaining()
    return subprocess.CompletedProcess(
        argv,
        proc.returncode,
        (out or b"").decode("utf-8", errors),
        (err or b"").decode("utf-8", errors),
    )
