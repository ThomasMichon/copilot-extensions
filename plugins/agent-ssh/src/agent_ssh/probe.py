"""Shared SSH reachability probe used by ``verify`` and ``refresh-mesh``."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable, Sequence

from agent_procutil import no_window_flags

IS_WINDOWS = sys.platform == "win32"
_ORIG_SUBPROCESS_RUN = subprocess.run


async def _probe_windows(
    name: str, timeout: int, *, config_file: str | None = None,
) -> bool:
    if type(timeout) is not int or timeout <= 0:
        raise ValueError("Windows SSH probe timeout must be a positive integer")
    from ssh_manager import proxy as ssh_proxy
    from ssh_manager.config_sources import SSHProfileSource
    from ssh_manager.process import terminate_ssh_process_tree

    support = getattr(ssh_proxy, "WINDOWS_OWNED_PROBE_VERSION", None)
    if type(support) is not int or support != 1:
        raise RuntimeError("Owned Windows probe support is unavailable; update the SSH runtime")
    executable = shutil.which("ssh")
    if executable is None:
        raise FileNotFoundError("OpenSSH client executable `ssh` is not available")
    source = SSHProfileSource(
        name, config_file=config_file, resolve_timeout=timeout, ssh_executable=executable,
    )
    config = await asyncio.to_thread(source.get_ssh_config)
    args = [executable]
    if config_file is not None:
        args.extend(["-F", config_file])
    args.extend([
        "-T", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={timeout}",
        "-o", "StrictHostKeyChecking=accept-new", name, "exit 0",
    ])
    process = await ssh_proxy.create_ssh_subprocess(
        *args,
        config=config, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        return await asyncio.wait_for(process.wait(), timeout=timeout) == 0
    except asyncio.TimeoutError:
        return False
    finally:
        await terminate_ssh_process_tree(process)


def probe_alias(name: str, timeout: int) -> bool:
    """Return ``True`` if ``ssh <name> exit 0`` succeeds within *timeout* seconds.

    A shell-agnostic no-op is required: ``true`` is a POSIX shell builtin that
    does not exist on a pwsh remote shell (the DefaultShell on every
    Windows/dtssh host in this mesh), so it made every such host register as a
    false-negative "unreachable" even though the SSH session itself
    authenticated and ran fine (copilot-extensions#2199). ``exit 0`` is valid,
    no-op syntax under both pwsh and POSIX shells (bash/sh).
    """
    if IS_WINDOWS:
        return asyncio.run(_probe_windows(name, timeout))
    proc = subprocess.run(
        [
            "ssh",
            "-o",
            "BatchMode=yes",
            "-o",
            f"ConnectTimeout={timeout}",
            "-o",
            "StrictHostKeyChecking=accept-new",
            name,
            "exit 0",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=no_window_flags(),
        check=False,
    )
    return proc.returncode == 0


async def _probe_posix_async(name: str, timeout: int) -> bool:
    """Async POSIX SSH reachability probe with owned child-process cleanup."""
    process = await asyncio.create_subprocess_exec(
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={timeout}",
        "-o",
        "StrictHostKeyChecking=accept-new",
        name,
        "exit 0",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        return await process.wait() == 0
    finally:
        if process.returncode is None:
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                await process.wait()


async def _probe_many_async(
    names: Sequence[str],
    timeout: int,
    *,
    max_workers: int,
    probe_coro: Callable[[str, int], Awaitable[bool]],
) -> list[bool]:
    """Probe aliases concurrently with bounded fan-out and single-pass cancellation.

    Uses ``asyncio.wait()`` rather than ``asyncio.gather()`` so cancelling the
    parent does not prematurely cancel children and trigger a second cancel
    while slower siblings are awaiting SSH process-tree cleanup.
    """
    if not names:
        return []
    semaphore = asyncio.Semaphore(max(1, int(max_workers)))

    async def _run_one(alias: str) -> bool:
        async with semaphore:
            return await probe_coro(alias, timeout)

    tasks: list[asyncio.Task[bool]] = [asyncio.create_task(_run_one(name)) for name in names]
    try:
        done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            task.result()
        return [task.result() for task in tasks]
    except BaseException:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _probe_many_windows(
    names: Sequence[str],
    timeout: int,
    *,
    max_workers: int,
    config_file: str | None = None,
) -> list[bool]:
    """Probe multiple Windows aliases concurrently with bounded fan-out."""
    return await _probe_many_async(
        names,
        timeout,
        max_workers=max_workers,
        probe_coro=lambda alias, t: _probe_windows(alias, t, config_file=config_file),
    )


def supports_async_batch() -> bool:
    """Return True when multi-host probing can use the cancellable asyncio path."""
    return IS_WINDOWS or subprocess.run is _ORIG_SUBPROCESS_RUN


def probe_aliases(
    names: Sequence[str],
    timeout: int,
    *,
    max_workers: int,
    config_file: str | None = None,
) -> list[bool]:
    """Run bounded parallel SSH probes on one cancellable main-thread event loop."""
    if IS_WINDOWS:
        return asyncio.run(
            _probe_many_windows(
                names,
                timeout,
                max_workers=max_workers,
                config_file=config_file,
            )
        )
    return asyncio.run(
        _probe_many_async(
            names,
            timeout,
            max_workers=max_workers,
            probe_coro=_probe_posix_async,
        )
    )
