"""Exact-process observations and producer-owned locators in daemon registrations."""

from __future__ import annotations

import errno
import os
import re
import threading
from collections.abc import Callable
from pathlib import Path

from .daemon_instances import DaemonInstanceReceipt, inspect_instances

_CachedRecord = tuple[tuple[int, int, int], dict[str, str] | None]


class InspectionCache:
    """Caller-owned memo of unchanged records; it never authorizes record effects.

    Unselected records are remembered only by their file key, so a long-lived
    observer re-reads only new or replaced registrations.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, _CachedRecord]] = {}

    def get(self, root: str, name: str) -> _CachedRecord | None:
        with self._lock:
            return self._entries.get(root, {}).get(name)

    def remember(self, root: str, name: str, entry: _CachedRecord) -> None:
        with self._lock:
            self._entries.setdefault(root, {})[name] = entry

    def retain(self, root: str, present: set[str]) -> None:
        with self._lock:
            known = self._entries.get(root, {})
            for name in [name for name in known if name not in present]:
                del known[name]


def _inventory_keys(root: Path) -> list[tuple[str, tuple[int, int, int] | None]]:
    if not os.access(root, os.R_OK | os.X_OK):
        raise PermissionError(errno.EACCES, "daemon instance inventory unreadable", str(root))
    listed = []
    with os.scandir(root) as entries:
        for entry in entries:
            if not entry.name.endswith(".instance"):
                continue
            try:
                # Records are replaced atomically, so a changed record changes this key.
                value = entry.stat(follow_symlinks=False)
                key: tuple[int, int, int] | None = (value.st_mtime_ns, value.st_size, value.st_ino)
            except OSError:
                key = None
            listed.append((entry.name, key))
    return sorted(listed)


def _inspect(
    registry_root: Path | None, keep: Callable[[dict[str, str]], bool] | None,
    cache: InspectionCache | None,
) -> list[dict[str, str]]:
    from . import _daemon_instance_store as store

    root = Path(registry_root) if registry_root is not None else store.registry_root()
    if not store._inventory_exists(root):
        return []
    store._root(root)
    listed = _inventory_keys(root)
    cache_root = str(root)
    results = []
    for name, key in listed:
        if cache is not None and key is not None:
            hit = cache.get(cache_root, name)
            if hit is not None and hit[0] == key:
                if hit[1] is not None:
                    results.append(dict(hit[1]))
                continue
        path = root / name
        try:
            record = store._read(path)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, UnicodeError):
            results.append({"instance_id": path.stem, "state": "held", "reason": "invalid-record"})
            continue
        kept = keep is None or keep(record)
        if cache is not None and key is not None:
            cache.remember(cache_root, name, (key, dict(record) if kept else None))
        if kept:
            results.append(record)
    if cache is not None:
        cache.retain(cache_root, {name for name, _ in listed})
    return results


def publish_file_observation(
    receipt: DaemonInstanceReceipt, name: str, path: str | Path,
) -> None:
    """Attribute a file to this process without granting artifact cleanup."""
    from . import _daemon_instance_store as store
    from ._daemon_instance_records import ProcessIdentity

    if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name):
        raise ValueError("invalid daemon file observation name")
    target = Path(path).expanduser().resolve(strict=True)
    if not target.is_file():
        raise ValueError("daemon file observation is not a file")
    with store._locked(receipt, wait_seconds=1) as record_path:
        record = store._read(record_path)
        if not ProcessIdentity.current().matches(record) or record.get("state") != "running":
            raise ValueError("daemon file observation belongs to another process")
        key = f"observation_{name}_path"
        if key not in record and sum(
            item.startswith("observation_") and item.endswith("_path") for item in record
        ) >= 16:
            raise ValueError("daemon file observation limit exceeded")
        record[key] = str(target)
        store._write(record_path, record)


def observe_instances(
    registry_root: Path | None = None, *, service: str | None = None,
    keep: Callable[[dict[str, str]], bool] | None = None,
    cache: InspectionCache | None = None,
) -> list[dict[str, str]]:
    """Read registrations and observe birth identity without signaling or cleanup.

    ``keep`` selects valid records before identity observation; ``cache`` lets a
    long-lived caller skip re-reading registrations whose files are unchanged.
    """
    from ._daemon_instance_identity import identity_state

    observed = []
    records = (
        inspect_instances(registry_root) if keep is None and cache is None
        else _inspect(registry_root, keep, cache)
    )
    for record in records:
        if (
            service is not None and record.get("service") != service
            and record.get("reason") != "invalid-record"
        ):
            continue
        value = dict(record)
        try:
            pid = int(record.get("pid", ""))
            birth = record.get("birth", "")
            status = identity_state(pid, birth) if pid > 0 and birth else "unknown"
        except (ValueError, OSError):
            status = "unknown"
        value["process_identity_state"] = status
        observed.append(value)
    return observed
