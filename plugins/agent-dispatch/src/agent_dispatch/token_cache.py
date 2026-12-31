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

import math
import os
import threading
import time
from collections.abc import Callable, Iterable

DEFAULT_TTL_SECONDS = 300.0
TTL_ENV = "AGENT_DISPATCH_TOKEN_CACHE_TTL"


class _Flight:
    """One in-progress fetch, shared with the callers that arrive during it."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.value: str | None = None
        self.error: BaseException | None = None
        # Values rejected while this fetch ran; a matching result is not cached.
        self.rejected: set[str] = set()


_clock: Callable[[], float] = time.monotonic
_lock = threading.Lock()
_entries: dict[str, tuple[str, float]] = {}
_inflight: dict[str, _Flight] = {}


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


def cached_fetch(command: str, fetch: Callable[[], str | None]) -> str | None:
    """Return the cached value for ``command``, else run ``fetch`` once.

    Callers that arrive while a fetch for the same command is in flight share
    its outcome -- including a failure -- instead of queueing their own
    attempts. Only a non-empty result is cached; a failure is shared with
    those waiters but not retained, so the next independent call retries.
    """
    ttl = ttl_seconds()
    if ttl <= 0:
        return fetch()
    with _lock:
        entry = _entries.get(command)
        if entry is not None:
            if _clock() < entry[1]:
                return entry[0]
            del _entries[command]
        flight = _inflight.get(command)
        leader = flight is None
        if flight is None:
            flight = _inflight[command] = _Flight()
    if not leader:
        flight.done.wait()
        if flight.error is not None:
            raise flight.error
        return flight.value
    try:
        flight.value = fetch()
    except BaseException as exc:
        flight.error = exc
        raise
    finally:
        with _lock:
            if flight.value and flight.value not in flight.rejected:
                _entries[command] = (flight.value, _clock() + ttl)
            del _inflight[command]
        flight.done.set()
    return flight.value


def forget_presented(values: Iterable[str]) -> None:
    """Evict every cached entry whose value equals one of ``values``.

    Called with the complete credential values a rejected request presented,
    so only those are re-fetched; a value that merely contains or prefixes
    another cached credential never evicts it. A fetch already in flight
    records the values too, so a refresh that returns a just-rejected value
    hands it to its callers without caching it for another TTL.
    """
    presented = set(values)
    with _lock:
        for command, (value, _expires) in list(_entries.items()):
            if value in presented:
                del _entries[command]
        for flight in _inflight.values():
            flight.rejected |= presented


def clear() -> None:
    """Drop every cached value."""
    with _lock:
        _entries.clear()
