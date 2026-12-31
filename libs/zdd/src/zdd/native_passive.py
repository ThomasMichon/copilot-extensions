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
from contextlib import closing, nullcontext
from dataclasses import dataclass, replace
from enum import Enum
from pathlib import Path

from . import breadcrumb, process_exit, routing
from .cutover_lock import CutoverBorrowError, CutoverLock, lock_path
from .diagnostics import process_start_time
from .native_passive_runtime import RuntimeSupport, probe_runtime, qualify_start_binding, verify_start_binding
from .native_passive_stage import locked_launcher_publication, locked_stage, sync_directory
from .native_passive_unit import NativePreparationError, NativeUnit, PreparationReason, linux_uid, read_native_unit
from .private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal, read_frame, write_frame

_DIRECTORY = ".native-passive"
_LIMIT = 8192
_LOOPBACK = "127.0.0.1"

ReadUnit = Callable[[str, float], NativeUnit]


class StartAdmission(Enum):
    """Decision supplied by the existing selected-unit authority, not a local policy."""

    ALLOWED = "allowed"
    MAINTENANCE_INHIBITED = "maintenance-inhibited"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class RetryReadback:
    """A native retry completed diagnosis, not application readiness or release."""

    request_id: str
    incumbent: str
    prior_outcome: str
    repair_evidence: bool

    def report(self) -> dict[str, object]:
        return {
            "schema": "zdd.native-passive-result", "version": 1,
            "state": "native-retry-reconciled", "id": self.request_id,
            "incumbent": self.incumbent, "prior_outcome": self.prior_outcome, "ready": False,
            "next_action": "reconcile-retained-preparation" if self.repair_evidence
            else "inspect-exact-prior-owner-and-retained-preparation",
        }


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


@dataclass(frozen=True)
class Preparation:
    id: str
    predecessor: routing.Endpoint
    port: int
    candidate: PeerIdentity
    unit: str
    invocation: str
    inode: int
    selection: SelectedService | None = None


@dataclass(frozen=True)
class _Request:
    id: str
    owner: PeerIdentity
    predecessor: routing.Endpoint
    port: int
    expires: float
    runtime: RuntimeSupport
    launcher: RuntimeSupport | None = None

    def wire(self, selected: SelectedService) -> dict[str, object]:
        record: dict[str, object] = {
            "version": 2, "id": self.id, "unit": selected.unit, "generation": selected.generation,
            "root": str(selected.root), "routing_root": str(selected.routing_root),
            "owner_pid": self.owner.pid, "owner_birth": self.owner.start_time,
            "predecessor": self.predecessor.to_dict(), "port": self.port, "expires": self.expires,
            "runtime": self.runtime.wire(),
        }
        if self.launcher is not None:
            record.update(version=3, launcher=self.launcher.wire())
        return record

    def deadline(self) -> Deadline:
        left = self.expires - time.monotonic()
        if not 0 < left <= 120:
            raise NativePreparationError(
                "native preparation request expired or has an invalid budget",
                reason=PreparationReason.REQUEST_DEADLINE,
            )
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


def _dispatch_path(selected: SelectedService) -> Path:
    return selected.stage / "dispatch.json"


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
    sync_directory(path.parent)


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
    launcher = data.get("launcher")
    request = _Request(
        identity, PeerIdentity(data["owner_pid"], data["owner_birth"], str(linux_uid())),
        predecessor, port, expires, RuntimeSupport.from_wire(data.get("runtime")),
        RuntimeSupport.from_wire(launcher) if launcher is not None else None,
    )
    if request.wire(selected) != data:
        raise NativePreparationError("native preparation request does not match selected service")
    return request


def _verify_incumbent(selected: SelectedService, old: routing.Endpoint) -> None:
    table = routing.read_table(selected.routing_root, strict=True) or {}
    if (
        old.pid is None or old.process_start_time is None or old.generation <= 0
        or old.client_host != _LOOPBACK or table.get("active") != old.to_dict()
        or os.path.lexists(breadcrumb.breadcrumb_path(selected.routing_root))
    ):
        raise NativePreparationError(
            "incumbent ownership changed during preparation", reason=PreparationReason.INCUMBENT,
        )
    with process_exit.open_process(old.pid, old.process_start_time) as process:
        if process.wait(0):
            raise NativePreparationError("incumbent exited during preparation", reason=PreparationReason.INCUMBENT)


