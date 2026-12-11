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
from single_instance_lease import AlreadyRunningError
from zdd.cutover_lock import CutoverLock

from .watch_installation import WatchInstallation
from .watch_private import (
    _sync_directory,
    _windows_private,
    require_private,
)
from .watch_private import (
    confirm_private as confirm_private,
)
from .watch_private import (
    write_private as write_private,
)
from .watch_sealing import _record_identity
from .watch_storage import (
    _MAX_METADATA_BYTES,
    _REPARSE_POINT,
    WATCH_ENGINE_GENERATION,
    WatchStatePaths,
    _regular_bytes,
    _reject_constant,
    _subscription_entries,
    _unique_object,
    watch_state_paths,
)
from .watch_storage import (
    read_transition_phase as read_transition_phase,
)
from .watch_transition import _SCHEMA, _validate_binding
from .watch_transition_import import (
    _build_isolated_candidate,
    _cleanup_abandoned_staging,
    _inspect_isolated_dir,
    _sha256_hex,
    _validate_import_metadata,
    _validate_isolated_subscriptions,
)
from .watch_transition_import import (
    _write_isolated_candidate as _write_isolated_candidate,
)
from .watch_transition_recovery import _controller_environment, _validate_scope

if TYPE_CHECKING:
    from single_instance_lease import SingleInstance

Document = dict[str, Any]
FRESH_BARRIER_BACKEND = "fresh-directory-barrier"
_BOOTSTRAP_SCHEMA = "agent-pull-requests.watch-fresh-bootstrap"
_BOOTSTRAP_MARKER_NAME = "fresh-bootstrap.json"
_EMPTY_DIGEST = hashlib.sha256(b"").hexdigest()
_FRESH_FIELDS = {"schema", "version", "phase", "binding", "controller", "seal", "import"}
_CONCURRENT_BOOTSTRAP_WAIT_S = 5.0
_UNATTRIBUTED_DIR_WAIT_S = 0.5
_CONCURRENT_BOOTSTRAP_POLL_S = 0.025


def is_fresh_barrier_document(document: Mapping[str, Any]) -> bool:
    """Return True iff *document* declares the fresh-root directory barrier backend."""
    seal = document.get("seal")
    return isinstance(seal, dict) and seal.get("backend") == FRESH_BARRIER_BACKEND


def _bootstrap_marker_path(paths: WatchStatePaths) -> Path:
    return paths.historical_lock / _BOOTSTRAP_MARKER_NAME


