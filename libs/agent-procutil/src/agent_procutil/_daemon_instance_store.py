"""Filesystem implementation shared by daemon entry points and explicit GC."""

from __future__ import annotations

import base64
import contextlib
import errno
import hashlib
import math
import logging
import os
import re
import stat
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Literal, Protocol, TypedDict, cast

from . import _daemon_instance_clock as lease_clock
from ._daemon_instance_io import read_cursor, read_record, write_cursor, write_record
from ._daemon_instance_owner import assert_path_owner, mkdir_private, open_private
from ._daemon_instance_identity import (
    birth_identity, delete_owned_file, identity_state, path_identity, retire_self, stop_identity,
)
from ._daemon_instance_records import (
    ProcessIdentity, admit_for_process, bind_for_process, finish_for_process, reserve_for_process,
)
from .daemon_instances import (
    INSTANCE_ENV, REGISTRY_ENV, TEST_CONTEXT_ENV, DaemonInstanceGuard, DaemonInstanceReceipt,
    DaemonInstanceSpec, DaemonLeasePolicy, InstanceCleanupResult, Purpose,
)


class _OwnerFields(TypedDict):
    run_id: str
    owner: str
    pid: int
    birth: str
    registry_root: str
    purpose: str
    ttl: float
    max_lifetime: float
    next_renew: float


class _OwnerContext(_OwnerFields, total=False):
    qualification_deadline: float


class _DeadlineOptions(TypedDict, total=False):
    deadline: float


_MAX_RECORD = 65536
_ID = re.compile(r"[a-f0-9]{32}\Z")
_local_lock = threading.RLock()
_guards: dict[str, tuple[DaemonInstanceReceipt, threading.Event]] = {}
_monitor: threading.Thread | None = None
_monitor_pid = 0
_owners: dict[str, _OwnerContext] = {}
_admitted: tuple[int, DaemonInstanceReceipt, int] | None = None
_expiry_job: object | None = None
_pause = threading.Event()
_wall_clock = time.time
_monotonic_clock = time.monotonic
_log = logging.getLogger("agent_procutil.daemon_instances")
_cursor_guard = threading.Lock()
_CURSOR_HEADER = b"copilot-daemon-reconcile-v1\n"


def _after_fork() -> None:
    global _local_lock, _monitor, _monitor_pid, _admitted, _pause, _cursor_guard
    _local_lock = threading.RLock()
    _monitor = None
    _monitor_pid = 0
    _admitted = None
    _pause = threading.Event()
    _cursor_guard = threading.Lock()
    _owners.clear()
    _guards.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def _test_context(environment: Mapping[str, str] | None = None) -> dict[str, str] | None:
    encoded = (os.environ if environment is None else environment).get(TEST_CONTEXT_ENV)
    if not encoded:
        encoded = os.environ.get(TEST_CONTEXT_ENV)
    if not encoded:
        return None
    if len(encoded) > 8192:
        raise ValueError("test lifecycle declaration exceeds its bound")
    context: dict[str, str] = {}
    for line in base64.b64decode(encoded, validate=True).splitlines():
        key, value = line.split(b"\t")
        name = key.decode("ascii")
        if name in context or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name):
            raise ValueError("invalid test lifecycle field")
        context[name] = base64.b64decode(value, validate=True).decode("utf-8")
    if (
        context["purpose"] not in ("unattended-test", "interactive-test")
        or identity_state(int(context["pid"]), context["birth"]) != "matching"
    ):
        raise ValueError("test lifecycle owner identity is unavailable")
    DaemonLeasePolicy(float(context["ttl"]), float(context["max_lifetime"]))
    return context


def require_declaration(purpose: Purpose | None) -> None:
    with _local_lock:
        nested = _admitted is not None and _admitted[0] == os.getpid()
    if nested or os.environ.get(INSTANCE_ENV) or _test_context() is not None:
        return
    if purpose is None:
        raise ValueError("direct daemon startup requires an explicit purpose or lifecycle reservation")


def registry_root() -> Path:
    override = os.environ.get(REGISTRY_ENV)
    if override:
        return Path(override)
    if sys.platform == "win32":
        import ctypes

        buffer = ctypes.create_unicode_buffer(32768)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 28, None, 0, buffer) != 0:
            raise OSError("daemon registry user profile unavailable")
        return Path(buffer.value) / "copilot-extensions" / "daemon-instances"
    import pwd

    state = Path(pwd.getpwuid(os.getuid()).pw_dir) / ".local" / "state"
    return state / "copilot-extensions" / "daemon-instances"


def _plain(path: Path, *, directory: bool = False, owned: bool = True) -> os.stat_result:
    info = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (
        not expected(info.st_mode) or path.is_symlink()
        or getattr(info, "st_file_attributes", 0) & 0x400
    ):
        raise OSError("daemon instance path is not an owned plain entry")
    if owned and sys.platform != "win32" and info.st_uid != os.getuid():
        raise OSError("daemon instance path has a foreign owner")
    if owned and os.name == "nt":
        assert_path_owner(path)
    return info


