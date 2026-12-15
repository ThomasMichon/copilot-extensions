"""Exact-process observations and producer-owned locators in daemon registrations."""

from __future__ import annotations

import os
import re
import threading
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from .daemon_instances import DaemonInstanceReceipt, inspect_instances

_Selection = Callable[[dict[str, str]], bool] | None
_CachedRecord = tuple[tuple[int, int, int], _Selection, dict[str, str] | None]


class InspectionCache:
    """Caller-owned memo of unchanged records; it never authorizes record effects.

    Unselected records are remembered only by their file key and selection
    callback. Reuse a callback only while its selection semantics stay fixed.
    """

    def __init__(self, *, max_entries: int = 65_536) -> None:
        if max_entries < 1:
            raise ValueError("max_entries must be positive")
        self._max_entries = max_entries
        self._lock = threading.Lock()
        self._kept: OrderedDict[tuple[str, str], _CachedRecord] = OrderedDict()
        self._rejected: OrderedDict[tuple[str, str], _CachedRecord] = OrderedDict()

    def get(self, root: str, name: str, keep: _Selection) -> _CachedRecord | None:
        with self._lock:
            key = (root, name)
            entry = self._kept.get(key)
            bucket = self._kept
            if entry is None:
                entry = self._rejected.get(key)
                bucket = self._rejected
            if entry is None or entry[1] is not keep:
                return None
            bucket.move_to_end(key)
            return entry

    def remember(self, root: str, name: str, entry: _CachedRecord) -> None:
        with self._lock:
            key = (root, name)
            if entry[2] is not None:
                self._rejected.pop(key, None)
                self._kept[key] = entry
                self._kept.move_to_end(key)
            else:
                self._kept.pop(key, None)
                self._rejected[key] = entry
                self._rejected.move_to_end(key)
            while len(self._kept) + len(self._rejected) > self._max_entries:
                if self._rejected:
                    self._rejected.popitem(last=False)
                else:
                    self._kept.popitem(last=False)

    def has_entries(self, root: str) -> bool:
        with self._lock:
            return any(key[0] == root for key in self._kept) or any(
                key[0] == root for key in self._rejected
            )

    def retain(self, root: str, present: set[str]) -> None:
        with self._lock:
            for bucket in (self._kept, self._rejected):
                for key in [key for key in bucket if key[0] == root and key[1] not in present]:
                    del bucket[key]


def _inventory_keys(root: Path) -> list[tuple[str, tuple[int, int, int] | None]]:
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
        if cache is not None:
            cache.retain(str(root), set())
        return []
    store._root(root)
    listed = _inventory_keys(root)
    cache_root = str(root)
    hits = [
        cache.get(cache_root, name, keep) if cache is not None and key is not None else None
        for name, key in listed
    ]
    results = []
    for (name, key), hit in zip(listed, hits):
        if hit is not None and hit[0] == key:
            if hit[2] is not None:
                results.append(dict(hit[2]))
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
            cache.remember(cache_root, name, (key, keep, dict(record) if kept else None))
        if kept:
            results.append(record)
    if cache is not None and cache.has_entries(cache_root):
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

    ``keep`` selects valid records before identity observation; invalid records
    remain visible. ``cache`` skips unchanged files when the same callback is
    reused. Use a new callback if its selection semantics change.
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
