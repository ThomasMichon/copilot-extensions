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
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from single_instance_lease import AlreadyRunningError, SingleInstance
from zdd.cutover_lock import CutoverLock
from zdd.routing_persistence import PublicationCommitUncertain, open_reader

from .watch_daemon import Fetch, NativeFetch, read_watch_state, rendezvous_fields, write_lock_data
from .watch_installation import WatchInstallation
from .watch_notification import LEGACY_CALLBACK_CWD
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
    _SUBSCRIPTIONS_SCHEMA,
    WATCH_ENGINE_GENERATION,
    WATCH_MAP_ENGINE_GENERATION,
    StateCommitUncertain,
    StateWriteRefused,
    VersionedSubscriptions,
    WatchStatePaths,
    _regular_bytes,
    _reject_constant,
    _round_trip_float,
    _subscription_entries,
    _unique_object,
    read_transition_phase,
    state_dir,
    watch_state_paths,
)
from .watch_transition import _FIELDS, _confirm_pin, _validate_binding, _validate_record
from .watch_transition_fresh import (
    acquire_fresh_barrier_lease,
    is_fresh_barrier_document,
    validate_fresh_barrier,
)
from .watch_transition_import import (
    _cleanup_abandoned_staging,
    _is_staging_tmp,
    _validate_import_metadata,
    _validate_windows_barrier,
)
from .watch_transition_recovery import _controller_environment, _validate_scope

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


_PREFLIGHT_SNAPSHOT_ATTEMPTS = 5
_PREFLIGHT_SNAPSHOT_RETRY_DELAY_S = 0.01


def _is_concurrent_replacement_error(error: BaseException) -> bool:
    return isinstance(error, PermissionError) and (
        "changed before its regular-file read" in str(error)
        or "changed during its bounded read" in str(error)
    )


