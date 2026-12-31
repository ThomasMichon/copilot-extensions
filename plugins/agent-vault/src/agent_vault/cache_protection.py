"""Secret-free observation of the primary protected cache and its optional replica."""

from __future__ import annotations

from . import cache_machine
from .cache import PersistentCache, _path_exists, cache_enabled_state


def inspect(cache: PersistentCache, *, inspect_replica: bool = False) -> dict[str, str]:
    """Check the primary without allowing replica reads to mask a primary failure."""
    enabled = cache_enabled_state()
    if enabled is not True:
        return {"primary": "disabled" if enabled is False else "policy-unavailable"}
    primary, replica = "unreadable", "not-configured"
    with cache._selection_guard():
        try:
            cache._refresh_selection()
            if cache._crypto_available():
                present = _path_exists(cache._cache_file)
                cache._read_selected_store(readonly=True, strict=True)
                if present == _path_exists(cache._cache_file):
                    primary = "readable" if present else "empty"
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
