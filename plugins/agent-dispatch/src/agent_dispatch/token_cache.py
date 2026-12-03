"""Process-memory cache for successful token-fetch command results.

A long-lived client (e.g. ``agent-dispatch supervise``) resolves its bearer,
control and capability credentials on every coordinator operation. Without a
cache, each resolution re-runs the configured ``*_TOKEN_COMMAND`` /
``*_CAPABILITY_COMMAND`` subprocess -- and a credential-store CLI can fan out
into many more processes -- several times per tick, indefinitely.

Successful results are kept **in this process's memory only** (never on disk,
in the environment or in logs), keyed by the exact command string, for a
bounded TTL (``AGENT_DISPATCH_TOKEN_CACHE_TTL`` seconds, default 300; ``0``
disables caching so every use re-runs the command). Failures are never cached,
so a briefly unavailable credential store recovers on the next use. A
coordinator ``401``/``403`` evicts every cached value the rejected request
carried (see :func:`forget_presented`), so a rotated credential is re-fetched
on the next use rather than after the TTL.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections.abc import Callable

DEFAULT_TTL_SECONDS = 300.0
TTL_ENV = "AGENT_DISPATCH_TOKEN_CACHE_TTL"

_clock: Callable[[], float] = time.monotonic
_lock = threading.Lock()
_entries: dict[str, tuple[str, float]] = {}
_fetch_locks: dict[str, threading.Lock] = {}


def ttl_seconds() -> float:
    """The configured success TTL; ``<= 0`` disables caching."""
    raw = os.environ.get(TTL_ENV, "").strip()
    if not raw:
        return DEFAULT_TTL_SECONDS
    try:
        ttl = float(raw)
    except ValueError:
        return DEFAULT_TTL_SECONDS
    return ttl if math.isfinite(ttl) else DEFAULT_TTL_SECONDS


def _cached(command: str) -> str | None:
    with _lock:
        entry = _entries.get(command)
        if entry is None:
            return None
        if _clock() >= entry[1]:
            del _entries[command]
            return None
        return entry[0]


def cached_fetch(command: str, fetch: Callable[[], str | None]) -> str | None:
    """Return the cached value for ``command``, else run ``fetch`` once.

    Concurrent callers for the same command share one in-flight fetch. Only a
    non-empty result is cached; ``None`` is returned uncached.
    """
    ttl = ttl_seconds()
    if ttl <= 0:
        return fetch()
    value = _cached(command)
    if value is not None:
        return value
    with _lock:
        fetch_lock = _fetch_locks.setdefault(command, threading.Lock())
    with fetch_lock:
        value = _cached(command)
        if value is not None:
            return value
        value = fetch()
        if value:
            with _lock:
                _entries[command] = (value, _clock() + ttl)
        return value


def forget_presented(*carriers: bytes) -> None:
    """Evict every cached value that appears in any of ``carriers``.

    Called with a rejected request's header values and body, so only the
    credentials that request actually presented are re-fetched.
    """
    with _lock:
        if not _entries:
            return
        for command, (value, _expires) in list(_entries.items()):
            needles = {value.encode(), json.dumps(value)[1:-1].encode()}
            if any(needle in carrier for carrier in carriers for needle in needles):
                del _entries[command]


def clear() -> None:
    """Drop every cached value."""
    with _lock:
        _entries.clear()
