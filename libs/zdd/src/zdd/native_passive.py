"""Prepare and read back a selected native standby without publishing a route."""

from __future__ import annotations

import json
import math
import os
import re
import socket
import stat
import sys
import time
import uuid
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from . import breadcrumb, process_exit, routing
from .cutover_lock import CutoverBorrowError, CutoverLock, lock_path
from .diagnostics import process_start_time
from .native_passive_runtime import RuntimeSupport, probe_runtime
from .native_passive_unit import NativePreparationError, NativeUnit, linux_uid, read_native_unit
from .private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal, read_frame, write_frame

_DIRECTORY = ".native-passive"
_LIMIT = 8192
_LOOPBACK = "127.0.0.1"

ReadUnit = Callable[[str, float], NativeUnit]


@dataclass(frozen=True)
class SelectedService:
    root: Path
    routing_root: Path
    unit: str
    generation: str

    @property
    def stage(self) -> Path:
        return self.root / _DIRECTORY

    def verify_unit(self, unit: NativeUnit) -> None:
        if unit.name != self.unit or unit.working_directory != self.root:
            raise NativePreparationError("native definition does not belong to this selection")
        if unit.refusal_restart_prevented is not True:
            raise NativePreparationError("selected native unit has no verified non-restart policy for staging refusal")


@dataclass(frozen=True)
class Preparation:
    id: str
    predecessor: routing.Endpoint
    port: int
    candidate: PeerIdentity
    unit: str
    invocation: str
    inode: int


@dataclass(frozen=True)
class _Request:
    id: str
    owner: PeerIdentity
    predecessor: routing.Endpoint
    port: int
    expires: float

    def wire(self, selected: SelectedService) -> dict[str, object]:
        return {
            "version": 1, "id": self.id, "unit": selected.unit, "generation": selected.generation,
            "root": str(selected.root), "routing_root": str(selected.routing_root),
            "owner_pid": self.owner.pid, "owner_birth": self.owner.start_time,
            "predecessor": self.predecessor.to_dict(), "port": self.port, "expires": self.expires,
        }

    def deadline(self) -> Deadline:
        left = self.expires - time.monotonic()
        if not 0 < left <= 120:
            raise NativePreparationError("native preparation request expired or has an invalid budget")
        return Deadline(left)


def _private_directory(path: Path, *, private: bool) -> os.stat_result:
    info = path.lstat()
    if (
        not path.is_absolute() or path.resolve(strict=True) != path
        or not stat.S_ISDIR(info.st_mode) or info.st_uid != linux_uid()
        or info.st_mode & (0o077 if private else 0o022)
    ):
        raise NativePreparationError("native preparation directory ownership is unavailable")
    return info


def _request_path(selected: SelectedService) -> Path:
    return selected.stage / "request.json"


def _readback_path(selected: SelectedService) -> Path:
    address = selected.stage / "readback.sock"
    if len(os.fsencode(address)) > 107:
        raise NativePreparationError("native preparation readback path is too long")
    return address


def preparation_pending(root: Path) -> bool:
    if sys.platform != "linux":
        return False
    try:
        (root / _DIRECTORY).lstat()
    except FileNotFoundError:
        return False
    return True


def _read_private(path: Path) -> object:
    if sys.platform != "linux":
        raise NativePreparationError("native preparation requires Linux")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        raw = stream.read(_LIMIT + 1)
    if (
        not stat.S_ISREG(info.st_mode) or info.st_uid != linux_uid() or info.st_nlink != 1
        or info.st_mode & 0o077 or len(raw) > _LIMIT
    ):
        raise NativePreparationError("native preparation request is not owned")
    return json.loads(raw)


def _write_new(path: Path, data: dict[str, object]) -> None:
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
        json.dump(data, stream)
        stream.flush()
        os.fsync(stream.fileno())


