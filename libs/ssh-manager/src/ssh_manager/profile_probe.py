"""Caller-owned asynchronous capture for local OpenSSH configuration probes."""

from __future__ import annotations

import asyncio
import locale
import logging
import subprocess
import sys
from collections.abc import Callable, Mapping
from typing import TypeVar

from agent_procutil import JobHandle, spawn_in_kill_on_close_job

from .process import redirected_ssh_env, ssh_subprocess_kwargs, terminate_ssh_process_tree


T = TypeVar("T")
log = logging.getLogger("ssh-manager.profile-probe")


def _job_retirement() -> Callable[[JobHandle, float], None]:
    if sys.platform == "win32":
        try:
            from agent_procutil._windows_caller_owned import _retire_job
        except ImportError as error:
            raise RuntimeError("Windows SSH probes require native Job-member retirement support") from error
        return _retire_job
    return lambda job, timeout: job.terminate_and_wait(timeout)


async def _settle(task: asyncio.Future[T], *, preserve_cancellation: bool = False) -> T:
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    result = task.result()
    if interrupted and preserve_cancellation:
        raise asyncio.CancelledError
    return result


async def capture(
    arguments: list[str], *, timeout: float | None,
    cwd: str | None = None, environment: Mapping[str, str] | None = None,
    low_integrity: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Retain spawn and whole-tree cleanup through cancellation or timeout."""
    retire_job = _job_retirement()
    integrity_kwargs = {"low_integrity": True} if low_integrity else {}
    spawning = asyncio.create_task(spawn_in_kill_on_close_job(
        *arguments, require_job=True,
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, cwd=cwd,
        env=redirected_ssh_env(environment, windows=sys.platform == "win32"),
        **ssh_subprocess_kwargs(), **integrity_kwargs,
    ))
    process: asyncio.subprocess.Process | None = None
    job: JobHandle | None = None
    communication: asyncio.Task[tuple[bytes, bytes]] | None = None

    async def close() -> None:
        if process is not None:
            reported = False
            while True:
                try:
                    if job is not None:
                        await asyncio.to_thread(retire_job, job, 2.0)
                    else:
                        await terminate_ssh_process_tree(process, grace=0)
                except (OSError, RuntimeError, TimeoutError):
                    if not reported:
                        log.warning("SSH probe cleanup unconfirmed; retaining the original owner")
                        reported = True
                    await asyncio.sleep(.1)
                else:
                    break
            await process.wait()
        if communication is not None:
            await communication

    try:
        try:
            process, job = await asyncio.shield(spawning)
        except asyncio.CancelledError:
            spawned, owned_job = await _settle(spawning)
            process, job = spawned, owned_job
            raise
        assert process is not None
        communication = asyncio.create_task(process.communicate())
        try:
            stdout, stderr = await asyncio.wait_for(asyncio.shield(communication), timeout)
        except asyncio.TimeoutError as error:
            if timeout is None:
                raise
            raise subprocess.TimeoutExpired(arguments, timeout) from error
        assert process.returncode is not None
        encoding = locale.getpreferredencoding(False)
        return subprocess.CompletedProcess(
            arguments, process.returncode, stdout.decode(encoding), stderr.decode(encoding),
        )
    finally:
        if process is not None and communication is None:
            communication = asyncio.create_task(process.communicate())
        await _settle(asyncio.create_task(close()), preserve_cancellation=True)
