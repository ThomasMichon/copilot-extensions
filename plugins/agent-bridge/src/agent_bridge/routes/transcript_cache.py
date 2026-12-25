"""Single-flight coalescing and bounded tail cache for transcript reads."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI

TranscriptKey = tuple[str, str, int | None]


class TranscriptReadCoalescer:
    """Coalesce concurrent transcript reads and short-TTL cache bounded tails.

    Concurrent callers requesting the same ``(worktree_id, session_id, tail)``
    share one in-flight subprocess invocation instead of spawning redundant
    reads in parallel. Bounded tail reads (``cacheable=True``) are also cached
    briefly so high-frequency status pollers avoid repeated subprocess churn
    while full-transcript reads remain uncached between sequential requests.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = 5.0,
        max_entries: int = 64,
    ) -> None:
        self._ttl = ttl_seconds
        self._max_entries = max_entries
        self._cache: dict[TranscriptKey, tuple[float, dict[str, Any]]] = {}
        self._inflight: dict[TranscriptKey, asyncio.Task[dict[str, Any]]] = {}

    def _put(self, key: TranscriptKey, payload: dict[str, Any]) -> None:
        if len(self._cache) >= self._max_entries:
            oldest = min(self._cache, key=lambda k: self._cache[k][0])
            self._cache.pop(oldest, None)
        self._cache[key] = (time.monotonic(), payload)

    async def close(self) -> None:
        """Cancel and await any outstanding transcript loaders on app shutdown."""
        tasks = list(self._inflight.values())
        self._inflight.clear()
        self._cache.clear()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def get_or_fetch(
        self,
        key: TranscriptKey,
        loader: Callable[[], Awaitable[dict[str, Any]]],
        *,
        cacheable: bool,
    ) -> dict[str, Any]:
        if cacheable:
            cached = self._cache.get(key)
            if cached is not None and (time.monotonic() - cached[0]) < self._ttl:
                return cached[1]

        task = self._inflight.get(key)
        if task is None or task.done():
            async def _run() -> dict[str, Any]:
                current = asyncio.current_task()
                try:
                    result = await loader()
                finally:
                    if self._inflight.get(key) is current:
                        self._inflight.pop(key, None)
                if cacheable:
                    self._put(key, result)
                return result

            task = asyncio.create_task(_run())
            self._inflight[key] = task

        return await asyncio.shield(task)


def coalescer_for_app(app: FastAPI) -> TranscriptReadCoalescer:
    """Return the app-scoped ``TranscriptReadCoalescer``, creating it on demand."""
    coalescer = getattr(app.state, "transcript_coalescer", None)
    if not isinstance(coalescer, TranscriptReadCoalescer):
        coalescer = TranscriptReadCoalescer()
        app.state.transcript_coalescer = coalescer
    return coalescer


async def close_coalescer_for_app(app: FastAPI) -> None:
    """Cancel and await any outstanding coalesced transcript loaders on *app*."""
    coalescer = getattr(app.state, "transcript_coalescer", None)
    if isinstance(coalescer, TranscriptReadCoalescer):
        await coalescer.close()