def _read_request(selected: SelectedService) -> _Request:
    _private_directory(selected.root, private=False)
    _private_directory(selected.stage, private=True)
    data = _read_private(_request_path(selected))
    if not isinstance(data, dict):
        raise NativePreparationError("native preparation request is invalid")
    old = data.get("predecessor")
    predecessor = routing.Endpoint.from_dict(old) if isinstance(old, dict) else None
    expires, port = data.get("expires"), data.get("port")
    identity = data.get("id")
    if (
        predecessor is None or old != predecessor.to_dict() or type(port) is not int
        or not 0 < port < 65536 or port == predecessor.port
        or not isinstance(expires, (int, float)) or isinstance(expires, bool)
        or not math.isfinite(expires) or not isinstance(identity, str)
        or re.fullmatch(r"[a-f0-9]{32}", identity) is None or type(data.get("version")) is not int
    ):
        raise NativePreparationError("native preparation request is invalid")
    request = _Request(
        identity, PeerIdentity(data["owner_pid"], data["owner_birth"], str(linux_uid())),
        predecessor, port, expires,
    )
    if request.wire(selected) != data:
        raise NativePreparationError("native preparation request does not match selected service")
    return request


def _verify_predecessor(selected: SelectedService, request: _Request) -> None:
    request.deadline()
    table = routing.read_table(selected.routing_root, strict=True) or {}
    old = request.predecessor
    if (
        old.pid is None or old.process_start_time is None or old.generation <= 0
        or old.client_host != _LOOPBACK or table.get("active") != old.to_dict()
        or os.path.lexists(breadcrumb.breadcrumb_path(selected.routing_root))
        or not _holds_cutover_lock(lock_path(selected.routing_root), request.owner.pid)
        or process_start_time(request.owner.pid) != request.owner.start_time
    ):
        raise NativePreparationError("incumbent or cutover ownership changed during preparation")
    with process_exit.open_process(old.pid, old.process_start_time) as process:
        if process.wait(0):
            raise NativePreparationError("incumbent exited during preparation")


def _holds_cutover_lock(path: Path, pid: int) -> bool:
    if sys.platform != "linux":
        return False
    import fcntl

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "r", encoding="ascii") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != linux_uid() or info.st_mode & 0o022:
            return False
        try:
            fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return stream.read(32).strip() == str(pid) and os.path.samestat(info, path.lstat())
        return False


def _claim_data(request: _Request, peer: PeerIdentity, invocation: str) -> dict[str, object]:
    return {"id": request.id, "pid": peer.pid, "birth": peer.start_time, "invocation": invocation}


def _release_matched_request(
    selected: SelectedService, request: _Request, peer: PeerIdentity, invocation: str,
) -> None:
    claim = selected.stage / "claim.json"
    ready = selected.stage / "readback-ready"
    if (
        _read_request(selected) != request or _read_private(claim) != _claim_data(request, peer, invocation)
        or _read_private(ready) != {"id": request.id}
        or {entry.name for entry in selected.stage.iterdir()} != {"request.json", "claim.json", ready.name}
    ):
        raise NativePreparationError("native preparation request changed before settlement")
    ready.unlink()
    claim.unlink()
    _request_path(selected).unlink()
    selected.stage.rmdir()


def _listener(peer: PeerIdentity, fd: object, inode: object, port: int) -> int:
    if type(fd) is not int or fd < 0 or type(inode) is not int or inode <= 0:
        raise NativePreparationError("native passive socket receipt is invalid")
    proc = Path("/proc") / str(peer.pid)
    address = int.from_bytes(socket.inet_aton(_LOOPBACK), sys.byteorder)
    local = f"{address:08X}:{port:04X}"
    if (
        not os.path.samestat((proc / "ns/net").stat(), Path("/proc/self/ns/net").stat())
        or os.readlink(proc / "fd" / str(fd)) != f"socket:[{inode}]"
    ):
        raise NativePreparationError("native passive socket is not owned by the selected process")
    with (proc / "net/tcp").open(encoding="ascii") as stream:
        table = stream.read((4 << 20) + 1)
    if len(table) > 4 << 20:
        raise NativePreparationError("native TCP listener evidence exceeds its bound")
    for line in table.splitlines()[1:]:
        row = line.split()
        if len(row) >= 10 and (row[1], row[3], row[9]) == (local, "0A", str(inode)):
            return inode
    raise NativePreparationError("native passive socket has not begun listening")


