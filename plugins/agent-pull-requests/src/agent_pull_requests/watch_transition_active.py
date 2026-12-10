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

from .watch_installation import WatchInstallation
from .watch_private import (
    _windows_private as _windows_private,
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
    _is_staging_tmp,
    _validate_import_metadata,
    _validate_windows_barrier,
)
from .watch_transition_recovery import _validate_scope

Document = dict[str, Any]


@dataclass(frozen=True)
class ActiveAuthority:
    journal: Document
    journal_bytes: bytes
    lease_identity: tuple[int, int]
    governed: bool


def _require_windows_active() -> None:
    if sys.platform != "win32":
        raise NotImplementedError(
            "watch active isolated authority requires a qualified POSIX"
            " execution-domain boot crossing",
        )


def _inspect_active_isolated_dir(
    paths: WatchStatePaths, *, max_staging_tmp: int = 0,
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
    staging_count = 0
    for entry in directory.iterdir():
        if entry == paths.isolated_subscriptions:
            continue
        if _is_staging_tmp(paths, entry) and staging_count < max_staging_tmp:
            staging_count += 1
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
    max_staging_tmp: int = 0,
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
    isolated_raw = _inspect_active_isolated_dir(paths, max_staging_tmp=max_staging_tmp)
    require_private(paths.journal)
    if _regular_bytes(paths.journal) != raw:
        raise PermissionError("watch active transition journal changed during validation")
    return cast(Document, document), raw, isolated_raw


def _require_writer_custody(
    root: Path, lease: SingleInstance, expected_lease_identity: tuple[int, int],
) -> None:
    from .watch_windows_sealing import _identity

    paths = watch_state_paths(root)
    if (
        not lease.held
        or lease.lock_path != paths.writer_lock
        or lease.held_file_identity() != expected_lease_identity
        or _identity(paths.writer_lock) != expected_lease_identity
    ):
        raise PermissionError("watch active isolated authority lost writer lease custody")


def adopt_active(
    root: Path, lease: SingleInstance, *,
    installation: WatchInstallation | None, guard: CutoverLock | None,
    validate: Callable[[], None], check_deadline: Callable[[], None],
) -> tuple[ActiveAuthority, list[dict[str, Any]]]:
    """Validate an active root, acquire writer.lock, and read final isolated state."""
    from .watch_windows_sealing import _acquire_barrier_lease, _identity

    validate()
    prior, original_bytes, pre_isolated_raw = _validate_active_root(
        root, installation=installation, guard=guard, check_scope=True, max_staging_tmp=0,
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
    post_doc, post_bytes, isolated_raw = _validate_active_root(
        root, installation=installation, guard=guard, check_scope=True,
        expected_journal=original_bytes, max_staging_tmp=0,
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
            lease_identity=lease_identity,
            governed=installation is not None,
        ),
        entries,
    )


def read_active_subscriptions(
    root: Path, lease: SingleInstance, *,
    expected_journal: bytes,
    expected_lease_identity: tuple[int, int],
) -> list[dict[str, Any]]:
    """Read isolated v2 subscriptions under held writer.lock; never fall back to legacy."""
    with _ATOMIC_REPLACE_LOCK:
        _require_writer_custody(root, lease, expected_lease_identity)
        document, _, isolated_raw = _validate_active_root(
            root, check_scope=False, expected_journal=expected_journal, max_staging_tmp=0,
        )
        _, entries = _parse_isolated_envelope(
            isolated_raw, min_engine_generation=document["import"]["engineGeneration"],
        )
        _require_writer_custody(root, lease, expected_lease_identity)
        return VersionedSubscriptions(entries)


def write_active_subscriptions(
    root: Path, lease: SingleInstance, entries: list[dict[str, Any]], *,
    expected_journal: bytes,
    expected_lease_identity: tuple[int, int],
    before_replace: Callable[[], None] | None = None,
) -> None:
    """Atomically replace only the active partition of isolated v2 state."""
    paths = watch_state_paths(root)

    def read_checked(*, max_staging_tmp: int = 0) -> tuple[bytes, Document]:
        try:
            _require_writer_custody(root, lease, expected_lease_identity)
            document, _, isolated_raw = _validate_active_root(
                root, check_scope=False, expected_journal=expected_journal,
                max_staging_tmp=max_staging_tmp,
            )
            envelope, _ = _parse_isolated_envelope(
                isolated_raw, min_engine_generation=document["import"]["engineGeneration"],
            )
        except (PermissionError, ValueError) as exc:
            raise StateWriteRefused(str(exc)) from None
        return isolated_raw, envelope

    with _ATOMIC_REPLACE_LOCK:
        original_raw, envelope = read_checked(max_staging_tmp=0)
        try:
            WatchRegistry().restore_state(entries, strict=True)
        except ValueError as exc:
            raise StateWriteRefused(str(exc)) from None
        # Mutate only the admitted partition; retain unknown versions and extensions.
        envelope["stateByVersion"]["1"]["subscriptions"] = entries

        def check_before_publish() -> None:
            current_raw, _ = read_checked(max_staging_tmp=1)
            if current_raw != original_raw:
                raise StateWriteRefused("watch isolated subscriptions changed before replacement")
            if before_replace is not None:
                before_replace()
            try:
                _require_writer_custody(root, lease, expected_lease_identity)
            except PermissionError as exc:
                raise StateWriteRefused(str(exc)) from None

        write_private(
            paths.isolated_subscriptions, envelope,
            before_publish=check_before_publish, create_parent=False,
        )
