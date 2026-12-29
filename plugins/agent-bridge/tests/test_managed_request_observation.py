from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agent_bridge.core_v2.actor_types import SessionState
from agent_bridge.core_v2.session_view import CoreV2SessionView
from agent_bridge.session_current_requests import snapshot
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget
from test_acp_current_requests import client, permission


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["legacy", "core_v2"])
async def test_actual_managed_permission_remains_visible_only_while_the_owner_is_current(
    engine: str,
) -> None:
    owner = client()
    sid = owner.acp_session_id
    target = SpawnTarget(type="local", cwd="/fixture")
    session: CoreV2SessionView | SimpleNamespace
    if engine == "core_v2":
        session = CoreV2SessionView(
            session_id="fixture", name="fixture", target=target, status=SessionStatus.IDLE,
            state=SessionState.IDLE, venue_id="local", launch_id="fixture-launch",
            acp_session_id=sid, cwd="/fixture", last_acked=0, queued_prompts=0, last_error=None,
            created_at=0.0, updated_at=0.0, client=owner,
        )
    else:
        session = SimpleNamespace(
            target=target, status=SessionStatus.IDLE, client=owner, stopping=False,
            reattach_pending=False,
        )
    known = SimpleNamespace(registry="owned", session=session, source={"durable_session_id": sid})
    task = await permission(owner)
    try:
        pending = snapshot(known)
        assert pending["availability"] == "observed" and pending["requests"][0]["kind"] == "permission"
        session.reattach_pending = True
        detached = snapshot(known)
        assert (detached["availability"], detached["reason"], detached["requests"]) == (
            "unknown", "session-unavailable", [],
        )
        assert not task.done()
        session.reattach_pending = False
        stop_marker = "stopping" if engine == "core_v2" else "_stop_settling"
        setattr(session, stop_marker, True)
        stopping = snapshot(known)
        assert (stopping["availability"], stopping["reason"], stopping["requests"]) == (
            "unknown", "session-unavailable", [],
        )
        assert not task.done()
        setattr(session, stop_marker, False)
        if engine == "legacy":
            setattr(session, "_stopping_count", 1)
            fenced = snapshot(known)
            assert (fenced["availability"], fenced["reason"], fenced["requests"]) == (
                "unknown", "session-unavailable", [],
            )
            assert not task.done()
            setattr(session, "_stopping_count", 0)
        assert snapshot(known)["requests"] == pending["requests"]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    cleared = snapshot(known)
    assert (cleared["availability"], cleared["requests"]) == ("observed", [])