def _expanded_path(path: Path) -> Path:
    if sys.platform != "win32" or ".." in path.parts:
        return path
    import ctypes
    from ctypes import wintypes

    # Expand DOS names without following junctions or symbolic links.
    expand = ctypes.WinDLL("kernel32", use_last_error=True).GetLongPathNameW
    expand.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    expand.restype = wintypes.DWORD
    size = expand(str(path), None, 0)
    if not size:
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_unicode_buffer(size)
    length = expand(str(path), buffer, size)
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    if length >= size:
        raise OSError("daemon path changed during name expansion")
    return Path(buffer.value)


def _root(path: Path, *, create: bool = False) -> Path:
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("daemon registry root must be absolute")
    if create:
        # Reject indirection before creating anything below an existing prefix.
        missing, current = [], path
        while not current.exists():
            missing.append(current)
            current = current.parent
        if current.resolve(strict=True) != _expanded_path(current):
            raise OSError("daemon registry parent is redirected")
        for entry in reversed(missing):
            mkdir_private(entry, exist_ok=True)
            _plain(entry, directory=True)
    expanded = _expanded_path(path)
    if path.resolve(strict=True) != expanded:
        raise OSError("daemon registry root is redirected")
    _plain(path, directory=True)
    return expanded


def _runtime_anchor(path: Path) -> Path:
    path = Path(path)
    if not path.exists():
        return _root(path, create=True)
    if not path.is_absolute():
        raise OSError("daemon runtime anchor is redirected")
    expanded = _expanded_path(path)
    if path.resolve(strict=True) != expanded:
        raise OSError("daemon runtime anchor is redirected")
    # Existing code/config roots may be borrowed read-only metadata. This
    # never grants deletion of the directory or ownership of files below it.
    _plain(path, directory=True, owned=False)
    return expanded


def _receipt(receipt: DaemonInstanceReceipt) -> Path:
    if not _ID.fullmatch(receipt.instance_id):
        raise ValueError("invalid daemon instance id")
    return _root(receipt.registry_root) / (receipt.instance_id + ".instance")


@contextlib.contextmanager
def _locked(
    receipt: DaemonInstanceReceipt, *, wait_seconds: float = 0, nonblocking: bool = False,
    deadline: float | None = None,
) -> Iterator[Path]:
    record = _receipt(receipt)
    options: _DeadlineOptions = {"deadline": deadline} if deadline is not None else {}
    with _file_lock(
        record.with_suffix(".lock"), wait_seconds=wait_seconds, nonblocking=nonblocking,
        **options,
    ):
        yield record


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    if type(deadline) not in (int, float) or not math.isfinite(deadline):
        raise ValueError("daemon lifecycle deadline must be finite")
    remaining = deadline - _monotonic_clock()
    if remaining <= 0:
        raise TimeoutError("original daemon lifecycle deadline exhausted; no further cleanup admitted")
    return remaining


class _CustodyLock(Protocol):
    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool: ...

    def release(self) -> None: ...


@contextlib.contextmanager
def _local_custody(
    guard: _CustodyLock, *, deadline: float | None = None, nonblocking: bool = False,
) -> Iterator[None]:
    remaining = _remaining(deadline)
    acquired = (
        guard.acquire(blocking=False) if nonblocking
        else guard.acquire(timeout=remaining) if remaining is not None
        else guard.acquire()
    )
    if not acquired:
        if remaining is not None and not nonblocking:
            raise TimeoutError("original daemon lifecycle lock deadline exhausted")
        raise BlockingIOError(errno.EAGAIN, "inventory collection already owned")
    try:
        _remaining(deadline)
        yield
    finally:
        guard.release()


@contextlib.contextmanager
def _file_lock(
    path: Path, *, wait_seconds: float = 0, guard: _CustodyLock | None = None,
    nonblocking: bool = False, deadline: float | None = None,
) -> Iterator[None]:
    guard = _local_lock if guard is None else guard
    with _local_custody(guard, deadline=deadline, nonblocking=nonblocking):
        try:
            _plain(path)
        except FileNotFoundError:
            pass
        _remaining(deadline)
        descriptor = open_private(
            path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600,
        )
        try:
            with os.fdopen(descriptor, "r+b", buffering=0) as stream:
                before = os.fstat(stream.fileno())
                if not os.path.samestat(before, _plain(path)):
                    raise OSError("daemon instance lock replaced")
                lock_deadline = _monotonic_clock() + wait_seconds
                if deadline is not None:
                    lock_deadline = min(lock_deadline, deadline)
                while True:
                    try:
                        _remaining(deadline)
                        if sys.platform == "win32":
                            import msvcrt
                            stream.seek(1 << 30)
                            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except OSError as error:
                        if error.errno not in (errno.EACCES, errno.EAGAIN) or _monotonic_clock() >= lock_deadline:
                            raise
                        _pause.wait(max(0, min(.005, lock_deadline - _monotonic_clock())))
                if not os.path.samestat(before, _plain(path)):
                    raise OSError("daemon instance lock replaced")
                _remaining(deadline)
                yield
        except BaseException:
            raise


