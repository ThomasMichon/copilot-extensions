"""Receiver-owned, nonactivating protected-cache observation."""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import cache_machine, cache_recovery, kek, service_cache_epochs
from .cache import IS_WINDOWS, PersistentCache, cache_enabled
from .cache_dpapi import MAGIC, CacheDecryptionUnavailable, CacheProtectionError
from .cache_observation_contract import CONTRACT, MAX_TARGETS, VERSION, empty_snapshot
from .cache_observation_records import classify
from .service_cache_store import ServiceCacheStore
from .ssh_key_files import _ordinary

if TYPE_CHECKING:
    from .service import VaultService


def _witness(paths: list[tuple[Path, int | None]]) -> list[object]:
    result: list[object] = []
    for path, limit in paths:
        try:
            if limit is None:
                stat = _ordinary(path, directory=True)
                result.append((stat.st_dev, stat.st_ino))
            elif limit == -1:
                stat = _ordinary(path, directory=False)
                result.append(tuple(getattr(stat, field) for field in (
                    "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns",
                )))
            else:
                result.append(cache_recovery._bytes(path, limit))
        except FileNotFoundError:
            result.append(None)
    return result


def _paths(persistent: PersistentCache) -> list[tuple[Path, int | None]]:
    root, base = persistent._root_dir, persistent._base_dir
    parent = root / cache_recovery.DIRECTORY
    paths = [
        (root, None), (parent, None), (parent / "active.json", 65536), (base, None),
        (persistent._cache_file, cache_recovery.MAX_CACHE_BYTES),
        (persistent._key_file, 65536), (root / service_cache_epochs.FILENAME, service_cache_epochs.MAX_BYTES),
        (root / "service-cache-state.lock", -1), (persistent._lock_file, -1),
        (base / cache_machine.DIRECTORY, None),
        (base / cache_machine.DIRECTORY / cache_machine.FILENAME, cache_machine.MAX_BYTES),
    ]
    if persistent._recovery is not None:
        paths.extend([
            (base.parent, None), (base.parent / "recovery.json", 65536),
            (base.parent / "coordinated.json", 65536),
        ])
    return paths


def _inspect_locked(
    persistent: PersistentCache, selected: ServiceCacheStore,
    targets: list[tuple[str, str]], blocked: set[str], max_age: int | None,
    result: dict[str, Any],
) -> None:
    primary = persistent._cache_file
    key = persistent._key_file
    primary_bytes = cache_recovery._bytes(primary, cache_recovery.MAX_CACHE_BYTES)[0] if primary.exists() else None
    key_bytes = cache_recovery._bytes(key, 65536)[0] if key.exists() else None
    result["primary"]["protection"] = (
        "unknown" if primary_bytes is None else "user-dpapi" if primary_bytes.startswith(MAGIC) else "fernet"
    )
    envelope = (
        "not-required" if key_bytes is None and primary_bytes is not None and primary_bytes.startswith(MAGIC)
        else "unknown" if key_bytes is None else "dpapi" if key_bytes.startswith(kek.WRAP_MAGIC + b"D")
        else "raw-wrapper" if key_bytes.startswith(kek.WRAP_MAGIC + b"R")
        else "unknown" if kek.is_wrapped(key_bytes) else "bare"
    )
    result["key"] = {
        "state": "missing" if key_bytes is None else "present", "envelope": envelope,
        "rewrap_on_write": envelope == "bare" if key_bytes is not None else None,
    }
    store = None
    # Read the primary separately: a usable replica must not hide primary failure.
    try:
        if not IS_WINDOWS and (
            primary_bytes is not None and primary_bytes.startswith(MAGIC)
            or envelope == "dpapi"
        ):
            result["primary"]["state"] = "unsupported"
        else:
            store = persistent._read_selected_store(readonly=True, strict=True)
            result["primary"]["state"] = "missing" if primary_bytes is None else "readable"
    except CacheDecryptionUnavailable:
        result["primary"]["state"] = "unavailable"
    except CacheProtectionError:
        result["primary"]["state"] = "invalid"
    except (OSError, RuntimeError, ValueError, ImportError):
        result["primary"]["state"] = "unavailable"
    if cache_machine.enabled(persistent):
        try:
            cache_machine.read_store(persistent)
            result["replica"] = {"state": "readable", "matches_primary": True}
        except (OSError, RuntimeError, ValueError, ImportError):
            result["replica"] = {"state": "unavailable", "matches_primary": None}
    else:
        result["replica"] = {
            "state": "not-applicable" if (persistent._base_dir / cache_machine.DIRECTORY).exists() else "absent",
            "matches_primary": None,
        }
    epochs = None
    try:
        epochs = service_cache_epochs.read(persistent._root_dir)
        path = persistent._root_dir / service_cache_epochs.FILENAME
        result["revocations"].update(
            state="readable" if path.exists() else "missing",
            bytes=path.stat().st_size if path.exists() else 0, fence_count=len(epochs),
        )
    except CacheProtectionError:
        result["revocations"]["state"] = "invalid"
    except (OSError, RuntimeError, ValueError, ImportError):
        pass
    if store is not None and epochs is not None:
        try:
            result["targets"] = classify(selected, store, epochs, targets, blocked, max_age)
        except (CacheProtectionError, ValueError, TypeError):
            result["primary"]["state"] = "invalid"
    result["state"] = "missing" if primary_bytes is None else "inspected"
    result["complete"] = (
        result["primary"]["state"] == "readable" and epochs is not None
        and result["key"]["envelope"] != "unknown"
        and result["replica"]["state"] in {"absent", "readable"}
        and result["selection"]["coordination"] in {"not-required", "complete"}
    )


