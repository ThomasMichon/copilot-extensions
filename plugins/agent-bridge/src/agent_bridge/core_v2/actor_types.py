"""Core value types and driver protocol for ``SessionActor``."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from .reconciler import ConnectedHost


async def close_driver_or_connected(driver: Any, connected: ConnectedHost) -> None:
    """Close ``driver`` if it provides ``close()``, else close ``connected``."""
    close_fn = getattr(driver, "close", None)
    if callable(close_fn):
        with contextlib.suppress(Exception):
            await close_fn()
    else:
        with contextlib.suppress(Exception):
            await connected.close()


async def cancel_and_drain(tasks: set[asyncio.Task[Any]]) -> None:
    """Cancel and await every task in ``tasks``, then clear the set."""
    if not tasks:
        return
    snapshot = list(tasks)
    for t in snapshot:
        t.cancel()
    await asyncio.gather(*snapshot, return_exceptions=True)
    tasks.clear()


class SessionState(str, Enum):
    """Lifecycle states owned by a single ``SessionActor``."""

    IDLE = "idle"
    RUNNING = "running"
    DISCONNECTED = "disconnected"
    STOPPED = "stopped"


class SessionStoppedError(RuntimeError):
    """Raised when a queued operation cannot run because the session stopped."""


@runtime_checkable
class SessionDriver(Protocol):
    """Execution boundary over a connected Copilot Driver SessionHost/ACP front."""

    @property
    def last_acked(self) -> int: ...

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]: ...

    async def interrupt(self) -> None: ...


DriverFactory = Callable[[ConnectedHost], SessionDriver]


@dataclass(frozen=True)
class SessionSnapshot:
    """Immutable read-only view of a ``SessionActor``."""

    session_id: str
    venue_id: str
    state: SessionState
    launch_id: str | None
    last_acked: int
    queued_prompts: int
    last_error: str | None


@dataclass
class _QueuedPrompt:
    seq: int
    prompt: str
    dedup_key: str | None
    future: asyncio.Future[dict[str, Any]]
    cancelled_check: Callable[[], bool] | None = None