def serve_requested_preparation(
    selected: SelectedService, *, read_unit: ReadUnit | None = None,
) -> bool:
    """Divert an admitted native startup before opening application state.

    No request preserves the existing boot path. Any present but unconfirmed
    request refuses instead of falling back to ordinary startup.
    """
    if not preparation_pending(selected.root):
        return False
    from .private_unix import UnixListener

    inspect = read_unit if read_unit is not None else read_native_unit
    try:
        address = _readback_path(selected)
        request = _read_request(selected)
        deadline = request.deadline()
        _verify_predecessor(selected, request)
        unit = inspect(selected.unit, deadline.remaining())
        selected.verify_unit(unit)
        peer = unit.peer()
        if peer.pid != os.getpid() or unit.invocation != os.environ.get("INVOCATION_ID"):
            raise NativePreparationError("preparation did not start in the selected native invocation")
        # A manager retry must not consume the same request after a crash.
        _write_new(selected.stage / "claim.json", _claim_data(request, peer, unit.invocation))
        with socket.socket() as standby:
            standby.bind((_LOOPBACK, request.port))
            standby.listen(1)
            fd, inode = standby.fileno(), os.fstat(standby.fileno()).st_ino
            with closing(UnixListener(address)) as receiver:
                # The socket pathname itself appears before listen has succeeded.
                _write_new(selected.stage / "readback-ready", {"id": request.id})
                with closing(receiver.accept(deadline, expected=request.owner)) as channel:
                    _verify_predecessor(selected, request)
                    write_frame(channel, {
                        "operation": "passive-prepared", "id": request.id, "port": request.port,
                        "fd": fd, "inode": inode, "ready": False,
                    }, deadline)
                    if read_frame(channel, deadline) != {"operation": "release-preparation", "id": request.id}:
                        raise NativePreparationError("native preparation release was not confirmed")
                    standby.close()
                    write_frame(channel, {"released": request.id}, deadline)
                    try:
                        read_frame(channel, deadline)
                    except PrivateIPCError as error:
                        if error.reason is not Refusal.CLOSED:
                            raise
                    else:
                        raise NativePreparationError("native preparation channel must close after release")
        return True
    except (OSError, ValueError, KeyError, PrivateIPCError, routing.ActivePublicationRefused):
        raise NativePreparationError("selected native preparation is unconfirmed; incumbent retained") from None


def _wait_for_clean_exit(
    selected: SelectedService, started: NativeUnit, runtime: RuntimeSupport,
    verify_definition: Callable[[NativeUnit], Path], inspect: ReadUnit, deadline: Deadline,
) -> None:
    delay = 0.25
    while True:
        settled = inspect(selected.unit, deadline.remaining())
        selected.verify_unit(settled)
        runtime.verify_unchanged(verify_definition(settled))
        if settled.clean_exit_of(started):
            return
        if settled != started and not settled.clean_stop_post_of(started):
            raise NativePreparationError("native preparation exit or pending restart is unconfirmed")
        time.sleep(min(delay, deadline.remaining()))
        delay = min(delay * 2, 2.0)