def _is_marker_staging_tmp(paths: WatchStatePaths, entry: Path) -> bool:
    if (
        not entry.name.startswith(f".{_BOOTSTRAP_MARKER_NAME}.")
        or not entry.name.endswith(".tmp")
    ):
        return False
    info = entry.lstat()
    return stat.S_ISREG(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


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


def _create_private_writer_lock(paths: WatchStatePaths) -> tuple[int, int]:
    """Ensure ``writer.lock`` exists with owner-private 0600 mode regardless of umask."""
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
        try:
            if sys.platform != "win32":
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        created = True
    if created and sys.platform != "win32":
        _sync_directory(paths.historical_lock)
    return _plain_identity(paths.writer_lock, directory=False)


def _cleanup_marker_staging(paths: WatchStatePaths) -> None:
    """Remove any validated ``.fresh-bootstrap.json.*.tmp`` hard-link staging files."""
    removed = False
    for entry in list(paths.historical_lock.iterdir()):
        if _is_marker_staging_tmp(paths, entry):
            entry.unlink()
            removed = True
    if removed and sys.platform != "win32":
        _sync_directory(paths.historical_lock)


def validate_fresh_barrier(
    root: Path, document: Document, *, allow_bootstrap_marker: bool = False,
) -> None:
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
    allowed = {paths.writer_lock}
    if allow_bootstrap_marker:
        allowed.add(_bootstrap_marker_path(paths))
    for entry in paths.historical_lock.iterdir():
        if entry in allowed or (allow_bootstrap_marker and _is_marker_staging_tmp(paths, entry)):
            _plain_identity(entry, directory=False)
            continue
        raise PermissionError("watch fresh active barrier has unexpected entries")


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
        identity = _create_private_writer_lock(paths)
        lease.lock_path = paths.writer_lock
        lease.acquire(expected_file_identity=identity)
    held_identity = _plain_identity(paths.writer_lock, directory=False)
    if lease.held_file_identity() != held_identity:
        raise PermissionError("watch fresh active barrier lost writer lease custody")
    return held_identity


def _validate_bootstrap_marker(
    canonical: Path,
    paths: WatchStatePaths,
    *,
    installation: WatchInstallation | None,
    guard: CutoverLock | None,
    allow_preflight_only: bool = False,
) -> tuple[Document, tuple[int, int]] | None:
    """Validate attributable in-progress/interrupted fresh-bootstrap marker."""
    marker = _bootstrap_marker_path(paths)
    if not os.path.lexists(marker):
        return None
    for forbidden in (
        paths.legacy_subscriptions,
        paths.retained_lock,
        paths.staged_barrier,
        paths.preparation_pin,
    ):
        if os.path.lexists(forbidden):
            raise PermissionError(
                f"watch fresh bootstrap has unexpected legacy artifact: {forbidden.name}",
            )
    barrier = _plain_identity(paths.historical_lock, directory=True)
    if sys.platform == "win32":
        _windows_private(paths.historical_lock, protect=False)
    for entry in paths.historical_lock.iterdir():
        if entry in (paths.writer_lock, marker) or _is_marker_staging_tmp(paths, entry):
            _plain_identity(entry, directory=False)
            continue
        raise PermissionError("watch fresh bootstrap barrier has unexpected entries")
    require_private(marker)
    raw = _regular_bytes(marker)
    if raw is None:
        return None
    try:
        document = json.loads(
            raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
        )
    except (ValueError, UnicodeError):
        raise PermissionError("watch fresh bootstrap marker is invalid") from None
    if (
        not isinstance(document, dict)
        or set(document) != {"schema", "version", "binding", "barrier"}
        or document.get("schema") != _BOOTSTRAP_SCHEMA
        or type(document.get("version")) is not int
        or document["version"] != 1
        or _record_identity(document.get("barrier")) != barrier
    ):
        raise PermissionError("watch fresh bootstrap marker metadata is invalid")
    binding = document["binding"]
    if not isinstance(binding, dict):
        raise PermissionError("watch fresh bootstrap binding is invalid")
    _validate_binding(canonical, binding)
    if installation is None or guard is not None:
        _validate_scope(canonical, binding, installation, guard)
    elif allow_preflight_only:
        if binding["kind"] != "installation":
            raise PermissionError("watch fresh bootstrap requires its governed installation")
        installation.validate_transition_origin_preflight(
            binding["installation"], environment=_controller_environment(),
        )
    else:
        raise PermissionError("watch fresh bootstrap requires its installation transaction")
    return document, barrier


def _has_marker_or_staging(paths: WatchStatePaths) -> bool:
    if os.path.lexists(_bootstrap_marker_path(paths)):
        return True
    try:
        return any(
            _is_marker_staging_tmp(paths, entry) for entry in paths.historical_lock.iterdir()
        )
    except OSError:
        return False


def has_pending_fresh_bootstrap(
    root: Path, *, installation: WatchInstallation | None = None,
) -> bool:
    """Return True if *root* has an attributable fresh bootstrap waiting to complete.

    Used by preflight callers so a concurrent start waits for or allows recovery
    of an attributable fresh bootstrap instead of failing immediately with
    missing-journal evidence, while unattributed stray directories still refuse.
    """
    if not root.exists():
        return False
    canonical = root.resolve(strict=True)
    paths = watch_state_paths(canonical)
    if not os.path.lexists(paths.historical_lock):
        return False
    marker = _bootstrap_marker_path(paths)
    if os.path.lexists(paths.journal):
        if not _has_marker_or_staging(paths):
            return False
        try:
            raw = _regular_bytes(paths.journal)
            if raw is None:
                return False
            document = json.loads(
                raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
            )
            if not isinstance(document, dict) or not is_fresh_barrier_document(document):
                return False
            validate_fresh_barrier(canonical, document, allow_bootstrap_marker=True)
            return True
        except (OSError, ValueError):
            return False
    try:
        info = paths.historical_lock.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    ):
        return False
    if not os.path.lexists(marker):
        # Briefly tolerate the microsecond window between peer mkdir and marker write.
        deadline = time.monotonic() + _UNATTRIBUTED_DIR_WAIT_S
        while time.monotonic() < deadline:
            if os.path.lexists(paths.journal):
                return False
            if os.path.lexists(marker):
                break
            time.sleep(_CONCURRENT_BOOTSTRAP_POLL_S)
    if os.path.lexists(paths.journal) or not os.path.lexists(marker):
        return False
    try:
        validated = _validate_bootstrap_marker(
            canonical, paths, installation=installation, guard=None,
            allow_preflight_only=installation is not None,
        )
    except (OSError, ValueError):
        return False
    return validated is not None


def _unlink_marker(paths: WatchStatePaths) -> None:
    marker = _bootstrap_marker_path(paths)
    try:
        marker.unlink()
    except FileNotFoundError:
        return
    if sys.platform != "win32":
        _sync_directory(paths.historical_lock)


