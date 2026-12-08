"""A reattached Session Host session keeps its launch's permission posture.

Adopting a live Host must not quietly turn a manual session into an
auto-approving one. A resume's ``permission_callback`` reaches the adopted
client, and a launch recorded as manual stays manual after a restart that has
no callback to supply. This applies to every hosted session, including a
same-machine command transport and a local copilot. A far-side recovery
likewise keeps the runtime its launch was pinned to, and only for that
launch.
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


@pytest.fixture
def locks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "locks"
    monkeypatch.setattr("ssh_manager.locks.locks_dir", lambda: path)
    return path


def _venue(kind: str) -> tuple[SpawnTarget, dict[str, Any]]:
    if kind == "container":
        return (SpawnTarget(type="command", cwd="/w", container={"name": "box"}),
                {"kind": "container", "container": "box", "host_alias": "x"})
    return (SpawnTarget(type="codespace", cwd="/w", codespace={"name": "cs-one"}),
            {"kind": "codespace", "codespace": "cs-one", "host_alias": "cs-one"})


def _far_side(kind: str, *, nonce: str = "nonce", **extra: Any) -> HostRecord:
    return HostRecord(
        session_id="s1", port=4100, host_pid=_HOST, child_pid=_CHILD, boundary=kind,
        endpoint=_venue(kind)[1], state_file="/home/u/.agent-bridge/session-hosts/host-s1.json",
        created_at=1000.0, nonce=nonce, extra={"remote_authority_v2": True, **extra},
    )


async def _recover(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch, rebuilt: HostRecord,
) -> HostRecord | None:
    """Startup recovery whose far side rebuilds ``rebuilt``; the indexed record after it."""

    class Spawner:
        boundary = rebuilt.boundary

        async def can_inspect_without_wake(self) -> bool:
            return True

        async def recover_record(self, _session_id: str) -> HostRecord:
            return rebuilt

    for module in ("container", "codespace"):
        monkeypatch.setattr(
            f"agent_bridge.session_host.{module}_transport.build_{module}_spawner",
            lambda *_args, **_kwargs: Spawner(),
        )
    await manager._recover_remote_host_records(session_ids={"s1"})
    return manager._host_index.get("s1") if manager._host_index is not None else None


@pytest.mark.asyncio
@pytest.mark.usefixtures("locks")
@pytest.mark.parametrize("kind", ["codespace", "container"])
async def test_a_far_side_recovery_keeps_a_manual_launch_manual(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    from agent_bridge.session_host.host_index import HostIndex

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    session = _stopped(manager, tmp_db, _venue(kind)[0])
    assert manager._host_index is not None
    manager._host_index.register(_far_side(kind, manual_permissions=True))

    # The far side's record cannot know how its launch was started.
    rec = await _recover(manager, monkeypatch, _far_side(kind, recovered_from_remote=True))

    assert rec is not None and rec.extra.get("recovered_from_remote") is True
    durable = HostIndex(manager._host_index._path).get("s1")
    assert durable is not None and durable.extra.get("manual_permissions") is True
    clients = _live_host(manager, monkeypatch)
    assert await manager._reattach_one(rec, session, new_status=SessionStatus.IDLE)
    assert clients[0].auto_approve is False
    assert await _held_for_resolution(clients[0])


@pytest.mark.asyncio
@pytest.mark.usefixtures("locks")
@pytest.mark.parametrize(("manual", "nonce"), [(False, "nonce"), (True, "relaunched")],
                         ids=["unmarked launch", "another launch"])
async def test_a_far_side_recovery_marks_only_the_same_manual_launch(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manual: bool, nonce: str,
) -> None:
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    _stopped(manager, tmp_db, _venue("codespace")[0])
    assert manager._host_index is not None
    marks: dict[str, Any] = {"manual_permissions": True} if manual else {}
    manager._host_index.register(_far_side("codespace", **marks))

    rec = await _recover(manager, monkeypatch, _far_side("codespace", nonce=nonce))

    assert rec is not None and rec.nonce == nonce
    assert "manual_permissions" not in rec.extra


@pytest.mark.asyncio
@pytest.mark.usefixtures("locks")
@pytest.mark.parametrize(("nonce", "owed"), [("nonce", True), ("relaunched", False)],
                         ids=["same launch", "another launch"])
async def test_a_far_side_recovery_keeps_a_stop_owed_only_to_the_same_launch(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, nonce: str, owed: bool,
) -> None:
    from agent_bridge.pending_stop import is_pending

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    _stopped(manager, tmp_db, _venue("container")[0])
    assert manager._host_index is not None
    manager._host_index.register(_far_side("container", pending_stop=True))

    # A record rebuilt from the far side cannot know the bridge owes a stop.
    rec = await _recover(manager, monkeypatch, _far_side("container", nonce=nonce))

    assert rec is not None and rec.nonce == nonce and is_pending(rec) is owed


# A launch-time runtime pin, and a reply that proves the pinned runtime gone.
_PINS: dict[str, dict[str, Any]] = {
    "container": {
        "kind": "container", "engine_id": "ENGINE:ONE", "container_id": "a1b2c3d4e5f6" + "0" * 52,
        "started_at": "2026-01-01T00:00:00.123456789Z", "pid_mode": "",
    },
    "codespace": {"kind": "codespace", "codespace_id": 4242, "owner_id": 77},
}
_GONE: dict[str, dict[str, Any]] = {
    "container": {"name": "box", "status": "missing", "running": False, "container_id": None,
                  "engine_id": "ENGINE:ONE"},
    "codespace": {"id": 4242, "state": "Deleted", "owner": 77},
}


@pytest.mark.asyncio
@pytest.mark.usefixtures("locks")
@pytest.mark.parametrize("kind", ["codespace", "container"])
@pytest.mark.parametrize(("launched", "found"), [("nonce", "nonce"), ("nonce", "relaunched"), ("", "")],
                         ids=["same launch", "another launch", "no nonce"])
async def test_a_far_side_recovery_keeps_the_runtime_pin_only_for_the_same_launch(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    kind: str, launched: str, found: str,
) -> None:
    from agent_bridge.session_host import runtime_state
    from agent_bridge.session_host.host_index import HostIndex

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    _stopped(manager, tmp_db, _venue(kind)[0])
    assert manager._host_index is not None
    manager._host_index.register(_far_side(kind, nonce=launched, runtime_identity=dict(_PINS[kind])))

    # The far side's record cannot know which runtime its launch was pinned to.
    rec = await _recover(manager, monkeypatch, _far_side(kind, nonce=found, recovered_from_remote=True))

    kept = found == "nonce"
    durable = HostIndex(manager._host_index._path).get("s1")
    classify = runtime_state.classify_container if kind == "container" else runtime_state.classify_codespace
    for record in (rec, durable):
        assert record is not None and record.nonce == found
        assert record.extra.get("recovered_from_remote") is True
        assert ("runtime_identity" in record.extra) is kept
        state = classify(_GONE[kind], record.extra.get("runtime_identity"))
        assert state.is_proof is kept and state.kind == ("removed" if kept else "unknown")


@pytest.mark.parametrize(("launched", "found", "kept"), [
    ("nonce", "nonce", True), ("nonce", "relaunched", False), ("", "", False),
], ids=["same launch", "another launch", "no nonce"])
def test_re_registering_keeps_the_runtime_pin_only_for_the_same_launch(
    tmp_path: Path, launched: str, found: str, kept: bool,
) -> None:
    from agent_bridge.session_host.host_index import HostIndex

    index = HostIndex(tmp_path / "hosts.json")
    index.register(_far_side("container", nonce=launched, runtime_identity=dict(_PINS["container"])))
    index.register(_far_side("container", nonce=found))
    rec = index.get("s1")
    assert rec is not None and (rec.extra.get("runtime_identity") == _PINS["container"]) is kept

    # A pin the replacement states itself wins over the recorded one.
    stated = {**_PINS["container"], "started_at": "2026-02-02T00:00:00Z"}
    index.register(_far_side("container", nonce=found, runtime_identity=stated))
    rec = index.get("s1")
    assert rec is not None and rec.extra["runtime_identity"] == stated


@pytest.mark.usefixtures("admitted")
@pytest.mark.asyncio
@_KINDS
async def test_a_callback_resume_keeps_an_automatic_launch_manual_for_good(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    from agent_bridge.session_host.host_index import HostIndex

    target = _target(kind, tmp_path)
    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    session = _stopped(manager, tmp_db, target)
    assert manager._host_index is not None
    manager._host_index.register(_record(session.session_id, target))
    clients = _live_host(manager, monkeypatch)

    await manager.resume_session(session.session_id, AsyncMock(), drain=False)

    assert clients[0].auto_approve is False
    durable = HostIndex(manager._host_index._path).get(session.session_id)
    assert durable is not None and durable.extra.get("manual_permissions") is True
    # A restart has no callback to supply; the launch stays manual.
    session.client, session.status = None, SessionStatus.STOPPED
    assert await manager._reattach_one(durable, session, new_status=SessionStatus.IDLE)
    assert clients[-1] is not clients[0] and clients[-1].auto_approve is False
    assert await _held_for_resolution(clients[-1])


@pytest.mark.asyncio
async def test_a_posture_that_cannot_be_recorded_publishes_nothing(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_host_launch_fence import LaunchFencePendingError

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    target = _target("command", tmp_path)
    session = _stopped(manager, tmp_db, target)
    assert manager._host_index is not None
    rec = _record(session.session_id, target)
    manager._host_index.register(rec)
    _live_host(manager, monkeypatch)

    async def refuse(session_id: str, expected: Any, **_kwargs: Any) -> None:
        raise LaunchFencePendingError(session_id, "flush", standing=expected)

    monkeypatch.setattr(manager, "_fence_launch_off_loop", refuse)
    with pytest.raises(LaunchFencePendingError):
        await manager._reattach_one(
            rec, session, new_status=SessionStatus.IDLE, permission_callback=AsyncMock(),
        )

    assert session.client is None and session.status is SessionStatus.STOPPED
    indexed = manager._host_index.get(session.session_id)
    assert indexed is not None and "manual_permissions" not in indexed.extra


@pytest.mark.asyncio
async def test_a_posture_write_waits_for_a_contended_index_off_the_loop(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    contended_host_index: Any,
) -> None:
    from agent_bridge.session_host.host_index import HostIndex

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    target = _target("command", tmp_path)
    session = _stopped(manager, tmp_db, target)
    index = manager._host_index
    assert index is not None
    rec = _record(session.session_id, target)
    index.register(rec)
    clients = _live_host(manager, monkeypatch)
    published_at_commit: list[bool] = []
    real = index.fenced_launch

    def fenced(*args: Any, **kwargs: Any) -> None:
        published_at_commit.append(session.client is not None)
        real(*args, **kwargs)

    monkeypatch.setattr(index, "fenced_launch", fenced)
    async with contended_host_index(index) as held:
        assert await asyncio.wait_for(manager._reattach_one(
            rec, session, new_status=SessionStatus.IDLE, permission_callback=AsyncMock(),
        ), timeout=10)
        assert held.released

    assert published_at_commit == [False]  # committed before the client was published
    assert session.client is clients[-1] and clients[-1].auto_approve is False
    durable = HostIndex(index._path).get(session.session_id)
    assert durable is not None and durable.extra.get("manual_permissions") is True


def test_the_index_never_loosens_a_manual_launch(tmp_path: Path) -> None:
    import dataclasses

    from agent_bridge.session_host.host_index import HostIndex

    target = _target("command", tmp_path)
    index = HostIndex(tmp_path / "hosts.json")
    index.register(_record("s1", target, manual=True))
    for loosened in ({}, {"manual_permissions": False}):
        record = _record("s1", target)
        record.extra.update(loosened)
        index.register(record)
        assert HostIndex(tmp_path / "hosts.json").get("s1").extra["manual_permissions"] is True  # type: ignore[union-attr]
        current = index.get("s1")
        index.fenced_launch("s1", current, replacement=dataclasses.replace(
            _record("s1", target), extra={**_record("s1", target).extra, **loosened},
        ))
        assert HostIndex(tmp_path / "hosts.json").get("s1").extra["manual_permissions"] is True  # type: ignore[union-attr]

    # Another launch keeps its own posture.
    index.register(dataclasses.replace(_record("s1", target), nonce="relaunched"))
    assert "manual_permissions" not in HostIndex(tmp_path / "hosts.json").get("s1").extra  # type: ignore[union-attr]


def _spawned() -> Any:
    return SimpleNamespace(
        local_port=49_999, host_pid=_HOST, child_pid=_CHILD, protocol_version=1,
        state_file="host.json", nonce="nonce", boundary="local", endpoint={},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "owner", ["retained recovery", "manual acquisition", "automatic acquisition"],
)
async def test_an_owned_launch_registers_its_permission_posture(
    tmp_db: Database, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str,
) -> None:
    from typing import cast

    from agent_bridge.local_launch_owner import LocalLaunchOwner
    from agent_bridge.retained_session_recovery import RetainedRecovery

    manager = SessionManager(tmp_db, session_host_state_dir=str(tmp_path / "hosts"))
    session = _stopped(manager, tmp_db, _target("local", tmp_path))
    assert manager._host_index is not None
    if owner == "retained recovery":
        RetainedRecovery.retain_host(
            cast(Any, SimpleNamespace(manager=manager, session_id=session.session_id)), _spawned(),
        )
    else:
        LocalLaunchOwner.retain_host(cast(Any, SimpleNamespace(
            frontend=SimpleNamespace(manager=manager), session_id=session.session_id,
            manual_permissions=owner == "manual acquisition",
        )), _spawned())
    manual = owner != "automatic acquisition"
    rec = manager._host_index.get(session.session_id)
    assert rec is not None and (rec.extra.get("manual_permissions") is True) is manual

    # A restart has no callback to supply.
    clients = _live_host(manager, monkeypatch)
    assert await manager._reattach_one(rec, session, new_status=SessionStatus.IDLE)
    assert clients[0].auto_approve is not manual
    assert await _held_for_resolution(clients[0]) is manual