def prepare_native_unit(
    selected: SelectedService, predecessor: routing.Endpoint, port: int, *,
    lease: CutoverLock, verify_definition: Callable[[NativeUnit], Path],
    start_selected: Callable[[NativeUnit, float], None], timeout: float,
    read_unit: ReadUnit | None = None,
) -> Preparation:
    """Run bounded prepare/readback and release; this is not promotion authority.

    The definition owner must return the exact interpreter the verified unit
    selects. That interpreter must answer the read-only preparation probe.
    The start authority must refuse if the supplied exact unit state changed.
    """
    from .private_unix import connect

    if (
        sys.platform != "linux" or lease.path != lock_path(selected.routing_root)
        or type(port) is not int or not 0 < port < 65536 or port == predecessor.port
        or type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120
    ):
        raise NativePreparationError("exact cutover authority and bounded native preparation are required")
    try:
        lease.require_owned()
    except CutoverBorrowError as error:
        raise NativePreparationError("exact cutover authority belongs to another execution") from error
    address = _readback_path(selected)
    inspect = read_unit if read_unit is not None else read_native_unit
    birth = process_start_time(os.getpid())
    if birth is None:
        raise NativePreparationError("native preparation requester identity is unavailable")
    request = _Request(
        uuid.uuid4().hex, PeerIdentity(os.getpid(), birth, str(os.getuid())),
        predecessor, port, time.monotonic() + timeout,
    )
    deadline = request.deadline()
    _verify_predecessor(selected, request)
    _private_directory(selected.root, private=False)
    initial = inspect(selected.unit, deadline.remaining())
    selected.verify_unit(initial)
    if (
        initial.active_state != "inactive" or initial.sub_state != "dead"
        or initial.main_pid != 0 or initial.job != 0
    ):
        raise NativePreparationError("selected native service is not independently inactive")
    runtime = probe_runtime(
        verify_definition(initial), selected.unit, selected.generation, selected.root, deadline.remaining(),
    )
    try:
        lease.require_owned()
        selected.stage.mkdir(mode=0o700)
        _write_new(_request_path(selected), request.wire(selected))
        _verify_predecessor(selected, request)
        if inspect(selected.unit, deadline.remaining()) != initial:
            raise NativePreparationError("selected native service changed before preparation start")
        if probe_runtime(
            verify_definition(initial), selected.unit, selected.generation, selected.root, deadline.remaining(),
        ) != runtime:
            raise NativePreparationError("selected native runtime changed before preparation start")
        runtime.verify_unchanged(verify_definition(initial))
        before_start = inspect(selected.unit, deadline.remaining())
        if before_start != initial:
            raise NativePreparationError("selected native service changed during runtime verification")
        _verify_predecessor(selected, request)
        # A failed or uncertain start retains the request. Never replay it or
        # remove the fence while the native manager may still execute it.
        lease.require_owned()
        start_selected(before_start, deadline.remaining())
        while not os.path.lexists(selected.stage / "readback-ready"):
            time.sleep(deadline.wait_slice())
        unit = inspect(selected.unit, deadline.remaining())
        selected.verify_unit(unit)
        runtime.verify_unchanged(verify_definition(unit))
        peer = unit.peer()
        if peer.pid == predecessor.pid or peer.pid == request.owner.pid or unit.invocation == initial.invocation:
            raise NativePreparationError("passive start did not produce an independent native invocation")
        with process_exit.open_process(peer.pid, peer.start_time) as process:
            with closing(connect(address, peer, deadline)) as channel:
                reply = read_frame(channel, deadline)
                if (
                    reply.get("operation") != "passive-prepared" or reply.get("id") != request.id
                    or type(reply.get("port")) is not int or reply["port"] != request.port
                    or reply.get("ready") is not False
                ):
                    raise NativePreparationError("selected unit did not confirm passive preparation")
                inode = _listener(peer, reply.get("fd"), reply.get("inode"), request.port)
                if inspect(selected.unit, deadline.remaining()) != unit or unit.peer() != peer:
                    raise NativePreparationError("selected native invocation changed during readback")
                lease.require_owned()
                _verify_predecessor(selected, request)
                write_frame(channel, {"operation": "release-preparation", "id": request.id}, deadline)
                if read_frame(channel, deadline) != {"released": request.id}:
                    raise NativePreparationError("native preparation release is unconfirmed")
            while not process.wait(min(deadline.remaining(), 30.0)):
                pass
        _wait_for_clean_exit(selected, unit, runtime, verify_definition, inspect, deadline)
        lease.require_owned()
        _verify_predecessor(selected, request)
        _release_matched_request(selected, request, peer, unit.invocation)
        return Preparation(request.id, predecessor, port, peer, unit.name, unit.invocation, inode)
    except (OSError, ValueError, CutoverBorrowError, PrivateIPCError, routing.ActivePublicationRefused):
        raise NativePreparationError("selected native preparation is unconfirmed; incumbent retained") from None
