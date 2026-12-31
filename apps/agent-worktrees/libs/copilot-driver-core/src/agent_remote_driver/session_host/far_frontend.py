"""Local frontend custody for explicitly selected, newly registered far Hosts."""

from __future__ import annotations

import asyncio
import ctypes
import os
import signal
import stat
import sys
import tempfile
import threading
from collections.abc import Awaitable, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from zdd.diagnostics import process_start_time
from zdd.private_peer import PeerProcess
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal, read_frame, write_frame
from zdd.private_unix import UnixChannel, UnixListener

from . import host_registration as reg
from .osutil import child_preexec

if sys.platform == "win32":  # pragma: no cover - native far-side placement is Linux-only
    raise ImportError("far frontend placement requires a Linux registrar")

if TYPE_CHECKING:
    from .launch_v2 import LaunchRequest
    from .launch_v2_host import Held

CONTRACT = "copilot-driver.far-native-frontend"
_LIFETIME = "linux-stable-credentials-v1"
_T = TypeVar("_T")


@dataclass(frozen=True)
class FrontendPlacement:
    """Trusted in-process launch selection, not a CLI, environment or wire option.

    The trusted executable takes the private socket path, session ID and
    launch ID as its final arguments, not a Host launch secret. It must
    register after its last exec and credential transition, and may not
    exec or change credentials again after registration.
    """

    argv: tuple[str, ...] = field(repr=False)


def frontend_placement_request(parent: PeerIdentity, session_id: str, launch_id: str) -> dict[str, object]:
    """Build the trusted companion's request after checking its final native binding."""
    number = ctypes.c_int()
    try:
        control = ctypes.CDLL("libc.so.6", use_errno=True).prctl
        if (
            sys.platform != "linux" or control(2, ctypes.byref(number), 0, 0, 0) != 0
            or number.value != signal.SIGKILL or os.getppid() != parent.pid
            or str(os.geteuid()) != parent.principal
            or process_start_time(parent.pid) != parent.start_time
        ):
            raise PrivateIPCError(Refusal.AUTHORITY)
    except (OSError, AttributeError):
        raise PrivateIPCError(Refusal.AUTHORITY) from None
    return {
        "contract": CONTRACT, "version": 1, "session_id": session_id, "launch_id": launch_id,
        "lifetime": _LIFETIME,
    }


def _require_placement_owner(dirfd: int, request: LaunchRequest, held: Held) -> None:
    if not reg._str_match(request.session_id, reg._SID) or not reg._str_match(request.launch_id, reg._HEX32):
        raise reg.RegistrationError("frontend-owner-refused")
    try:
        reg._check_dir(dirfd, 0o077)
        directory = Path(os.readlink(f"/proc/self/fd/{dirfd}"))
        actual = directory.stat(follow_symlinks=False)
        pinned = os.fstat(dirfd)
        lock = os.fstat(held.lock)
        named_lock = os.stat(reg.HOST_LOCK, dir_fd=dirfd, follow_symlinks=False)
        claim = reg.parse_claim(reg._read_entry(dirfd, f"{request.launch_id}.claim"))
        if (
            not directory.is_absolute()
            or (actual.st_dev, actual.st_ino) != (pinned.st_dev, pinned.st_ino)
            or not stat.S_ISREG(lock.st_mode)
            or (lock.st_dev, lock.st_ino) != (named_lock.st_dev, named_lock.st_ino)
            or not reg.same_instance(reg.instance_check(dirfd), request.recorded)
            or held.host_pid != os.getpid() or held.host_sid != os.getsid(0)
            or process_start_time(held.host_pid) != str(held.host_start_ticks)
            or claim != {
                "kind": "host", "host_pid": held.host_pid, "host_sid": held.host_sid,
                "host_start_ticks": held.host_start_ticks, "boot_id": request.recorded["boot_id"],
                "pidns": request.recorded["pidns"], "init_start": request.recorded["init_start"],
            }
        ):
            raise reg.RegistrationError("frontend-owner-refused")
    except (OSError, KeyError, TypeError, ValueError):
        raise reg.RegistrationError("frontend-owner-refused") from None


@contextmanager
def _rendezvous() -> Iterator[Path]:
    """Keep transient AF_UNIX names short without reusing a predecessor's directory."""
    root = Path("/tmp")
    try:
        info = root.lstat()
        if (
            not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.geteuid())
            or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)
        ):
            raise reg.RegistrationError("frontend-rendezvous-unavailable")
        directory = Path(tempfile.mkdtemp(prefix="cdh-f-", dir=root))
        original = directory.lstat()
    except OSError:
        raise reg.RegistrationError("frontend-rendezvous-unavailable") from None
    try:
        yield directory / "frontend.sock"
    finally:
        try:
            current = directory.lstat()
            if (current.st_dev, current.st_ino) == (original.st_dev, original.st_ino):
                directory.rmdir()
        except OSError:
            pass


