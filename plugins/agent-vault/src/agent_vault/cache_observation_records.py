"""Pure qualification of explicitly selected protected records; never reconcile."""

from __future__ import annotations

import math
import time
from typing import Any

from . import service_cache_epochs
from .cache_dpapi import CacheProtectionError
from .service_cache_store import COLLECTION, ServiceCacheStore, _counter, _legacy_records


def classify(
    selected: ServiceCacheStore, store: dict[str, Any], epochs: dict[str, str],
    targets: list[tuple[str, str]], blocked: set[str], max_age: int | None,
) -> list[dict[str, Any]]:
    """Inspect binding, rotation and revocation without calling record/get/guard."""
    records = store.get(COLLECTION, {})
    if not isinstance(records, dict):
        raise CacheProtectionError("Invalid service cache collection")
    _counter(store)
    now = time.time()
    result = []
    for index, (entry, field) in enumerate(targets):
        binding, entry, field = selected._identity(entry, field)
        legacy = _legacy_records(store, entry, field)
        fences = service_cache_epochs.snapshot(epochs, selected.database, entry, field)
        record = records.get(binding)
        item: dict[str, Any] = {
            "index": index, "state": "missing" if record is None else "invalid",
            "pending_rotation": any("rotation" in value for _p, _f, value in legacy),
            "binding_matches": None, "revocation_matches": None, "fresh": None,
            "blocked": any(binding.startswith(prefix) for prefix in blocked),
            "generation": None, "relevant_fences": [bool(value) for value in fences],
        }
        if isinstance(record, dict):
            stamp, generation = record.get("cached_at_epoch"), record.get("generation")
            item["binding_matches"] = (
                record.get("binding") == binding and record.get("database") == selected.database
                and record.get("entry") == entry and record.get("field") == field
            )
            item["revocation_matches"] = record.get("epochs") == fences
            item["fresh"] = (
                isinstance(stamp, (int, float)) and not isinstance(stamp, bool)
                and 0 <= stamp <= now and math.isfinite(stamp)
                and (max_age is None or now - stamp <= max_age)
            )
            if type(generation) is int and 0 <= generation < 2**64:
                item["generation"] = generation
            if (
                isinstance(record.get("value"), str) and item["generation"] is not None
                and item["binding_matches"] and item["revocation_matches"] and item["fresh"]
                and not item["pending_rotation"] and not item["blocked"]
            ):
                item["state"] = "valid"
        result.append(item)
    return result
