"""Thread-safe publication of a :class:`~.host_index.HostIndex`'s in-memory cache.

A mutation may run in a worker thread (off the event loop) while the loop
refreshes the cache. Each mutation therefore reads, edits and flushes its own
transaction (:class:`_Txn`), never the shared cache, and publishes the result
under the index lock once it is done. A lock-free refresh publishes only when
no other publication landed during its read, so it can never replace a
committed map with an older one.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .host_index import HostRecord

# What a read of the index file raises when it is unreadable: a JSON integer
# literal past the interpreter's digit limit is a plain ``ValueError`` (not a
# ``JSONDecodeError``) and a non-mapping envelope an ``AttributeError``.
_READ_ERRORS = (OSError, ValueError, AttributeError, TypeError)


class _Txn:
    """One locked read: the map it read, its working copy and what it committed.

    A body replaces ``records`` (and its records, via ``replace``), never
    mutates them, so ``read`` stays the durable state it saw.
    """

    __slots__ = ("committed", "read", "records", "undecodable")

    def __init__(self, records: dict[str, HostRecord], undecodable: dict[str, Any]) -> None:
        self.read = self.records = records
        self.undecodable = undecodable
        self.committed: dict[str, HostRecord] | None = None

    @property
    def latest(self) -> dict[str, HostRecord]:
        return self.read if self.committed is None else self.committed


class _IndexCache:
    """The cached map and its generation-checked publication."""

    # A refresh that keeps losing to concurrent publications stops retrying:
    # each of those read the file under the lock after it began.
    _REFRESH_ATTEMPTS = 3

    def _init_cache(self) -> None:
        self._records: dict[str, HostRecord] = {}
        # Rows the last lenient read could not decode, kept verbatim: they
        # are written back on every flush and fail every launch fence closed.
        self._undecodable: dict[str, Any] = {}
        # Per-session launch baseline this HostIndex instance loaded, registered,
        # claimed, or committed -- never overwritten by whole-file cache refreshes
        # (``refresh`` / ``admit``), so an unrelated session's admission cannot
        # hide a cross-writer re-adoption of another session's Host.
        self._local_baselines: dict[str, HostRecord] = {}
        # Guards only the publication below (never held across IO).
        self._cache_lock = threading.Lock()
        self._generation = 0

    def local_baseline(self, session_id: str) -> HostRecord | None:
        """Return this instance's last known baseline for ``session_id``."""
        with self._cache_lock:
            return self._local_baselines.get(session_id)

    def set_local_baseline(self, record: HostRecord) -> None:
        """Record a snapshot of a launch this instance authored, claimed, or adopted."""
        from dataclasses import replace

        snapshot = replace(record, extra=dict(record.extra))
        with self._cache_lock:
            self._local_baselines[record.session_id] = snapshot

    def _drop_local_baseline(self, session_id: str) -> None:
        with self._cache_lock:
            self._local_baselines.pop(session_id, None)

    def _seed_local_baselines(self) -> None:
        from dataclasses import replace

        with self._cache_lock:
            self._local_baselines = {
                sid: replace(rec, extra=dict(rec.extra))
                for sid, rec in self._records.items()
            }

    def _load_or_raise(
        self, *, require_file: bool = False, v2: bool = False,
    ) -> tuple[dict[str, HostRecord], dict[str, Any]]:
        raise NotImplementedError

    def _load(self) -> None:
        """(Re)populate the cache from disk, keeping it on a read failure.

        A transient read failure or corrupt/partial write on an *existing*
        index file must never be treated as "empty" (PR #4543 review); only a
        missing file is. A mutation instead uses the strict
        :meth:`_load_or_raise`, since mutating a stale snapshot after a read
        failure could clobber a concurrent writer. A read that another
        publication overtook is retried, never published.
        """
        for _ in range(self._REFRESH_ATTEMPTS):
            seen = self._generation
            try:
                records, undecodable = self._load_or_raise()
            except _READ_ERRORS:
                return
            if self._publish(records, undecodable, if_generation=seen):
                return

    def _publish(
        self, records: dict[str, HostRecord], undecodable: dict[str, Any], *,
        if_generation: int | None = None,
    ) -> bool:
        """Make ``records`` the cache, unless another publication followed ``if_generation``."""
        with self._cache_lock:
            if if_generation is not None and self._generation != if_generation:
                return False
            self._records, self._undecodable = records, undecodable
            self._generation += 1
            return True