def _verify_predecessor(selected: SelectedService, request: _Request) -> None:
    request.deadline()
    _verify_incumbent(selected, request.predecessor)
    if (
        not _holds_cutover_lock(lock_path(selected.routing_root), request.owner.pid)
        or process_start_time(request.owner.pid) != request.owner.start_time
    ):
        raise NativePreparationError("cutover owner changed during preparation", reason=PreparationReason.CUTOVER_OWNER)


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


def _claim_data(request: _Request, peer: PeerIdentity, unit: NativeUnit) -> dict[str, object]:
    return {
        "id": request.id, "pid": peer.pid, "birth": peer.start_time,
        "invocation": unit.invocation, "restarts": unit.restarts,
        "unit": unit.name, "fragment": str(unit.fragment), "root": str(unit.working_directory),
    }


def _recorded_retry_exited(
    request: _Request, unit: NativeUnit, old: object, claim: dict[str, object], outcome: str,
) -> bool:
    if not isinstance(old, dict) or old.get("previous") != claim or old.get("outcome") != outcome:
        return False
    retry = old.get("retry")
    if not isinstance(retry, dict):
        return False
    pid, birth, invocation, restarts = (retry.get(key) for key in ("pid", "birth", "invocation", "restarts"))
    prior_restarts = claim.get("restarts")
    if (
        type(pid) is not int or pid <= 0 or not isinstance(birth, str)
        or not isinstance(invocation, str) or re.fullmatch(r"[a-f0-9]{32}", invocation) is None
        or invocation in (claim.get("invocation"), unit.invocation)
        or type(prior_restarts) is not int or type(restarts) is not int or not prior_restarts < restarts < unit.restarts
    ):
        return False
    peer = PeerIdentity(pid, birth, str(linux_uid()))
    prior_unit = replace(unit, main_pid=pid, invocation=invocation, restarts=restarts)
    return retry == _claim_data(request, peer, prior_unit) and process_exit.observe_original_exit(pid, birth)


def _publish_retry(selected: SelectedService, request: _Request, record: dict[str, object]) -> None:
    # A crash while writing must not leave partial or extra files in the active stage.
    pending = selected.root / f".native-passive-retry-{request.id}"
    if os.path.lexists(pending):
        info = pending.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != linux_uid() or info.st_nlink != 1 or info.st_mode & 0o077:
            raise NativePreparationError("native retry staging ownership is unavailable")
        pending.unlink()
    _write_new(pending, record)
    pending.replace(selected.stage / "retry.json")
    sync_directory(selected.stage)
    sync_directory(selected.root)