def _read(path: Path) -> dict[str, str]:
    return read_record(path, plain=_plain, maximum=_MAX_RECORD, identity=_ID)


def _write(path: Path, record: dict[str, str]) -> None:
    write_record(path, record, plain=_plain, maximum=_MAX_RECORD, open_private=open_private)


def source_provenance(source: Path) -> tuple[Path, str]:
    """Resolve a real source file or an existing member of a real zip artifact."""
    source = Path(source)
    if not source.is_absolute():
        raise ValueError("daemon source provenance must be absolute")
    candidate, members = source, list[str]()
    while not candidate.exists():
        members.insert(0, candidate.name)
        if candidate.parent == candidate:
            raise ValueError("daemon source provenance does not exist")
        candidate = candidate.parent
    if not candidate.is_file():
        raise ValueError("daemon source provenance must name an existing artifact")
    artifact = candidate.resolve(strict=True)
    if not members:
        return artifact, ""
    if artifact.suffix.lower() not in (".pyz", ".zip") or any(
        part in ("", ".", "..") for part in members
    ):
        raise ValueError("daemon source provenance is not a zip member")
    member = "/".join(members)
    try:
        with zipfile.ZipFile(artifact) as archive:
            if archive.getinfo(member).is_dir():
                raise ValueError("daemon source provenance is not a source member")
    except (zipfile.BadZipFile, KeyError) as error:
        raise ValueError("daemon source member does not exist") from error
    return artifact, member


def reserve(
    spec: DaemonInstanceSpec, *, environment: Mapping[str, str] | None = None,
) -> DaemonInstanceReceipt:
    return reserve_for_process(spec, ProcessIdentity.current(), environment=environment)


def bind_process(receipt: DaemonInstanceReceipt, pid: int, *, observed_birth: str | None = None) -> None:
    birth = observed_birth if observed_birth is not None else birth_identity(pid)
    bind_for_process(receipt, ProcessIdentity(pid, birth), ProcessIdentity.current())


def cancel_reservation(receipt: DaemonInstanceReceipt, creation_refused: bool) -> None:
    if creation_refused is not True:
        raise ValueError("unknown creation outcomes must retain their instance record")
    with _locked(receipt) as path:
        record = _read(path)
        if (
            record["state"] != "reserved" or "pid" in record
            or (record["launcher_pid"], record["launcher_birth"]) != (
                str(os.getpid()), birth_identity(os.getpid()),
            )
        ):
            raise ValueError("daemon reservation cannot be cancelled")
        path.unlink()


def finish_failed_launch(
    receipt: DaemonInstanceReceipt, identity: tuple[int, str] | None, *,
    exit_confirmed: bool, admission_possible: bool,
) -> bool:
    """Settle tracking only; failed launch never grants application-file deletion."""
    with _locked(receipt, wait_seconds=1) as path:
        record = _read(path)
        if (record["launcher_pid"], record["launcher_birth"]) != (
            str(os.getpid()), birth_identity(os.getpid()),
        ):
            return False
        if identity is not None:
            pid, birth = identity
            if "pid" in record and (record["pid"], record["birth"]) != (str(pid), birth):
                return False
            if record["state"] not in ("reserved", "bound", "running", "finished"):
                return False
            record.update(pid=str(pid), birth=birth)
        if not exit_confirmed or identity is None:
            record["spawn_failure"] = "exit-unconfirmed" if not exit_confirmed else "identity-unavailable"
            _write(path, record)
            return False
        observed = identity_state(identity[0], identity[1])
        if observed != "dead":
            record["spawn_failure"] = "process-" + observed
            _write(path, record)
            return False
        if (
            not admission_possible and record["state"] != "running"
            and record["artifact_count"] == "0" and record.get("protected", "0") == "0"
        ):
            path.unlink()
            return True
        record.update(state="finished", spawn_failure="exit-confirmed-effects-held")
        _write(path, record)
        return False


def _expire(record: dict[str, str], now: float) -> bool:
    if record["purpose"] == "production":
        return False
    if sys.platform.startswith("linux") or record.get("schema") == "2":
        deadline, hard = lease_clock.bounds(record)
        return _monotonic_clock() >= min(deadline, hard)
    deadline, hard = float(record["deadline"]), float(record["hard_deadline"])
    if not 0 < deadline <= hard:
        raise ValueError("invalid daemon expiry policy")
    return now >= min(deadline, hard)


