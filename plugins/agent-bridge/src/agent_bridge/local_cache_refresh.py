"""Bounded subprocess helpers shared by agent-bridge's local launch path.

``local_static_preparation`` runs the optional agent-worktrees owner through
these helpers before a local Copilot launch. Other modules reuse the same
whole-tree-kill primitives for their own short-lived child processes.

agent-bridge runs inside a long-lived asyncio event loop shared by every
concurrent session this daemon serves. Every subprocess call here is
therefore natively async (``asyncio.create_subprocess_exec`` +
``asyncio.wait_for``), never a synchronous call or a background thread a
timeout could only abandon, and a timeout kills the whole process tree, not
only the direct child.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
log = logging.getLogger(__name__)

RefreshStatus = Literal["ready", "partial", "unavailable", "failed", "timeout", "skipped"]


@dataclass(frozen=True)
class RefreshResult:
    status: RefreshStatus
    changed: int = 0
    unchanged: int = 0
    warnings: int = 0
    blocking: int = 0
    detail: str = ""
    removed: int = 0
    generation: str = ""
    reused: bool = False
    counts_known: bool = True

    @property
    def diagnostic(self) -> str:
        counts = (
            f"{self.changed} installed, {self.unchanged} unchanged, "
            f"{self.removed} removed, {self.warnings} warnings, {self.blocking} failures"
        )
        if not self.counts_known:
            counts = f"publication counts unavailable, {self.blocking} failures"
        suffix = f"; {self.detail}" if self.detail else ""
        return f"[local-guidance] {self.status}: {counts}{suffix}"


@dataclass(frozen=True)
class _RunResult:
    status: Literal["completed", "failed", "timeout"]
    stdout: str = ""
    returncode: int | None = None
    detail: str = ""


def _report(result: RefreshResult) -> RefreshResult:
    if result.status != "ready" or result.warnings or result.detail:
        log.warning(result.diagnostic)
    return result


def _checkout_root(path: str | Path) -> Path:
    candidate = Path(path).absolute()
    for root in (candidate, *candidate.parents):
        if (root / ".git").exists():
            return root
    return candidate


def _process_start_time(pid: int) -> str | None:
    if sys.platform == "darwin":
        # Bridge already requires agent-procutil[metrics], which supplies psutil.
        # Its public native backend supports Darwin without a /proc dependency.
        import psutil

        try:
            value = psutil.Process(pid).create_time()
        except psutil.NoSuchProcess:
            return None
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError("Darwin process birth identity is invalid")
        return f"darwin:{value!r}"
    from zdd.diagnostics import process_start_time

    result: str | None = process_start_time(pid)
    return result

# Worst-case wall time `_kill_tree` can add ON TOP OF a subprocess's own
# `wait_for` timeout. On Windows this bounds the final `proc.wait()` after
# the Job Object close already requested termination (the close itself is
# not a further wait); on POSIX it bounds `proc.wait()` after `os.killpg`'s
# `SIGKILL`, which is immediate but still needs the kernel to finish
# reaping. The genuine hard ceiling on a bounded call's total wall time is
# therefore `timeout + _CLEANUP_GRACE_S`, never `timeout` alone -- asserted
# directly in `test_descendant_of_a_timed_out_child_does_not_survive`.
_CLEANUP_GRACE_S = 1.5

async def _kill_tree(
    proc: asyncio.subprocess.Process,
    job_handle: Any | None,
    expected_group_identity: str | None,
) -> None:
    """Kill ``proc``'s whole process tree, never just the direct child --
    bounded subprocesses can spawn descendants (Git child processes, an
    ``agent-worktrees`` lookup) that a bare
    ``proc.kill()`` alone would leave running past a timeout.

    Windows: ``job_handle.close()`` (``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``)
    is the authoritative kill here, not a heuristic -- it terminates every
    process still assigned to the per-invocation kill-on-close Job Object
    (see ``_run_bounded``), independent of what state the direct child is
    in. ``job_handle`` is only ever ``None`` on Windows when Job Object
    setup itself failed (rare); ``_run_bounded`` refuses to use an
    unprotected process in that case (see its own docstring), so this
    function is never actually called with ``job_handle is None`` on
    Windows in practice -- there is deliberately no weaker fallback here
    for that path.

    POSIX: signals the whole process group directly via ``os.killpg``,
    using ``proc.pid`` itself as the pgid -- **not** a live
    ``os.getpgid(pid)`` lookup (as ``procgroup.safe_killpg`` does), which
    this exact scenario breaks: a direct child that already exited quickly
    (e.g. a descendant inherited its stdout/stderr handles and is the only
    thing still running) has often already been reaped by asyncio's own
    SIGCHLD watcher by the time this runs, making ``os.getpgid(proc.pid)``
    fail with ``ProcessLookupError`` even though the *group* (and the
    surviving descendant in it) is still very much alive. ``proc.pid`` is
    a safe stand-in for the pgid here specifically because this process
    was spawned with ``start_new_session=True`` (``_run_bounded``), which
    makes a POSIX child its own session and process-group leader at
    creation -- an invariant true regardless of whether the leader itself
    later exits or is reaped.

    This repository's PID-destruction rule requires identity verification
    before any destructive termination by numeric ID, since an exited and
    reaped PID is eventually reusable by an unrelated process. ``_run_
    bounded`` captures ``expected_group_identity`` through this module's
    native birth-identity adapter immediately after spawn, before any
    reaping could occur. Linux retains the ZDD identity reader; macOS uses
    the already-required psutil native backend. A missing *baseline*
    fails this check closed and the
    group is never signaled. With a baseline established, this function
    re-reads the *current* occupant's start-time token for that same
    numeric ID before signaling: a live, **different** identity there
    means the PID has already been recycled, and the group signal is
    refused outright (never killpg'd). A ``None`` *current* reading (the
    common case this whole fix exists for -- the original leader already
    exited and was reaped, with no new process having claimed that exact
    number yet) is not itself evidence of a mismatch and does not block
    the signal -- only a confirmed, live, differing identity does, and
    only once a real baseline was captured to compare against. Still
    refuses to signal this call's own process group (the same safety
    check ``procgroup.safe_killpg`` makes) before ever calling
    ``os.killpg``."""
    if job_handle is not None:
        with contextlib.suppress(Exception):
            job_handle.close()
    elif sys.platform != "win32":
        with contextlib.suppress(Exception):
            import signal

            # Unavailable birth evidence never authorizes a group signal.
            # A known baseline may outlive its reaped leader, but a confirmed
            # different current occupant must still refuse numeric-ID cleanup.
            current_identity = _process_start_time(proc.pid)
            identity_established = expected_group_identity is not None
            identity_mismatch = (
                identity_established
                and current_identity is not None
                and current_identity != expected_group_identity
            )
            if (
                identity_established
                and not identity_mismatch
                and proc.pid != os.getpgid(0)
            ):
                with contextlib.suppress(
                    ProcessLookupError, PermissionError, OSError
                ):
                    os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=_CLEANUP_GRACE_S)


async def _run_bounded_result(
    argv: list[str], *, timeout: float | None, env: dict[str, str] | None = None,
    retire_group: bool = False,
) -> _RunResult:
    """Run ``argv``, bounded by ``timeout``; kill the whole process tree
    (see ``_kill_tree``) rather than just the direct child if it runs over.
    Returns a bounded outcome, retaining stdout even on a nonzero exit so
    partial safe installation can be diagnosed.

    Windows: spawned via ``agent_procutil.spawn_in_kill_on_close_job`` --
    a per-invocation kill-on-close Job Object, closed unconditionally in
    this function's own ``finally`` (on success *and* failure, not only on
    a timeout) -- a descendant can outlive the direct child via inherited
    stdio handles even on an otherwise clean completion, and closing the
    job is the one thing that reaches it regardless. ``no_window_flags()``
    is passed alongside so this short-lived captured child never allocates
    a visible console window under agent-bridge's own windowless resident
    daemon (``docs/patterns/windows-background-process-launch.md``). Job
    arming is **mandatory**, not best-effort: if the Job Object itself
    fails to attach (``job_handle is None`` -- ``spawn_in_kill_on_close_
    job`` still resumes the process in that case, by its own contract),
    this function kills that unprotected process immediately and returns
    a failed outcome rather than ever calling ``communicate()`` against it --
    never proceeding with a spawn this module's own whole-tree guarantee
    couldn't actually honor. POSIX: spawned with ``start_new_session=
    True`` so the child leads its own process group, reached via a direct,
    identity-verified ``os.killpg`` on a timeout (see ``_kill_tree``'s own
    docstring for the identity check and why not ``procgroup.
    safe_killpg``).

    ``asyncio.CancelledError`` is a ``BaseException``, not an ``Exception``
    -- a plain ``except Exception`` around the ``communicate()`` await
    would let a cancelled ``start_session`` (daemon shutdown, request
    teardown) skip tree cleanup entirely, leaving the just-spawned
    bounded process (and its descendants) running. This catches
    cancellation separately, shields the same cleanup so it isn't itself
    cancelled mid-kill (the pattern ``session_host/endpoints.py``'s own SSH
    probe cleanup already uses), then re-raises -- cancellation must still
    propagate, only the leak is closed.
    """
    from agent_procutil import no_window_flags, spawn_in_kill_on_close_job

    cleanup_attempted = False
    try:
        proc, job_handle = await spawn_in_kill_on_close_job(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=(sys.platform != "win32"),
            creationflags=no_window_flags(),
        )
    except Exception as exc:
        return _RunResult("failed", detail=f"subprocess launch failed: {exc}")
    expected_group_identity: str | None = None
    if sys.platform != "win32":
        with contextlib.suppress(Exception):
            # Captured immediately after spawn, before any await that
            # could let the process exit and be reaped -- this is the
            # identity token `_kill_tree` later re-verifies against.
            expected_group_identity = _process_start_time(proc.pid)
    if sys.platform == "win32" and job_handle is None:
        # Job Object setup failed; the process is already running
        # unprotected (spawn_in_kill_on_close_job's own contract still
        # resumes it). Refuse to use it rather than fall back to a weaker
        # guarantee this module doesn't actually make.
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=_CLEANUP_GRACE_S)
        return _RunResult("failed", detail="mandatory Windows Job containment unavailable")
    if retire_group and job_handle is None and expected_group_identity is None:
        # asyncio exposes no public close for captured subprocess pipes.
        # Close only this owned transport; never signal an unverified group.
        with contextlib.suppress(Exception):
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                transport.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=_CLEANUP_GRACE_S)
        return _RunResult(
            "failed",
            detail="process birth identity unavailable; preparation stopped; descendant cleanup is unconfirmed",
        )
    exit_watch: asyncio.Task[None] | None = None

    async def retire_after_owner_exit() -> None:
        nonlocal cleanup_attempted
        # Process.wait() can itself await pipe closure on asyncio transports.
        # The public returncode is updated independently when the owner exits.
        while proc.returncode is None:
            await asyncio.sleep(0.02)
        cleanup_attempted = True
        await _kill_tree(proc, job_handle, expected_group_identity)

    try:
        if retire_group:
            exit_watch = asyncio.create_task(retire_after_owner_exit())
        try:
            stdout, _stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
        except BaseException as exc:
            cleanup_attempted = True
            with contextlib.suppress(Exception):
                await asyncio.shield(
                    _kill_tree(proc, job_handle, expected_group_identity)
                )
            if isinstance(exc, asyncio.CancelledError):
                raise
            status: Literal["failed", "timeout"] = (
                "timeout" if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) else "failed"
            )
            return _RunResult(status, detail=f"subprocess {status}: {exc}")
        return _RunResult(
            "completed",
            stdout.decode("utf-8", errors="replace"),
            proc.returncode,
            _stderr.decode("utf-8", errors="replace").strip()[:1000],
        )
    finally:
        if exit_watch is not None:
            if not exit_watch.done():
                exit_watch.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await exit_watch
        if job_handle is not None:
            with contextlib.suppress(Exception):
                job_handle.close()
        elif retire_group and not cleanup_attempted:
            with contextlib.suppress(Exception):
                await asyncio.shield(_kill_tree(proc, None, expected_group_identity))


async def _run_bounded(
    argv: list[str], *, timeout: float, env: dict[str, str] | None = None
) -> str | None:
    """Compatibility interface for callers requiring only clean stdout."""
    result = await _run_bounded_result(argv, timeout=timeout, env=env)
    return result.stdout if result.status == "completed" and result.returncode == 0 else None
