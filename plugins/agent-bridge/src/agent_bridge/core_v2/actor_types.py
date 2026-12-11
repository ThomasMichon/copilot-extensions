"""Core value types and driver protocol for ``SessionActor``."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from .reconciler import ConnectedHost


@dataclass
class SessionSubscriberState:
    """Shared live subscriber count and last-disconnect activity for one ``core_v2`` session."""

    subscriber_count: int = 0
    last_activity_at: float = 0.0

    def touch(self, now: float | None = None) -> float:
        ts = time.time() if now is None else float(now)
        if ts > self.last_activity_at:
            self.last_activity_at = ts
        return self.last_activity_at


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
    on_dispatch: Callable[[], None] | None = None


async def invoke_driver_turn(driver: SessionDriver, item: _QueuedPrompt) -> dict[str, Any]:
    """Invoke ``driver.run_turn`` forwarding optional cancellation/dispatch fences."""
    import inspect

    params = inspect.signature(driver.run_turn).parameters
    kwargs: dict[str, Any] = {"dedup_key": item.dedup_key}
    if "cancelled_check" in params:
        kwargs["cancelled_check"] = item.cancelled_check
    if "on_dispatch" in params:
        kwargs["on_dispatch"] = item.on_dispatch
    elif item.on_dispatch is not None:
        item.on_dispatch()
    return await driver.run_turn(item.prompt, **kwargs)


async def invoke_driver_interrupt(driver: SessionDriver, *, force: bool = False) -> None:
    """Invoke ``driver.interrupt`` forwarding ``force=True`` when supported."""
    import inspect

    if force and "force" in inspect.signature(driver.interrupt).parameters:
        await driver.interrupt(force=True)  # type: ignore[call-arg]
    else:
        await driver.interrupt()