@dataclass(frozen=True, repr=False)
class FrontendReceipt:
    """Local placement evidence; no forwarded endpoint or ACP continuity claim."""

    session_id: str
    launch_id: str
    boot_id: str
    host_pid: int
    host_start_ticks: int
    frontend: PeerIdentity


class PlacedFrontend:
    """Retained exact frontend owned by the registering Host loop."""

    def __init__(
        self, dirfd: int, request: LaunchRequest, held: Held, reference: PeerProcess,
    ) -> None:
        self._dirfd, self._request, self._held = dirfd, request._replace(recorded=dict(request.recorded)), held
        self._reference = reference
        self._loop = asyncio.get_running_loop()

    def receipt(self, deadline: Deadline) -> FrontendReceipt:
        if asyncio.get_running_loop() is not self._loop:
            raise reg.RegistrationError("frontend-owner-refused")
        _require_placement_owner(self._dirfd, self._request, self._held)
        if self._reference.exited(deadline):
            raise reg.RegistrationError("frontend-peer-refused")
        return FrontendReceipt(
            self._request.session_id, self._request.launch_id, str(self._request.recorded["boot_id"]),
            self._held.host_pid, self._held.host_start_ticks, self._reference.peer,
        )

    def close(self) -> None:
        self._reference.close()


_Spawn = Callable[..., Awaitable[asyncio.subprocess.Process]]


async def _native_io(
    worker: ThreadPoolExecutor, deadline: Deadline, cancellation: threading.Event,
    operation: Callable[[], _T], *, discard: Callable[[_T], None] | None = None,
) -> _T:
    timeout = deadline.remaining()
    pending = asyncio.get_running_loop().run_in_executor(worker, operation)
    interrupted: asyncio.CancelledError | None = None
    try:
        ready, _ = await asyncio.wait({pending}, timeout=timeout)
        if ready:
            return pending.result()
    except asyncio.CancelledError as error:
        interrupted = error
    cancellation.set()
    while not pending.done():
        try:
            await asyncio.wait({pending})
        except asyncio.CancelledError as error:
            interrupted = error
    if pending.exception() is None and discard is not None:
        discard(pending.result())
    if interrupted is not None:
        raise interrupted
    raise PrivateIPCError(Refusal.DEADLINE)


async def place_frontend(
    dirfd: int, request: LaunchRequest, held: Held, selection: FrontendPlacement, spawn: _Spawn,
) -> PlacedFrontend:
    """Launch one locally owned peer and consume one request bound to that launch."""
    _require_placement_owner(dirfd, request, held)
    if (
        type(selection) is not FrontendPlacement or type(selection.argv) is not tuple
        or not selection.argv or any(type(arg) is not str or "\0" in arg for arg in selection.argv)
        or not os.path.isabs(selection.argv[0])
    ):
        raise reg.RegistrationError("frontend-mode-refused")
    cancellation = threading.Event()
    deadline = Deadline(5, cancelled=cancellation)
    reference: PeerProcess | None = None
    channel: UnixChannel | None = None
    try:
        with _rendezvous() as endpoint, closing(UnixListener(endpoint)) as listener, ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="far-native-frontend",
        ) as worker:
            process = await asyncio.wait_for(
                spawn(
                    *selection.argv, str(endpoint), request.session_id, request.launch_id,
                    stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL, env={"PATH": os.defpath},
                    preexec_fn=child_preexec(required_parent=held.host_pid),
                ),
                timeout=deadline.remaining(),
            )
            deadline.remaining()
            birth = process_start_time(process.pid)
            if birth is None or process.returncode is not None:
                raise reg.RegistrationError("frontend-peer-refused")
            peer = PeerIdentity(process.pid, birth, str(os.geteuid()))
            accepted = await _native_io(
                worker, deadline, cancellation, lambda: listener.accept(deadline, expected=peer),
                discard=UnixChannel.close,
            )
            channel = accepted
            wire = await _native_io(worker, deadline, cancellation, lambda: read_frame(accepted, deadline))
            if type(wire) is not dict or type(wire.get("version")) is not int or wire != {
                "contract": CONTRACT, "version": 1,
                "session_id": request.session_id, "launch_id": request.launch_id,
                "lifetime": _LIFETIME,
            }:
                raise reg.RegistrationError("frontend-request-refused")
            reference = channel.retain_peer(deadline)
            placed = PlacedFrontend(dirfd, request, held, reference)
            placed.receipt(deadline)
            await _native_io(worker, deadline, cancellation, lambda: write_frame(accepted, {"placed": True}, deadline))
            placed.receipt(deadline)
            reference = None
            return placed
    except PrivateIPCError:
        raise reg.RegistrationError("frontend-peer-refused") from None
    finally:
        cancellation.set()
        if channel is not None:
            channel.close()
        if reference is not None:
            reference.close()