def observe(
    persistent: PersistentCache, kpdb: str, group: str | None,
    targets: list[tuple[str, str]], blocked: set[str], max_age: int | None,
) -> dict[str, Any]:
    """Read under existing locks and reject any changed selection or input."""
    result = empty_snapshot(len(targets))
    if not cache_enabled():
        result["state"] = "disabled"
        return result
    try:
        with persistent._selection_guard():
            persistent._refresh_selection()
            paths = _paths(persistent)
            before = _witness(paths)
            base, recovery = persistent._base_dir, persistent._recovery
            result["selection"] = {
                "identity": cache_recovery.source_key(persistent._root_dir),
                "recovery": "selected" if recovery is not None else "inactive",
                "coordination": "not-required",
            }
            if recovery is not None:
                try:
                    cache_recovery.require_coordinated(persistent._root_dir, recovery)
                    result["selection"]["coordination"] = "complete"
                except (OSError, RuntimeError, ValueError):
                    result["selection"]["coordination"] = "pending"
            with contextlib.ExitStack() as locks:
                # Never create a diagnostic lock. Missing coordination is incomplete.
                for path in (persistent._root_dir / "service-cache-state.lock", persistent._lock_file):
                    locks.enter_context(persistent._file_lock(path, readonly=True))
                cipher = persistent._fernet
                try:
                    selected = ServiceCacheStore(persistent, kpdb, group)
                    _inspect_locked(persistent, selected, targets, blocked, max_age, result)
                finally:
                    persistent._fernet = cipher
                after_selection = cache_recovery.selected_cache(persistent._root_dir)
                if (
                    after_selection != (base, recovery) or persistent._base_dir != base
                    or cache_recovery.source_key(persistent._root_dir) != result["selection"]["identity"]
                    or _witness(paths) != before
                ):
                    return empty_snapshot(len(targets), "changed")
            return result
    except TimeoutError:
        return empty_snapshot(len(targets), "busy")
    except FileNotFoundError:
        result["state"] = "missing"
        result["complete"] = False
        return result
    except (OSError, RuntimeError, ValueError, ImportError):
        return empty_snapshot(len(targets))


def handle(vault: VaultService, request: dict[str, Any], cache_factory: Any) -> dict[str, Any]:
    """Validate before protected reads; never enter ordinary credential dispatch."""
    receiver = vault._cache_observation_receiver
    if request.get("expected_receiver") != receiver:
        return {"ok": False, "code": "observation_receiver_changed"}
    targets = request.get("targets")
    max_age = request.get("max_age_seconds")
    if (
        not isinstance(targets, list) or len(targets) > MAX_TARGETS
        or any(
            not isinstance(pair, list) or len(pair) != 2 or any(
                not isinstance(value, str) or not value.strip() or len(value) > 4096
                or any(ord(char) < 32 for char in value) for value in pair
            ) or not pair[0].strip().lstrip("/") for pair in targets
        )
        or "kpdb" in request and (
            not isinstance(request["kpdb"], str) or not request["kpdb"].strip()
        )
        or request.get("group") is not None and not isinstance(request["group"], str)
        or max_age is not None and (type(max_age) is not int or not 0 <= max_age < 2**64)
    ):
        return {"ok": False, "code": "invalid_observation_request"}
    if not vault._credential_lock.acquire(timeout=2.0):
        snapshot = empty_snapshot(len(targets), "busy")
    else:
        try:
            kpdb = request.get("kpdb") or vault._default_kpdb
            if not isinstance(kpdb, str) or not kpdb:
                snapshot = empty_snapshot(len(targets))
            else:
                snapshot = observe(
                    cache_factory(), kpdb, request.get("group"),
                    [(pair[0], pair[1]) for pair in targets],
                    vault._blocked_service_cache, max_age,
                )
        except (OSError, RuntimeError, ValueError, ImportError):
            snapshot = empty_snapshot(len(targets))
        finally:
            vault._credential_lock.release()
    return {
        "ok": True, "contract": CONTRACT, "version": VERSION, "owner": "selected-service",
        "receiver": receiver, "snapshot": snapshot,
    }