def _retry_readback(
    selected: SelectedService, request: _Request, unit: NativeUnit, peer: PeerIdentity,
) -> RetryReadback:
    claim = _read_private(selected.stage / "claim.json")
    if (
        not isinstance(claim, dict) or claim.get("id") != request.id
        or type(claim.get("pid")) is not int or claim["pid"] == peer.pid
        or not isinstance(claim.get("birth"), str)
        or not isinstance(claim.get("invocation"), str) or claim["invocation"] == unit.invocation
        or type(claim.get("restarts")) is not int or unit.restarts <= claim["restarts"]
        or claim.get("unit") != unit.name or claim.get("fragment") != str(unit.fragment)
        or claim.get("root") != str(unit.working_directory)
    ):
        raise NativePreparationError("retained preparation does not establish a native retry")
    prior = PeerIdentity(claim["pid"], claim["birth"], str(linux_uid()))
    if not process_exit.observe_original_exit(prior.pid, prior.start_time):
        raise NativePreparationError("prior native preparation may still be running")
    try:
        outcome = _read_private(selected.stage / "outcome.json")
    except FileNotFoundError:
        outcome = None
    previous = "unconfirmed"
    if (
        isinstance(outcome, dict) and outcome.get("claim") == claim
        and outcome.get("state") in ("refused", "refused-before-listener", "released")
    ):
        previous = outcome["state"]
    incumbent = "unconfirmed"
    try:
        _verify_incumbent(selected, request.predecessor)
    except (OSError, ValueError, NativePreparationError, routing.ActivePublicationRefused):
        pass
    else:
        incumbent = "exact-route-and-process-retained"
    repair_evidence = False
    if incumbent == "exact-route-and-process-retained" and previous in ("released", "refused-before-listener"):
        evidence: dict[str, object] = {
            "previous": claim, "retry": _claim_data(request, peer, unit), "outcome": previous,
        }
        try:
            recorded = _read_private(selected.stage / "retry.json")
        except FileNotFoundError:
            _publish_retry(selected, request, evidence)
            repair_evidence = True
        else:
            if recorded == evidence:
                repair_evidence = True
            elif _recorded_retry_exited(request, unit, recorded, claim, previous):
                _publish_retry(selected, request, evidence)
                repair_evidence = True
    return RetryReadback(request.id, incumbent, previous, repair_evidence)


def _release_matched_request(
    selected: SelectedService, request: _Request, peer: PeerIdentity, unit: NativeUnit,
    stage: os.stat_result, deadline: Deadline,
) -> None:
    exact = _claim_data(request, peer, unit)
    _clear_matched_request(selected, request, exact, "released", stage, deadline)


def _released_socket(path: Path, ready: object, request: _Request) -> bool:
    if not isinstance(ready, dict) or ready.get("id") != request.id:
        raise NativePreparationError("native preparation readiness changed before settlement")
    stamp = ready.get("socket")
    if set(ready) == {"id"}:
        stamp = None
    elif (
        set(ready) != {"id", "socket"} or not isinstance(stamp, list)
        or len(stamp) != 3 or any(type(value) is not int for value in stamp)
    ):
        raise NativePreparationError("native preparation socket witness is invalid")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISSOCK(info.st_mode) or info.st_uid != linux_uid() or info.st_mode & 0o077
        or stamp != [info.st_dev, info.st_ino, info.st_ctime_ns]
    ):
        raise NativePreparationError("native preparation socket changed before settlement")
    return True


def _clear_matched_request(
    selected: SelectedService, request: _Request, claim_data: dict[str, object], outcome_state: str,
    stage: os.stat_result, deadline: Deadline, retry_data: dict[str, object] | None = None,
) -> None:
    claim = selected.stage / "claim.json"
    ready = selected.stage / "readback-ready"
    address = _readback_path(selected)
    outcome = selected.stage / "outcome.json"
    retry = selected.stage / "retry.json"
    dispatch = _dispatch_path(selected)
    expected = {"request.json", dispatch.name, claim.name, outcome.name}
    if outcome_state == "released":
        expected.add(ready.name)
    if retry_data is not None:
        expected.add(retry.name)
    with locked_stage(selected.stage, deadline) as current:
        if (
            not os.path.samestat(stage, current) or _read_request(selected) != request
            or _read_private(dispatch) != {"id": request.id} or _read_private(claim) != claim_data
            or _read_private(outcome) != {"state": outcome_state, "claim": claim_data}
            or (retry_data is not None and _read_private(retry) != retry_data)
        ):
            raise NativePreparationError("native preparation request changed before settlement")
        proof = _read_private(ready) if outcome_state == "released" else None
        stale = outcome_state == "released" and _released_socket(address, proof, request)
        if {entry.name for entry in selected.stage.iterdir()} != expected | ({address.name} if stale else set()):
            raise NativePreparationError("native preparation request changed before settlement")
        if stale and _released_socket(address, proof, request):
            address.unlink()
        _retire_stage(selected, request, current, expected)