def admit(
    service: str, *, runtime_root: str | os.PathLike[str] | None = None,
    source: str | os.PathLike[str] | None = None, purpose: Purpose | None = None,
    owner: str | None = None, registry_root: str | os.PathLike[str] | None = None,
    lease: DaemonLeasePolicy | None = None,
) -> DaemonInstanceGuard:
    with _local_lock:
        return _admit_owned(
            service, runtime_root=runtime_root, source=source, purpose=purpose,
            owner=owner, registry_root=registry_root, lease=lease,
        )


def _admit_owned(
    service: str, *, runtime_root: str | os.PathLike[str] | None = None,
    source: str | os.PathLike[str] | None = None, purpose: Purpose | None = None,
    owner: str | None = None, registry_root: str | os.PathLike[str] | None = None,
    lease: DaemonLeasePolicy | None = None,
) -> DaemonInstanceGuard:
    global _admitted
    with _local_lock:
        if _admitted is not None and _admitted[0] == os.getpid():
            _, receipt, references = _admitted
            _admitted = (os.getpid(), receipt, references + 1)
            return DaemonInstanceGuard(receipt)
    inherited = os.environ.get(INSTANCE_ENV)
    if inherited:
        receipt = DaemonInstanceReceipt(
            inherited, Path(registry_root or os.environ[REGISTRY_ENV]),
        )
    else:
        context = _test_context()
        if context:
            if purpose == "interactive-test" and context["purpose"] != "interactive-test":
                raise ValueError("interactive daemon requires a pause-tolerant lifecycle owner")
            if context["purpose"] == "interactive-test":
                purpose = "interactive-test"
            else:
                purpose = "unattended-test"
            lease = DaemonLeasePolicy(float(context["ttl"]), float(context["max_lifetime"]))
        elif purpose is None:
            raise ValueError(
                "direct daemon startup requires an explicit purpose or lifecycle reservation"
            )
        if source is None:
            source = getattr(sys.modules.get("__main__"), "__file__", None)
            if source is None:
                raise ValueError("direct daemon startup requires source provenance")
        source = Path(source).absolute()
        runtime = Path(runtime_root) if runtime_root is not None else source_provenance(source)[0].parent
        receipt = reserve(DaemonInstanceSpec(
            service, runtime, source, purpose, owner,
            Path(registry_root) if registry_root is not None else None, lease,
        ))
    record = admit_for_process(receipt, ProcessIdentity.current())
    # Do not let later unassociated children consume their parent's reservation.
    os.environ.pop(INSTANCE_ENV, None)
    os.environ.pop(REGISTRY_ENV, None)
    if not record.get("supervisor_pid"):
        _register_monitor(receipt, record)
    with _local_lock:
        _admitted = (os.getpid(), receipt, 1)
    return DaemonInstanceGuard(receipt)


def renew(receipt: DaemonInstanceReceipt) -> None:
    with _locked(receipt, wait_seconds=1) as path:
        record = _read(path)
        if record["purpose"] == "production":
            raise ValueError("production daemon leases cannot be renewed")
        if (
            record["owner_pid"] != str(os.getpid())
            or record["owner_birth"] != birth_identity(os.getpid())
            or record["state"] not in ("reserved", "bound", "running")
        ):
            raise ValueError("daemon lease belongs to its test lifecycle owner")
        now = _wall_clock()
        if sys.platform.startswith("linux") or record.get("schema") == "2":
            deadline, hard = lease_clock.bounds(record)
            monotonic = _monotonic_clock()
            if monotonic >= deadline:
                raise ValueError("expired daemon lease cannot be revived")
            record["deadline_mono"] = str(min(monotonic + float(record["ttl"]), hard))
        elif _expire(record, now):
            raise ValueError("expired daemon lease cannot be revived")
        record.update(deadline=str(min(now + float(record["ttl"]), float(record["hard_deadline"]))),
                      updated=str(now))
        _write(path, record)


def _register_monitor(receipt: DaemonInstanceReceipt, record: dict[str, str]) -> None:
    global _monitor, _monitor_pid, _expiry_job
    if record["purpose"] == "production":
        return
    if os.name == "nt" and _expiry_job is None:
        from . import _assign_suspended_to_kill_on_close_job as assign_job, contained_test_mode
        _expiry_job = assign_job(os.getpid(), allow_breakaway=not contained_test_mode())
        if _expiry_job is None:
            raise OSError("disposable daemon descendant custody unavailable")
    with _local_lock:
        if _monitor_pid != os.getpid():
            _guards.clear()
            _monitor = None
            _monitor_pid = os.getpid()
        _guards[receipt.instance_id] = (receipt, threading.Event())
        _ensure_monitor()


def _ensure_monitor() -> None:
    global _monitor
    if _monitor is None or not _monitor.is_alive():
        _monitor = threading.Thread(target=_observe_expiry, name="daemon-instance-lifecycle", daemon=True)
        _monitor.start()


