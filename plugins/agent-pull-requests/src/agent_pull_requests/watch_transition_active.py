"""Active isolated-authority adoption and atomic read/write persistence.

Adopts a validated ``phase == "active"`` transition root under the existing
inner ``writer.lock`` lease and routes subscription reads/writes exclusively to
``watch-state/subscriptions.json`` while preserving unknown ``stateByVersion``
partitions, extensions, and engine generation boundaries. Never falls back to
or re-imports legacy ``watch-subscriptions.json``.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from single_instance_lease import SingleInstance
from zdd.cutover_lock import CutoverLock
from zdd.routing_persistence import PublicationCommitUncertain

from .watch_installation import WatchInstallation
from .watch_private import (
    _windows_private as _windows_private,
)
from .watch_private import (
    confirm_private as confirm_private,
)
from .watch_private import (
    require_private as require_private,
)
from .watch_private import (
    write_private as write_private,
)
from .watch_registry import WatchRegistry
from .watch_sealing import _record_identity
from .watch_storage import (
    _ATOMIC_REPLACE_LOCK,
    _REPARSE_POINT,
    StateCommitUncertain,
    StateWriteRefused,
    VersionedSubscriptions,
    WatchStatePaths,
    _regular_bytes,
    _reject_constant,
    _round_trip_float,
    _subscription_entries,
    _unique_object,
    watch_state_paths,
)
from .watch_transition import _FIELDS, _confirm_pin, _validate_record
from .watch_transition_import import (
    _cleanup_abandoned_staging,
    _is_staging_tmp,
    _validate_import_metadata,
    _validate_windows_barrier,
)
from .watch_transition_recovery import _validate_scope

Document = dict[str, Any]


@dataclass
class ActiveAuthority:
    journal: Document
    journal_bytes: bytes
    journal_identity: tuple[int, int]
    barrier_identity: tuple[int, int]
    isolated_dir_identity: tuple[int, int]
    lease_identity: tuple[int, int]
    min_engine_generation: int
    governed: bool
    valid: bool = True

    def invalidate(self) -> None:
        self.valid = False


def _require_windows_active() -> None:
    if sys.platform != "win32":
        raise NotImplementedError(
            "watch active isolated authority requires a qualified POSIX"
            " execution-domain boot crossing",
        )


def _plain_identity(path: Path, *, directory: bool) -> tuple[int, int]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        raise PermissionError(f"watch active path disappeared: {path.name}") from None
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
        raise PermissionError(f"watch active path must be plain: {path.name}")
    return info.st_dev, info.st_ino


def _inspect_active_isolated_dir(
    paths: WatchStatePaths, *, allow_staging_tmp: bool = False,
) -> bytes:
    directory = paths.isolated_subscriptions.parent
    try:
        info = directory.lstat()
    except FileNotFoundError:
        raise PermissionError("watch active isolated state directory is missing") from None
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
        raise PermissionError("watch isolated state directory must be a plain directory")
    if sys.platform == "win32":
        _windows_private(directory, protect=False)
    elif info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise PermissionError("watch isolated state directory must be owner-private")
    for entry in directory.iterdir():
        if entry == paths.isolated_subscriptions:
            continue
        if allow_staging_tmp and _is_staging_tmp(paths, entry):
            continue
        raise PermissionError("watch isolated state directory has unexpected entries")
    if not os.path.lexists(paths.isolated_subscriptions):
        raise PermissionError("watch active isolated subscriptions file is missing")
    require_private(paths.isolated_subscriptions)
    raw = _regular_bytes(paths.isolated_subscriptions, max_bytes=None)
    if raw is None:
        raise PermissionError("watch active isolated subscriptions file is missing")
    return raw


def _parse_isolated_envelope(
    isolated_raw: bytes, *, min_engine_generation: int,
) -> tuple[Document, list[dict[str, Any]]]:
    try:
        data = json.loads(
            isolated_raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=_round_trip_float,
        )
    except (ValueError, UnicodeError):
        raise PermissionError("watch isolated subscriptions JSON is invalid") from None
    if not isinstance(data, dict):
        raise PermissionError("watch isolated subscriptions must be a versioned envelope")
    try:
        selected = _subscription_entries(data)
        if data["engineGeneration"] < min_engine_generation:
            raise ValueError("watch isolated subscriptions lowered engine generation")
        WatchRegistry().restore_state(selected, strict=True)
    except ValueError as error:
        raise PermissionError(str(error)) from None
    return cast(Document, data), list(selected)


def _validate_active_root(
    root: Path, *,
    installation: WatchInstallation | None = None,
    guard: CutoverLock | None = None,
    check_scope: bool = True,
    expected_journal: bytes | None = None,
    allow_staging_tmp: bool = False,
) -> tuple[Document, bytes, bytes]:
    _require_windows_active()
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise PermissionError("watch active authority requires its canonical state root")
    paths = watch_state_paths(root)
    require_private(paths.journal)
    raw = _regular_bytes(paths.journal)
    if raw is None:
        raise PermissionError("watch active transition journal disappeared")
    if expected_journal is not None and raw != expected_journal:
        raise PermissionError("watch active transition journal changed after adoption")
    try:
        document = json.loads(
            raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant,
        )
    except (ValueError, UnicodeError):
        raise PermissionError("watch active transition journal is invalid") from None
    if (
        not isinstance(document, dict)
        or document.get("version") != 2
        or document.get("phase") != "active"
    ):
        raise PermissionError("watch active authority requires a committed v2 active journal")
    if set(document) != _FIELDS | {"origin", "controller", "seal", "import"}:
        raise PermissionError("watch active transition journal fields are invalid")
    origin = document.get("origin")
    if not isinstance(origin, dict):
        raise PermissionError("watch active transition origin is invalid")
    if any(
        json.dumps(document[field], sort_keys=True)
        != json.dumps(origin.get(field), sort_keys=True)
        for field in ("schema", "binding", "lease")
    ) or (
        "seal" in origin
        and json.dumps(document["seal"], sort_keys=True)
        != json.dumps(origin["seal"], sort_keys=True)
    ):
        raise PermissionError("watch active authority changed immutable origin evidence")
    origin_phase = origin.get("phase")
    if origin_phase not in ("prepared", "sealed-legacy"):
        raise PermissionError("watch active origin phase is invalid")
    if origin_phase == "sealed-legacy" and "seal" not in origin:
        raise PermissionError("watch active sealed origin is missing its seal evidence")
    if check_scope:
        _validate_scope(root, document["controller"], installation, guard)
        _validate_scope(root, origin.get("binding"), installation, guard)
    _validate_record(
        {key: value for key, value in origin.items() if key != "seal"},
        origin["binding"],
        phase=origin_phase,
    )
    _validate_windows_barrier(root, document)
    _validate_import_metadata(document["import"])
    isolated_raw = _inspect_active_isolated_dir(paths, allow_staging_tmp=allow_staging_tmp)
    require_private(paths.journal)
    if _regular_bytes(paths.journal) != raw:
        raise PermissionError("watch active transition journal changed during validation")
    return cast(Document, document), raw, isolated_raw


def _require_writer_custody(
    root: Path, lease: SingleInstance, expected_lease_identity: tuple[int, int],
) -> None:
    paths = watch_state_paths(root)
    if (
        not lease.held
        or lease.lock_path != paths.writer_lock
        or lease.held_file_identity() != expected_lease_identity
        or _plain_identity(paths.writer_lock, directory=False) != expected_lease_identity
    ):
        raise PermissionError("watch active isolated authority lost writer lease custody")


def _verify_adopted_custody(
    root: Path, lease: SingleInstance, authority: ActiveAuthority,
) -> None:
    """Verify adopted topology via O(1) fixed-path checks without directory scans."""
    if not authority.valid:
        raise PermissionError("watch active isolated authority was invalidated")
    _require_writer_custody(root, lease, authority.lease_identity)
    paths = watch_state_paths(root)
    if (
        _plain_identity(paths.historical_lock, directory=True) != authority.barrier_identity
        or _plain_identity(paths.isolated_subscriptions.parent, directory=True)
        != authority.isolated_dir_identity
        or _plain_identity(paths.journal, directory=False) != authority.journal_identity
        or os.path.lexists(paths.staged_barrier)
    ):
        raise PermissionError("watch active isolated topology changed after adoption")
    if _regular_bytes(paths.journal) != authority.journal_bytes:
        raise PermissionError("watch active transition journal changed after adoption")


def adopt_active(
    root: Path, lease: SingleInstance, *,
    installation: WatchInstallation | None, guard: CutoverLock | None,
    validate: Callable[[], None], check_deadline: Callable[[], None],
) -> tuple[ActiveAuthority, list[dict[str, Any]]]:
    """Validate an active root, acquire writer.lock, reconcile staging, and read state."""
    from .watch_windows_sealing import _acquire_barrier_lease, _identity

    validate()
    prior, original_bytes, pre_isolated_raw = _validate_active_root(
        root, installation=installation, guard=guard, check_scope=True, allow_staging_tmp=True,
    )
    _parse_isolated_envelope(
        pre_isolated_raw, min_engine_generation=prior["import"]["engineGeneration"],
    )
    validate()
    check_deadline()
    _acquire_barrier_lease(root, prior, lease)
    paths = watch_state_paths(root)
    lease_identity = _identity(paths.writer_lock)
    _require_writer_custody(root, lease, lease_identity)
    validate()
    _confirm_pin(root, _record_identity(prior["lease"]))
    confirm_private(paths.journal)
    _cleanup_abandoned_staging(paths)
    post_doc, post_bytes, isolated_raw = _validate_active_root(
        root, installation=installation, guard=guard, check_scope=True,
        expected_journal=original_bytes, allow_staging_tmp=False,
    )
    _, entries = _parse_isolated_envelope(
        isolated_raw, min_engine_generation=post_doc["import"]["engineGeneration"],
    )
    _require_writer_custody(root, lease, lease_identity)
    check_deadline()
    return (
        ActiveAuthority(
            journal=post_doc,
            journal_bytes=post_bytes,
            journal_identity=_plain_identity(paths.journal, directory=False),
            barrier_identity=_record_identity(post_doc["seal"]["barrier"]),
            isolated_dir_identity=_plain_identity(
                paths.isolated_subscriptions.parent, directory=True,
            ),
            lease_identity=lease_identity,
            min_engine_generation=post_doc["import"]["engineGeneration"],
            governed=installation is not None,
        ),
        entries,
    )


def read_active_subscriptions(
    root: Path, lease: SingleInstance, authority: ActiveAuthority,
) -> list[dict[str, Any]]:
    """Read isolated v2 subscriptions under held writer.lock; never fall back to legacy."""
    paths = watch_state_paths(root)
    with _ATOMIC_REPLACE_LOCK:
        try:
            _verify_adopted_custody(root, lease, authority)
            require_private(paths.isolated_subscriptions)
            isolated_raw = _regular_bytes(paths.isolated_subscriptions, max_bytes=None)
            if isolated_raw is None:
                raise PermissionError("watch active isolated subscriptions file is missing")
            _, entries = _parse_isolated_envelope(
                isolated_raw, min_engine_generation=authority.min_engine_generation,
            )
            _require_writer_custody(root, lease, authority.lease_identity)
        except Exception:
            authority.invalidate()
            raise
        return VersionedSubscriptions(entries)


def write_active_subscriptions(
    root: Path, lease: SingleInstance, entries: list[dict[str, Any]],
    authority: ActiveAuthority, *,
    before_replace: Callable[[], None] | None = None,
) -> None:
    """Atomically replace only the active partition using adopted topology evidence."""
    paths = watch_state_paths(root)

    def read_checked() -> tuple[bytes, Document]:
        try:
            _verify_adopted_custody(root, lease, authority)
            isolated_raw = _regular_bytes(paths.isolated_subscriptions, max_bytes=None)
            if isolated_raw is None:
                raise PermissionError("watch active isolated subscriptions file is missing")
            envelope, _ = _parse_isolated_envelope(
                isolated_raw, min_engine_generation=authority.min_engine_generation,
            )
        except (OSError, ValueError) as exc:
            authority.invalidate()
            raise StateWriteRefused(str(exc)) from None
        return isolated_raw, envelope

    with _ATOMIC_REPLACE_LOCK:
        original_raw, envelope = read_checked()
        try:
            WatchRegistry().restore_state(entries, strict=True)
        except ValueError as exc:
            authority.invalidate()
            raise StateWriteRefused(str(exc)) from None
        # Mutate only the admitted partition; retain unknown versions and extensions.
        envelope["stateByVersion"]["1"]["subscriptions"] = entries

        def check_before_publish() -> None:
            current_raw, _ = read_checked()
            if current_raw != original_raw:
                authority.invalidate()
                raise StateWriteRefused("watch isolated subscriptions changed before replacement")
            if before_replace is not None:
                before_replace()
            try:
                _require_writer_custody(root, lease, authority.lease_identity)
            except PermissionError as exc:
                authority.invalidate()
                raise StateWriteRefused(str(exc)) from None

        try:
            write_private(
                paths.isolated_subscriptions, envelope,
                before_publish=check_before_publish, create_parent=False,
            )
        except StateCommitUncertain:
            authority.invalidate()
            raise
        except PublicationCommitUncertain as exc:
            authority.invalidate()
            raise StateCommitUncertain(str(exc)) from exc
        except (OSError, ValueError) as exc:
            authority.invalidate()
            raise StateWriteRefused(str(exc)) from None
