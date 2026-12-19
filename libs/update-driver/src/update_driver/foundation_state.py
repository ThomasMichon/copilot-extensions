"""Native foundation progress under the same installation execution authority."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import sys
import time
import uuid
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO

from single_instance_lease.operation import OperationLock

from . import boot
from .participant import BorrowedCustody

SCHEMA = "copilot-extensions.installation-foundation-operation"
VERSION = 1
FILENAME = "foundation-operation.json"
ARTIFACT_DIRECTORY = "foundation"
MAX_BYTES = 32768


class FoundationStateError(RuntimeError):
    """Missing ownership, corrupt progress or unproved native settlement."""


class FoundationReadError(FoundationStateError):
    """Transient I/O or concurrent-replacement error while observing foundation state."""


class _SnapshotReplaced(FoundationReadError):
    """An ordinary progress file changed between its path and descriptor probes."""


@dataclass(frozen=True)
class FoundationOperation:
    operation_id: str
    source_hash: str
    boot_id: str | None
    state: str
    started_at: float
    finished_at: float | None = None
    exit_code: int | None = None
    error: str | None = None
    settled_boot_id: str | None = None
    settled_at: float | None = None
    recovery_authority: str | None = None
    released_at: float | None = None

    @property
    def fenced(self) -> bool:
        return (
            self.state in {"running", "interrupted"}
            and self.settled_at is None
            and self.released_at is None
        )


def _root(root: Path) -> Path:
    root = Path(root)
    if not root.is_absolute() or root.resolve() != root:
        raise FoundationStateError("foundation root must be absolute and unlinked")
    return root


def _validate(value: object) -> FoundationOperation:
    all_fields = set(FoundationOperation.__dataclass_fields__)
    release_fields = {"recovery_authority", "released_at"}
    core_fields = all_fields - release_fields
    if (
        not isinstance(value, dict)
        or set(value) not in (core_fields | {"schema", "version"}, all_fields | {"schema", "version"})
        or value.get("schema") != SCHEMA or type(value.get("version")) is not int
        or value["version"] != VERSION
    ):
        raise FoundationStateError("unsupported foundation operation schema")
    data: dict[str, Any] = {key: value.get(key) for key in all_fields}
    op_id, src_hash = data["operation_id"], data["source_hash"]
    if (
        not isinstance(op_id, str) or not re.fullmatch(r"[0-9a-f]{32}", op_id)
        or not isinstance(src_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", src_hash)
    ):
        raise FoundationStateError("malformed foundation operation identity")
    authority, released = data["recovery_authority"], data["released_at"]
    if (authority is None) != (released is None):
        raise FoundationStateError("malformed foundation recovery-authorization evidence")
    boot_id = data["boot_id"]
    if authority is None:
        if not isinstance(boot_id, str) or not boot.valid_boot_identity(boot_id):
            raise FoundationStateError("malformed foundation admission boot identity")
    elif boot_id is not None and (not isinstance(boot_id, str) or not boot.valid_boot_identity(boot_id)):
        raise FoundationStateError("malformed foundation admission boot identity")
    state = data["state"]
    if not isinstance(state, str) or state not in {"running", "completed", "failed", "interrupted"}:
        raise FoundationStateError("malformed foundation operation state")
    for key in ("started_at", "finished_at", "settled_at", "released_at"):
        number = data[key]
        if number is None and key != "started_at":
            continue
        try:
            valid = isinstance(number, (int, float)) and type(number) is not bool and math.isfinite(number) and number >= 0
        except OverflowError:
            valid = False
        if not valid:
            raise FoundationStateError("malformed foundation operation timestamp")
    code, error = data["exit_code"], data["error"]
    if code is not None and (type(code) is not int or not -(1 << 63) <= code < (1 << 63)):
        raise FoundationStateError("malformed foundation exit status")
    if error is not None and (
        not isinstance(error, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", error)
    ):
        raise FoundationStateError("foundation errors must be bounded reason codes")
    if (
        (state == "running" and (data["finished_at"] is not None or code is not None or error is not None))
        or (state == "completed" and (data["finished_at"] is None or code != 0 or error is not None))
        or (state == "failed" and (data["finished_at"] is None or code in (None, 0) or error is None))
        or (state == "interrupted" and (data["finished_at"] is None or code is not None or error is None))
    ):
        raise FoundationStateError("inconsistent foundation operation outcome")
    settled, settled_at = data["settled_boot_id"], data["settled_at"]
    if (settled is None) != (settled_at is None) or (
        settled is not None and (
            state != "interrupted" or not isinstance(settled, str) or not boot.valid_boot_identity(settled)
            or boot_id is None
            or settled == boot_id
            or settled.split(":", 1)[0] != boot_id.split(":", 1)[0]
        )
    ):
        raise FoundationStateError("malformed foundation positive-settlement evidence")
    if authority is not None and (
        authority != "operator_repair"
        or settled is not None
        or state != "interrupted"
        or data["finished_at"] is None
        or not error
    ):
        raise FoundationStateError("malformed foundation recovery-authorization evidence")
    return FoundationOperation(
        operation_id=op_id,
        source_hash=src_hash,
        boot_id=boot_id,
        state=state,
        started_at=float(data["started_at"]),
        finished_at=None if data["finished_at"] is None else float(data["finished_at"]),
        exit_code=code,
        error=error,
        settled_boot_id=settled,
        settled_at=None if settled_at is None else float(settled_at),
        recovery_authority=authority,
        released_at=None if released is None else float(released),
    )


def _plain(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = {}
    for key, item in pairs:
        if key in value:
            raise FoundationStateError("duplicate foundation progress field")
        value[key] = item
    return value


def _open_read(path: Path) -> BinaryIO:
    if sys.platform != "win32":
        return os.fdopen(os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)), "rb")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    # Share deletion for atomic replacement; open the reparse point itself.
    handle = kernel.CreateFileW(str(path), 0x80000000, 0x7, None, 3, 0x00200000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    try:
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def read(root: Path) -> FoundationOperation | None:
    """Read a bounded snapshot; absence never creates or repairs anything."""
    attempts = 0
    while True:
        try:
            return _read_snapshot(root)
        except _SnapshotReplaced as error:
            attempts += 1
            if attempts == 3:
                raise FoundationReadError(
                    "foundation operation changed during repeated observation",
                ) from error


def _read_snapshot(root: Path) -> FoundationOperation | None:
    path = _root(root) / FILENAME
    try:
        before = path.lstat()
    except FileNotFoundError:
        try:
            (path.parent / ARTIFACT_DIRECTORY).lstat()
        except FileNotFoundError:
            return None
        except OSError as error:
            raise FoundationReadError(f"foundation artifacts unavailable: {type(error).__name__}") from error
        raise FoundationStateError("foundation progress missing for existing artifacts")
    except OSError as error:
        raise FoundationReadError(f"foundation state unavailable: {type(error).__name__}") from error
    try:
        if not _plain(before) or before.st_size > MAX_BYTES:
            raise FoundationStateError("foundation operation must be a bounded plain file")
        with _open_read(path) as stream:
            opened = os.fstat(stream.fileno())
            if not _plain(opened):
                raise FoundationStateError("foundation operation descriptor must be a plain file")
            if not os.path.samestat(before, opened):
                raise _SnapshotReplaced("foundation operation changed during observation")
            raw = stream.read(MAX_BYTES + 1)
    except OSError as error:
        raise FoundationReadError(f"foundation state unavailable: {type(error).__name__}") from error
    try:
        if len(raw) > MAX_BYTES:
            raise FoundationStateError("foundation operation exceeds its size bound")
        return _validate(json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object))
    except (UnicodeError, ValueError, TypeError, RecursionError) as error:
        raise FoundationStateError(f"foundation state unavailable: {type(error).__name__}") from error


def _owned(root: Path, custody: OperationLock | BorrowedCustody) -> Path:
    root = _root(root)
    if isinstance(custody, BorrowedCustody):
        matches = custody.root == root
    else:
        matches = isinstance(custody, OperationLock) and custody.path == root / "execution.lock"
    if not matches:
        raise FoundationStateError("foundation requires the installation execution lock")
    custody.assert_owned()
    return root


def _move_windows(temporary: Path, path: Path) -> None:
    if sys.platform != "win32":
        raise FoundationStateError("Windows move helper called on non-Windows platform")
    import ctypes
    from ctypes import wintypes

    move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
    move.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD]
    move.restype = wintypes.BOOL
    if not move(str(temporary), str(path), 0x1 | 0x8):  # REPLACE_EXISTING | WRITE_THROUGH
        raise ctypes.WinError(ctypes.get_last_error())


def _publish(temporary: Path, path: Path) -> None:
    if sys.platform == "win32":
        deadline = time.monotonic() + 2
        while True:
            try:
                _move_windows(temporary, path)
                break
            except OSError as error:
                # MoveFileEx can refuse even a delete-sharing reader until it closes.
                if getattr(error, "winerror", None) not in {5, 32, 33} or time.monotonic() >= deadline:
                    raise
                time.sleep(.01)
        return
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _write(
    root: Path, value: FoundationOperation, custody: OperationLock | BorrowedCustody,
) -> FoundationOperation:
    root = _owned(root, custody)
    document = {"schema": SCHEMA, "version": VERSION, **asdict(value)}
    if document["recovery_authority"] is None and document["released_at"] is None:
        document.pop("recovery_authority")
        document.pop("released_at")
    value = _validate(document)
    path = root / FILENAME
    temporary = root / f".foundation-operation-{uuid.uuid4().hex}.tmp"
    created = False
    try:
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        created = True
        with os.fdopen(fd, "wb") as stream:
            stream.write((json.dumps(document, sort_keys=True, allow_nan=False) + "\n").encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        custody.assert_owned()
        _publish(temporary, path)
    except OSError as error:
        raise FoundationStateError(f"foundation progress persistence failed: {type(error).__name__}") from error
    finally:
        if created:
            temporary.unlink(missing_ok=True)
    return value


def _admit_queue(root: Path, custody: OperationLock | BorrowedCustody) -> None:
    from . import core

    path = root / "queue.sqlite3"
    try:
        identity = path.lstat()
    except FileNotFoundError:
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                path.with_name(path.name + suffix).lstat()
            except FileNotFoundError:
                continue
            raise FoundationStateError("foundation queue sidecar exists without its database")
        return
    current = core._active_transaction.get()
    enclosing = (
        current is not None and current.root == root and current._lock is custody
    )
    with core._database(root, expected_identity=identity) as db:
        if core._has_fence(db, root):
            raise FoundationStateError("foundation fenced by unsettled queue transaction")
        for row in db.execute("SELECT * FROM requests WHERE state='running'"):
            request = core._request(row, root)
            if not request.unresolved:
                continue
            if enclosing and current is not None and request == current.request and request.state == "running":
                current.assert_owned()
                continue
            raise FoundationStateError("foundation fenced by unsettled queue transaction")


def begin(
    root: Path, source_hash: str, custody: OperationLock | BorrowedCustody,
) -> FoundationOperation:
    """Admit only an explicitly owned new bootstrap, never replay an uncertain one."""
    root = _owned(root, custody)
    if not isinstance(source_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", source_hash):
        raise FoundationStateError("foundation requires a full source digest")
    prior = read(root)
    if prior is not None and prior.fenced:
        raise FoundationStateError("foundation fenced; explicit positive settlement required")
    _admit_queue(root, custody)
    try:
        admission_boot = boot.kernel_boot_identity()
    except Exception as error:
        raise FoundationStateError(f"foundation boot evidence unavailable: {type(error).__name__}") from error
    return _write(root, FoundationOperation(
        uuid.uuid4().hex, source_hash, admission_boot, "running", time.time(),
    ), custody)


def finish(
    root: Path, operation: FoundationOperation, custody: OperationLock, *,
    exit_code: int | None, error: str | None = None,
) -> FoundationOperation:
    """The trusted producer certifies settlement with an integer; uncertainty has none."""
    root = _owned(root, custody)
    if read(root) != operation or operation.state != "running":
        raise FoundationStateError("foundation completion does not match its active operation")
    state = "interrupted" if exit_code is None else ("completed" if exit_code == 0 else "failed")
    return _write(root, replace(
        operation, state=state, exit_code=exit_code, error=error, finished_at=time.time(),
    ), custody)


def reconcile_lost(root: Path, custody: OperationLock) -> FoundationOperation | None:
    """Free kernel custody proves owner loss, never descendant settlement."""
    root = _owned(root, custody)
    operation = read(root)
    if operation is not None and operation.state == "running":
        operation = _write(root, replace(
            operation, state="interrupted", finished_at=time.time(),
            error="owner_lost_custody",
        ), custody)
    return operation


def _different_boot(operation: FoundationOperation, current: str | None) -> str | None:
    if (
        not boot.valid_boot_identity(current) or operation.boot_id is None
        or current == operation.boot_id
        or current is None
        or current.split(":", 1)[0] != operation.boot_id.split(":", 1)[0]
    ):
        return None
    return current


def recover_after_restart(root: Path, custody: OperationLock) -> FoundationOperation | None:
    """Explicitly settle an old-boot fence, retaining the interrupted outcome."""
    root = _owned(root, custody)
    operation = read(root)
    if operation is None or not operation.fenced:
        return operation
    try:
        probed = boot.kernel_boot_identity()
    except Exception as error:
        raise FoundationStateError(f"foundation boot evidence unavailable: {type(error).__name__}") from error
    current = _different_boot(operation, probed)
    if current is None:
        raise FoundationStateError("foundation recovery requires a different native kernel boot")
    if read(root) != operation:
        raise FoundationStateError("foundation recovery state changed during observation")
    return _write(root, replace(
        operation, state="interrupted", finished_at=operation.finished_at or time.time(),
        error=operation.error or "owner_lost_custody", settled_boot_id=current, settled_at=time.time(),
    ), custody)


def release_for_manual_continuation(
    root: Path, custody: OperationLock, *, reason: str = "manual_continuation_unconfirmed",
) -> FoundationOperation | None:
    """Release an unsettled foundation fence under custody without claiming settlement."""
    root = _owned(root, custody)
    operation = read(root)
    if operation is None or not operation.fenced:
        return operation
    try:
        probed: str | None = boot.kernel_boot_identity()
    except Exception:
        probed = None
    current = _different_boot(operation, probed)
    if read(root) != operation:
        raise FoundationStateError("foundation state changed during manual continuation")
    now = time.time()
    if current is not None:
        return _write(root, replace(
            operation, state="interrupted", finished_at=operation.finished_at or now,
            error=operation.error or "owner_lost_custody", settled_boot_id=current, settled_at=now,
        ), custody)
    return _write(root, replace(
        operation, state="interrupted", finished_at=operation.finished_at or now,
        exit_code=None, error=operation.error or reason,
        settled_boot_id=None, settled_at=None,
        recovery_authority="operator_repair", released_at=now,
    ), custody)


def write_retained_uncertain_marker(
    root: Path, custody: OperationLock, *, reason: str = "retained_uncertain_foundation",
) -> FoundationOperation:
    """Record an explicitly uncertain, non-fenced boundary when existing artifacts remain."""
    root = _owned(root, custody)
    try:
        current: str | None = boot.kernel_boot_identity()
        if not boot.valid_boot_identity(current):
            current = None
    except Exception:
        current = None
    now = time.time()
    return _write(root, FoundationOperation(
        operation_id=uuid.uuid4().hex,
        source_hash="0" * 64,
        boot_id=current,
        state="interrupted",
        started_at=now,
        finished_at=now,
        exit_code=None,
        error=reason,
        settled_boot_id=None,
        settled_at=None,
        recovery_authority="operator_repair",
        released_at=now,
    ), custody)
