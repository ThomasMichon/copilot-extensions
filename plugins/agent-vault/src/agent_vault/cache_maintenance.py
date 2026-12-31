"""Metadata-only maintenance of the selected service's protected records."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from . import config, service_cache
from .cache import cache_enabled
from .cache_protection import inspect
from .cache_write import CacheWriteReason, CacheWriteReport, CacheWriteStage
from .credential_fields import canonical_field
from .service_cache_store import ServiceCacheStore

if TYPE_CHECKING:
    from .cache import PersistentCache
    from .service import VaultService

CONTRACT = "agent-vault.cache-maintenance"
VERSION = 1
FAILURE_MESSAGES = {
    "invalid_request": "invalid protected-cache maintenance request",
    "cache_unavailable": "selected service protected cache is unavailable",
    "cache_primary_unreadable": "selected service cannot read the primary protected cache",
    "cache_replica_unavailable": "selected service cannot read the primary protected cache or its configured replica",
    "context_mismatch": "selected service has not verified its cache-capable serving context",
    "needs_unlock": "selected service requires an existing operator unlock",
    "entry_missing": "selected credential is unavailable",
    "cache_write_failed": "selected service could not verify its protected cache write",
}


def describe() -> dict[str, object]:
    return {
        "contract": CONTRACT,
        "version": VERSION,
        "operations": ["populate", "verify"],
        "owner": "selected-service",
        "returns_credentials": False,
        "write_diagnostics": "stage-v1",
    }


def _failure(
    code: str,
    stage: CacheWriteStage | None = None,
    reason: CacheWriteReason | None = None,
) -> dict[str, Any]:
    return {
        "ok": False,
        "code": code,
        "error": FAILURE_MESSAGES[code],
        **({"needs_unlock": True} if code == "needs_unlock" else {}),
        **({"write_stage": stage.value} if stage is not None else {}),
        **({"write_reason": reason.value} if reason is not None else {}),
    }


def protection_failure(health: dict[str, str]) -> str | None:
    if health.get("primary") == "unreadable":
        if health.get("replica") == "unavailable":
            return "cache_replica_unavailable"
        return "cache_primary_unreadable"
    if health.get("primary") == "policy-unavailable":
        return "cache_unavailable"
    return None


def _cache_failure(
    persistent: PersistentCache, fallback: str, stage: CacheWriteStage | None = None,
) -> dict[str, Any]:
    try:
        health = inspect(persistent, inspect_replica=True)
    except (OSError, RuntimeError, ValueError, ImportError):
        return _failure(fallback, stage)
    return _failure(protection_failure(health) or fallback, stage)


def validate_selector(request: dict[str, Any]) -> dict[str, Any] | None:
    if "kpdb" in request:
        selected = request["kpdb"]
        if not isinstance(selected, str) or not selected.strip():
            return _failure("invalid_request")
    return None


def handle(
    vault: VaultService,
    persistent: PersistentCache,
    kpdb: str | None,
    group: str | None,
    request: dict[str, Any],
) -> dict[str, Any]:
    operation = request.get("operation")
    entry, field = request.get("entry"), request.get("field", "password")
    max_age = request.get("max_age_seconds")
    if (
        operation not in ("populate", "verify")
        or not isinstance(kpdb, str) or not kpdb
        or group is not None and not isinstance(group, str)
        or not isinstance(entry, str) or not entry.strip()
        or not isinstance(field, str) or not field.strip()
        or max_age is not None and (type(max_age) is not int or max_age < 0)
    ):
        return _failure("invalid_request")
    if not config.normalize_entry(entry, ""):
        return _failure("invalid_request")
    field = canonical_field(field)
    if not cache_enabled() or not persistent.enabled:
        return _failure("cache_unavailable")
    try:
        selected = ServiceCacheStore(persistent, kpdb, group)
        value: str | None = None
        generation = 0
        if operation == "populate":
            context = vault._request_ctx
            report = CacheWriteReport()
            prior_unlock = getattr(context, "require_existing_unlock", False)
            prior_report = getattr(context, "cache_write_report", None)
            context.require_existing_unlock = True
            context.cache_write_report = report
            try:
                value, generation = vault.get_with_generation(
                    kpdb, entry, field, selected.group, refresh=True,
                )
            finally:
                context.require_existing_unlock = prior_unlock
                context.cache_write_report = prior_report
            if value is None:
                return _failure("entry_missing" if vault.cli.has_password(kpdb) else "needs_unlock")
            if report.stage is not None or getattr(context, "cache_warning", None) == service_cache.WRITE_FAILED:
                return _failure("cache_write_failed", report.stage, report.reason)
        service_cache.require_binding(vault, service_cache.binding_for(
            kpdb, selected.group, config.normalize_entry(entry, selected.group), field,
        ))
        try:
            record = selected.record(entry, field, max_age_seconds=max_age)
        except (OSError, RuntimeError, ValueError, ImportError):
            return _cache_failure(
                persistent, "cache_unavailable", CacheWriteStage.READBACK if operation == "populate" else None,
            )
        if operation == "populate" and (
            record is None or record["value"] != value or record["generation"] != generation
        ):
            return _cache_failure(persistent, "cache_write_failed", CacheWriteStage.READBACK)
    except (OSError, RuntimeError, ValueError, ImportError):
        return _cache_failure(persistent, "cache_unavailable")
    return {
        "ok": True,
        "contract": CONTRACT,
        "version": VERSION,
        "present": record is not None,
        "owner": "selected-service",
    }