@contextlib.contextmanager
def test_lifecycle(
    owner: str, root: Path, purpose: str, policy: DaemonLeasePolicy | None,
    *, deadline: float | None = None, cleanup_results: list[InstanceCleanupResult] | None = None,
) -> Iterator[dict[str, str]]:
    options: _DeadlineOptions = {"deadline": deadline} if deadline is not None else {}
    _remaining(deadline)
    if not owner or len(owner) > 200 or any(ord(char) < 32 for char in owner):
        raise ValueError("test lifecycle owner must be explicit and printable")
    if purpose == "production":
        raise ValueError("test lifecycle purpose must be explicit")
    if policy is None:
        if purpose != "unattended-test":
            raise ValueError("interactive tests require an explicit pause-tolerant lease")
        policy = DaemonLeasePolicy()
    root = _root(root, create=True)
    context: _OwnerContext = {
        "run_id": uuid.uuid4().hex, "owner": owner, "pid": os.getpid(),
        "birth": birth_identity(os.getpid()), "registry_root": str(root),
        "purpose": purpose, "ttl": policy.ttl_seconds,
        "max_lifetime": policy.max_lifetime_seconds,
        "next_renew": 0,
    }
    if deadline is not None:
        context["qualification_deadline"] = deadline
    with _local_custody(_local_lock, deadline=deadline):
        _owners[context["run_id"]] = context
        _ensure_monitor()
    try:
        declaration = b"".join(
            key.encode("ascii") + b"\t" + base64.b64encode(str(value).encode()) + b"\n"
            for key, value in sorted(context.items())
            if key not in ("next_renew", "qualification_deadline")
        )
        _remaining(deadline)
        yield {TEST_CONTEXT_ENV: base64.b64encode(declaration).decode("ascii")}
    finally:
        with _local_custody(_local_lock, deadline=deadline):
            _owners.pop(context["run_id"], None)
        if deadline is not None:
            _settle_lifecycle_monitor(deadline)
        # Explicit test teardown is primary; expiry and installer GC are backstops.
        for record in inspect(root):
            if record.get("run_id") != context["run_id"]:
                if cleanup_results is not None and record.get("state") == "held":
                    cleanup_results.append(InstanceCleanupResult(
                        record["instance_id"], "held", record.get("reason", "invalid-record"),
                    ))
                continue
            receipt = DaemonInstanceReceipt(record["instance_id"], root)
            try:
                _remaining(deadline)
                with _locked(
                    receipt, wait_seconds=1,
                    **options,
                ) as path:
                    current = _read(path)
                    if sys.platform.startswith("linux") or current.get("schema") == "2":
                        lease_deadline, _ = lease_clock.bounds(current)
                        current["deadline_mono"] = str(min(_monotonic_clock(), lease_deadline))
                    current["deadline"] = str(min(_wall_clock(), float(current["deadline"])))
                    _write(path, current)
                outcome = cleanup(
                    receipt, **options,
                )
                if cleanup_results is not None:
                    cleanup_results.append(outcome)
                if outcome.status == "held":
                    _log.warning(
                        "daemon instance cleanup held: %s %s state=%s pid=%s runtime=%s",
                        receipt.instance_id, outcome.reason, current.get("state"),
                        current.get("pid"), current.get("runtime_root"),
                    )
            except (OSError, ValueError, KeyError) as error:
                # Preserve the exact original entry for explicit reconciliation.
                _log.warning(
                    "daemon instance cleanup held: %s %s", receipt.instance_id, type(error).__name__,
                )
                if cleanup_results is not None:
                    cleanup_results.append(InstanceCleanupResult(
                        receipt.instance_id, "held", type(error).__name__,
                    ))
                continue
        _remaining(deadline)


def _settle_lifecycle_monitor(deadline: float) -> None:
    with _local_custody(_local_lock, deadline=deadline):
        if _owners or _guards:
            raise RuntimeError("qualification lifecycle has other live custody; monitor settlement unconfirmed")
        monitor = _monitor
    if monitor is not None:
        monitor.join(timeout=_remaining(deadline))
        if monitor.is_alive():
            raise TimeoutError("original lifecycle monitor did not settle within its deadline")
    _remaining(deadline)


