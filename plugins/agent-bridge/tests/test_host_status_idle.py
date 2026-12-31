"""Host-status task idles on its wake event while no subscription exists."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Coroutine
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
import pytest

from agent_bridge.db import Database
from agent_bridge.status_runtime import StatusRuntime
from agent_bridge.status_store import Selection, StatusStore


def runtime_for(db: Database) -> StatusRuntime:
    app = FastAPI()
    app.state.db = db
    app.state.ready = True
    app.state.session_manager = SimpleNamespace(is_draining=False)
    for session in ("watcher", "agent-a"):
        db.register_live_session(
            session, machine=None, cwd=None, worktree_id=None, repo=None,
            branch=None, pid=None, role=None, now=time.time(),
        )
    runtime = StatusRuntime(app)
    app.state.status_runtime = runtime
    return runtime


def selection() -> Selection:
    return Selection.model_validate({
        "watcher": "watcher", "agents": [{"session_id": "agent-a"}], "events": ["idle"],
    })


def test_idle_backstop_applies_only_without_subscriptions(
    tmp_db: Database, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = runtime_for(tmp_db)
    timeouts: list[float] = []

    async def wait_for(awaitable: Coroutine[Any, Any, Any], timeout: float) -> bool:
        awaitable.close()
        timeouts.append(timeout)
        if len(timeouts) == 1:
            StatusStore(tmp_db).subscribe("watch", selection())
        elif len(timeouts) == 2:
            StatusStore(tmp_db).remove("watch")
        else:
            raise asyncio.CancelledError()
        return True

    monkeypatch.setattr(asyncio, "wait_for", wait_for)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(runtime.run())
    assert timeouts == [60.0, 5.0, 60.0]


def test_idle_runtime_dispatches_promptly_on_wake(tmp_db: Database) -> None:
    runtime = runtime_for(tmp_db)
    dispatched: list[float] = []

    async def until(count: int) -> None:
        for _ in range(200):
            if len(dispatched) >= count:
                return
            await asyncio.sleep(.01)

    async def run() -> None:
        original_dispatch = runtime.dispatch
        def record() -> None:
            dispatched.append(time.monotonic())
            original_dispatch()
        runtime.dispatch = record  # type: ignore[method-assign]
        runtime.start()
        await until(1)
        assert len(dispatched) == 1
        runtime.wake.set()
        await until(2)
        assert len(dispatched) == 2
        await runtime.close()

    asyncio.run(run())
