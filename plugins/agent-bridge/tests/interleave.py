"""Test harness for pausing one session operation while another runs.

``Interleaver`` installs a hook for the named checkpoints in
``agent_bridge.interleave_points``: an operation that reaches a paused
checkpoint waits there until the test releases it. ``CallRecorder`` records
which public per-session methods call each other, and whether the inner call
ran inside the outer call's task (a nested call) or in a task it spawned.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest

from agent_bridge import interleave_points
from agent_bridge.session_owner.context import acting_task

PER_SESSION_METHODS = (
    "resume_session",
    "stop_session",
    "end_session",
    "end_session_if_idle",
    "interrupt_turn",
    "submit_prompt",
    "submit_or_queue_prompt",
    "resync_session",
    "handoff_session",
)


@dataclass
class Gate:
    """One paused checkpoint: ``reached`` is set when an operation waits there."""

    name: str
    session_id: str | None
    reached: asyncio.Event = field(default_factory=asyncio.Event)
    _released: asyncio.Event = field(default_factory=asyncio.Event)

    def release(self) -> None:
        self._released.set()

    async def wait_reached(self, timeout: float = 5.0) -> None:
        await asyncio.wait_for(self.reached.wait(), timeout)


class Interleaver:
    """Pause operations at named checkpoints and record every checkpoint hit."""

    def __init__(self) -> None:
        self.hits: list[tuple[str, str | None]] = []
        self._gates: dict[tuple[str, str | None], Gate] = {}
        # Every gate made, including ones already reached and waiting, which
        # ``_hook`` has taken out of ``_gates``.
        self._made: list[Gate] = []

    def pause_at(self, name: str, session_id: str | None = None) -> Gate:
        """Pause the next operation that reaches ``name`` (for ``session_id``)."""
        gate = Gate(name, session_id)
        self._gates[(name, session_id)] = gate
        self._made.append(gate)
        return gate

    async def _hook(self, name: str, context: dict[str, Any]) -> None:
        sid = context.get("session_id")
        self.hits.append((name, sid))
        gate = self._gates.pop((name, sid), None) or self._gates.pop((name, None), None)
        if gate is None:
            return
        gate.reached.set()
        await gate._released.wait()

    def release_all(self) -> None:
        """Release every gate, whether an operation is waiting there or not."""
        for gate in self._made:
            gate.release()

    @contextlib.contextmanager
    def installed(self) -> Iterator[Interleaver]:
        uninstall = interleave_points.install(self._hook)
        try:
            yield self
        finally:
            # A failed test must not leave an operation paused at a checkpoint.
            self.release_all()
            uninstall()


@dataclass(frozen=True)
class Call:
    """One per-session call made while another per-session call was running."""

    caller: str
    caller_session: str
    callee: str
    session_id: str
    same_task: bool

    @property
    def same_session(self) -> bool:
        return self.caller_session == self.session_id


_running: contextvars.ContextVar[tuple[tuple[str, str, asyncio.Task[Any] | None], ...]] = (
    contextvars.ContextVar("interleave_running", default=())
)


class CallRecorder:
    """Record calls between ``PER_SESSION_METHODS`` on one manager instance.

    A task spawned by a running method copies its context, so it inherits the
    caller's frame; ``same_task`` tells a nested call from one in a spawned task.
    """

    def __init__(self, manager: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        self.calls: list[Call] = []
        self._manager = manager
        for name in PER_SESSION_METHODS:
            monkeypatch.setattr(manager, name, self._wrap(name, getattr(manager, name)))

    def _sid(self, ref: str) -> str:
        resolved = self._manager._resolve_ref(ref)
        return resolved if isinstance(resolved, str) else ref

    def _wrap(
        self, name: str, method: Callable[..., Awaitable[Any]],
    ) -> Callable[..., Awaitable[Any]]:
        @functools.wraps(method)
        async def wrapper(session_id: str, *args: Any, **kwargs: Any) -> Any:
            sid = self._sid(session_id)
            frames = _running.get()
            task = acting_task()  # a routed step acts for its caller
            if frames:
                caller, caller_sid, caller_task = frames[-1]
                self.calls.append(Call(caller, caller_sid, name, sid, caller_task is task))
            token = _running.set((*frames, (name, sid, task)))
            try:
                return await method(session_id, *args, **kwargs)
            finally:
                _running.reset(token)

        return wrapper

    def edges(self, *, same_session: bool | None = None, same_task: bool | None = None) -> set[
        tuple[str, str]
    ]:
        return {
            (c.caller, c.callee)
            for c in self.calls
            if (same_session is None or c.same_session == same_session)
            and (same_task is None or c.same_task == same_task)
        }