def _observe_expiry() -> None:
    observations: dict[str, float | lease_clock.WallLeaseObservation] = {}
    while True:
        with _local_lock:
            entries = list(_guards.values())
            owners = list(_owners.values())
        if not entries and not owners:
            return
        for context in owners:
            qualification_deadline = context.get("qualification_deadline")
            if qualification_deadline is not None and _monotonic_clock() >= qualification_deadline:
                continue
            if _monotonic_clock() < context["next_renew"]:
                continue
            context["next_renew"] = _monotonic_clock() + min(30, float(context["ttl"]) / 3)
            try:
                records = inspect(Path(context["registry_root"]))
            except (OSError, ValueError):
                continue
            for record in records:
                if record.get("run_id") != context["run_id"] or record.get("state") not in (
                    "reserved", "bound", "running",
                ):
                    continue
                try:
                    if sys.platform.startswith("linux") or record.get("schema") == "2":
                        deadline, _ = lease_clock.bounds(record)
                        remaining = deadline - _monotonic_clock()
                    else:
                        remaining = float(record["deadline"]) - _wall_clock()
                    if remaining > float(record["ttl"]) / 3:
                        continue
                    renew(DaemonInstanceReceipt(record["instance_id"], Path(context["registry_root"])))
                except (OSError, ValueError, KeyError) as error:
                    _log.warning("daemon lease renewal held: %s %s", record["instance_id"], error)
                    continue
        for receipt, stopped in entries:
            if stopped.is_set():
                continue
            try:
                with _locked(receipt) as path:
                    record = _read(path)
                    if (record.get("pid"), record.get("birth")) != (
                        str(os.getpid()), birth_identity(os.getpid()),
                    ):
                        raise ValueError("daemon monitor instance identity changed")
                    if sys.platform.startswith("linux") or record.get("schema") == "2":
                        deadline, hard = lease_clock.bounds(record)
                        previous = observations.setdefault(receipt.instance_id, hard)
                        if hard != previous:
                            raise ValueError("daemon monotonic hard bound changed")
                        if _monotonic_clock() >= min(deadline, hard):
                            retire_self()
                        continue
                observation = observations.get(receipt.instance_id)
                monotonic = _monotonic_clock()
                if observation is None:
                    observation = lease_clock.WallLeaseObservation(
                        record, wall=_wall_clock(), monotonic=monotonic,
                    )
                observations[receipt.instance_id] = observation
                wall_observation = cast(lease_clock.WallLeaseObservation, observation)
                if wall_observation.expired(record, wall=_wall_clock(), monotonic=monotonic):
                    retire_self()
            except OSError as error:
                if error.errno in (errno.EACCES, errno.EAGAIN):
                    hard_bound = observations.get(receipt.instance_id)
                    if hard_bound is not None and (
                        _monotonic_clock() >= cast(float, hard_bound) if sys.platform.startswith("linux")
                        else cast(lease_clock.WallLeaseObservation, hard_bound).past_hard(_monotonic_clock())
                    ):
                        retire_self()
                    continue
                retire_self()
            except (ValueError, KeyError):
                # A lost/foreign record cannot extend an admitted disposable life.
                retire_self()
        _pause.wait(0.1)


def add_artifact(receipt: DaemonInstanceReceipt, artifact: Path) -> None:
    with _locked(receipt, wait_seconds=1) as path:
        record = _read(path)
        if (record.get("pid"), record.get("birth")) != (str(os.getpid()), birth_identity(os.getpid())):
            raise ValueError("daemon artifact custody belongs to the admitted process")
        root = Path(record["runtime_root"])
        artifact = _expanded_path(artifact)
        if not artifact.is_absolute() or artifact.parent.resolve(strict=True) != artifact.parent:
            raise ValueError("daemon artifact parent is redirected")
        artifact.relative_to(root)
        if artifact.is_relative_to(path.parent):
            raise ValueError("daemon inventory is not an application lifecycle artifact")
        if artifact == Path(record["source"]):
            raise ValueError("daemon source is not a lifecycle artifact")
        _plain(artifact)
        device, inode = path_identity(artifact)
        count = int(record["artifact_count"])
        if count >= 64:
            raise ValueError("daemon lifecycle artifact declaration exceeds its bound")
        record.update({
            f"artifact_{count}_path": str(artifact),
            f"artifact_{count}_device": device,
            f"artifact_{count}_inode": inode,
            "artifact_count": str(count + 1),
        })
        _write(path, record)


def close_guard(receipt: DaemonInstanceReceipt) -> None:
    global _admitted
    with _local_lock:
        if _admitted is not None and _admitted[:2] == (os.getpid(), receipt):
            if _admitted[2] > 1:
                _admitted = (os.getpid(), receipt, _admitted[2] - 1)
                return
            _admitted = None
    finish_for_process(receipt, ProcessIdentity.current())
    with _local_lock:
        entry = _guards.pop(receipt.instance_id, None)
        if entry:
            entry[1].set()


def _inventory_paths(root: Path) -> Iterator[Path]:
    if not os.access(root, os.R_OK | os.X_OK):
        raise PermissionError(errno.EACCES, "daemon instance inventory unreadable", str(root))
    # pathlib.glob suppresses PermissionError and would turn denied inventory
    # into a false empty result. Preserve filesystem errors explicitly.
    with os.scandir(root) as entries:
        for entry in entries:
            if entry.name.endswith(".instance"):
                yield root / entry.name


def _inventory_exists(root: Path) -> bool:
    if not root.is_absolute():
        raise ValueError("daemon registry root must be absolute")
    try:
        root.lstat()
    except FileNotFoundError:
        return False
    return True