def _reap_retired_stage(retired: Path, identity: os.stat_result, entries: set[str]) -> None:
    """Best-effort removal of exact terminal evidence after startup is unblocked."""
    if not os.path.samestat(identity, retired.lstat()) or {p.name for p in retired.iterdir()} != entries:
        return
    for name in sorted(entries):
        (retired / name).unlink()
    retired.rmdir()
    sync_directory(retired.parent)


def _retire_stage(
    selected: SelectedService, request: _Request, identity: os.stat_result, entries: set[str],
) -> None:
    retired = selected.root / f".native-passive-retired-{request.id}"
    if os.path.lexists(retired):
        raise NativePreparationError("native preparation has unexpected retirement evidence")
    # Atomically take the startup name out of circulation before reaping any file.
    selected.stage.rename(retired)
    sync_directory(selected.root)
    try:
        _reap_retired_stage(retired, identity, entries)
    except OSError:
        pass  # Detached terminal evidence does not withhold normal startup.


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
) -> bool | RetryReadback:
    """Divert an admitted native startup before opening application state.

    No request preserves the existing boot path. Any present but unconfirmed
    request refuses instead of falling back to ordinary startup.
    """
    if not preparation_pending(selected.root):
        return False
    inspect = read_unit if read_unit is not None else read_native_unit
    try:
        address = _readback_path(selected)
        with locked_stage(selected.stage, Deadline(2)) as stage:
            request = _read_request(selected)
            if _read_private(_dispatch_path(selected)) != {"id": request.id}:
                raise NativePreparationError("native preparation has no exact dispatch authorization")
        # A manager retry diagnoses retained evidence even after the staging
        # deadline. It does not get a fresh deadline for the original effects.
        unit = inspect(selected.unit, 2.0)
        selected.verify_unit(unit)
        verify_start_binding(unit, request.runtime.executable, selected.root, request.launcher)
        request.runtime.verify_unchanged(Path(sys.executable))
        peer = unit.peer()
        if peer.pid != os.getpid() or unit.invocation != os.environ.get("INVOCATION_ID"):
            raise NativePreparationError(
                "preparation did not start in the selected native invocation",
                reason=PreparationReason.NATIVE_INVOCATION,
            )
        claim = _claim_data(request, peer, unit)
        with locked_stage(selected.stage, Deadline(2)) as current:
            if (
                not os.path.samestat(stage, current) or _read_request(selected) != request
                or _read_private(_dispatch_path(selected)) != {"id": request.id}
            ):
                raise NativePreparationError("native preparation request changed before its claim")
            try:
                _write_new(selected.stage / "claim.json", claim)
            except FileExistsError:
                return _retry_readback(selected, request, unit, peer)
        outcome = selected.stage / "outcome.json"
        try:
            try:
                _verify_predecessor(selected, request)
            except NativePreparationError:
                _write_new(outcome, {"state": "refused-before-listener", "claim": claim})
                raise
            _listen_and_readback(selected, request, address, outcome, claim)
        except (OSError, ValueError, NativePreparationError, PrivateIPCError, routing.ActivePublicationRefused):
            try:
                _write_new(outcome, {"state": "refused", "claim": claim})
            except FileExistsError:
                pass  # The listener may already have verifiably closed.
            raise
        return True
    except (OSError, ValueError, KeyError, PrivateIPCError, routing.ActivePublicationRefused):
        raise NativePreparationError("selected native preparation is unconfirmed; incumbent retained") from None


