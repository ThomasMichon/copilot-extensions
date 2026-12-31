"""Offline records in the canonical encrypted cache, separate from local credentials."""

from __future__ import annotations

from collections.abc import Callable
from typing import Protocol

from .cache import PersistentCache, cache_enabled
from .cache_dpapi import CacheProtectionError

COLLECTION = "central_read_v1"


class Backup(Protocol):
    def load(self, scope: str) -> dict[str, object] | None: ...

    def replace(self, scope: str, record: dict[str, object]) -> None: ...


class ProtectedBackup:
    def __init__(self, selected_cache: Callable[[], PersistentCache]) -> None:
        self._selected_cache = selected_cache

    def load(self, scope: str) -> dict[str, object] | None:
        if not cache_enabled():
            raise CacheProtectionError("Central read backup is disabled")
        cache = self._selected_cache()
        with cache._store_lock():
            record = self._records(cache._read_selected_store(readonly=True, strict=True)).get(
                scope
            )
        return record if isinstance(record, dict) else None

    def replace(self, scope: str, record: dict[str, object]) -> None:
        if not cache_enabled():
            raise CacheProtectionError("Central read backup is disabled")
        cache = self._selected_cache()
        with cache._store_lock():
            store = cache._read_selected_store(readonly=True, strict=True)
            self._records(store)[scope] = record
            if not cache._write_store_unlocked(store):
                raise CacheProtectionError("Central read backup was not written")

    @staticmethod
    def _records(store: dict[str, object]) -> dict[str, object]:
        records = store.setdefault(COLLECTION, {})
        if not isinstance(records, dict):
            raise CacheProtectionError("Invalid central read backup collection")
        return records