def _cleanup_leftover_marker(
    canonical: Path, paths: WatchStatePaths,
) -> bool:
    """Clean up a leftover marker/staging file if a prior attempt crashed after journal."""
    if not _has_marker_or_staging(paths):
        return True
    raw = _regular_bytes(paths.journal)
    if raw is None:
        return False
    document = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if not isinstance(document, dict) or not is_fresh_barrier_document(document):
        return False
    validate_fresh_barrier(canonical, document, allow_bootstrap_marker=True)
    identity = _create_private_writer_lock(paths)
    lease = single_instance_lease.SingleInstance(paths.historical_lock, service="writer")
    try:
        lease.acquire(expected_file_identity=identity)
    except AlreadyRunningError:
        # Peer still holds writer.lock while finishing cleanup; wait briefly.
        deadline = time.monotonic() + _CONCURRENT_BOOTSTRAP_WAIT_S
        while time.monotonic() < deadline and _has_marker_or_staging(paths):
            time.sleep(_CONCURRENT_BOOTSTRAP_POLL_S)
        return not _has_marker_or_staging(paths)
    try:
        _unlink_marker(paths)
        _cleanup_marker_staging(paths)
        return True
    finally:
        lease.release()


def _finish_bootstrap_under_lease(
    canonical: Path,
    paths: WatchStatePaths,
    binding: Document,
    barrier: tuple[int, int],
) -> bool:
    """Complete isolated-state and active-journal publication while holding writer.lock."""
    if os.path.lexists(paths.journal):
        _unlink_marker(paths)
        _cleanup_marker_staging(paths)
        return True
    if os.path.lexists(paths.legacy_subscriptions):
        raise PermissionError("watch legacy state appeared during fresh bootstrap")
    if _plain_identity(paths.historical_lock, directory=True) != barrier:
        raise PermissionError("watch fresh barrier changed during bootstrap")

    _cleanup_marker_staging(paths)
    # Validate isolated directory topology (rejecting symlinks/junctions or wrong
    # ownership) BEFORE deleting any abandoned staging files inside it.
    _inspect_isolated_dir(
        paths, require_present=False, allow_staging_tmp=True, allow_unprotected_empty=True,
    )
    _cleanup_abandoned_staging(paths)
    existing_isolated = _inspect_isolated_dir(
        paths, require_present=False, allow_staging_tmp=False, allow_unprotected_empty=True,
    )
    if existing_isolated is not None:
        parsed = _validate_isolated_subscriptions(existing_isolated)
        if parsed.get("activeStateVersion") != 1 or _subscription_entries(parsed) != []:
            raise PermissionError(
                "watch interrupted fresh bootstrap refuses to overwrite non-empty isolated state",
            )
        written = existing_isolated
    else:
        candidate_doc, _candidate_raw = _build_isolated_candidate(None, [])

        def before_replace() -> None:
            if os.path.lexists(paths.legacy_subscriptions) or os.path.lexists(paths.journal):
                raise PermissionError("watch fresh root changed during isolated state write")
            if _plain_identity(paths.historical_lock, directory=True) != barrier:
                raise PermissionError("watch fresh barrier changed during isolated state write")

        written = _write_isolated_candidate(
            canonical, paths, candidate_doc, before_replace=before_replace,
        )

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

    def before_journal_publish() -> None:
        if os.path.lexists(paths.legacy_subscriptions) or os.path.lexists(paths.journal):
            raise PermissionError("watch fresh root changed before journal publication")
        if _plain_identity(paths.historical_lock, directory=True) != barrier:
            raise PermissionError("watch fresh barrier changed before journal publication")

    write_private(
        paths.journal, target, replace=False, create_parent=False,
        before_publish=before_journal_publish,
    )
    confirm_private(paths.journal)
    _unlink_marker(paths)
    _cleanup_marker_staging(paths)
    validate_fresh_barrier(canonical, target)
    return True


def _wait_or_recover_existing_barrier(
    canonical: Path,
    paths: WatchStatePaths,
    *,
    installation: WatchInstallation | None,
    guard: CutoverLock | None,
) -> bool:
    """Wait for a live peer bootstrap or recover an attributable interrupted one."""
    deadline = time.monotonic() + _CONCURRENT_BOOTSTRAP_WAIT_S
    unattributed_deadline = time.monotonic() + _UNATTRIBUTED_DIR_WAIT_S
    marker = _bootstrap_marker_path(paths)

    while True:
        if os.path.lexists(paths.journal):
            if _has_marker_or_staging(paths):
                _cleanup_leftover_marker(canonical, paths)
            return read_transition_phase(canonical) == "active"

        if os.path.lexists(marker):
            validated = _validate_bootstrap_marker(
                canonical, paths, installation=installation, guard=guard,
            )
            if validated is not None:
                marker_doc, barrier = validated
                identity = _create_private_writer_lock(paths)
                lease = single_instance_lease.SingleInstance(
                    paths.historical_lock, service="writer",
                )
                try:
                    lease.acquire(expected_file_identity=identity)
                except AlreadyRunningError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            "timed out waiting for concurrent fresh watch bootstrap",
                        ) from None
                    time.sleep(_CONCURRENT_BOOTSTRAP_POLL_S)
                    continue
                try:
                    return _finish_bootstrap_under_lease(
                        canonical, paths, marker_doc["binding"], barrier,
                    )
                finally:
                    lease.release()

        now = time.monotonic()
        if now >= unattributed_deadline:
            raise ValueError("watch state transition evidence has no journal")
        time.sleep(_CONCURRENT_BOOTSTRAP_POLL_S)


