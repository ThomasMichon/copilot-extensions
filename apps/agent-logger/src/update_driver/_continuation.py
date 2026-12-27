"""Bounded manual continuation through stale or unsupported queue/foundation state."""

from __future__ import annotations

from collections.abc import Callable
import json
import os
import stat
import time
import uuid
from pathlib import Path

from single_instance_lease.operation import OperationLock, OperationLockedError

from . import authority, boot, core, foundation_state
from ._directory import create_queue_directory

RETAINED_DIRECTORY = "retained-uncertain"
RETAINED_SCHEMA = "copilot-extensions.retained-uncertain-state"
_QUEUE_SIDECARS = ("-wal", "-shm", "-journal")


def is_manual_request(spec: core.RequestSpec) -> bool:
    """Explicit manual continuation requires repair=True without an automatic --auto flag."""
    return spec.repair and "--auto" not in spec.argv


def _plain_file(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISREG(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400)


def _plain_dir(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & 0x400)


def _ensure_retained_bucket(root: Path, kind: str) -> Path:
    retained = root / RETAINED_DIRECTORY
    if os.path.lexists(retained):
        if not _plain_dir(retained):
            raise core.StateError("retained uncertain state directory must be ordinary and unlinked")
    else:
        create_queue_directory(retained)
    bucket = retained / f"{kind}-{int(time.time())}-{uuid.uuid4().hex[:12]}"
    create_queue_directory(bucket, exist_ok=False)
    return bucket


def _retain_files(root: Path, kind: str, paths: list[Path], reason: str) -> Path:
    for path in paths:
        if not _plain_file(path):
            raise core.StateError("unrecoverable state entry must be an ordinary unlinked file")
    bucket = _ensure_retained_bucket(root, kind)
    planned = [path.name for path in paths]
    metadata = {
        "schema": RETAINED_SCHEMA,
        "version": 1,
        "kind": kind,
        "outcome": "unknown",
        "replayed": False,
        "reason": reason,
        "retained_at": time.time(),
        "files": planned,
    }
    encoded = (json.dumps(metadata, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    fd = os.open(bucket / "metadata.json", os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    for path in paths:
        os.replace(path, bucket / path.name)
    return bucket


def _continue_foundation(root: Path, lock: OperationLock) -> None:
    try:
        operation = foundation_state.read(root)
    except foundation_state.FoundationReadError as error:
        raise core.StateError(str(error)) from error
    except foundation_state.FoundationStateError as error:
        progress = root / foundation_state.FILENAME
        if os.path.lexists(progress):
            if not _plain_file(progress):
                raise core.StateError("foundation progress must be an ordinary unlinked file") from error
            _retain_files(root, "foundation", [progress], f"unrecoverable_foundation:{type(error).__name__}")
        artifacts = root / foundation_state.ARTIFACT_DIRECTORY
        if os.path.lexists(artifacts):
            if not _plain_dir(artifacts):
                raise core.StateError("foundation artifacts directory must be ordinary and unlinked") from error
            foundation_state.write_retained_uncertain_marker(root, lock)
        return
    if operation is not None and operation.fenced:
        try:
            foundation_state.release_for_manual_continuation(root, lock)
        except foundation_state.FoundationStateError as error:
            raise core.StateError(str(error)) from error


def _probe_existing_file(path: Path, *, label: str) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    except OSError as error:
        raise core.StateError(f"{label} unavailable: {type(error).__name__}") from error
    if not stat.S_ISREG(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400):
        raise core.StateError(f"{label} must be a plain local file")
    return True


def _continue_queue(
    root: Path,
    lock: OperationLock,
    *,
    allow_retention: bool,
    release_fences: bool = True,
    before_commit: Callable[[], None] | None = None,
) -> None:
    queue_path = root / "queue.sqlite3"
    queue_present = _probe_existing_file(queue_path, label="queue")
    present_sidecars = [
        sidecar for suffix in _QUEUE_SIDECARS
        if _probe_existing_file(sidecar := root / f"queue.sqlite3{suffix}", label="queue sidecar")
    ]
    if not queue_present:
        if authority.guarded(root):
            raise core.StateError("update authority database is missing")
        if present_sidecars and not allow_retention:
            raise core.StateError("update authority state is unavailable or invalid")
        if present_sidecars:
            _retain_files(root, "queue", present_sidecars, "orphaned_queue_sidecars")
        if before_commit is not None:
            before_commit()
        return

    def _retain_corrupt_queue(error: core.UnrecoverableQueueError) -> None:
        if not allow_retention or authority.guarded(root):
            raise error
        to_retain = [queue_path, *[
            sidecar for suffix in _QUEUE_SIDECARS
            if _probe_existing_file(sidecar := root / f"queue.sqlite3{suffix}", label="queue sidecar")
        ]]
        _retain_files(root, "queue", to_retain, f"unrecoverable_queue:{type(error).__name__}")
        if before_commit is not None:
            before_commit()

    # Validate healthy state in a read-only snapshot first so healthy manual
    # submissions never acquire BEGIN EXCLUSIVE or block concurrent readers.
    needs_write = False
    try:
        with core._database(
            root, allow_pristine=True, require_authority_guard=True,
        ) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            pristine = version == 0 and not db.execute("SELECT name FROM sqlite_master").fetchall()
            if not pristine and release_fences:
                if version in (2, 3):
                    needs_write = True
                else:
                    for row in db.execute("SELECT * FROM requests WHERE state != 'completed'"):
                        if core._request(row, root).unresolved:
                            needs_write = True
    except core.HotJournalRecoveryError:
        needs_write = True
    except core.UnrecoverableQueueError as error:
        _retain_corrupt_queue(error)
        return

    if not needs_write:
        if before_commit is not None:
            before_commit()
        return

    current_boot: str | None = None
    if release_fences:
        try:
            probed_boot = boot.kernel_boot_identity()
            if boot.valid_boot_identity(probed_boot):
                current_boot = probed_boot
        except Exception:
            current_boot = None

    try:
        with core._database(
            root, writable=True, allow_pristine=True, require_authority_guard=True,
        ) as db:
            db.execute("BEGIN EXCLUSIVE")
            lock.assert_owned()
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if (
                not release_fences
                or (
                    version == 0
                    and not db.execute("SELECT name FROM sqlite_master").fetchall()
                )
            ):
                if before_commit is not None:
                    before_commit()
                db.commit()
                return
            if version in (2, 3):
                core._upgrade_schema(db, root, lock)
            requests = tuple(
                core._request(row, root)
                for row in db.execute("SELECT * FROM requests WHERE state != 'completed'")
            )
            unresolved = tuple(item for item in requests if item.unresolved)
            if not unresolved:
                if before_commit is not None:
                    before_commit()
                db.commit()
                return
            core._upgrade_schema(db, root, lock)
            now = time.time()
            for item in unresolved:
                if (
                    current_boot is not None
                    and item.boot_id is not None
                    and boot.valid_boot_identity(item.boot_id)
                    and item.boot_id != current_boot
                    and item.boot_id.split(":", 1)[0] == current_boot.split(":", 1)[0]
                ):
                    db.execute(
                        """UPDATE requests SET state='interrupted',settled_boot_id=?,settled_at=?,
                        settlement_kind='kernel_restart',
                        finished_at=COALESCE(finished_at,?),
                        error=COALESCE(NULLIF(error,''),'previous owner interrupted across kernel restart')
                        WHERE id=?""",
                        (current_boot, now, now, item.id),
                    )
                else:
                    db.execute(
                        """UPDATE requests SET state=CASE WHEN state IN ('running','pending')
                        THEN 'interrupted' ELSE state END,
                        finished_at=COALESCE(finished_at,?),
                        error=COALESCE(NULLIF(error,''),'manual continuation; prior settlement unconfirmed'),
                        recovery_authority='operator_repair',released_at=? WHERE id=?""",
                        (now, now, item.id),
                    )
            if before_commit is not None:
                before_commit()
            lock.assert_owned()
            db.commit()
    except core.UnrecoverableQueueError as error:
        _retain_corrupt_queue(error)


def needs_pre_authority_retention(root: Path) -> bool:
    """True when an unguarded root has structurally unrecoverable headers or a hot rollback journal."""
    if not os.path.lexists(root):
        return False
    guarded_root = authority.guarded(root)
    queue_path = root / "queue.sqlite3"
    if not os.path.lexists(queue_path):
        return not guarded_root and any(
            os.path.lexists(root / f"queue.sqlite3{suffix}") for suffix in _QUEUE_SIDECARS
        )
    try:
        with core._database(root, allow_pristine=True):
            return False
    except core.HotJournalRecoveryError:
        return True
    except core.UnrecoverableQueueError:
        return not guarded_root


def needs_manual_continuation(root: Path) -> bool:
    """True when stale, fenced, hot-journal, or structurally unrecoverable state blocks manual admission."""
    if not os.path.lexists(root):
        return False
    try:
        operation = foundation_state.read(root)
    except foundation_state.FoundationReadError as error:
        raise core.StateError(str(error)) from error
    except foundation_state.FoundationStateError:
        return True
    if operation is not None and operation.fenced and operation.state == "interrupted":
        return True
    queue_path = root / "queue.sqlite3"
    if not os.path.lexists(queue_path):
        return any(os.path.lexists(root / f"queue.sqlite3{suffix}") for suffix in _QUEUE_SIDECARS)
    try:
        with core._database(root, allow_pristine=True, require_authority_guard=True) as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and not db.execute("SELECT name FROM sqlite_master").fetchall():
                return False
            if version in (2, 3):
                return True
            for row in db.execute("SELECT * FROM requests WHERE state != 'completed'"):
                if core._request_fenced(core._request(row, root)):
                    return True
    except (core.UnrecoverableQueueError, core.HotJournalRecoveryError):
        return True
    return False


def _probe_path(path: Path, *, directory: bool, label: str) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise core.StateError(f"{label} unavailable: {type(error).__name__}") from error
    valid = (
        stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    ) and not (getattr(info, "st_file_attributes", 0) & 0x400)
    if not valid:
        expected = "ordinary and unlinked" if directory else "an ordinary unlinked file"
        raise core.StateError(f"{label} must be {expected}")


def _validate_foundation_paths(root: Path) -> None:
    try:
        guarded_root = authority.guarded(root)
    except authority.AuthorityError as error:
        raise core.StateError("update authority state is unavailable or invalid") from error
    if guarded_root and not os.path.lexists(root / "queue.sqlite3"):
        raise core.StateError("update authority database is missing")
    _probe_path(root / foundation_state.FILENAME, directory=False, label="foundation progress")
    _probe_path(
        root / foundation_state.ARTIFACT_DIRECTORY,
        directory=True,
        label="foundation artifacts directory",
    )
    _probe_path(
        root / RETAINED_DIRECTORY,
        directory=True,
        label="retained uncertain state directory",
    )


def prepare_manual_enqueue(root: Path) -> None:
    """Reconcile lost custody and run manual continuation atomically under one execution.lock."""
    if not os.path.lexists(root):
        return
    lock = OperationLock(root / "execution.lock")
    try:
        lock.acquire()
    except OperationLockedError:
        _validate_foundation_paths(root)
        if needs_manual_continuation(root):
            continue_manual_state(root, authority_held=True)
        return
    try:
        continue_manual_state(root, custody=lock, authority_held=True)
    finally:
        lock.release()


def continue_manual_state(
    root: Path, *, custody: OperationLock | None = None, allow_queue_retention: bool = True,
    authority_held: bool = False, allow_foundation: bool = True, release_fences: bool = True,
) -> None:
    """Preserve prior uncertain state without replay under exclusive custody, then clear fences."""
    root = core._root(root)
    if not os.path.lexists(root):
        return
    lock = custody or OperationLock(root / "execution.lock")
    if custody is None:
        try:
            lock.acquire()
        except OperationLockedError as error:
            raise core.StateError(
                "installation execution is active; manual continuation cannot alter active state",
            ) from error
    else:
        lock.assert_owned()
    gate: OperationLock | None = None
    try:
        if not authority_held:
            gate = authority._wait_operation(
                root / "authority.lock", time.monotonic() + 30, "update authority",
            )
        _validate_foundation_paths(root)
        try:
            foundation_state.read(root)
        except foundation_state.FoundationReadError as error:
            raise core.StateError(str(error)) from error
        except foundation_state.FoundationStateError:
            pass
        _continue_queue(
            root,
            lock,
            allow_retention=allow_queue_retention,
            release_fences=release_fences,
            before_commit=(lambda: _continue_foundation(root, lock)) if allow_foundation else None,
        )
    finally:
        if gate is not None:
            gate.release()
        if custody is None:
            lock.release()
