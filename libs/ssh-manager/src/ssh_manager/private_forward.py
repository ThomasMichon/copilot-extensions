"""Own a POSIX SSH LocalForward and its private Unix socket generation."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from functools import partial
import os
import time
from typing import TypeVar, cast

from agent_procutil.command_pipe import CommandPipe
from .config_sources import SSHConfig
from .forward import build_forward_ssh_args
from .local_endpoint import UnixEndpoint, _SocketLease
from .process import terminate_ssh_process_tree
from .proxy import create_ssh_subprocess, ssh_process_env
from .redaction import redacted_body, redacted_exit

_GATED_STARTS = ThreadPoolExecutor(max_workers=4, thread_name_prefix="ssh-gated-start")
_GATED_START_TIMEOUT_S = 2.0
_T = TypeVar("_T")


async def _join_owned(task: asyncio.Future[_T]) -> bool:
    interrupted = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            interrupted = True
    return interrupted


async def _start_gated(pipe: CommandPipe, start: Callable[[], None]) -> None:
    deadline = time.monotonic() + _GATED_START_TIMEOUT_S
    pipe.deadline = deadline
    queued = _GATED_STARTS.submit(copy_context().run, start)
    startup = asyncio.wrap_future(queued)
    try:
        done, _ = await asyncio.wait({startup}, timeout=max(0.0, deadline - time.monotonic()))
        if not done:
            raise TimeoutError("private forward start deadline")
        startup.result()
    except (asyncio.CancelledError, TimeoutError) as exc:
        if not queued.cancel():
            interrupted = await _join_owned(startup)
            if not startup.cancelled():
                startup.exception()
            if interrupted:
                raise asyncio.CancelledError from exc
        raise


def _process_scope_settled(process: asyncio.subprocess.Process) -> bool:
    # The SSH launch made the retained child its own group leader. After
    # its exit, only a read-only existence check is safe for that number.
    probe = getattr(os, "killpg", None)
    if process.returncode is None or not callable(probe) or process.pid <= 0:
        return False
    try:
        probe(process.pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


class PrivateUnixForward:
    """The only establish, refresh and retirement owner of each socket lease."""

    _redact = True

    def __init__(
        self, config: SSHConfig, remote_port: int, *,
        ready_timeout: float = 40.0, probe_interval: float = .25, caller_owned: bool = False,
    ) -> None:
        if type(remote_port) is not int or not 0 < remote_port <= 65535:
            raise ValueError("Invalid far-side port")
        self._config = config
        self._remote_port = remote_port
        self._ready_timeout = ready_timeout
        self._probe_interval = probe_interval
        self._caller_owned = caller_owned
        self._lock = asyncio.Lock()
        self._lease: _SocketLease | None = None

    @property
    def cleanup_pending(self) -> bool:
        return self._lease is not None

    def owned_process_ids(self) -> tuple[int, int] | None:
        owner = self._lease.caller_owned if self._lease is not None else None
        if owner is None or owner.process is None or owner.native_pid is None:
            return None
        return owner.process.pid, owner.native_pid

    def socket_directory_witness(self) -> dict[str, object]:
        if self._lease is None or self._lease.caller_owned is None:
            raise ConnectionError("Private SSH forward custody is unavailable")
        return self._lease.directory_witness()

    @redacted_exit("private local forward establish")
    async def establish(
        self, *, before_exec: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> UnixEndpoint:
        async with self._lock:
            return await self._establish(before_exec)

    async def _establish(
        self, before_exec: Callable[[int, int], Awaitable[None]] | None = None,
    ) -> UnixEndpoint:
        if self._lease is not None:
            raise ConnectionError("Previous private SSH forward generation still held")
        if before_exec is not None and not self._caller_owned:
            raise ConnectionError("Gated SSH forward custody is unavailable")
        lease = _SocketLease.allocate()
        self._lease = lease
        try:
            args = build_forward_ssh_args(
                self._config, None, self._remote_port, _unix_lease=lease,
            )
            if self._caller_owned:
                lease.caller_owned = CommandPipe()
                loop = asyncio.get_running_loop()

                def persist_guardian(guardian: int, native: int, deadline: float) -> None:
                    assert before_exec is not None
                    async def publish() -> None:
                        await before_exec(guardian, native)

                    stored = asyncio.run_coroutine_threadsafe(publish(), loop)
                    try:
                        stored.result(timeout=max(0.0, deadline - time.monotonic()))
                    except BaseException:
                        stored.cancel()
                        raise

                pinned_env = ssh_process_env(self._config)
                start = partial(
                    lease.caller_owned.start, args, os.getcwd(),
                    dict(os.environ) if pinned_env is None else pinned_env,
                    **({"before_exec": persist_guardian} if before_exec is not None else {}),
                )
                # The gated callback's durable write may itself need the default executor.
                if before_exec is not None:
                    await _start_gated(lease.caller_owned, start)
                else:
                    startup = asyncio.create_task(asyncio.to_thread(start))
                    if await _join_owned(startup):
                        if not startup.cancelled():
                            startup.exception()
                        raise asyncio.CancelledError
                    startup.result()
            else:
                spawning = asyncio.ensure_future(redacted_body(True, "private forward spawn", lambda:
                    create_ssh_subprocess(
                        *args, config=self._config, env=ssh_process_env(self._config),
                        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL, redact_diagnostics=True,
                    ),
                ))
                try:
                    lease.process = await asyncio.shield(spawning)
                except asyncio.CancelledError:
                    await _join_owned(spawning)
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        lease.process = spawning.result()
                        lease.stamp = lease.probe_identity()
                    raise
            await self._wait_ready(lease, lease.process)
            lease.admitted = True
            return UnixEndpoint(lease)
        except BaseException:
            with contextlib.suppress(Exception):
                await self._retire_owned(lease)
            raise

    async def _wait_ready(
        self, lease: _SocketLease, process: asyncio.subprocess.Process | None,
    ) -> None:
        loop = asyncio.get_running_loop()
        open_unix_connection = getattr(asyncio, "open_unix_connection", None)
        if not callable(open_unix_connection):
            raise ConnectionError("Private Unix sockets are unsupported")
        deadline = loop.time() + self._ready_timeout
        while lease.process_alive() and (remaining := deadline - loop.time()) > 0:
            try:
                stamp = lease.probe_identity()
            except FileNotFoundError:
                pass
            else:
                lease.stamp = stamp
                try:
                    _, writer = cast(
                        tuple[asyncio.StreamReader, asyncio.StreamWriter],
                        await asyncio.wait_for(open_unix_connection(lease.path), min(1.0, remaining)),
                    )
                except (OSError, TimeoutError, asyncio.TimeoutError):
                    pass
                else:
                    writer.close()
                    try:
                        await asyncio.wait_for(writer.wait_closed(), min(1.0, remaining))
                    except (OSError, TimeoutError, asyncio.TimeoutError):
                        writer.transport.abort()
                    lease.probe_identity()
                    if lease.process_alive():
                        return
            await asyncio.sleep(min(self._probe_interval, max(0, deadline - loop.time())))
        raise ConnectionError("Private SSH forward did not become ready")

    @redacted_exit("private local forward refresh")
    async def refresh(self, endpoint: UnixEndpoint) -> UnixEndpoint:
        async with self._lock:
            if self._lease is not endpoint._lease:
                raise ConnectionError("Private SSH forward generation has changed")
            await self._retire_owned(endpoint._lease)
            return await self._establish()

    @redacted_exit("private local forward cancel")
    async def cancel(self, endpoint: UnixEndpoint | None = None) -> None:
        expected = endpoint._lease if endpoint is not None else self._lease
        async with self._lock:
            if expected is not None and self._lease is expected:
                await self._retire_owned(expected)

    async def _retire_owned(self, lease: _SocketLease) -> None:
        task = asyncio.ensure_future(redacted_body(
            True, "private forward teardown", lambda: self._retire(lease),
        ))
        if await _join_owned(task):
            if not task.cancelled():
                task.exception()
            raise asyncio.CancelledError
        task.result()

    async def _retire(self, lease: _SocketLease) -> None:
        lease.admitted = False
        process = lease.process
        if lease.caller_owned is not None:
            await asyncio.to_thread(lease.caller_owned.close, time.monotonic() + 4)
        if process is not None and process.returncode is None:
            await terminate_ssh_process_tree(process)
        if process is not None and not _process_scope_settled(process):
            raise ConnectionError("Private SSH forward process scope is unsettled")
        lease.dispose(settled_process=process is not None or lease.caller_owned is not None)
        self._lease = None
