"""Context-scoped records inside the existing protected store, not legacy slots."""

from __future__ import annotations

import hashlib
import json
import math
import os
from pathlib import Path
import time
from typing import Any

from . import config, service_cache_epochs
from .cache import PersistentCache, cache_enabled, cache_enabled_state
from .cache_dpapi import CacheProtectionError
from .cache_write import CacheWriteReport, CacheWriteStage
from .credential_fields import canonical_field
from .identity_context import identity_cache_digest

PREFIX = "agent-vault.service-cache.v1:"
COLLECTION = "service_entries"


class RevocationChanged(CacheProtectionError):
    """A read cannot publish through a later credential-cache revocation."""


def database_binding(kpdb: str) -> str:
    database = os.path.normcase(str(Path(kpdb).resolve())).encode()
    return PREFIX + hashlib.sha256(database).hexdigest() + ":"


def binding_for(kpdb: str, group: str, entry: str, field: str) -> str:
    installation = identity_cache_digest(
        kpdb, str(config.home_dir()), config.installation_id() or "",
    )
    subject = json.dumps(
        [installation, group, config.normalize_entry(entry, ""), canonical_field(field)],
        separators=(",", ":"),
    ).encode()
    return database_binding(kpdb) + hashlib.sha256(subject).hexdigest()


def _records(store: dict[str, Any]) -> dict[str, Any]:
    records = store.setdefault(COLLECTION, {})
    if not isinstance(records, dict):
        raise CacheProtectionError("Unsupported protected service cache schema")
    return records


def _has_persisted_cache(persistent: PersistentCache) -> bool:
    root_dir = getattr(persistent, "_root_dir", None)
    if isinstance(root_dir, Path) and callable(getattr(persistent, "_select_base", None)):
        from .cache_recovery import require_source, selected_cache

        with persistent._selection_guard():
            if persistent._store_pinned:
                if persistent._recovery is not None:
                    require_source(root_dir, persistent._recovery)
            else:
                base, recovery = selected_cache(root_dir)
                if persistent._recovery is not None and (
                    recovery is None or recovery["source"] != persistent._recovery["source"]
                ):
                    raise CacheProtectionError("selected Vault changed during cache recovery")
                persistent._recovery = recovery
                persistent._select_base(base)
    cache_file = getattr(persistent, "_cache_file", None)
    return isinstance(cache_file, Path) and cache_file.exists()


def _available(persistent: PersistentCache, *, allow_disabled: bool = False) -> None:
    ok = persistent._crypto_available() if allow_disabled else persistent.enabled
    if not ok:
        raise CacheProtectionError("Configured cache protection is unavailable")


def _counter(store: dict[str, Any]) -> int:
    value = store.get("service_generation", 0)
    if type(value) is not int or value < 0:
        raise CacheProtectionError("Invalid service-cache generation metadata")
    return value


def _entry(record: dict[str, Any]) -> str | None:
    value = record.get("entry")
    return config.normalize_entry(value, "") if isinstance(value, str) else None


def _field(record: dict[str, Any]) -> str | None:
    value = record.get("field")
    return canonical_field(value) if isinstance(value, str) else None


def _legacy_records(store: dict[str, Any], entry: str, field: str) -> list[tuple[str, str, dict[str, Any]]]:
    result: list[tuple[str, str, dict[str, Any]]] = []
    for path, fields in store["entries"].items():
        if config.normalize_entry(path, "") != entry:
            continue
        if not isinstance(fields, dict):
            PersistentCache._field_record(store, path, field, strict=True)
            continue
        for attribute in fields:
            if canonical_field(attribute) == field:
                record = PersistentCache._field_record(store, path, attribute, strict=True)
                result.append((path, attribute, record))
    return result


