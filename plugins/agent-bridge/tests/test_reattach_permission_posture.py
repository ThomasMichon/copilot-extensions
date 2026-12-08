"""A reattached Session Host session keeps its launch's permission posture.

Adopting a live Host must not quietly turn a manual session into an
auto-approving one. A resume's ``permission_callback`` reaches the adopted
client, and a launch recorded as manual stays manual after a restart that has
no callback to supply. This applies to every hosted session, including a
same-machine command transport and a local copilot.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from agent_bridge.db import Database
from agent_bridge.session_host.host_index import HostRecord
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

_HOST, _CHILD = 999_960, 999_961
_KINDS = pytest.mark.parametrize("kind", ["command", "local"], ids=["command", "local copilot"])


def _target(kind: str, tmp_path: Path) -> SpawnTarget:
    if kind == "command":
        return SpawnTarget(type="command", spawn_command=["provider", "--stdio"])
    return SpawnTarget(type="local", project="p", cwd=str(tmp_path / "policy-checkout"))


@pytest.fixture
def admitted(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from repository_policy import require_agent_hosting

    guest = tmp_path / "policy-checkout"
    (guest / ".git").mkdir(parents=True)

    async def query(_target: SpawnTarget, *, operation: str) -> dict[str, Any]:
        return {**require_agent_hosting(guest, operation=operation).to_dict(), "allowed": True}

    monkeypatch.setattr("agent_bridge.provider_hosting.query_provider_policy", query)
    monkeypatch.setattr("agent_bridge.hosting_policy.query_ssh_policy", query)


def _record(sid: str, target: SpawnTarget, *, manual: bool = False) -> HostRecord:
    extra: dict[str, Any] = {"host_process_start": "tok-host", "child_process_start": "tok-child"}
    if target.type == "command":
        extra["hosted_transport"] = "command"
    if manual:
        extra["manual_permissions"] = True
    return HostRecord(
        session_id=sid, port=49_999, host_pid=_HOST, child_pid=_CHILD, host_version="test",
        state_file="host.json", created_at=time.time(), nonce="nonce", extra=extra,
    )


def _stopped(manager: SessionManager, db: Database, target: SpawnTarget) -> Session:
    """A session whose frontend stopped (or restarted) while its Host lives on."""
    session = Session("s1", "one", target, "provider")
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "native-1"
    manager._sessions[session.session_id] = session
    db.create_session(
        session_id=session.session_id, name=session.name, agent_name=session.agent_name,
        caller_id=None, target_dir=None, target_type=target.type,
        status=SessionStatus.STOPPED.value, now=1, target_json=target.to_json(),
    )
    db.update_session_acp_id(session.session_id, "native-1")
    return session


def _live_host(manager: SessionManager, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Accept every reattach to the indexed Host; return the adopted clients."""
    from agent_bridge import session_manager as core

    monkeypatch.setattr(manager, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(manager, "_ensure_forward", AsyncMock())
    sock: Any = SimpleNamespace(
        attach=AsyncMock(return_value=SimpleNamespace(child_pid=_CHILD)), close=AsyncMock(),
    )
    streams: Any = SimpleNamespace(
        reader=object(), writer=object(), child_exit_code=None, aclose=AsyncMock(),
    )
    monkeypatch.setattr("agent_remote_driver.session_host.client.SessionHostClient.connect",
                        AsyncMock(return_value=sock))
    monkeypatch.setattr("agent_bridge.session_host.acp_adapter.open_acp_streams",
                        AsyncMock(return_value=streams))
    monkeypatch.setattr("agent_bridge.session_manager.spawn",
                        AsyncMock(side_effect=AssertionError("a live Host is never respawned")))
    clients: list[Any] = []
    real = core.AcpClient

    def adopt(**kwargs: Any) -> Any:
        client: Any = real(**kwargs)
        client.start_streams = AsyncMock()
        client.load_session = AsyncMock(side_effect=AssertionError("must not reload a live child"))
        clients.append(client)
        return client

    monkeypatch.setattr(core, "AcpClient", adopt)
    return clients


def _request(client: Any) -> asyncio.Task[Any]:
    schema = importlib.import_module("acp.schema")
    return asyncio.create_task(client._handle_permission_request(
        [schema.PermissionOption(option_id="allow", name="Allow", kind="allow_once")],
        schema.ToolCallUpdate(tool_call_id="tool-1", title="Run tool"),
    ))


async def _held_for_resolution(client: Any) -> bool:
    """Whether a permission request waits for an explicit answer."""
    pending = _request(client)
    try:
        await asyncio.sleep(0)
        return not pending.done() and client._pending_permission_future is not None
    finally:
        pending.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await pending


@pytest.mark.usefixtures("admitted")
@pytest.mark.asyncio
@_KINDS
async def test_a_resume_that_reattaches_keeps_its_permission_callback(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    target = _target(kind, tmp_path)
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    session = _stopped(manager, tmp_db, target)
    manager._host_index.register(_record(session.session_id, target))
    clients = _live_host(manager, monkeypatch)
    answered: list[str] = []

    async def callback(native: str, _options: Any, _tool_call: Any) -> Any:
        answered.append(native)
        return {"outcome": {"outcome": "cancelled"}}

    resumed = await manager.resume_session(session.session_id, callback, drain=False)

    assert resumed is session and session.status is SessionStatus.IDLE
    assert len(clients) == 1 and session.client is clients[0]
    assert clients[0].auto_approve is False
    await _request(clients[0])
    assert answered == ["native-1"]


@pytest.mark.asyncio
@_KINDS
async def test_a_restart_reattach_keeps_a_manual_launch_manual(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    target = _target(kind, tmp_path)
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    session = _stopped(manager, tmp_db, target)
    rec = _record(session.session_id, target, manual=True)
    manager._host_index.register(rec)
    clients = _live_host(manager, monkeypatch)

    # A startup reattach has no caller, so no callback.
    assert await manager._reattach_one(rec, session, new_status=SessionStatus.IDLE)

    assert clients[0].auto_approve is False
    assert await _held_for_resolution(clients[0])


@pytest.mark.asyncio
async def test_an_unmarked_launch_still_auto_approves_after_a_reattach(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    target = _target("command", tmp_path)
    session = _stopped(manager, tmp_db, target)
    rec = _record(session.session_id, target)
    manager._host_index.register(rec)
    clients = _live_host(manager, monkeypatch)

    assert await manager._reattach_one(rec, session, new_status=SessionStatus.IDLE)

    assert clients[0].auto_approve is True
    assert not await _held_for_resolution(clients[0])
