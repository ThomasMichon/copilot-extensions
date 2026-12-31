"""Async subprocess support, loaded only by async consumers."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from typing import Any

from . import JobHandle

_procutil = sys.modules[__package__]


async def spawn_in_kill_on_close_job(
    *args: str,
    require_job: bool = False,
    low_integrity: bool = False,
    **kwargs: Any,
) -> tuple[asyncio.subprocess.Process, JobHandle | None]:
    """Spawn a child already contained by a kill-on-close Job Object.

    On Windows the child is created with ``CREATE_SUSPENDED``, assigned to a
    kill-on-close job, and then resumed, with no ``await`` between creation and
    assignment: the child can neither run nor start descendants outside the job.
    One window remains by design: if the owner is hard-killed in the instant
    between ``CreateProcess`` returning and the assignment, the child stays
    suspended (it never runs, so it opens no connection). Closing that window
    would need a hand-rolled ``CreateProcessW`` with ``PROC_THREAD_ATTRIBUTE_JOB_LIST``,
    which ``asyncio``'s subprocess transport (pipes, overlapped I/O) can't use.
    Optional job failure still resumes with ``None`` for compatibility.
    With ``require_job=True``, failure kills and settles the suspended child
    before raising, without ever resuming it. Off Windows this is
    a plain ``asyncio.create_subprocess_exec`` call returning ``(process, None)``.

    With ``low_integrity=True`` (Windows only), the child is created atomically
    inside a non-breakaway ``KILL_ON_JOB_CLOSE`` Job using a privilege-reduced
    Low Mandatory Level (``S-1-16-4096``) restricted duplicate of the caller's
    primary token (without ``SANDBOX_INERT``). On non-Windows platforms
    ``low_integrity=True`` fails closed with ``NotImplementedError`` instead of
    silently spawning at normal integrity.
    """
    if type(low_integrity) is not bool:
        raise ValueError("low_integrity must be a boolean")
    if low_integrity:
        if not _procutil._is_windows():
            raise NotImplementedError("low_integrity spawn is only supported on Windows")
        from . import _windows_low_integrity

        return await _windows_low_integrity.spawn_async(*args, **kwargs)
    if not _procutil._is_windows():
        process = await _procutil.asyncio.create_subprocess_exec(*args, **kwargs)
        return process, None

    spawn_kwargs = dict(kwargs)
    from . import _job_scopes

    job_name = _job_scopes.new_name()
    spawn_kwargs["env"] = _job_scopes.child_environment(
        spawn_kwargs.get("env"), append=job_name,
    )
    spawn_kwargs["creationflags"] = (
        int(spawn_kwargs.get("creationflags", 0)) | _procutil._CREATE_SUSPENDED
    )
    process = await _procutil.asyncio.create_subprocess_exec(*args, **spawn_kwargs)
    job_handle: JobHandle | None = None
    try:
        pid = getattr(process, "pid", None)
        if not isinstance(pid, int):
            _procutil.log.debug("spawned process has no integer pid; cannot assign owner job")
            try:
                process.kill()
            except ProcessLookupError:
                pass
            raise RuntimeError("spawned suspended process has no integer pid")
        job_handle = _procutil._assign_suspended_to_kill_on_close_job(pid, name=job_name)
        if job_handle is None and require_job:
            raise RuntimeError("Windows descendant Job assignment failed before child resume")
        if not _procutil._resume_suspended_process(pid):
            _procutil.log.debug("killing pid %s because suspended-start resume failed", pid)
            try:
                process.kill()
            except ProcessLookupError:
                pass
            if job_handle is not None:
                job_handle.close()
            raise RuntimeError(f"failed to resume suspended process {pid}")
    except BaseException:
        if job_handle is not None:
            job_handle.close()
        if require_job:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            cleanup = asyncio.create_task(process.wait())
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    continue
            await cleanup
        raise
    return process, job_handle


spawn_in_kill_on_close_job.__module__ = __package__