def bootstrap_fresh_isolated_root(
    root: Path,
    *,
    installation: WatchInstallation | None = None,
    guard: CutoverLock | None = None,
) -> bool:
    """Atomically bootstrap a brand-new root into active isolated v2 authority.

    Returns ``True`` if *root* is now a committed fresh active isolated root
    (including after waiting for a concurrent peer or recovering an attributable
    interrupted fresh bootstrap), or ``False`` if *root* already has legacy or
    non-fresh state (leaving it untouched for preflight/legacy/guarded recovery).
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

    # Already committed active root (clean up leftover bootstrap marker/staging if present).
    if os.path.lexists(paths.journal):
        if _has_marker_or_staging(paths):
            _cleanup_leftover_marker(canonical, paths)
        return False

    # Existing legacy or historical transition artifacts: never touch.
    if any(
        os.path.lexists(path)
        for path in (
            paths.legacy_subscriptions,
            paths.retained_lock,
            paths.staged_barrier,
            paths.preparation_pin,
        )
    ):
        return False

    # Existing barrier directory (concurrent peer or interrupted fresh bootstrap).
    if os.path.lexists(paths.historical_lock):
        try:
            info = paths.historical_lock.lstat()
        except FileNotFoundError:
            return False
        if stat.S_ISDIR(info.st_mode) and not (
            getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
        ):
            return _wait_or_recover_existing_barrier(
                canonical, paths, installation=installation, guard=guard,
            )
        return False

    if os.path.lexists(paths.isolated_subscriptions.parent):
        return False
    try:
        phase = read_transition_phase(canonical)
    except ValueError as phase_error:
        try:
            info = paths.historical_lock.lstat()
        except FileNotFoundError:
            raise phase_error from None
        if stat.S_ISDIR(info.st_mode) and not (
            getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
        ):
            return _wait_or_recover_existing_barrier(
                canonical, paths, installation=installation, guard=guard,
            )
        raise
    if phase == "active":
        return True
    if phase != "absent":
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
            return _wait_or_recover_existing_barrier(
                canonical, paths, installation=installation, guard=guard,
            )
        return False

    binding: Document = {"kind": "legacy", "stateRoot": str(canonical)}
    if installation is not None:
        binding.update(kind="installation", installation=installation.evidence())

    lease: SingleInstance | None = None
    marker_published = False
    try:
        if sys.platform == "win32":
            _windows_private(paths.historical_lock, protect=True)
        else:
            os.chmod(paths.historical_lock, 0o700)
            _sync_directory(paths.historical_lock)
            _sync_directory(canonical)
        barrier = _plain_identity(paths.historical_lock, directory=True)
        # Acquire writer.lock BEFORE making fresh-bootstrap.json visible so no
        # concurrent peer can claim recovery before the creator finishes.
        identity = _create_private_writer_lock(paths)
        candidate_lease = single_instance_lease.SingleInstance(
            paths.historical_lock, service="writer",
        )
        try:
            candidate_lease.acquire(expected_file_identity=identity)
        except AlreadyRunningError:
            return _wait_or_recover_existing_barrier(
                canonical, paths, installation=installation, guard=guard,
            )
        lease = candidate_lease
        marker_doc: Document = {
            "schema": _BOOTSTRAP_SCHEMA,
            "version": 1,
            "binding": binding,
            "barrier": {"device": barrier[0], "inode": barrier[1]},
        }
        write_private(
            _bootstrap_marker_path(paths), marker_doc, replace=False, create_parent=False,
        )
        confirm_private(_bootstrap_marker_path(paths))
        marker_published = True
        return _finish_bootstrap_under_lease(canonical, paths, binding, barrier)
    except BaseException:
        if (
            not marker_published
            and not os.path.lexists(paths.journal)
            and not os.path.lexists(paths.isolated_subscriptions.parent)
        ):
            if lease is not None:
                try:
                    _cleanup_marker_staging(paths)
                    _unlink_marker(paths)
                finally:
                    lease.release()
                    lease = None
            try:
                paths.writer_lock.unlink(missing_ok=True)
                paths.historical_lock.rmdir()
            except OSError:
                pass
        raise
    finally:
        if lease is not None:
            lease.release()
