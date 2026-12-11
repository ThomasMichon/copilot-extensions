"""Cross-platform fresh-root isolated watch bootstrap (never migrates legacy roots).

A genuinely fresh state root has never had a historical ``agent-pull-requests-watch.lock``
regular file or ``watch-subscriptions.json`` legacy registry. Atomically creating
``agent-pull-requests-watch.lock`` as an owner-private directory with ``mkdir``
fences all pre-transition historical engines before any daemon or legacy file can
exist, so neither POSIX nor Windows requires a historical-descriptor boot crossing.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any

import single_instance_lease
from zdd.cutover_lock import CutoverLock

from .watch_installation import WatchInstallation
from .watch_private import (
    _sync_directory,
    _windows_private,
    confirm_private,
    write_private,
)
from .watch_sealing import _record_identity
from .watch_storage import (
    _MAX_METADATA_BYTES,
    _REPARSE_POINT,
    WATCH_ENGINE_GENERATION,
    read_transition_phase,
    watch_state_paths,
)
from .watch_transition import _SCHEMA, _validate_binding
from .watch_transition_import import (
    _build_isolated_candidate,
    _sha256_hex,
    _validate_import_metadata,
    _write_isolated_candidate,
)

if TYPE_CHECKING:
    from single_instance_lease import SingleInstance

Document = dict[str, Any]
FRESH_BARRIER_BACKEND = "fresh-directory-barrier"
_EMPTY_DIGEST = hashlib.sha256(b"").hexdigest()
_FRESH_FIELDS = {"schema", "version", "phase", "binding", "controller", "seal", "import"}
_CONCURRENT_BOOTSTRAP_WAIT_S = 5.0
_CONCURRENT_BOOTSTRAP_POLL_S = 0.025


def is_fresh_barrier_document(document: Mapping[str, Any]) -> bool:
    """Return True iff *document* declares the fresh-root directory barrier backend."""
    seal = document.get("seal")
    return isinstance(seal, dict) and seal.get("backend") == FRESH_BARRIER_BACKEND


def _plain_identity(path: Path, *, directory: bool) -> tuple[int, int]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise PermissionError(f"watch fresh barrier path disappeared: {path.name}") from None
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
        raise PermissionError(f"watch fresh barrier path must be plain: {path.name}")
    if sys.platform != "win32":
        if info.st_uid != os.getuid():
            raise PermissionError(f"watch fresh barrier path must be owner-private: {path.name}")
        if directory and stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError("watch fresh barrier directory must be mode 0700")
        if not directory and stat.S_IMODE(info.st_mode) & 0o077 != 0:
            raise PermissionError("watch fresh barrier file must be owner-private")
    return info.st_dev, info.st_ino


def validate_fresh_barrier(root: Path, document: Document) -> None:
    """Validate a fresh isolated root barrier on both POSIX and Windows."""
    if (
        set(document) != _FRESH_FIELDS
        or document.get("schema") != _SCHEMA
        or type(document.get("version")) is not int
        or document["version"] != 2
        or document.get("phase") != "active"
    ):
        raise PermissionError("watch fresh active journal fields are invalid")
    if not isinstance(document.get("binding"), dict) or not isinstance(
        document.get("controller"), dict,
    ):
        raise PermissionError("watch fresh active journal binding is invalid")
    _validate_binding(root, document["binding"])
    _validate_binding(root, document["controller"])
    seal = document.get("seal")
    if (
        not isinstance(seal, dict)
        or set(seal) != {"backend", "barrier", "boot"}
        or seal["backend"] != FRESH_BARRIER_BACKEND
        or seal["boot"] is not None
    ):
        raise PermissionError("watch fresh active barrier evidence is invalid")
    barrier = _record_identity(seal["barrier"])
    provenance = _validate_import_metadata(document.get("import"))
    if provenance["sourceBytes"] != 0 or provenance["sourceDigest"] != _EMPTY_DIGEST:
        raise PermissionError("watch fresh active root must not carry legacy import provenance")
    paths = watch_state_paths(root)
    for forbidden in (
        paths.legacy_subscriptions,
        paths.retained_lock,
        paths.staged_barrier,
        paths.preparation_pin,
    ):
        if os.path.lexists(forbidden):
            raise PermissionError(
                f"watch fresh active root has unexpected legacy artifact: {forbidden.name}",
            )
    if _plain_identity(paths.historical_lock, directory=True) != barrier:
        raise PermissionError("watch fresh active barrier directory identity differs")
    if sys.platform == "win32":
        _windows_private(paths.historical_lock, protect=False)
    entries = list(paths.historical_lock.iterdir())
    if entries and entries != [paths.writer_lock]:
        raise PermissionError("watch fresh active barrier has unexpected entries")
    for entry in entries:
        _plain_identity(entry, directory=False)


def acquire_fresh_barrier_lease(
    root: Path, document: Document, lease: SingleInstance,
) -> tuple[int, int]:
    """Acquire ``writer.lock`` inside a validated fresh directory barrier."""
    validate_fresh_barrier(root, document)
    paths = watch_state_paths(root)
    if lease.held:
        if lease.lock_path != paths.writer_lock:
            raise PermissionError("watch fresh active lease retains an unexpected path")
    else:
        created = False
        try:
            fd = os.open(
                paths.writer_lock,
                os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0),
                0o600,
            )
        except FileExistsError:
            pass
        else:
            os.close(fd)
            created = True
        if created and sys.platform != "win32":
            _sync_directory(paths.historical_lock)
        identity = _plain_identity(paths.writer_lock, directory=False)
        lease.lock_path = paths.writer_lock
        lease.acquire(expected_file_identity=identity)
    held_identity = _plain_identity(paths.writer_lock, directory=False)
    if lease.held_file_identity() != held_identity:
        raise PermissionError("watch fresh active barrier lost writer lease custody")
    return held_identity


def _wait_for_peer_bootstrap(canonical: Path) -> bool:
    deadline = time.monotonic() + _CONCURRENT_BOOTSTRAP_WAIT_S
    while time.monotonic() < deadline:
        try:
            if read_transition_phase(canonical) == "active":
                return True
        except ValueError:
            pass
        time.sleep(_CONCURRENT_BOOTSTRAP_POLL_S)
    try:
        return read_transition_phase(canonical) == "active"
    except ValueError:
        return False


def bootstrap_fresh_isolated_root(
    root: Path,
    *,
    installation: WatchInstallation | None = None,
    guard: CutoverLock | None = None,
) -> bool:
    """Atomically bootstrap a brand-new root into active isolated v2 authority.

    Returns ``True`` if *root* is now a committed fresh active isolated root, or
    ``False`` if *root* already has any legacy/historical artifact (leaving it
    completely untouched for ordinary legacy handling or guarded recovery).
    """
    if installation is not None:
        if guard is None:
            raise PermissionError("watch fresh bootstrap requires an installation transaction")
        guard.require_owned()
    elif guard is not None:
        raise PermissionError("watch legacy fresh bootstrap has no installation transaction")

    root.mkdir(parents=True, exist_ok=True)
    canonical = root.resolve(strict=True)
    if installation is not None and installation.state_root.resolve(strict=True) != canonical:
        raise PermissionError("watch fresh bootstrap installation state root differs")
    paths = watch_state_paths(canonical)
    guarded = (
        paths.legacy_subscriptions,
        paths.historical_lock,
        paths.retained_lock,
        paths.staged_barrier,
        paths.preparation_pin,
        paths.journal,
        paths.isolated_subscriptions.parent,
    )
    if any(os.path.lexists(path) for path in guarded):
        return False
    if read_transition_phase(canonical) != "absent":
        return False

    try:
        paths.historical_lock.mkdir(mode=0o700)
    except FileExistsError:
        try:
            info = paths.historical_lock.lstat()
        except FileNotFoundError:
            return False
        if stat.S_ISDIR(info.st_mode) and not (
            getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
        ):
            return _wait_for_peer_bootstrap(canonical)
        return False

    try:
        if sys.platform == "win32":
            _windows_private(paths.historical_lock, protect=True)
        else:
            os.chmod(paths.historical_lock, 0o700)
            _sync_directory(paths.historical_lock)
            _sync_directory(canonical)

        lease = single_instance_lease.SingleInstance(paths.historical_lock, service="writer")
        lease.acquire()
    except BaseException:
        if (
            not os.path.lexists(paths.writer_lock)
            and not os.path.lexists(paths.journal)
            and not os.path.lexists(paths.isolated_subscriptions.parent)
        ):
            try:
                paths.historical_lock.rmdir()
            except OSError:
                pass
        raise

    try:
        if os.path.lexists(paths.legacy_subscriptions):
            raise PermissionError("watch legacy state appeared during fresh bootstrap")
        if sys.platform != "win32":
            os.chmod(paths.writer_lock, 0o600)
            _sync_directory(paths.historical_lock)
        barrier = _plain_identity(paths.historical_lock, directory=True)
        candidate_doc, _candidate_raw = _build_isolated_candidate(None, [])

        def before_replace() -> None:
            if os.path.lexists(paths.legacy_subscriptions) or os.path.lexists(paths.journal):
                raise PermissionError("watch fresh root changed during isolated state write")
            if _plain_identity(paths.historical_lock, directory=True) != barrier:
                raise PermissionError("watch fresh barrier changed during isolated state write")

        written = _write_isolated_candidate(
            canonical, paths, candidate_doc, before_replace=before_replace,
        )
        binding: Document = {"kind": "legacy", "stateRoot": str(canonical)}
        if installation is not None:
            binding.update(kind="installation", installation=installation.evidence())
        target: Document = {
            "schema": _SCHEMA,
            "version": 2,
            "phase": "active",
            "binding": binding,
            "controller": binding,
            "seal": {
                "backend": FRESH_BARRIER_BACKEND,
                "barrier": {"device": barrier[0], "inode": barrier[1]},
                "boot": None,
            },
            "import": {
                "sourceDigest": _EMPTY_DIGEST,
                "sourceBytes": 0,
                "candidateDigest": _sha256_hex(written),
                "engineGeneration": WATCH_ENGINE_GENERATION,
            },
        }
        if len(json.dumps(target, allow_nan=False).encode("utf-8")) > _MAX_METADATA_BYTES:
            raise ValueError("watch fresh active journal exceeds its bounded size")
        write_private(
            paths.journal, target, replace=False, create_parent=False,
            before_publish=before_replace,
        )
        confirm_private(paths.journal)
        validate_fresh_barrier(canonical, target)
        return True
    finally:
        lease.release()
