"""Secret-free observation of the primary protected cache and its optional replica."""

from __future__ import annotations

from . import cache_machine, cache_recovery
from .cache import PersistentCache, _path_exists, cache_enabled_state


def _read_primary(cache: PersistentCache) -> str:
    if not cache._crypto_available():
        return "unreadable"
    present = _path_exists(cache._cache_file)
    cache._read_selected_store(readonly=True, strict=True)
    if present != _path_exists(cache._cache_file):
        return "unreadable"
    return "readable" if present else "empty"


def inspect_scoped_primary(cache: PersistentCache) -> tuple[str, tuple[str, str] | None]:
    """Return readable evidence and scope from the same pinned primary store."""
    if cache_enabled_state() is not True:
        return "unreadable", None
    try:
        with cache._selection_guard():
            cache._refresh_selection()
            pinned = cache._store_pinned
            cache._store_pinned = True
            try:
                scope = (
                    cache_recovery.source_key(cache._root_dir),
                    cache_recovery.source_key(cache._base_dir),
                )
                cache._read_selected_store(readonly=True, strict=True, require_primary=True)
            finally:
                cache._store_pinned = pinned
            cache._refresh_selection()
            if (
                cache_enabled_state() is True
                and scope == (
                    cache_recovery.source_key(cache._root_dir),
                    cache_recovery.source_key(cache._base_dir),
                )
                and _path_exists(cache._cache_file)
            ):
                return "readable", scope
    except (OSError, RuntimeError, ValueError, ImportError):
        pass
    return "unreadable", None


def inspect(cache: PersistentCache, *, inspect_replica: bool = False) -> dict[str, str]:
    """Check the primary without allowing replica reads to mask a primary failure."""
    enabled = cache_enabled_state()
    if enabled is not True:
        return {"primary": "disabled" if enabled is False else "policy-unavailable"}
    primary, replica = "unreadable", "not-configured"
    with cache._selection_guard():
        try:
            cache._refresh_selection()
            primary = _read_primary(cache)
        except (OSError, RuntimeError, ValueError, ImportError):
            pass
        if inspect_replica:
            try:
                if cache_machine.enabled(cache):
                    cache_machine.read_store(cache)
                    replica = "readable"
            except (OSError, RuntimeError, ValueError, ImportError):
                replica = "unavailable"
    return (
        {"primary": primary, "replica": replica} if inspect_replica else {"primary": primary}
    )
