"""One existing-daemon task for bounded notice recovery and host fanout."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from typing import TYPE_CHECKING, Any, Callable, cast

from .runtime_custody import RuntimeCustodyError
from .status_notices import deliver_notice
from .status_store import Selection, StatusStore

if TYPE_CHECKING:
    from fastapi import FastAPI

_POLL_INTERVAL = 5.0
# Subscribe/ack/unsubscribe and remote pages set ``wake``; with no subscription
# nothing can become deliverable, so idle waits only need a long backstop.
_IDLE_BACKSTOP = 60.0


class StatusRuntime:
    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.wake = asyncio.Event()
        self.task: asyncio.Task[None] | None = None
        self.remote: Any = None
        self.error: str | None = None
        self.streams = 0

    def _fanout(self) -> Any:
        from .status_remote import HostFanout
        return cast("Callable[[FastAPI], Any]", HostFanout)(self.app)

    def start(self) -> None:
        if self.task is None:
            self.task = asyncio.create_task(self.run())

    async def close(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self.remote is not None:
            await self.remote.close()

    async def prepare(self, selection: Selection) -> Selection:
        if any(a.host != "local" for a in selection.agents):
            if self.remote is None:
                self.remote = self._fanout()
            prepared: Selection = await self.remote.prepare(selection)
            return prepared
        return selection

    def dispatch(self) -> None:
        state = self.app.state
        if (
            not getattr(state, "ready", False) or getattr(state, "shutting_down", False)
            or state.db.read_only or getattr(state.session_manager, "is_draining", False)
        ):
            return
        selected = StatusStore(state.db)
        pending = selected.pending()
        if pending:
            admission = None
            refusal = None
            try:
                admission = state.live_inbox_runtime.producer_admission(state.db, state.loop_governance)
            except (RuntimeCustodyError, AttributeError):
                refusal = "Current retained inbox frontend is unavailable"
            for sub in pending:
                deliver_notice(state.db, sub["id"], admission=admission, refusal=refusal)
        # Silence is an observation, never an instruction to cancel/recreate.
        from .routes.live_sessions import _live_liveness
        from .db_core import live_session_is_fresh
        agents = {
            a.session_id
            for sub in state.db.execute_read("SELECT selection FROM bridge_status_subscriptions")
            for a in Selection.model_validate_json(sub["selection"]).agents if a.host == "local"
        }
        now = time.time()
        for session_id in agents:
            row = state.db.get_live_session(session_id)
            if row and live_session_is_fresh(row, now) and _live_liveness(row, now=now) == "stalled":
                selected.publish(
                    session_id, "stalled", f"stalled:{session_id}:{row.get('last_activity_at')}",
                    evidence="silence_observation",
                )

    async def run(self) -> None:
        while True:
            self.wake.clear()
            idle = False
            if getattr(self.app.state, "ready", False):
                try:
                    if getattr(self.app.state.session_manager, "is_draining", False):
                        if self.remote is not None:
                            await self.remote.close()
                            self.remote = None
                        await asyncio.sleep(_POLL_INTERVAL)
                        continue
                    self.dispatch()
                    if self.remote is None:
                        remote_selected = any(
                            agent.host != "local"
                            for row in self.app.state.db.execute_read("SELECT selection FROM bridge_status_subscriptions")
                            for agent in Selection.model_validate_json(row["selection"]).agents
                        )
                        if remote_selected:
                            self.remote = self._fanout()
                    if self.remote is not None:
                        await self.remote.reconcile()
                    idle = not self.app.state.db.execute_read(
                        "SELECT 1 FROM bridge_status_subscriptions LIMIT 1",
                    )
                    self.error = None
                except (sqlite3.Error, RuntimeCustodyError, ValueError):
                    self.error = "status_runtime_unavailable"
            try:
                await asyncio.wait_for(
                    self.wake.wait(), timeout=_IDLE_BACKSTOP if idle else _POLL_INTERVAL,
                )
            except (TimeoutError, asyncio.TimeoutError):
                pass
