"""Records for the SSH connection and its owned child channels."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol, TypedDict

from .config_sources import SSHConfig
from .manager_redaction import terminate_to_completion
from .platform import PlatformInfo
from .process import process_cleanup_pending, run_process_cleanup

_CONFIRM_CLEANUP_TIMEOUT = .25


class GuardedInputPermit(Protocol):
    """Revalidate admission at the write and withdraw it only if no write was attempted."""

    @property
    def is_current(self) -> Callable[[], bool]: ...

    @property
    def withdraw(self) -> Callable[[], Awaitable[None]]: ...


BeforeInput = Callable[[], Awaitable[GuardedInputPermit | None]]


class InputAdmission(TypedDict, total=False):
    before_input: BeforeInput


class GuardedInputUnavailable(RuntimeError):
    """The owned helper could not receive input before any write was attempted."""


class GuardedInputCleanupStarted(GuardedInputUnavailable):
    """Admission failed before input and cleanup of the owned child was attempted."""


@dataclass
class ConnectionInfo:
    """Information about an active SSH master connection."""

    host: str
    config: SSHConfig
    socket_path: Path
    master_process: asyncio.subprocess.Process | None
    platform: PlatformInfo
    port_forwards: list[str] = field(default_factory=list)
    connection_identity: str = ""
    child_processes: list[asyncio.subprocess.Process] = field(default_factory=list)
    # Every subprocess, including a Windows proxy child, uses the owning
    # ConfigSource's environment rather than a different ambient account.
    env: dict[str, str] | None = None
    session_forwards_confirmed: bool = False
    pending_spawns: int = 0
    pending_input_cleanup: int = 0

    @property
    def multiplexed(self) -> bool:
        return self.platform.supports_control_master

    async def spawn_owned(self, launch: Awaitable[asyncio.subprocess.Process]) -> asyncio.subprocess.Process:
        self.pending_spawns += 1
        try:
            for child in tuple(self.child_processes):
                self.release_settled(child)
            process = await launch
            self.child_processes.append(process)
            return process
        finally:
            self.pending_spawns -= 1

    def release_settled(self, child: asyncio.subprocess.Process) -> None:
        if child.returncode is not None and not process_cleanup_pending(child) and child in self.child_processes:
            self.child_processes.remove(child)


async def hangup_stdio(
    proc: asyncio.subprocess.Process, grace: float,
    terminate: Callable[[asyncio.subprocess.Process], Awaitable[None]],
) -> None:
    if proc.stdin is not None and not proc.stdin.is_closing():
        proc.stdin.close()
        try:
            await proc.stdin.wait_closed()
        except (AttributeError, ConnectionError, OSError):
            pass
    if proc.returncode is None:
        try:
            await asyncio.wait_for(proc.wait(), timeout=grace)
        except TimeoutError:
            await terminate(proc)


async def write_guarded_input(
    info: ConnectionInfo, proc: asyncio.subprocess.Process, data: bytes | None, lock: asyncio.Lock,
    is_current: Callable[[], bool], admit: BeforeInput,
    deadline: float | None, abort: Callable[[], Awaitable[None]],
) -> None:
    def require_input_pipe() -> asyncio.StreamWriter:
        pipe = proc.stdin
        if proc.returncode is not None or pipe is None or pipe.is_closing():
            raise GuardedInputUnavailable("SSH command input stream is unavailable")
        return pipe

    if deadline is None:
        await lock.acquire()
    else:
        try:
            await asyncio.wait_for(lock.acquire(), timeout=remaining_timeout(deadline))
        except TimeoutError:
            raise GuardedInputUnavailable("SSH input admission deadline expired") from None
    gate: asyncio.Future[GuardedInputPermit | None] | None = None
    permit: GuardedInputPermit | None = None
    try:
        try:
            if not is_current():
                raise RuntimeError("SSH connection retired before command input")
            if data is not None:
                require_input_pipe()
            if deadline is None:
                permit = await admit()
            else:
                if remaining_timeout(deadline) == 0:
                    raise GuardedInputUnavailable("SSH input admission deadline expired")
                gate = asyncio.ensure_future(admit())
                done, _ = await asyncio.wait({gate}, timeout=remaining_timeout(deadline))
                if not done or remaining_timeout(deadline) == 0:
                    raise GuardedInputUnavailable("SSH input admission deadline expired")
                permit = gate.result()
            if data is not None:
                pipe = require_input_pipe()
                if permit is not None and not permit.is_current():
                    raise GuardedInputUnavailable("SSH command input admission is no longer current")
                gate, permit = None, None
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    pipe.write(data)
                pipe.close()
        except (asyncio.CancelledError, GuardedInputUnavailable):
            if gate is not None or permit is not None:
                info.pending_input_cleanup += 1
            raise
        finally:
            lock.release()
    except (asyncio.CancelledError, GuardedInputUnavailable) as exc:
        if gate is None and permit is None:
            raise

        async def settle_no_write() -> None:
            if gate is not None:
                gate.cancel()
            try:
                await abort()
            finally:
                completed = permit
                if gate is not None:
                    await asyncio.gather(gate, return_exceptions=True)
                    completed = gate.result() if not gate.cancelled() and gate.exception() is None else None
                if completed is not None:
                    await completed.withdraw()

        try:
            # The input decision is irrevocable; no host lock is needed to settle its cleanup.
            await terminate_to_completion(settle_no_write)
        finally:
            info.pending_input_cleanup -= 1
        if isinstance(exc, GuardedInputUnavailable):
            raise GuardedInputCleanupStarted(str(exc)) from None
        raise


def remaining_timeout(deadline: float | None) -> float | None:
    return None if deadline is None else max(0.0, deadline - time.monotonic())


async def capture_before_deadline(
    capture: Awaitable[tuple[bytes, bytes]], deadline: float | None, timeout: float | None,
) -> tuple[bytes, bytes]:
    return await asyncio.wait_for(capture, timeout=timeout if deadline is None else remaining_timeout(deadline))


def carrier_transport_identity(info: ConnectionInfo) -> str:
    """Key a carrier by SSH routing plus tunnels inherited by its process."""
    forwards = sorted(
        " ".join(str(forward).split())
        for forward in getattr(info, "port_forwards", [])
    )
    if not forwards:
        return info.connection_identity
    encoded = json.dumps(
        {"connection_identity": info.connection_identity, "port_forwards": forwards},
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class DirectConnectionRetirement:
    """Keep retired direct connections out of admission until their children exit."""

    def __init__(self) -> None:
        self.pending: dict[str, ConnectionInfo] = {}

    async def disconnect(
        self, host: str, active: dict[str, ConnectionInfo], carriers: Collection[str],
        terminate: Callable[[asyncio.subprocess.Process], Awaitable[None]],
    ) -> None:
        info = self.pending.get(host)
        if info is None:
            info = active.get(host)
            if info is None:
                return
            if info.multiplexed or info.master_process is not None or carrier_transport_identity(info) in carriers:
                raise RuntimeError("Confirmed SSH disconnect requires an owned direct connection")
            self.pending[host] = active.pop(host)
        if info.pending_spawns:
            raise TimeoutError("SSH child spawn is pending")
        if info.pending_input_cleanup:
            raise TimeoutError("SSH command input cleanup is pending")
        for child in tuple(info.child_processes):
            if child.returncode is None:
                await terminate(child)
            if child.returncode is None:
                raise TimeoutError("SSH child exit was not confirmed")
            await run_process_cleanup(child, timeout=_CONFIRM_CLEANUP_TIMEOUT)
            if process_cleanup_pending(child):
                raise TimeoutError("SSH child cleanup is pending")
            info.release_settled(child)
        del self.pending[host]