def reconcile_retained_preparation(
    selected: SelectedService, request_id: str, *, lease: CutoverLock,
    verify_definition: Callable[[NativeUnit], Path], read_unit: ReadUnit | None = None,
) -> None:
    """Settle a positively released or diagnosed no-listener standby."""
    if sys.platform != "linux" or lease.path != lock_path(selected.routing_root):
        raise NativePreparationError("exact selected cutover authority is required for recovery")
    inspect = read_unit if read_unit is not None else read_native_unit
    try:
        lease.require_owned()
        deadline = Deadline(3)
        with locked_stage(selected.stage, deadline) as stage:
            request = _read_request(selected)
        if request.id != request_id:
            raise NativePreparationError("retained preparation does not match the recovery request")
        _verify_incumbent(selected, request.predecessor)
        claim = _read_private(selected.stage / "claim.json")
        if not isinstance(claim, dict):
            raise NativePreparationError("prior native preparation claim is unavailable")
        outcome = _read_private(selected.stage / "outcome.json")
        if (
            not isinstance(outcome, dict) or outcome.get("claim") != claim
            or outcome.get("state") not in ("released", "refused-before-listener")
        ):
            raise NativePreparationError("prior native preparation outcome is unconfirmed")
        outcome_state = outcome["state"]
        retry_path = selected.stage / "retry.json"
        retry = _read_private(retry_path) if os.path.lexists(retry_path) else None
        last = claim
        if retry is not None:
            if (
                not isinstance(retry, dict) or retry.get("previous") != claim
                or retry.get("outcome") != outcome_state or not isinstance(retry.get("retry"), dict)
            ):
                raise NativePreparationError("retained native retry evidence is unconfirmed")
            last = retry["retry"]
        elif outcome_state != "released":
            raise NativePreparationError("native retry must reconcile a no-listener refusal")
        peer = PeerIdentity(last["pid"], last["birth"], str(linux_uid()))
        prior = PeerIdentity(claim["pid"], claim["birth"], str(linux_uid()))
        unit = inspect(selected.unit, 2.0)
        selected.verify_unit(unit)
        _verify_runtime_binding(selected, unit, request, verify_definition)
        if (
            type(last.get("restarts")) is not int or not isinstance(last.get("invocation"), str)
            or re.fullmatch(r"[a-f0-9]{32}", last["invocation"]) is None
        ):
            raise NativePreparationError("prior native preparation invocation is unavailable")
        previous = NativeUnit(
            unit.name, "active", "running", peer.pid, "", last["invocation"],
            unit.fragment, unit.working_directory, restarts=last["restarts"], entrypoint=unit.entrypoint,
        )
        if (
            _claim_data(request, peer, previous) != last or not unit.clean_exit_of(previous)
            or not process_exit.observe_original_exit(prior.pid, prior.start_time)
            or not process_exit.observe_original_exit(peer.pid, peer.start_time)
        ):
            raise NativePreparationError("prior native preparation exit is unconfirmed")
        lease.require_owned()
        if inspect(selected.unit, 2.0) != unit:
            raise NativePreparationError("native manager state changed during preparation recovery")
        _verify_runtime_binding(selected, unit, request, verify_definition)
        _verify_incumbent(selected, request.predecessor)
        _clear_matched_request(selected, request, claim, outcome_state, stage, deadline, retry)
    except (OSError, ValueError, KeyError, CutoverBorrowError, PrivateIPCError, routing.ActivePublicationRefused):
        raise NativePreparationError("native preparation recovery is unconfirmed; evidence retained") from None


def _listen_and_readback(
    selected: SelectedService, request: _Request, address: Path, outcome: Path,
    claim: dict[str, object],
) -> None:
    from .private_unix import UnixListener

    deadline = request.deadline()
    with socket.socket() as standby:
        try:
            standby.bind((_LOOPBACK, request.port))
        except OSError:
            _write_new(outcome, {"state": "refused-before-listener", "claim": claim})
            raise
        standby.listen(1)
        fd, inode = standby.fileno(), os.fstat(standby.fileno()).st_ino
        with closing(UnixListener(address)) as receiver:
            # The socket pathname itself appears before listen has succeeded.
            bound = address.lstat()
            if not stat.S_ISSOCK(bound.st_mode) or receiver._inode != (bound.st_dev, bound.st_ino):
                raise NativePreparationError("native preparation socket does not belong to its listener")
            _write_new(selected.stage / "readback-ready", {
                "id": request.id, "socket": [bound.st_dev, bound.st_ino, bound.st_ctime_ns],
            })
            with closing(receiver.accept(deadline, expected=request.owner)) as channel:
                _verify_predecessor(selected, request)
                write_frame(channel, {
                    "operation": "passive-prepared", "id": request.id, "port": request.port,
                    "fd": fd, "inode": inode, "ready": False,
                }, deadline)
                if read_frame(channel, deadline) != {"operation": "release-preparation", "id": request.id}:
                    raise NativePreparationError("native preparation release was not confirmed")
                standby.close()
                _write_new(outcome, {"state": "released", "claim": claim})
                write_frame(channel, {"released": request.id}, deadline)
                try:
                    read_frame(channel, deadline)
                except PrivateIPCError as error:
                    if error.reason is not Refusal.CLOSED:
                        raise
                else:
                    raise NativePreparationError("native preparation channel must close after release")