def inspect(root: str | os.PathLike[str] | None = None) -> list[dict[str, str]]:
    root = Path(root) if root is not None else registry_root()
    if not _inventory_exists(root):
        return []
    _root(root)
    results = []
    for path in sorted(_inventory_paths(root)):
        try:
            results.append(_read(path))
        except (OSError, ValueError, UnicodeError):
            results.append({"instance_id": path.stem, "state": "held", "reason": "invalid-record"})
    return results


def cleanup(
    receipt: DaemonInstanceReceipt, *, terminate: bool = True, stop_timeout: float = 5,
    _caller_pid: int | None = None, deadline: float | None = None,
    runtime_root: str | os.PathLike[str] | None = None, _collection: bool = False,
) -> InstanceCleanupResult:
    options: _DeadlineOptions = {"deadline": deadline} if deadline is not None else {}
    removed: list[str] = []

    def result(
        status: Literal["settled", "held", "live", "missing"], reason: str,
    ) -> InstanceCleanupResult:
        return InstanceCleanupResult(receipt.instance_id, status, reason, tuple(removed))

    def stop_budget() -> float:
        remaining = _remaining(deadline)
        return min(stop_timeout, remaining) if remaining is not None else stop_timeout

    try:
        _remaining(deadline)
        with _locked(receipt, **options) as path:
            try:
                record = _read(path)
            except FileNotFoundError:
                return result("missing", "record-absent")
            if runtime_root is not None and (
                _runtime_scope_key(record["runtime_root"]) != _runtime_scope_key(runtime_root)
            ):
                return result("held", "runtime-scope-mismatch")
            if record["state"] not in ("reserved", "bound", "running", "finished", "cleaning"):
                return result("held", "unknown-state")
            if "pid" not in record:
                return result("held", "launch-outcome-unknown")
            if record.get("protected", "0") != "0":
                return result("held", "protected-work")
            if (
                _collection and record["purpose"] == "production"
                and record.get("lifecycle") != "finite-worker"
            ):
                status, reason = _settle_finished_resident(path, record, deadline, removed)
                return result(status, reason)
            if record.get("lifecycle") == "finite-worker" and record["purpose"] == "production":
                if record.get("spawn_failure"):
                    return result("held", "spawn-failure-held")
                observed = identity_state(int(record["pid"]), record["birth"])
                if observed == "matching":
                    return result("live", "finite-worker-running")
                if observed != "dead":
                    return result("held", "process-" + observed)
                _remaining(deadline)
                path.unlink()
                _remaining(deadline)
                return result("settled", "finite-worker-exit-observed")
            root = Path(record["runtime_root"])
            _plain(root, directory=True, owned=False)
            if root.resolve(strict=True) != root or path_identity(root) != (
                record["runtime_device"], record["runtime_inode"],
            ):
                return result("held", "runtime-root-changed")
            count = int(record["artifact_count"])
            if not 0 <= count <= 64:
                return result("held", "invalid-artifact-count")
            artifacts = []
            for index in range(count):
                _remaining(deadline)
                artifact = Path(record[f"artifact_{index}_path"])
                artifact.relative_to(root)
                if artifact.is_relative_to(path.parent):
                    return result("held", "inventory-artifact-refused")
                if artifact.parent.resolve(strict=True) != artifact.parent:
                    return result("held", "artifact-parent-changed")
                try:
                    _plain(artifact)
                except FileNotFoundError:
                    continue
                if path_identity(artifact) != (
                    record[f"artifact_{index}_device"], record[f"artifact_{index}_inode"],
                ):
                    return result("held", "artifact-identity-changed")
                artifacts.append(artifact)
            state = identity_state(int(record["pid"]), record["birth"])
            if state in ("unknown", "reused"):
                return result("held", "process-" + state)
            supervisor_pid = record.get("supervisor_pid")
            witness = path.with_suffix(".settled")
            if supervisor_pid:
                supervisor_state = identity_state(int(supervisor_pid), record["supervisor_birth"])
                if supervisor_state in ("unknown", "reused"):
                    return result("held", "supervisor-" + supervisor_state)
                if supervisor_state == "matching":
                    if not _expire(record, _wall_clock()):
                        return result("live", "production-or-unexpired")
                    if int(supervisor_pid) in (os.getpid(), _caller_pid):
                        return result("held", "self-cleanup-refused")
                    if not terminate or not stop_identity(
                        int(supervisor_pid), record["supervisor_birth"],
                        timeout=stop_budget(), graceful=True,
                    ):
                        return result("held", "descendant-settlement-unconfirmed")
                    _remaining(deadline)
                if record.get("tree_settled") != "1":
                    try:
                        proof = _read(witness)
                    except (OSError, ValueError):
                        return result("held", "descendant-settlement-unconfirmed")
                    if proof.get("tree_settled") != "1" or any(
                        proof.get(key) != record[key] for key in (
                            "pid", "birth", "supervisor_pid", "supervisor_birth",
                        )
                    ):
                        return result("held", "descendant-settlement-unconfirmed")
                    record["tree_settled"] = "1"
                    _write(path, record)
                state = identity_state(int(record["pid"]), record["birth"])
                if state != "dead":
                    return result("held", "process-" + state)
            if state == "matching":
                if not _expire(record, _wall_clock()):
                    return result("live", "production-or-unexpired")
                if not terminate:
                    return result("held", "stop-required")
                if int(record["pid"]) in (os.getpid(), _caller_pid):
                    return result("held", "self-cleanup-refused")
                if not stop_identity(int(record["pid"]), record["birth"], timeout=stop_budget()):
                    return result("held", "stop-unconfirmed")
                _remaining(deadline)
            _remaining(deadline)
            record["state"] = "cleaning"
            _write(path, record)
            for artifact in artifacts:
                _remaining(deadline)
                _plain(artifact)
                index = next(i for i in range(count) if record[f"artifact_{i}_path"] == str(artifact))
                if path_identity(artifact) != (
                    record[f"artifact_{index}_device"], record[f"artifact_{index}_inode"],
                ):
                    return result("held", "artifact-identity-changed")
                delete_owned_file(artifact, (
                    record[f"artifact_{index}_device"], record[f"artifact_{index}_inode"],
                ))
                removed.append(str(artifact))
            if supervisor_pid and witness.exists():
                _remaining(deadline)
                _plain(witness)
                witness.unlink()
                removed.append(str(witness))
            _remaining(deadline)
            path.unlink()
            _remaining(deadline)
            # The canonical lock entry stays: unlinking a lock permits split custody.
            return result("settled", "process-exit-observed")
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as error:
        _log.warning("daemon instance cleanup failed: %s", receipt.instance_id, exc_info=True)
        return result("held", type(error).__name__)