class ServiceCacheStore:
    def __init__(self, persistent: PersistentCache, kpdb: str, group: str | None) -> None:
        self.persistent, self.kpdb = persistent, kpdb
        self.group = group if group is not None else config.load_config().group or ""
        self.database = database_binding(kpdb)

    def _identity(
        self, entry: str, field: str, canonical: bool = False,
    ) -> tuple[str, str, str]:
        entry = config.normalize_entry(entry, "" if canonical else self.group)
        field = canonical_field(field)
        return binding_for(self.kpdb, self.group, entry, field), entry, field

    def _discard(self, records: dict[str, Any], entry: str, field: str | None = None) -> bool:
        changed = False
        for key, record in list(records.items()):
            if (
                isinstance(record, dict) and record.get("database") == self.database
                and _entry(record) == entry and (
                    field is None or _field(record) == field
                )
            ):
                del records[key]
                changed = True
        return changed

    def revocation_state(
        self, entry: str, field: str, *, canonical: bool = False,
    ) -> tuple[str, ...]:
        _binding, entry, field = self._identity(entry, field, canonical)
        with service_cache_epochs.guard(self.persistent):
            return tuple(service_cache_epochs.snapshot(
                service_cache_epochs.read(self.persistent._root_dir), self.database, entry, field,
            ))

    def record(
        self, entry: str, field: str = "password", *, max_age_seconds: int | None = None,
        canonical: bool = False, readonly: bool = False,
    ) -> dict[str, Any] | None:
        if not cache_enabled():
            return None
        _available(self.persistent)
        binding, entry, field = self._identity(entry, field, canonical)
        with service_cache_epochs.guard(self.persistent):
            store = self.persistent._read_store(readonly=True, strict=True)
            records = _records(store)
            epoch_state = service_cache_epochs.read(self.persistent._root_dir)
            _counter(store)
            legacy = _legacy_records(store, entry, field)
            if any("rotation" in record for _path, _attribute, record in legacy):
                if readonly:
                    raise CacheProtectionError("Protected service cache has a pending rotation")
                # A later rollback must not resurrect a revoked service value.
                if self._discard(records, entry, field):
                    service_cache_epochs.revoke(self.persistent._root_dir, self.database, entry, field)
                    if not self.persistent._write_store_unlocked(store):
                        raise CacheProtectionError("Protected service cache revocation failed")
                return None
            record = records.get(binding)
            if not isinstance(record, dict):
                return None
            stamp, generation = record.get("cached_at_epoch"), record.get("generation")
            if (
                record.get("binding") != binding or record.get("database") != self.database
                or record.get("entry") != entry or record.get("field") != field
                or not isinstance(record.get("value"), str)
                or type(generation) is not int or generation < 0
                or not isinstance(stamp, (int, float)) or isinstance(stamp, bool)
                or not math.isfinite(stamp)
                or not 0 <= stamp <= time.time()
                or record.get("epochs") != service_cache_epochs.snapshot(
                    epoch_state, self.database, entry, field,
                )
                or (max_age_seconds is not None and time.time() - stamp > max_age_seconds)
            ):
                return None
            return dict(record)

    def put(
        self, entry: str, field: str, value: str, generation: int, *, operation: int | None = None,
        canonical: bool = False,
        expected_revocation: tuple[str, ...] | None = None,
        report: CacheWriteReport | None = None,
    ) -> int | None:
        if report is not None:
            report.stage = CacheWriteStage.PREPARATION
        if not cache_enabled():
            return None
        try:
            _available(self.persistent)
            binding, entry, field = self._identity(entry, field, canonical)
            with service_cache_epochs.guard(self.persistent):
                epoch_state = service_cache_epochs.read(self.persistent._root_dir)
                if expected_revocation is not None and expected_revocation != tuple(
                    service_cache_epochs.snapshot(epoch_state, self.database, entry, field)
                ):
                    raise RevocationChanged("Credential-cache revocation changed during the read")
                store = self.persistent._read_store(readonly=True, strict=True)
                records = _records(store)
                counter = _counter(store)
                legacy = self.persistent._field_record(store, entry, field, strict=True)
                pending = legacy.get("rotation") if isinstance(legacy, dict) else None
                aliases = _legacy_records(store, entry, field)
                if operation is not None and (
                    not isinstance(pending, dict) or pending.get("operation") != operation
                    or pending.get("candidate") != value
                    or any(
                        "rotation" in record and (path != entry or attribute != field)
                        for path, attribute, record in aliases
                    )
                ):
                    return None
                if operation is None and any("rotation" in record for _p, _f, record in aliases):
                    if self._discard(records, entry, field):
                        service_cache_epochs.revoke(self.persistent._root_dir, self.database, entry, field)
                        self.persistent._write_store_unlocked(store)
                    return None
                prior = pending.get("previous") if isinstance(pending, dict) else legacy
                relevant = [
                    record for record in records.values()
                    if isinstance(record, dict) and record.get("database") == self.database
                    and _entry(record) == entry and _field(record) == field
                ]
                floors = [counter, *(
                    record["generation"] for record in [
                        *relevant, prior, *(record for _path, _attribute, record in aliases),
                    ]
                    if isinstance(record, dict) and type(record.get("generation")) is int
                    and record["generation"] >= 0
                )]
                generation = max(generation, max(floors) + 1)
                if any(record.get("value") != value for record in relevant):
                    service_cache_epochs.revoke(self.persistent._root_dir, self.database, entry, field)
                epochs = service_cache_epochs.snapshot(
                    service_cache_epochs.read(self.persistent._root_dir), self.database, entry, field,
                )
                if operation is not None:
                    _, fields = self.persistent._fields_for_write(store, entry)
                    fields[field] = {
                        "value": value, "generation": generation, "cached_at_epoch": time.time(),
                        "cached_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    }
                records[binding] = {
                    "binding": binding, "database": self.database, "entry": entry, "field": field,
                    "value": value, "generation": generation, "cached_at_epoch": time.time(),
                    "epochs": epochs,
                }
                store["service_generation"] = generation
                saved = (
                    self.persistent._write_store_unlocked(store)
                    if report is None
                    else self.persistent._write_store_unlocked(store, report=report)
                )
                return generation if saved else None
        except RevocationChanged:
            raise
        except (OSError, RuntimeError, ValueError, ImportError):
            return None

    def invalidate(
        self, entry: str, field: str | None = None, *, legacy: bool = False,
        canonical: bool = False,
    ) -> bool:
        state = cache_enabled_state()
        if state is None:
            return False
        try:
            if state is False and not _has_persisted_cache(self.persistent):
                return True
            entry = config.normalize_entry(entry, "" if canonical else self.group)
            field = canonical_field(field) if field is not None else None
            with service_cache_epochs.guard(self.persistent):
                service_cache_epochs.revoke(self.persistent._root_dir, self.database, entry, field)
                _available(self.persistent, allow_disabled=(state is False))
                store = self.persistent._read_store(readonly=True, strict=True)
                records = _records(store)
                changed = self._discard(records, entry, field)
                aliases = [
                    (path, fields) for path, fields in store["entries"].items()
                    if config.normalize_entry(path, "") == entry and isinstance(fields, dict)
                ]
                pending = any(
                    isinstance(record, dict) and "rotation" in record
                    for _path, fields in aliases for record in fields.values()
                )
                alternate_pending = any(
                    isinstance(record, dict) and "rotation" in record
                    and (path != entry or attribute != canonical_field(attribute))
                    for path, fields in aliases for attribute, record in fields.items()
                )
                if legacy and not pending:
                    for path, fields in aliases:
                        if field is None:
                            del store["entries"][path]
                        else:
                            for attribute in list(fields):
                                if canonical_field(attribute) == field:
                                    del fields[attribute]
                        changed = True
                saved = not changed or self.persistent._write_store_unlocked(store)
                return saved and not alternate_pending and not (legacy and pending)
        except (OSError, RuntimeError, ValueError, ImportError):
            return False


def revoke_records(persistent: PersistentCache, prefix: str) -> bool:
    state = cache_enabled_state()
    if state is None:
        return False
    try:
        if state is False and not _has_persisted_cache(persistent):
            return True
        with service_cache_epochs.guard(persistent):
            service_cache_epochs.revoke(persistent._root_dir, None if prefix == PREFIX else prefix)
            _available(persistent, allow_disabled=(state is False))
            store = persistent._read_store(readonly=True, strict=True)
            records = _records(store)
            for key in list(records):
                if key.startswith(prefix):
                    del records[key]
            return persistent._write_store_unlocked(store)
    except (OSError, RuntimeError, ValueError, ImportError):
        return False