def _require_start_admission(admit: Callable[[], StartAdmission]) -> None:
    decision = admit()
    if decision is StartAdmission.MAINTENANCE_INHIBITED:
        raise NativePreparationError(
            "explicit maintenance inhibits native preparation", state=decision.value,
            next_action="recheck-owner-maintenance-window",
            reason=PreparationReason.MAINTENANCE,
        )
    if decision is not StartAdmission.ALLOWED:
        raise NativePreparationError("native preparation admission is unavailable")


def _arm_request(
    selected: SelectedService, request: _Request, initial: NativeUnit, lease: CutoverLock,
    admit_start: Callable[[], StartAdmission], inspect: ReadUnit, deadline: Deadline,
) -> os.stat_result:
    lease.require_owned()
    if os.path.lexists(selected.stage):
        raise NativePreparationError("native preparation already has retained evidence")
    staging = selected.root / f".native-passive-staging-{request.id}"
    staging.mkdir(mode=0o700)
    _write_new(staging / "request.json", request.wire(selected))
    stage = staging.lstat()
    try:
        _require_start_admission(admit_start)
        if inspect(selected.unit, deadline.remaining()) != initial:
            raise NativePreparationError("selected native service changed before dispatch authorization")
        _verify_predecessor(selected, request)
        lease.require_owned()
        _write_new(staging / "dispatch.json", {"id": request.id})
        if os.path.lexists(selected.stage) or not os.path.samestat(stage, staging.lstat()):
            raise NativePreparationError("another request already owns native preparation")
        # Both durable records become visible to startup together.
        staging.rename(selected.stage)
    except (OSError, ValueError, NativePreparationError, CutoverBorrowError, PrivateIPCError, routing.ActivePublicationRefused):
        try:
            if os.path.samestat(stage, staging.lstat()):
                entries = {entry.name for entry in staging.iterdir()}
                if entries in ({"request.json"}, {"request.json", "dispatch.json"}):
                    _reap_retired_stage(staging, stage, entries)
        except (OSError, ValueError, NativePreparationError, PrivateIPCError):
            pass  # A still-hidden sibling cannot withhold startup after interruption.
        raise
    sync_directory(selected.root)
    return stage


def _wait_for_clean_exit(
    selected: SelectedService, started: NativeUnit, runtime: RuntimeSupport,
    verify_definition: Callable[[NativeUnit], Path], inspect: ReadUnit, deadline: Deadline,
    launcher: RuntimeSupport | None = None,
) -> None:
    delay = 0.25
    while True:
        settled = inspect(selected.unit, deadline.remaining())
        selected.verify_unit(settled)
        if launcher is not None:
            verify_start_binding(settled, runtime.executable, selected.root, launcher)
        runtime.verify_unchanged(verify_definition(settled) if launcher is None else runtime.executable)
        if settled.clean_exit_of(started):
            return
        if settled != started and not settled.clean_stop_post_of(started):
            raise NativePreparationError("native preparation exit or pending restart is unconfirmed")
        time.sleep(min(delay, deadline.remaining()))
        delay = min(delay * 2, 2.0)


def _verify_runtime_binding(
    selected: SelectedService, unit: NativeUnit, request: _Request, verify_definition: Callable[[NativeUnit], Path],
) -> None:
    executable = verify_definition(unit) if request.launcher is None else request.runtime.executable
    request.runtime.verify_unchanged(executable)
    verify_start_binding(unit, executable, selected.root, request.launcher)