def _settle_finished_resident(
    path: Path, record: dict[str, str], deadline: float | None, removed: list[str],
) -> tuple[Literal["settled", "held", "live"], str]:
    """Remove only a finished resident's control record after observed exit."""
    if record["state"] != "finished":
        return "held", "resident-production"
    if record.get("spawn_failure"):
        return "held", "spawn-failure-held"
    state = identity_state(int(record["pid"]), record["birth"])
    if state == "matching":
        return "live", "resident-finished-running"
    if state != "dead":
        return "held", "process-" + state
    witness = path.with_suffix(".settled")
    supervisor_pid = record.get("supervisor_pid")
    if supervisor_pid:
        supervisor_state = identity_state(int(supervisor_pid), record["supervisor_birth"])
        if supervisor_state == "matching":
            return "live", "resident-supervisor-running"
        if supervisor_state != "dead":
            return "held", "supervisor-" + supervisor_state
        if record.get("tree_settled") != "1":
            try:
                proof = _read(witness)
            except (OSError, ValueError):
                return "held", "descendant-settlement-unconfirmed"
            if proof.get("tree_settled") != "1" or any(
                proof.get(key) != record[key] for key in (
                    "pid", "birth", "supervisor_pid", "supervisor_birth",
                )
            ):
                return "held", "descendant-settlement-unconfirmed"
        if witness.exists():
            _remaining(deadline)
            _plain(witness)
            witness.unlink()
            removed.append(str(witness))
    _remaining(deadline)
    path.unlink()
    _remaining(deadline)
    return "settled", "resident-finished-exit-observed"


def _runtime_scope_key(runtime_root: str | os.PathLike[str]) -> bytes:
    path = Path(runtime_root)
    if sys.platform == "win32":
        try:
            path = _expanded_path(path)
        except FileNotFoundError:
            # Missing runtime scopes retain their existing lexical identity.
            pass
    return os.fsencode(os.path.normcase(os.fspath(path)))


def _cursor_path(root: Path, runtime_root: str | os.PathLike[str] | None = None) -> Path:
    if runtime_root is None:
        return root / ".reconcile.cursor"
    scope = _runtime_scope_key(runtime_root)
    return root / (".reconcile." + hashlib.sha256(scope).hexdigest() + ".cursor")


def _read_cursor(root: Path, runtime_root: str | os.PathLike[str] | None = None) -> str:
    return read_cursor(
        _cursor_path(root, runtime_root), plain=_plain, header=_CURSOR_HEADER, identity=_ID,
    )


def _write_cursor(
    root: Path, key: str, runtime_root: str | os.PathLike[str] | None = None,
) -> None:
    write_cursor(
        _cursor_path(root, runtime_root), key, plain=_plain, header=_CURSOR_HEADER,
        open_private=open_private,
    )


def reconcile(
    root: str | os.PathLike[str] | None, limit: int, max_seconds: float = 5, *,
    _caller_pid: int | None = None, terminate: bool = False,
    runtime_root: str | os.PathLike[str] | None = None,
) -> list[InstanceCleanupResult]:
    from ._daemon_instance_reconcile import reconcile as collect

    return collect(
        sys.modules[__name__], root, limit, max_seconds,
        _caller_pid=_caller_pid, terminate=terminate, runtime_root=runtime_root,
    )