def _windows_delete_sharing_bytes(path: Path) -> bytes | None:
    """Read one regular-file snapshot with delete sharing so Windows publication never blocks."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
    ):
        raise PermissionError("watch journal metadata must be a regular non-link file")
    try:
        with open_reader(path) as handle:
            opened = os.fstat(handle.fileno())
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
                raise PermissionError(
                    "watch journal metadata changed before its regular-file read",
                )
            content = handle.buffer.read()
            finished = os.fstat(handle.fileno())
    except FileNotFoundError:
        raise PermissionError(
            "watch journal metadata changed before its regular-file read",
        ) from None
    try:
        current = path.lstat()
    except FileNotFoundError:
        raise PermissionError(
            "watch journal metadata changed during its bounded read",
        ) from None
    identities = [
        (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns)
        for item in (info, opened, finished, current)
    ]
    metadata_stable = all(
        (before.st_mode, before.st_ctime_ns) == (after.st_mode, after.st_ctime_ns)
        for before, after in ((info, current), (opened, finished))
    )
    if (
        any(item != identities[0] for item in identities[1:])
        or not metadata_stable
        or not stat.S_ISREG(current.st_mode)
        or getattr(current, "st_file_attributes", 0) & _REPARSE_POINT
    ):
        raise PermissionError("watch journal metadata changed during its bounded read")
    return content


def _read_preflight_isolated_bytes(path: Path) -> bytes | None:
    if os.name == "nt":
        return _windows_delete_sharing_bytes(path)
    return _regular_bytes(path, max_bytes=None)


def _inspect_active_isolated_dir(
    paths: WatchStatePaths, *, allow_staging_tmp: bool = False,
    retry_concurrent_replace: bool = False,
) -> bytes:
    attempts = _PREFLIGHT_SNAPSHOT_ATTEMPTS if retry_concurrent_replace else 1
    for attempt in range(attempts):
        directory = paths.isolated_subscriptions.parent
        try:
            info = directory.lstat()
        except FileNotFoundError:
            raise PermissionError("watch active isolated state directory is missing") from None
        if (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & _REPARSE_POINT
        ):
            raise PermissionError("watch isolated state directory must be a plain directory")
        if sys.platform == "win32":
            _windows_private(directory, protect=False)
        elif info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError("watch isolated state directory must be owner-private")
        retry_needed = False
        for entry in directory.iterdir():
            if entry == paths.isolated_subscriptions:
                continue
            if allow_staging_tmp:
                try:
                    if _is_staging_tmp(paths, entry):
                        continue
                except FileNotFoundError:
                    if retry_concurrent_replace and attempt + 1 < attempts:
                        retry_needed = True
                        break
                    raise PermissionError(
                        "watch isolated state directory changed during inspection",
                    ) from None
            raise PermissionError("watch isolated state directory has unexpected entries")
        if retry_needed:
            time.sleep(_PREFLIGHT_SNAPSHOT_RETRY_DELAY_S)
            continue
        if not os.path.lexists(paths.isolated_subscriptions):
            raise PermissionError("watch active isolated subscriptions file is missing")
        try:
            require_private(paths.isolated_subscriptions)
            raw = (
                _read_preflight_isolated_bytes(paths.isolated_subscriptions)
                if retry_concurrent_replace
                else _regular_bytes(paths.isolated_subscriptions, max_bytes=None)
            )
        except PermissionError as exc:
            if (
                retry_concurrent_replace
                and _is_concurrent_replacement_error(exc)
                and attempt + 1 < attempts
            ):
                time.sleep(_PREFLIGHT_SNAPSHOT_RETRY_DELAY_S)
                continue
            raise
        if raw is None:
            raise PermissionError("watch active isolated subscriptions file is missing")
        return raw
    raise PermissionError("watch isolated subscriptions did not stabilize during preflight")


def _entry_uses_callback_cwd(entry: dict[str, Any]) -> bool:
    return entry.get("notification_protocol") == LEGACY_CALLBACK_CWD or (
        isinstance(entry.get("notify"), dict) and "cwd" in entry["notify"]
    )


def _parse_isolated_envelope(
    isolated_raw: bytes, *, min_engine_generation: int,
) -> tuple[Document, VersionedSubscriptions]:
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
        if data.get("schema") != _SUBSCRIPTIONS_SCHEMA:
            raise ValueError("unsupported persisted watch subscriptions schema")
        if type(data.get("version")) is not int or data["version"] != 2:
            raise ValueError("unsupported persisted watch subscriptions contract version")
        if not {"activeStateVersion", "engineGeneration", "stateByVersion"} <= data.keys():
            raise ValueError("unsupported persisted watch subscriptions contract version")
        generation = data["engineGeneration"]
        if type(generation) is not int or generation <= 0:
            raise ValueError("invalid persisted watch subscriptions engine generation")
        if generation < min_engine_generation:
            raise ValueError("watch isolated subscriptions lowered engine generation")
        versions = data["stateByVersion"]
        if not isinstance(versions, dict) or any(
            not key.isascii() or not key.isdecimal() or key.startswith("0")
            for key in versions
        ):
            raise ValueError("invalid persisted watch subscriptions version partitions")
        active = data["activeStateVersion"]
        if type(active) is not int or active not in (1, 2):
            raise ValueError("unsupported persisted watch subscriptions active state version")
        if active == 1:
            if generation > WATCH_ENGINE_GENERATION:
                raise ValueError("persisted watch subscriptions require a newer engine generation")
            selected_list = _subscription_entries(data)
            versioned = VersionedSubscriptions(selected_list, engine_generation=generation)
        else:
            if generation < WATCH_MAP_ENGINE_GENERATION:
                raise ValueError("watch isolated v2 map requires updated engine generation")
            if generation > WATCH_MAP_ENGINE_GENERATION:
                raise ValueError("persisted watch subscriptions require a newer engine generation")
            partition = versions.get("2")
            if not isinstance(partition, dict) or not isinstance(
                partition.get("subscriptions"), dict,
            ):
                raise ValueError("invalid persisted watch subscriptions selected partition")
            sub_map = partition["subscriptions"]
            keys: list[str] = []
            values: list[dict[str, Any]] = []
            for key, value in sub_map.items():
                if not isinstance(key, str) or not key.strip() or "\0" in key:
                    raise ValueError("invalid persisted watch subscription storage key")
                if not isinstance(value, dict):
                    raise ValueError("invalid persisted watch subscription entry")
                keys.append(key)
                values.append(value)
            versioned = VersionedSubscriptions(
                values,
                storage_ids=tuple(keys),
                allow_callback_cwd=True,
                engine_generation=generation,
            )
        WatchRegistry().restore_state(versioned, strict=True)
    except ValueError as error:
        raise PermissionError(str(error)) from None
    return cast(Document, data), versioned


def _validate_active_scope(
    root: Path,
    binding: object,
    installation: WatchInstallation | None,
    guard: CutoverLock | None,
    verify_authority: Callable[[], None] | None,
    *,
    allow_preflight_scope: bool,
) -> None:
    if installation is None or guard is not None:
        _validate_scope(root, binding, installation, guard)
        return
    if not isinstance(binding, dict):
        raise PermissionError("watch active transition binding is invalid")
    _validate_binding(root, binding)
    if binding["kind"] != "installation":
        raise PermissionError("watch active transition requires its governed installation")
    if verify_authority is not None:
        installation.require_transition_origin_authorized(
            binding["installation"],
            verify_authority=verify_authority,
            environment=_controller_environment(),
        )
        return
    if not allow_preflight_scope:
        raise PermissionError("watch active transition requires its installation transaction")
    installation.validate_transition_origin_preflight(
        binding["installation"], environment=_controller_environment(),
    )


def _validate_active_root(
    root: Path, *,
    installation: WatchInstallation | None = None,
    guard: CutoverLock | None = None,
    verify_authority: Callable[[], None] | None = None,
    check_scope: bool = True,
    allow_preflight_scope: bool = False,
    expected_journal: bytes | None = None,
    allow_staging_tmp: bool = False,
    retry_concurrent_replace: bool = False,
) -> tuple[Document, bytes, bytes]:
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
    if is_fresh_barrier_document(document):
        validate_fresh_barrier(root, document)
        if check_scope:
            _validate_active_scope(
                root, document["controller"], installation, guard, verify_authority,
                allow_preflight_scope=allow_preflight_scope,
            )
            _validate_active_scope(
                root, document["binding"], installation, guard, verify_authority,
                allow_preflight_scope=allow_preflight_scope,
            )
    else:
        _require_windows_active()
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
            _validate_active_scope(
                root, document["controller"], installation, guard, verify_authority,
                allow_preflight_scope=allow_preflight_scope,
            )
            _validate_active_scope(
                root, origin.get("binding"), installation, guard, verify_authority,
                allow_preflight_scope=allow_preflight_scope,
            )
        _validate_record(
            {key: value for key, value in origin.items() if key != "seal"},
            origin["binding"],
            phase=origin_phase,
        )
        _validate_windows_barrier(root, document)
        _validate_import_metadata(document["import"])
    isolated_raw = _inspect_active_isolated_dir(
        paths, allow_staging_tmp=allow_staging_tmp,
        retry_concurrent_replace=retry_concurrent_replace,
    )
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
    verify_authority: Callable[[], None] | None = None,
) -> tuple[ActiveAuthority, list[dict[str, Any]]]:
    """Validate an active root, acquire writer.lock, reconcile staging, and read state."""
    from .watch_windows_sealing import _acquire_barrier_lease, _identity

    validate()
    prior, original_bytes, pre_isolated_raw = _validate_active_root(
        root, installation=installation, guard=guard, verify_authority=verify_authority,
        check_scope=True, allow_staging_tmp=True, retry_concurrent_replace=True,
    )
    _parse_isolated_envelope(
        pre_isolated_raw, min_engine_generation=prior["import"]["engineGeneration"],
    )
    validate()
    check_deadline()
    paths = watch_state_paths(root)
    if is_fresh_barrier_document(prior):
        lease_identity = acquire_fresh_barrier_lease(root, prior, lease)
        _require_writer_custody(root, lease, lease_identity)
        validate()
    else:
        _acquire_barrier_lease(root, prior, lease)
        lease_identity = _identity(paths.writer_lock)
        _require_writer_custody(root, lease, lease_identity)
        validate()
        _confirm_pin(root, _record_identity(prior["lease"]))
    confirm_private(paths.journal)
    _cleanup_abandoned_staging(paths)
    post_doc, post_bytes, isolated_raw = _validate_active_root(
        root, installation=installation, guard=guard, verify_authority=verify_authority,
        check_scope=True, expected_journal=original_bytes, allow_staging_tmp=False,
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
        return entries


def write_active_subscriptions(
    root: Path, lease: SingleInstance, entries: list[dict[str, Any]],
    authority: ActiveAuthority, *,
    before_replace: Callable[[], None] | None = None,
    storage_id_for_entry: Callable[[dict[str, Any]], str | None] | None = None,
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
        needs_v2 = envelope["activeStateVersion"] == 2 or any(
            _entry_uses_callback_cwd(entry) for entry in entries
        )
        if not needs_v2:
            try:
                WatchRegistry().restore_state(entries, strict=True, allow_callback_cwd=False)
            except ValueError as exc:
                authority.invalidate()
                raise StateWriteRefused(str(exc)) from None
            # Mutate only the admitted partition; retain unknown versions and extensions.
            envelope["stateByVersion"]["1"]["subscriptions"] = entries
        else:
            if storage_id_for_entry is None:
                authority.invalidate()
                raise StateWriteRefused("watch v2 map persistence requires storage identities")
            entries_map: dict[str, dict[str, Any]] = {}
            for entry in entries:
                storage_id = storage_id_for_entry(entry)
                if (
                    not isinstance(storage_id, str)
                    or not storage_id.strip()
                    or "\0" in storage_id
                    or storage_id in entries_map
                ):
                    authority.invalidate()
                    raise StateWriteRefused(
                        "watch v2 map persistence requires unique storage identities",
                    )
                entries_map[storage_id] = entry
            try:
                candidate = VersionedSubscriptions(
                    entries, storage_ids=tuple(entries_map), allow_callback_cwd=True,
                )
                WatchRegistry().restore_state(candidate, strict=True)
            except ValueError as exc:
                authority.invalidate()
                raise StateWriteRefused(str(exc)) from None
            v2_partition = envelope["stateByVersion"].get("2")
            if v2_partition is None:
                envelope["stateByVersion"]["2"] = {"subscriptions": entries_map}
            elif isinstance(v2_partition, dict) and (
                "subscriptions" not in v2_partition
                or isinstance(v2_partition["subscriptions"], dict)
            ):
                v2_partition["subscriptions"] = entries_map
            else:
                authority.invalidate()
                raise StateWriteRefused(
                    "persisted watch subscriptions version 2 partition is incompatible",
                )
            envelope["activeStateVersion"] = 2
            envelope["engineGeneration"] = max(
                int(envelope["engineGeneration"]), WATCH_MAP_ENGINE_GENERATION,
            )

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


def preflight_watch_state(
    root: Path | None = None, *,
    installation: WatchInstallation | None = None,
    guard: CutoverLock | None = None,
) -> Literal["legacy", "active"]:
    """Validate ordinary startup state without falling back from an active root."""
    target = state_dir() if root is None else root
    phase = read_transition_phase(target)
    if phase == "absent":
        read_watch_state(target)
        return "legacy"
    if phase != "active":
        raise ValueError(f"watch state transition requires guarded recovery ({phase})")
    try:
        canonical = target.resolve(strict=True)
        document, _, isolated_raw = _validate_active_root(
            canonical,
            installation=installation,
            guard=guard,
            check_scope=True,
            allow_preflight_scope=installation is not None and guard is None,
            allow_staging_tmp=True,
            retry_concurrent_replace=True,
        )
        _parse_isolated_envelope(
            isolated_raw, min_engine_generation=document["import"]["engineGeneration"],
        )
    except (OSError, ValueError, NotImplementedError) as exc:
        raise ValueError(
            f"watch state transition requires guarded recovery (active): {exc}",
        ) from exc
    return "active"


def active_lease_probe(root: Path) -> tuple[SingleInstance, tuple[int, int]] | None:
    """Inspect the active isolated writer.lock without creating or replacing files."""
    paths = watch_state_paths(root.resolve(strict=True))
    _plain_identity(paths.historical_lock, directory=True)
    if not os.path.lexists(paths.writer_lock):
        return None
    identity = _plain_identity(paths.writer_lock, directory=False)
    return SingleInstance(paths.historical_lock, service="writer"), identity


def serve_active_isolated(
    root: Path, *,
    fetch: Fetch,
    native_fetch: NativeFetch | None,
    bound_fetch: Any = None,
    poll_interval: float,
    drain_timeout: float,
) -> int:
    """Run the standalone foreground owner against a committed active isolated root."""
    from work_coalescing_singleton import CoalescingServer

    from .watch_retirement import WatchRetirement
    from .watch_writer import WatchWriter

    canonical = root.resolve(strict=True)
    writer = WatchWriter(
        root=canonical, authorize=lambda _: None,
        fetch=fetch, native_fetch=native_fetch, bound_fetch=bound_fetch,
        poll_interval=poll_interval,
    )
    try:
        try:
            writer.adopt_active_state_transition(timeout=30.0)
        except AlreadyRunningError as exc:
            print(f"agent-pull-requests: watch daemon already running (pid {exc.holder_pid})")
            return 0
        with WatchRetirement(timeout=drain_timeout) as retirement:
            retirement.close_owner = lambda: writer.close(timeout=drain_timeout)
            writer.activate(timeout=30.0)
            server = CoalescingServer(writer.compute, on_idle=None)
            retirement.server = server
            server.start()
            write_lock_data(rendezvous_fields(server))
            print(
                f"agent-pull-requests: watch daemon listening ({server.rendezvous()['endpoint']})",
            )
            try:
                writer.daemon.wait_for_shutdown()
            except KeyboardInterrupt:
                pass
        return 0
    finally:
        if not writer._closed:
            writer.close(timeout=drain_timeout)