def prepare_native_unit(
    selected: SelectedService, predecessor: routing.Endpoint, port: int, *,
    lease: CutoverLock, verify_definition: Callable[[NativeUnit], Path],
    start_selected: Callable[[NativeUnit, float], None],
    admit_start: Callable[[], StartAdmission], timeout: float,
    read_unit: ReadUnit | None = None,
) -> Preparation:
    """Run bounded prepare/readback and release; this is not promotion authority.

    The definition owner must return the exact interpreter the verified unit
    selects. That interpreter must answer the read-only preparation probe.
    The loaded entry must either launch it directly or provide the stable
    retained-request gate before its ordinary rolling selector.
    The start authority must refuse if the supplied exact unit state changed;
    admission comes from that owner's existing scoped controls.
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
    _require_start_admission(admit_start)
    address = _readback_path(selected)
    inspect = read_unit if read_unit is not None else read_native_unit
    birth = process_start_time(os.getpid())
    if birth is None:
        raise NativePreparationError("native preparation requester identity is unavailable")
    expires = time.monotonic() + timeout
    deadline = Deadline(timeout)
    _verify_incumbent(selected, predecessor)
    _private_directory(selected.root, private=False)
    initial = inspect(selected.unit, deadline.remaining())
    selected.verify_unit(initial)
    if (
        initial.active_state != "inactive" or initial.sub_state != "dead"
        or initial.main_pid != 0 or initial.job != 0
    ):
        raise NativePreparationError("selected native service is not independently inactive")
    executable = verify_definition(initial)
    launcher = qualify_start_binding(initial, executable, selected.root, deadline.remaining())
    runtime = probe_runtime(
        executable, selected.unit, selected.generation, selected.root, deadline.remaining(), launcher is not None,
    )
    request = _Request(
        uuid.uuid4().hex, PeerIdentity(os.getpid(), birth, str(os.getuid())),
        predecessor, port, expires, runtime, launcher,
    )
    try:
        lease.require_owned()
        _verify_predecessor(selected, request)
        if inspect(selected.unit, deadline.remaining()) != initial:
            raise NativePreparationError("selected native service changed before preparation start")
        if probe_runtime(
            verify_definition(initial), selected.unit, selected.generation, selected.root, deadline.remaining(),
            launcher is not None,
        ) != runtime:
            raise NativePreparationError("selected native runtime changed before preparation start")
        runtime.verify_unchanged(verify_definition(initial))
        _require_start_admission(admit_start)
        before_start = inspect(selected.unit, deadline.remaining())
        if before_start != initial:
            raise NativePreparationError("selected native service changed during runtime verification")
        _verify_predecessor(selected, request)
        with locked_launcher_publication(selected.root, launcher.executable, deadline) if launcher else nullcontext():
            _verify_runtime_binding(selected, before_start, request, verify_definition)
            stage = _arm_request(selected, request, before_start, lease, admit_start, inspect, deadline)
        # A failed or uncertain start retains the request. Never replay it or
        # remove the fence while the native manager may still execute it.
        lease.require_owned()
        start_selected(before_start, deadline.remaining())
        while not os.path.lexists(selected.stage / "readback-ready"):
            time.sleep(deadline.wait_slice())
        unit = inspect(selected.unit, deadline.remaining())
        selected.verify_unit(unit)
        if unit.entrypoint != initial.entrypoint:
            raise NativePreparationError("selected native startup changed during preparation")
        _verify_runtime_binding(selected, unit, request, verify_definition)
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
        _wait_for_clean_exit(selected, unit, runtime, verify_definition, inspect, deadline, launcher)
        lease.require_owned()
        _verify_predecessor(selected, request)
        _release_matched_request(selected, request, peer, unit, stage, deadline)
        return Preparation(request.id, predecessor, port, peer, unit.name, unit.invocation, inode, selection=selected)
    except (OSError, ValueError, CutoverBorrowError, PrivateIPCError, routing.ActivePublicationRefused):
        raise NativePreparationError("selected native preparation is unconfirmed; incumbent retained") from None
