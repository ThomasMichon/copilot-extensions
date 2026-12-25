"""Thread-safe per-session asyncio wakeup registry for retained-inbox long-polls."""

from __future__ import annotations

import asyncio
import threading

_MAX_TRACKED_VERSIONS = 4096


class LiveInboxWakeup:
    """Coordinate immediate wakeup of long-polling live-session receivers.

    Producers call :meth:`notify` after committing a new message or control row;
    receivers capture :meth:`snapshot` *before* their read check and pass it as
    ``since`` to :meth:`wait` so an enqueue concurrent with the read never gets
    lost. :meth:`notify_all` wakes every waiter on drain or shutdown.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._versions: dict[str, int] = {}
        self._waiters: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
        self._closed = False

    def snapshot(self, session_id: str) -> int:
        with self._lock:
            if self._closed:
                return -1
            return self._versions.get(session_id, 0)

    def notify(self, session_id: str) -> None:
        if not session_id:
            return
        with self._lock:
            self._seq += 1
            self._versions[session_id] = self._seq
            if len(self._versions) > _MAX_TRACKED_VERSIONS:
                idle = [k for k in self._versions if k not in self._waiters and k != session_id]
                for key in idle[: len(idle) // 2 or 1]:
                    self._versions.pop(key, None)
            waiters = self._waiters.pop(session_id, None)
        if waiters:
            self._signal(waiters)

    def notify_all(self) -> None:
        with self._lock:
            self._closed = True
            waiters = [w for group in self._waiters.values() for w in group]
            self._waiters.clear()
        if waiters:
            self._signal(waiters)

    def reopen(self) -> None:
        with self._lock:
            self._closed = False

    @staticmethod
    def _signal(waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] | list[tuple[asyncio.AbstractEventLoop, asyncio.Event]]) -> None:
        for loop, event in waiters:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(event.set)
                except RuntimeError:
                    pass

    async def wait(self, session_id: str, *, since: int, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for ``session_id`` to advance past ``since``.

        Returns True when woken by a notification or shutdown, False on timeout.
        """
        if timeout <= 0 or since < 0:
            return since < 0
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        entry = (loop, event)
        with self._lock:
            if self._closed or self._versions.get(session_id, 0) != since:
                return True
            self._waiters.setdefault(session_id, set()).add(entry)
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            with self._lock:
                group = self._waiters.get(session_id)
                if group is not None:
                    group.discard(entry)
                    if not group:
                        self._waiters.pop(session_id, None)
