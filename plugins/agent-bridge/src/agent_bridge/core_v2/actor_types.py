"""Core value types and driver protocol for ``SessionActor``."""

from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol, runtime_checkable

from agent_bridge.transport import SpawnTarget

from .reconciler import ConnectedHost


def canonical_payload_hash(payload: Mapping[str, Any]) -> str:
    """Compute a deterministic SHA-256 digest of a JSON-serializable payload."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def serialize_spawn_target(target: SpawnTarget) -> dict[str, Any]:
    """Serialize a ``SpawnTarget`` into JSON-safe durable metadata."""
    parsed = json.loads(target.to_json())
    return dict(parsed) if isinstance(parsed, dict) else {"type": target.type, "cwd": target.cwd}


def deserialize_spawn_target(raw: Any, fallback_cwd: str) -> SpawnTarget:
    """Reconstruct a ``SpawnTarget`` from persisted durable metadata."""
    if not isinstance(raw, Mapping):
        return SpawnTarget(type="local", cwd=fallback_cwd or ".")
    try:
        target = SpawnTarget.from_json(json.dumps(dict(raw)))
    except Exception:
        return SpawnTarget(type="local", cwd=fallback_cwd or ".")
    if not target.cwd:
        target.cwd = fallback_cwd or "."
    return target


@dataclass
class SessionSubscriberState:
    """Shared live subscriber count and last-disconnect activity for one ``core_v2`` session."""

    subscriber_count: int = 0
    last_activity_at: float = 0.0
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False, compare=False)
    _sealed: bool = field(default=False, init=False, repr=False, compare=False)

    def subscribe(self) -> bool:
        with self._lock:
            if self._sealed:
                return False
            self.subscriber_count += 1
            return True

    def unsubscribe(self) -> float | None:
        with self._lock:
            self.subscriber_count = max(0, self.subscriber_count - 1)
            return self.touch() if self.subscriber_count == 0 else None

    def seal_if_unwatched(self) -> bool | None:
        """None if watched; otherwise report whether this attempt acquired the seal."""
        with self._lock:
            if self.subscriber_count:
                return None
            acquired = not self._sealed
            self._sealed = True
            return acquired

    def unseal(self) -> None:
        with self._lock:
            self._sealed = False

    def touch(self, now: float | None = None) -> float:
        ts = time.time() if now is None else float(now)
        if ts > self.last_activity_at:
            self.last_activity_at = ts
        return self.last_activity_at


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
    stopping: bool = False
    starting: bool = False


@dataclass
class _QueuedPrompt:
    seq: int
    prompt: str
    dedup_key: str | None
    future: asyncio.Future[dict[str, Any]]
    cancelled_check: Callable[[], bool] | None = None
    on_dispatch: Callable[[], None] | None = None
    dispatch_gate: asyncio.Lock | None = None


async def invoke_driver_turn(driver: SessionDriver, item: _QueuedPrompt) -> dict[str, Any]:
    """Invoke ``driver.run_turn`` forwarding optional cancellation/dispatch fences."""
    import inspect

    params = inspect.signature(driver.run_turn).parameters
    kwargs: dict[str, Any] = {"dedup_key": item.dedup_key}
    if "cancelled_check" in params:
        kwargs["cancelled_check"] = item.cancelled_check
    if "dispatch_gate" in params:
        kwargs["dispatch_gate"] = item.dispatch_gate
    if "on_dispatch" in params:
        kwargs["on_dispatch"] = item.on_dispatch
    elif item.on_dispatch is not None:
        if item.dispatch_gate is None:
            item.on_dispatch()
        else:
            async with item.dispatch_gate:
                if item.cancelled_check is not None and item.cancelled_check():
                    return {"stop_reason": "interrupted"}
                item.on_dispatch()
    return await driver.run_turn(item.prompt, **kwargs)


async def invoke_driver_interrupt(driver: SessionDriver, *, force: bool = False) -> None:
    """Invoke ``driver.interrupt`` forwarding ``force=True`` when supported."""
    import inspect

    if force and "force" in inspect.signature(driver.interrupt).parameters:
        await driver.interrupt(force=True)  # type: ignore[call-arg]
    else:
        await driver.interrupt()
