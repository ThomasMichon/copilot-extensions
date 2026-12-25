"""Guarded final-source import to isolated per-version state; never activate effects."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from single_instance_lease import SingleInstance
from update_driver.boot import (
    ExecutionDomainBootEvidence,
    ExecutionDomainEvidenceError,
    parse_execution_domain_boot_evidence,
)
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
from .watch_registry import WatchRegistry
from .watch_sealing import _record_identity
from .watch_storage import (
    _MAX_METADATA_BYTES,
    _REPARSE_POINT,
    _SUBSCRIPTIONS_SCHEMA,
    WATCH_ENGINE_GENERATION,
    WatchStatePaths,
    _regular_bytes,
    _reject_constant,
    _round_trip_float,
    _subscription_entries,
    _unique_object,
    watch_state_paths,
)
from .watch_transition import _FIELDS, _confirm_pin, _pin_identity, _validate_record
from .watch_transition_recovery import _validate_scope

Document = dict[str, Any]
_WINDOWS_BACKEND = "windows-move-no-replace"
_IMPORT_FIELDS = {"sourceDigest", "sourceBytes", "candidateDigest", "engineGeneration"}


def _require_windows_import() -> None:
    if sys.platform != "win32":
        raise NotImplementedError(
            "watch final import requires a qualified POSIX execution-domain boot crossing",
        )


def qualify_boot_crossing(
    sealed: object, current: object,
) -> tuple[ExecutionDomainBootEvidence, ExecutionDomainBootEvidence]:
    """Require the same qualified execution domain and a different valid kernel boot."""
    before = parse_execution_domain_boot_evidence(sealed)
    after = parse_execution_domain_boot_evidence(current)
    if before.platform != after.platform or before.source != after.source:
        raise ExecutionDomainEvidenceError(
            "execution-domain boot evidence changed platform or provider",
        )
    if before.domain != after.domain:
        raise ExecutionDomainEvidenceError(
            "execution-domain identity differs; copied or moved state root cannot import",
        )
    if before.boot == after.boot:
        raise ExecutionDomainEvidenceError(
            "kernel boot identity is unchanged; a subsequent same-domain boot is required",
        )
    return before, after


def _sha256_hex(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _valid_hex_digest(value: object) -> bool:
    return (
        isinstance(value, str) and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _validate_import_metadata(value: object) -> Document:
    if not isinstance(value, dict) or set(value) != _IMPORT_FIELDS:
        raise PermissionError("watch active transition import provenance is invalid")
    if (
        not _valid_hex_digest(value["sourceDigest"])
        or not _valid_hex_digest(value["candidateDigest"])
        or type(value["sourceBytes"]) is not int or value["sourceBytes"] < 0
        or type(value["engineGeneration"]) is not int or value["engineGeneration"] <= 0
    ):
        raise PermissionError("watch active transition import provenance is malformed")
    if value["engineGeneration"] > WATCH_ENGINE_GENERATION:
        raise PermissionError("watch active transition requires a newer engine generation")
    return cast(Document, value)


def _is_staging_tmp(paths: WatchStatePaths, entry: Path) -> bool:
    if (
        not entry.name.startswith(f".{paths.isolated_subscriptions.name}.")
        or not entry.name.endswith(".tmp")
    ):
        return False
    info = entry.lstat()
    return stat.S_ISREG(info.st_mode) and not (
        getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    )


def _inspect_isolated_dir(
    paths: WatchStatePaths, *, require_present: bool,
    allow_staging_tmp: bool = False, allow_unprotected_empty: bool = False,
) -> bytes | None:
    directory = paths.isolated_subscriptions.parent
    try:
        info = directory.lstat()
    except FileNotFoundError:
        if require_present:
            raise PermissionError("watch active isolated state directory is missing") from None
        return None
    if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT:
        raise PermissionError("watch isolated state directory must be a plain directory")
    entries = list(directory.iterdir())
    if sys.platform == "win32":
        try:
            _windows_private(directory, protect=False)
        except PermissionError:
            if not (allow_unprotected_empty and not require_present and not entries):
                raise
    elif info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        if not (
            allow_unprotected_empty and not require_present and not entries
            and info.st_uid == os.getuid()
        ):
            raise PermissionError("watch isolated state directory must be owner-private")
    for entry in entries:
        if entry == paths.isolated_subscriptions:
            continue
        if allow_staging_tmp and _is_staging_tmp(paths, entry):
            continue
        raise PermissionError("watch isolated state directory has unexpected entries")
    raw = _regular_bytes(paths.isolated_subscriptions, max_bytes=None)
    if require_present and raw is None:
        raise PermissionError("watch active isolated subscriptions file is missing")
    return raw


def _cleanup_abandoned_staging(paths: WatchStatePaths) -> None:
    directory = paths.isolated_subscriptions.parent
    if not os.path.lexists(directory):
        return
    removed = False
    for entry in list(directory.iterdir()):
        if entry == paths.isolated_subscriptions:
            continue
        if not _is_staging_tmp(paths, entry):
            raise PermissionError("watch isolated state directory has unexpected entries")
        entry.unlink()
        removed = True
    if removed and sys.platform != "win32":
        _sync_directory(directory)


def _validate_isolated_subscriptions(raw: bytes) -> Document:
    try:
        data = json.loads(
            raw.decode("utf-8"),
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
        WatchRegistry().restore_state(selected, strict=True)
    except ValueError as error:
        raise PermissionError(str(error)) from None
    return cast(Document, data)


def _read_final_legacy(
    paths: WatchStatePaths,
) -> tuple[bytes | None, Document | None, list[dict[str, Any]]]:
    raw = _regular_bytes(paths.legacy_subscriptions, max_bytes=None)
    if raw is None:
        return None, None, []
    try:
        parsed = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
            parse_float=_round_trip_float,
        )
        entries = list(_subscription_entries(parsed))
        WatchRegistry().restore_state(entries, strict=True)
    except (ValueError, UnicodeError) as error:
        raise PermissionError(f"watch final legacy source is invalid: {error}") from None
    envelope = cast(Document, parsed) if isinstance(parsed, dict) else None
    return raw, envelope, entries


def _build_isolated_candidate(
    envelope: Document | None, entries: list[dict[str, Any]],
) -> tuple[Document, bytes]:
    document: Document = (
        envelope
        if envelope is not None
        else {
            "schema": _SUBSCRIPTIONS_SCHEMA,
            "version": 2,
            "activeStateVersion": 1,
            "engineGeneration": WATCH_ENGINE_GENERATION,
            "stateByVersion": {
                "1": {"subscriptions": entries},
            },
        }
    )
    raw = json.dumps(document, allow_nan=False).encode("utf-8")
    _validate_isolated_subscriptions(raw)
    return document, raw


def _validate_windows_barrier(root: Path, document: Document) -> None:
    from .watch_windows_sealing import _identity

    paths = watch_state_paths(root)
    seal = document.get("seal")
    if (
        not isinstance(seal, dict) or set(seal) != {"backend", "barrier", "boot"}
        or seal["backend"] != _WINDOWS_BACKEND or seal["boot"] is not None
    ):
        raise PermissionError("watch import requires qualified Windows sealing evidence")
    original = _record_identity(document["lease"])
    barrier = _record_identity(seal["barrier"])
    if original == barrier or _pin_identity(root) != original:
        raise PermissionError("watch import lost its original inode pin")
    if os.path.lexists(paths.staged_barrier):
        raise PermissionError("watch import has an unfinished staged barrier")
    if (
        _identity(paths.retained_lock) != original
        or _identity(paths.historical_lock, directory=True, installed=True) != barrier
    ):
        raise PermissionError("watch import barrier topology differs from its record")


def _read_import_state(
    root: Path, installation: WatchInstallation | None, guard: CutoverLock | None, *,
    allow_staging_tmp: bool = False, allow_unprotected_empty: bool = False,
) -> tuple[Document, bytes]:
    _require_windows_import()
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise PermissionError("watch import requires its canonical state root")
    paths = watch_state_paths(root)
    require_private(paths.journal)
    raw = _regular_bytes(paths.journal)
    if raw is None:
        raise PermissionError("watch import journal disappeared")
    document = json.loads(raw, object_pairs_hook=_unique_object, parse_constant=_reject_constant)
    if not isinstance(document, dict) or type(document.get("version")) is not int:
        raise PermissionError("watch import journal is invalid")
    phase = document.get("phase")
    if phase not in ("sealed-legacy", "active"):
        raise PermissionError("watch import requires a sealed-legacy or active journal")
    if document["version"] == 1:
        if phase != "sealed-legacy" or set(document) != _FIELDS | {"seal"}:
            raise PermissionError("watch v1 import journal is invalid")
        origin = document
    elif document["version"] == 2 and isinstance(document.get("origin"), dict):
        expected_keys = _FIELDS | {"origin", "controller", "seal"} | (
            {"import"} if phase == "active" else set()
        )
        if set(document) != expected_keys:
            raise PermissionError("watch v2 import journal fields are invalid")
        origin = document["origin"]
        if any(
            json.dumps(document[field], sort_keys=True)
            != json.dumps(origin.get(field), sort_keys=True)
            for field in ("schema", "binding", "lease")
        ) or (
            "seal" in origin
            and json.dumps(document["seal"], sort_keys=True)
            != json.dumps(origin["seal"], sort_keys=True)
        ):
            raise PermissionError("watch import changed immutable origin evidence")
        _validate_scope(root, document["controller"], installation, guard)
    else:
        raise PermissionError("watch import journal version is unsupported")

    _validate_scope(root, origin.get("binding"), installation, guard)
    origin_phase = origin.get("phase")
    if origin_phase not in ("prepared", "sealed-legacy"):
        raise PermissionError("watch import origin phase is invalid")
    if origin_phase == "sealed-legacy" and "seal" not in origin:
        raise PermissionError("watch import sealed origin is missing its seal evidence")
    _validate_record(
        {key: value for key, value in origin.items() if key != "seal"},
        origin["binding"],
        phase=origin_phase,
    )
    _validate_windows_barrier(root, document)

    if phase == "active":
        provenance = _validate_import_metadata(document["import"])
        isolated_raw = _inspect_isolated_dir(paths, require_present=True)
        if isolated_raw is None:
            raise PermissionError("watch active isolated subscriptions file is missing")
        _validate_isolated_subscriptions(isolated_raw)
        if _sha256_hex(isolated_raw) != provenance["candidateDigest"]:
            raise PermissionError("watch active isolated subscriptions digest differs")
    else:
        _inspect_isolated_dir(
            paths, require_present=False,
            allow_staging_tmp=allow_staging_tmp,
            allow_unprotected_empty=allow_unprotected_empty,
        )

    require_private(paths.journal)
    if _regular_bytes(paths.journal) != raw:
        raise PermissionError("watch import journal changed during admission")
    return cast(Document, document), raw


def _protect_isolated_dir(root: Path, paths: WatchStatePaths) -> None:
    directory = paths.isolated_subscriptions.parent
    created = False
    if not os.path.lexists(directory):
        directory.mkdir(mode=0o700)
        created = True
    if sys.platform == "win32":
        needs_protect = created
        if not needs_protect:
            try:
                _windows_private(directory, protect=False)
            except PermissionError:
                if list(directory.iterdir()):
                    raise
                needs_protect = True
        _windows_private(directory, protect=needs_protect)
    else:
        info = directory.lstat()
        if (
            not created and stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
            and stat.S_IMODE(info.st_mode) != 0o700 and not list(directory.iterdir())
        ):
            directory.chmod(0o700)
            _sync_directory(directory)
        elif created:
            _sync_directory(directory)
            _sync_directory(root)
    _inspect_isolated_dir(
        paths, require_present=False, allow_staging_tmp=False, allow_unprotected_empty=False,
    )


def _write_isolated_candidate(
    root: Path, paths: WatchStatePaths, candidate: Document, *,
    before_replace: Callable[[], None],
) -> bytes:
    _protect_isolated_dir(root, paths)
    write_private(
        paths.isolated_subscriptions, candidate,
        before_publish=before_replace, create_parent=False,
    )
    confirm_private(paths.isolated_subscriptions)
    written = _inspect_isolated_dir(paths, require_present=True, allow_staging_tmp=False)
    if written is None:
        raise PermissionError("watch written isolated subscriptions file disappeared")
    _validate_isolated_subscriptions(written)
    return written


def import_sealed(
    root: Path, lease: SingleInstance, *,
    installation: WatchInstallation | None, guard: CutoverLock | None,
    validate: Callable[[], None], check_deadline: Callable[[], None],
) -> Document:
    """Import final legacy bytes into watch-state/subscriptions.json and commit active."""
    from .watch_windows_sealing import _acquire_barrier_lease, _identity

    validate()
    prior, original_bytes = _read_import_state(
        root, installation, guard, allow_staging_tmp=True, allow_unprotected_empty=True,
    )
    paths = watch_state_paths(root)
    identity = _record_identity(prior["lease"])
    controller: Document = {"kind": "legacy", "stateRoot": str(root)}
    if installation is not None:
        controller.update(kind="installation", installation=installation.evidence())
    origin = prior if prior["version"] == 1 else prior["origin"]

    if prior["phase"] == "sealed-legacy":
        legacy_raw, legacy_envelope, entries = _read_final_legacy(paths)
        candidate_doc, candidate_raw = _build_isolated_candidate(legacy_envelope, entries)
        candidate_digest = _sha256_hex(candidate_raw)
        import_meta: Document = {
            "sourceDigest": _sha256_hex(b"" if legacy_raw is None else legacy_raw),
            "sourceBytes": 0 if legacy_raw is None else len(legacy_raw),
            "candidateDigest": candidate_digest,
            "engineGeneration": WATCH_ENGINE_GENERATION,
        }
        target: Document = {
            "schema": origin["schema"],
            "version": 2,
            "phase": "active",
            "binding": origin["binding"],
            "lease": origin["lease"],
            "seal": prior["seal"],
            "origin": origin,
            "controller": controller,
            "import": import_meta,
        }
    else:
        legacy_raw = None
        candidate_doc = None
        candidate_digest = prior["import"]["candidateDigest"]
        target = {**prior, "controller": controller}

    published_bytes = json.dumps(target, allow_nan=False).encode("utf-8")
    if len(published_bytes) > _MAX_METADATA_BYTES:
        raise ValueError("watch active transition journal exceeds its bounded size")

    validate()
    allow_incomplete = prior["phase"] == "sealed-legacy"
    if _read_import_state(
        root, installation, guard,
        allow_staging_tmp=allow_incomplete, allow_unprotected_empty=allow_incomplete,
    )[1] != original_bytes:
        raise PermissionError("watch import journal changed before barrier acquisition")
    check_deadline()
    _acquire_barrier_lease(root, prior, lease)

    def custody() -> None:
        if lease.lock_path != paths.writer_lock or lease.held_file_identity() != _identity(
            paths.writer_lock,
        ):
            raise PermissionError("watch import native barrier custody changed")

    def check_journal(
        expected: bytes, *,
        allow_staging_tmp: bool = False, allow_unprotected_empty: bool = False,
    ) -> None:
        validate()
        custody()
        _, current_bytes = _read_import_state(
            root, installation, guard,
            allow_staging_tmp=allow_staging_tmp,
            allow_unprotected_empty=allow_unprotected_empty,
        )
        if current_bytes != expected:
            raise PermissionError("watch import journal changed before boundary")
        custody()
        check_deadline()

    check_journal(
        original_bytes,
        allow_staging_tmp=allow_incomplete,
        allow_unprotected_empty=allow_incomplete,
    )
    _confirm_pin(root, identity)

    if prior["phase"] == "active":
        if target == prior:
            confirm_private(paths.journal)
            check_journal(original_bytes)
        else:
            write_private(
                paths.journal, target, create_parent=False,
                before_publish=lambda: check_journal(original_bytes),
            )
            check_journal(published_bytes)
        return target

    if candidate_doc is None:
        raise PermissionError("watch sealed import candidate is unavailable")

    _cleanup_abandoned_staging(paths)
    check_journal(original_bytes, allow_staging_tmp=False, allow_unprotected_empty=True)

    def before_candidate_replace() -> None:
        current_legacy, _, _ = _read_final_legacy(paths)
        if current_legacy != legacy_raw:
            raise PermissionError("watch final legacy source changed during import")
        check_journal(original_bytes, allow_staging_tmp=True)

    written = _write_isolated_candidate(
        root, paths, candidate_doc, before_replace=before_candidate_replace,
    )
    if _sha256_hex(written) != candidate_digest:
        raise PermissionError("watch written isolated candidate digest differs")

    def before_active_commit() -> None:
        current_legacy, _, _ = _read_final_legacy(paths)
        if current_legacy != legacy_raw:
            raise PermissionError("watch final legacy source changed during import")
        isolated_raw = _inspect_isolated_dir(paths, require_present=True)
        if isolated_raw is None:
            raise PermissionError("watch isolated candidate disappeared before active commit")
        _validate_isolated_subscriptions(isolated_raw)
        if _sha256_hex(isolated_raw) != candidate_digest:
            raise PermissionError("watch isolated candidate changed before active commit")
        check_journal(original_bytes, allow_staging_tmp=False)

    write_private(
        paths.journal, target, create_parent=False, before_publish=before_active_commit,
    )
    check_journal(published_bytes)
    return target
