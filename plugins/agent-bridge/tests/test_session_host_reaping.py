"""Session Host lifetime: no leaked Host process tree, no reaped live work.

The bridge frees a local Session Host when nothing can use it any more:

* ACP disconnect cleanup reaps the local Host of an owned session, unless the
  daemon is stopping or draining (re-read before every stop), the session is a
  protected 0-turn session, or the Host still runs work;
* the idle reaper ends orphaned 0-turn sessions (legacy and ``core_v2``) and
  reaps a dormant STOPPED session's leftover local Host;
* a connected ACP client counts as a live subscriber, so neither reaper frees a
  session it still observes;
* tripping the Session Host reaping KillSwitch restores the prior behavior live.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, Mock

import agent_killswitch as ks
import pytest
from agent_remote_driver.session_host.client import SessionHostClient
from fastapi.testclient import TestClient

from agent_bridge import (
    acquisition_launch_owner, interleave_points, owned_workspace, session_manager,
)
from agent_bridge.acp_agent import BridgeAgent
from agent_bridge.app import create_app
from agent_bridge.core_v2.actor_types import SessionState
from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.db import Database
from agent_bridge.models import ServiceConfig
from agent_bridge.routes.acp_ws import _daemon_stopping
from agent_bridge.session_host.host_index import HostIndex, HostRecord
from agent_bridge.session_host.host_record import is_unreapable
from agent_bridge.session_host_launch_fence import LaunchFencePendingError
from agent_bridge.session_manager import Session, SessionBusyError, SessionManager
from agent_bridge.session_monitoring import SESSION_HOST_REAPING_KILLSWITCH_GUID
from agent_bridge.native_session_import import NATIVE_OWNER_CALLER_PREFIX as _NATIVE_OWNER_CALLER_PREFIX
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


@pytest.fixture(autouse=True)
def _isolated_killswitch_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Every test reads its own empty KillSwitch table, never the user's."""
    monkeypatch.setenv("CE_KILLSWITCH_TABLE_FILE", str(tmp_path / "killswitches.yaml"))
    monkeypatch.delenv("CE_KILLSWITCH", raising=False)
    monkeypatch.delenv("CE_BREAKGLASS", raising=False)
    yield


# -- legacy helpers ----------------------------------------------------------


def _mgr(tmp_path: Path, *, ttl: float = 60.0) -> SessionManager:
    return SessionManager(
        Database(tmp_path / "reap.db"),
        session_host_state_dir=str(tmp_path / "hosts"),
        idle_reap_ttl_seconds=ttl,
    )


def _session(
    mgr: SessionManager, sid: str = "s1", *, status: SessionStatus = SessionStatus.IDLE,
    idle_for: float = 120.0, turns: int = 0, subscribers: int = 0,
) -> Session:
    s = Session(sid, sid, SpawnTarget(type="local", cwd="/tmp/x"))
    s.status = status
    s.turn_count = turns
    s.updated_at = time.time() - idle_for
    s.subscriber_count = subscribers
    s.acp_session_id = f"native-{sid}"
    mgr._sessions[sid] = s
    mgr.db.create_session(
        sid, sid, None, s.target.cwd, s.target.type, status.value, s.updated_at,
        acp_session_id=s.acp_session_id, target_json=s.target.to_json(),
    )
    return s


def _host(
    mgr: SessionManager, sid: str = "s1", *, boundary: str = "local",
    extra: dict[str, object] | None = None,
) -> None:
    index = mgr._host_index
    assert index is not None
    index.register(HostRecord(
        session_id=sid, port=1, host_pid=1, child_pid=1, boundary=boundary,
        extra=dict(extra or {}),
    ))


def _embody(mgr: SessionManager, sid: str = "s1") -> None:
    """A provider embodiment: a 0-turn session that resumes by reattaching its Host."""
    mgr.db.execute_write(
        "INSERT INTO provider_embodiments (key_digest, facts_digest, state, session_id) "
        "VALUES (?, ?, ?, ?)", (f"key-{sid}", "facts", "bound", sid),
    )


def _hold_custody(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every session carries a retained runtime-custody association."""
    monkeypatch.setattr(acquisition_launch_owner, "session_association", lambda _m, _s: "{}")


# -- legacy 0-turn orphans ---------------------------------------------------


@pytest.mark.asyncio
async def test_reaper_ends_orphaned_zero_turn_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A 0-turn session has no conversation a fresh child could load_session, so a
    # stop would strand an unresumable row holding its Host: the orphan is ended.
    mgr = _mgr(tmp_path)
    index = mgr._host_index
    assert index is not None
    remove = index.remove
    reap = Mock(side_effect=lambda rec, _reason: remove(rec.session_id))
    monkeypatch.setattr(mgr, "_reap_host_record", reap)
    _session(mgr, idle_for=99999)
    _host(mgr)

    assert await mgr.sweep_idle_sessions() == 1
    reap.assert_called_once()  # its Host was reaped with it
    assert index.get("s1") is None
    assert mgr.get_session("s1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", [
    "within-ttl", "subscriber", "pending-prompt", "provider-embodiment", "native-owner",
    "allocation", "recovery-held", "runtime-custody",
])
async def test_reaper_keeps_guarded_zero_turn_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard: str,
) -> None:
    mgr = _mgr(tmp_path)
    s = _session(
        mgr, idle_for=10 if guard == "within-ttl" else 120,
        subscribers=1 if guard == "subscriber" else 0,
    )
    if guard == "pending-prompt":
        mgr.db.enqueue_prompt("s1", "queued", time.time())
    elif guard == "provider-embodiment":
        _embody(mgr)
    elif guard == "native-owner":
        s.target = dataclasses.replace(s.target, worktree_id="wt1")
        s.caller_id = _NATIVE_OWNER_CALLER_PREFIX + "wt1"
    elif guard == "allocation":
        monkeypatch.setattr(owned_workspace, "retains_allocation", lambda _s: True)
    elif guard == "recovery-held":
        monkeypatch.setattr(mgr.db, "retained_recovery_held", lambda _sid: True)
    elif guard == "runtime-custody":
        _hold_custody(monkeypatch)
    end = AsyncMock()
    monkeypatch.setattr(mgr, "end_session_if_idle", end)

    assert await mgr.sweep_idle_sessions() == 0
    end.assert_not_awaited()
    assert mgr.get_session("s1") is s and s.status == SessionStatus.IDLE


@pytest.mark.asyncio
async def test_reaper_keeps_zero_turn_direct_ssh_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A process-owned direct SSH session has no Host record yet is not local: never ended.
    mgr = _mgr(tmp_path)
    s = _session(mgr)
    s.target = SpawnTarget(type="ssh", cwd="/tmp/x")
    end = AsyncMock()
    monkeypatch.setattr(mgr, "end_session_if_idle", end)

    assert await mgr.sweep_idle_sessions() == 0
    end.assert_not_awaited()
    assert mgr.get_session("s1") is s and s.status == SessionStatus.IDLE


# -- core_v2 0-turn orphans --------------------------------------------------


def _v2_facade(
    monkeypatch: pytest.MonkeyPatch, *, turns: int = 0, acp: str | None = "native-v1",
    idle_for: float = 120.0, subscribers: int = 0, pending: int = 0, spy: bool = True,
) -> tuple[CoreV2SessionFacade, MagicMock, AsyncMock, AsyncMock]:
    """A ``core_v2`` facade holding one idle local session ``v1``; end/stop spied."""
    rec = SimpleNamespace(
        session_id="v1", state=SessionState.IDLE, venue_id="local", turn_count=turns,
        acp_session_id=acp, updated_at=time.time() - idle_for,
        launch_id="original-launch", created_at=1.0, exact_end_phase=None,
    )
    registry = MagicMock()
    registry.get.return_value = rec
    registry.list_all.return_value = [rec]
    registry.count_pending_prompts.return_value = pending
    registry.peek_next_admitted_turn.return_value = None
    registry.list_pending_receipt_turns.return_value = []
    engine = MagicMock()
    engine.get_actor.return_value = None
    engine._coordinator._run_store = AsyncMock(return_value=rec.launch_id)
    legacy = SimpleNamespace(
        sweep_idle_sessions=AsyncMock(return_value=0), _idle_reap_ttl_seconds=60.0,
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy, engine=engine, registry=registry, transport_factory=MagicMock(),
    )
    facade._subscriber_state_for("v1").subscriber_count = subscribers
    monkeypatch.setattr(facade, "_has_active_turn_task", lambda _sid: False)
    monkeypatch.setattr(facade, "_oldest_legacy_managed_created_at", lambda _sid: None)
    end, stop = AsyncMock(), AsyncMock()
    if spy:
        monkeypatch.setattr(facade, "end_session_if_idle", end)
        monkeypatch.setattr(facade, "stop_session", stop)
    return facade, registry, end, stop


@pytest.mark.asyncio
@pytest.mark.parametrize(("turns", "acp"), [(0, "native-v1"), (1, None)])
async def test_v2_reaper_ends_orphaned_zero_turn_session(
    monkeypatch: pytest.MonkeyPatch, turns: int, acp: str | None,
) -> None:
    facade, _registry, end, stop = _v2_facade(monkeypatch, turns=turns, acp=acp)
    assert await facade.sweep_idle_sessions() == 1
    end.assert_awaited_once()
    assert end.await_args is not None
    assert end.await_args.args == ("v1",)
    busy = end.await_args.kwargs["extra_busy_check"]
    assert busy() is False  # still an eligible orphan
    facade.add_subscriber("v1")
    assert busy() is True  # a late subscriber disqualifies it at the stop decision
    stop.assert_not_awaited()


@pytest.mark.asyncio
async def test_v2_end_rechecks_orphan_after_strict_host_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # SSE registration takes no turn lock while the strict Host census is awaited.
    facade, registry, _end, _stop = _v2_facade(monkeypatch, spy=False)
    observed = False

    async def list_for_end() -> list[object]:
        nonlocal observed
        await asyncio.sleep(0)
        observed = True
        facade.add_subscriber("v1")
        return []

    actor = SimpleNamespace(
        driver=None, state=SessionState.DISCONNECTED, _list_end_registrations=list_for_end,
    )

    async def stop_after_census(*_args: object, check_idle: Callable[[], None], **_kwargs: object) -> None:
        check_idle()
        pytest.fail("A late subscriber must prevent the exact stop")

    retire = Mock()
    monkeypatch.setattr(facade, "_ensure_actor_for_record", AsyncMock(return_value=actor))
    monkeypatch.setattr(facade, "_reconcile_pending_receipt_turns", lambda _sid: None)
    monkeypatch.setattr(facade, "_is_adopted_turn_live", AsyncMock(return_value=False))
    monkeypatch.setattr(facade, "_require_current_end_replay", AsyncMock(return_value=None))
    monkeypatch.setattr(facade, "_has_end_stop_witness", AsyncMock(return_value=False))
    monkeypatch.setattr(facade, "_stop_exact_end", stop_after_census)
    monkeypatch.setattr(facade, "_retire_ended_session", retire)

    assert await facade.sweep_idle_sessions() == 0
    retire.assert_not_called()
    registry.remove_session.assert_not_called()
    assert observed and actor.state is SessionState.DISCONNECTED


@pytest.mark.asyncio
async def test_v2_reaper_backs_off_a_retained_host_claim(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from agent_bridge.core_v2.transports import TransportUnavailableError

    facade, _registry, end, _stop = _v2_facade(monkeypatch)
    end.side_effect = TransportUnavailableError("retained Host claim")
    now = time.time()
    assert await facade.sweep_idle_sessions(now=now) == 0
    assert await facade.sweep_idle_sessions(now=now + 1) == 0
    end.assert_awaited_once()
    assert await facade.sweep_idle_sessions(now=now + 5) == 0
    assert end.await_count == 2 and caplog.text.count("retained Host claim") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", ["within-ttl", "subscriber", "pending-prompt"])
async def test_v2_reaper_keeps_guarded_zero_turn_session(
    monkeypatch: pytest.MonkeyPatch, guard: str,
) -> None:
    facade, _registry, end, stop = _v2_facade(
        monkeypatch, idle_for=10 if guard == "within-ttl" else 120,
        subscribers=1 if guard == "subscriber" else 0,
        pending=1 if guard == "pending-prompt" else 0,
    )
    assert await facade.sweep_idle_sessions() == 0
    end.assert_not_awaited()
    stop.assert_not_awaited()


@pytest.mark.asyncio
async def test_v2_reaper_skips_zero_turn_session_with_held_turn_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A held turn lock (e.g. a resync) may change subscribers or TTL: skip, do not queue.
    facade, _registry, end, stop = _v2_facade(monkeypatch)
    lock = facade._turn_lock_for("v1")
    await lock.acquire()
    try:
        assert await facade.sweep_idle_sessions() == 0
    finally:
        lock.release()
    end.assert_not_awaited()
    stop.assert_not_awaited()


# -- dormant STOPPED local Session Hosts -------------------------------------


def _dormant(
    mgr: SessionManager, monkeypatch: pytest.MonkeyPatch, *, idle_for: float = 120.0,
    boundary: str = "local", extra: dict[str, object] | None = None,
) -> tuple[Session, Mock, AsyncMock]:
    """A plainly stopped session whose local Session Host outlived its stop."""
    s = _session(mgr, status=SessionStatus.STOPPED, idle_for=idle_for, turns=1)
    s.background_recovery_enabled = False
    _host(mgr, boundary=boundary, extra=extra)
    index = mgr._host_index
    assert index is not None
    remove = index.remove
    monkeypatch.setattr(mgr, "_rec_host_alive", lambda _rec: True)
    reap = Mock(side_effect=lambda rec, _reason: remove(rec.session_id))
    monkeypatch.setattr(mgr, "_reap_host_record", reap)
    stop = AsyncMock()
    monkeypatch.setattr(mgr, "stop_session", stop)
    return s, reap, stop


@pytest.mark.asyncio
@pytest.mark.parametrize(("extra", "turns"), [
    ({}, 1), ({"hosted_transport": True}, 1), ({}, 0),
])
async def test_reaper_frees_dormant_stopped_local_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra: dict[str, object], turns: int,
) -> None:
    mgr = _mgr(tmp_path)
    s, reap, stop = _dormant(mgr, monkeypatch, extra=extra)
    s.turn_count = turns  # an unprotected 0-turn Host owes no reattach either

    assert await mgr.sweep_idle_sessions() == 1
    reap.assert_called_once()
    assert reap.call_args.args[1] == "dormant stopped reap"
    stop.assert_not_awaited()  # already stopped: no second stop
    # The Host is gone, so a resume cannot reattach it: it starts a fresh child.
    index = mgr._host_index
    assert index is not None and index.get(s.session_id) is None
    assert s.status == SessionStatus.STOPPED
    assert not s._lifecycle_lock.locked()
    assert await mgr.sweep_idle_sessions() == 0  # nothing left to reap


@pytest.mark.asyncio
@pytest.mark.parametrize("guard", [
    "redeploy-detach", "zero-turn-embodiment", "within-ttl", "subscriber", "pending-stop",
    "retiring", "lifecycle-lock", "turn-lock", "native-transport", "runtime-custody",
    "remote-boundary", "attached-client",
])
async def test_reaper_keeps_guarded_dormant_stopped_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, guard: str,
) -> None:
    mgr = _mgr(tmp_path)
    markers: dict[str, dict[str, object]] = {
        "pending-stop": {"pending_stop": True}, "retiring": {"retiring": True},
    }
    s, reap, stop = _dormant(
        mgr, monkeypatch,
        idle_for=10 if guard == "within-ttl" else 120,
        boundary="ssh" if guard == "remote-boundary" else "local",
        extra=markers.get(guard),
    )
    if guard == "redeploy-detach":
        s.background_recovery_enabled = True
    elif guard == "zero-turn-embodiment":
        s.turn_count = 0  # a 0-turn provider embodiment resumes by reattaching its Host
        _embody(mgr, s.session_id)
    elif guard == "subscriber":
        s.subscriber_count = 1
    elif guard == "native-transport":
        cast(Any, s)._native_turn_transport = object()
    elif guard == "runtime-custody":
        _hold_custody(monkeypatch)
    elif guard == "attached-client":
        s.client = MagicMock(has_active_background_tasks=False)
    held: asyncio.Lock | None = {
        "lifecycle-lock": s._lifecycle_lock, "turn-lock": s._turn_start_lock,
    }.get(guard)
    if held is not None:
        await held.acquire()
    try:
        assert await mgr.sweep_idle_sessions() == 0
    finally:
        if held is not None:
            held.release()
    reap.assert_not_called()
    stop.assert_not_awaited()
    index = mgr._host_index
    assert index is not None and index.get(s.session_id) is not None
    assert s.status == SessionStatus.STOPPED


# -- ACP disconnect cleanup --------------------------------------------------


@pytest.mark.parametrize(("state", "draining", "expected"), [
    ({}, False, False),
    ({"shutting_down": True}, False, True),
    ({"uvicorn_server": SimpleNamespace(should_exit=True)}, False, True),
    ({}, True, True),
])
def test_daemon_stopping(state: dict[str, object], draining: bool, expected: bool) -> None:
    app = SimpleNamespace(state=SimpleNamespace(**state))
    assert _daemon_stopping(app, SimpleNamespace(is_draining=draining)) is expected


def test_close_during_daemon_stop_preserves_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "nonexistent-projects.yaml"),
    )
    app = create_app(
        config=ServiceConfig(port=0, bind="127.0.0.1", db_path=str(tmp_path / "test.db")),
        token="test-token",
    )
    cleanup = AsyncMock()
    monkeypatch.setattr(BridgeAgent, "cleanup", cleanup)
    with TestClient(app) as client:
        app.state.resolver = None
        with client.websocket_connect(
            "/acp/test-agent", subprotocols=["acp.v1", "bearer.test-token"],
        ):
            app.state.shutting_down = True
    cleanup.assert_awaited_once()
    assert cleanup.await_args is not None
    preserve = cleanup.await_args.kwargs["preserve_hosts"]
    assert callable(preserve) and preserve() is True  # re-read at each stop


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["drain", "callable"])
async def test_cleanup_rechecks_daemon_stop_before_each_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via: str,
) -> None:
    # The daemon starts stopping while the first session's stop is awaited: the
    # second session must be detached for reattach, not reaped.
    mgr = _mgr(tmp_path)
    agent = BridgeAgent(mgr, default_agent="test-agent")
    for sid in ("s1", "s2"):
        _session(mgr, sid, turns=1)
        _host(mgr, sid)
        agent._owned_sessions.add(sid)
    stopping = False
    calls: list[dict[str, object]] = []

    async def stop(_sid: str, **kwargs: object) -> None:
        nonlocal stopping
        calls.append(kwargs)
        stopping = True

    monkeypatch.setattr(mgr, "stop_session", stop)
    monkeypatch.setattr(
        SessionManager, "is_draining", property(lambda _self: via == "drain" and stopping),
    )
    monkeypatch.setattr(SessionManager, "cancel_turns_on_redeploy", property(lambda _self: False))

    await agent.cleanup(preserve_hosts=lambda: via == "callable" and stopping)

    assert calls == [
        {"reap_host": True},
        {"cancel_turn": False, "allow_background_recovery": True, "reap_host": False},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "reap"), [
    ("unattached-after-restart", False), ("reattached-after-turn", False),
    ("attached-background-work", True), ("attached-idle", True),
])
async def test_cleanup_reaps_v2_host_only_when_attached_and_idle(
    monkeypatch: pytest.MonkeyPatch, case: str, reap: bool,
) -> None:
    # A v2 session unattached, or reattached after a restart (even once its
    # adopted turn ended), may still run background sub-agents started before
    # the restart that this generation cannot see: disconnect only detaches it.
    # A session attached in this generation is reaped unless it is busy.
    facade, _registry, _end, _stop = _v2_facade(monkeypatch, turns=1, spy=False)
    client = SimpleNamespace(
        adopted_hosted_turn=False,
        active_background_tasks=["bg-subagent"] if case == "attached-background-work" else [],
    )
    snap = SimpleNamespace(state=SessionState.STOPPED)
    unattached = case == "unattached-after-restart"
    actor = SimpleNamespace(
        driver=None if unattached else SimpleNamespace(acp_client=client),
        reattached_host=case == "reattached-after-turn",
        try_reattach=AsyncMock(return_value=snap),
        detach=AsyncMock(return_value=snap),
        stop=AsyncMock(return_value=snap),
    )
    view = SimpleNamespace(
        session_id="v1", status=SessionStatus.IDLE, venue_id="local", turn_count=1,
        client=None if unattached else client,
    )
    cast(MagicMock, facade._engine).get_actor.return_value = actor
    stop_session = AsyncMock(wraps=facade.stop_session)
    monkeypatch.setattr(facade, "get_session", Mock(return_value=view))
    monkeypatch.setattr(facade, "stop_session", stop_session)
    monkeypatch.setattr(facade, "_ensure_actor_for_record", AsyncMock(return_value=actor))
    monkeypatch.setattr(facade, "_adopt_if_reattached", AsyncMock(return_value=True))
    monkeypatch.setattr(facade, "_sync_record", Mock())
    monkeypatch.setattr(facade, "_view_from_record", Mock())
    agent = BridgeAgent(cast(SessionManager, facade), default_agent="test-agent")

    await agent.load_session(cwd="/tmp", session_id="v1")
    await agent.cleanup()

    stop_session.assert_awaited_once_with("v1", reap_host=reap)
    if case == "attached-idle":
        actor.stop.assert_awaited_once()
    else:
        actor.stop.assert_not_awaited()  # the Host and its work survive
    state = facade._peek_subscriber_state("v1")
    assert state is not None and state.subscriber_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("case", "reap"), [
    ("reattached", False), ("adopted", False), ("attached", True),
])
async def test_cleanup_decides_v2_reap_by_canonical_id_for_native_load(
    monkeypatch: pytest.MonkeyPatch, case: str, reap: bool,
) -> None:
    # A client may load a v2 session by its native ACP id; the adopted-Host set and
    # the engine are keyed by the canonical bridge id, so cleanup must look up that.
    facade, _registry, _end, _stop = _v2_facade(monkeypatch, turns=1, spy=False)
    client = SimpleNamespace(adopted_hosted_turn=False, active_background_tasks=[])
    snap = SimpleNamespace(state=SessionState.STOPPED)
    actor = SimpleNamespace(
        driver=SimpleNamespace(acp_client=client),
        reattached_host=case == "reattached",
        detach=AsyncMock(return_value=snap),
        stop=AsyncMock(return_value=snap),
    )
    view = SimpleNamespace(
        session_id="v1", status=SessionStatus.IDLE, venue_id="local", turn_count=1,
        client=client,
    )
    if case == "adopted":
        facade._adopted_hosts.add("v1")
    cast(MagicMock, facade._engine).get_actor.side_effect = (
        lambda sid: actor if sid == "v1" else None
    )
    stop_session = AsyncMock(wraps=facade.stop_session)
    monkeypatch.setattr(facade, "get_session", Mock(return_value=view))
    monkeypatch.setattr(facade, "stop_session", stop_session)
    monkeypatch.setattr(facade, "_ensure_actor_for_record", AsyncMock(return_value=actor))
    monkeypatch.setattr(facade, "_sync_record", Mock())
    monkeypatch.setattr(facade, "_view_from_record", Mock())
    agent = BridgeAgent(cast(SessionManager, facade), default_agent="test-agent")

    await agent.load_session(cwd="/tmp", session_id="native-v1")
    await agent.cleanup()

    stop_session.assert_awaited_once_with("v1", reap_host=reap)
    if reap:
        actor.stop.assert_awaited_once()
    else:
        actor.stop.assert_not_awaited()  # the Host and its work survive


# -- connected ACP observers -------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["owner", "guest"])
async def test_connected_acp_client_keeps_zero_turn_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str,
) -> None:
    mgr = _mgr(tmp_path)
    s = _session(mgr)
    end, stop = AsyncMock(), AsyncMock()
    monkeypatch.setattr(mgr, "end_session_if_idle", end)
    monkeypatch.setattr(mgr, "stop_session", stop)
    if role == "guest":
        agent = BridgeAgent(mgr, adopt_session_id="s1")
        await agent.new_session(cwd="/tmp")
    else:
        agent = BridgeAgent(mgr, default_agent="test-agent")
        await agent.load_session(cwd="/tmp", session_id="s1")

    assert s.subscriber_count == 1
    assert await mgr.sweep_idle_sessions() == 0
    end.assert_not_awaited()
    assert mgr.get_session("s1") is s

    await agent.cleanup()
    assert s.subscriber_count == 0
    s.updated_at = time.time() - 120  # the TTL runs out after the disconnect
    assert await mgr.sweep_idle_sessions() == 1
    end.assert_awaited_once()
    assert end.await_args is not None and end.await_args.args == ("s1",)
    assert callable(end.await_args.kwargs.get("extra_busy_check"))


@pytest.mark.asyncio
async def test_close_session_releases_subscription(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = _mgr(tmp_path)
    s = _session(mgr)
    monkeypatch.setattr(mgr, "end_session", AsyncMock())
    agent = BridgeAgent(mgr, default_agent="test-agent")
    await agent.load_session(cwd="/tmp", session_id="s1")
    assert s.subscriber_count == 1

    await agent.close_session("s1")
    assert s.subscriber_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["owner", "guest"])
async def test_connected_acp_client_keeps_zero_turn_v2_session(
    monkeypatch: pytest.MonkeyPatch, role: str,
) -> None:
    facade, _registry, end, _stop = _v2_facade(monkeypatch)
    view = SimpleNamespace(
        session_id="v1", status=SessionStatus.IDLE, venue_id="local", turn_count=0,
    )
    monkeypatch.setattr(facade, "get_session", Mock(return_value=view))
    sm = cast(SessionManager, facade)
    if role == "guest":
        agent = BridgeAgent(sm, adopt_session_id="v1")
        await agent.new_session(cwd="/tmp")
    else:
        agent = BridgeAgent(sm, default_agent="test-agent")
        await agent.load_session(cwd="/tmp", session_id="v1")

    assert await facade.sweep_idle_sessions() == 0
    end.assert_not_awaited()

    await agent.cleanup()
    state = facade._peek_subscriber_state("v1")
    assert state is not None and state.subscriber_count == 0
    assert await facade.sweep_idle_sessions(now=time.time() + 120) == 1
    end.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(("role", "release"), [
    ("owner", "cleanup"), ("owner", "close"), ("guest", "cleanup"),
])
async def test_subscription_survives_native_id_rotation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str, release: str,
) -> None:
    # A client names the session by its native ACP id; a cold recreation then
    # rotates that id. Releasing the old id must still drop the subscription, or
    # the session reads as watched forever and is never reclaimed.
    mgr = _mgr(tmp_path)
    s = _session(mgr, turns=1)
    s.acp_session_id = "native-old"
    stop = AsyncMock()
    monkeypatch.setattr(mgr, "stop_session", stop)
    if role == "guest":
        agent = BridgeAgent(mgr, adopt_session_id="native-old")
        await agent.new_session(cwd="/tmp")
    else:
        agent = BridgeAgent(mgr, default_agent="test-agent")
        await agent.load_session(cwd="/tmp", session_id="native-old")
    assert s.subscriber_count == 1

    s.acp_session_id = "native-new"
    assert mgr._resolve_ref("native-old") is None
    if release == "close":
        client = AsyncMock()
        client.is_running = True
        client.has_active_background_tasks = True
        client.active_background_tasks = ["bg-1"]
        s.client = client
        # A refused end keeps the subscription and its alias, so the idle sweep
        # still sees the session as watched and the close can be retried.
        with pytest.raises(SessionBusyError):
            await agent.close_session("native-old")
        assert s.subscriber_count == 1
        assert mgr.get_session("s1") is s
        assert "s1" in agent._subscribed_sessions

        client.has_active_background_tasks = False
        client.active_background_tasks = []
        await agent.close_session("native-old")  # the real end, by the canonical id
        assert mgr.get_session("s1") is None
        assert agent._subscribed_sessions == set()
        assert agent._subscribed_aliases == {}
    else:
        _host(mgr)
        await agent.cleanup()
        assert s.subscriber_count == 0
        if role == "owner":  # the owned session is stopped by its bridge id
            stop.assert_awaited_once_with("s1", reap_host=True)
        else:
            stop.assert_not_awaited()


# -- lifecycle lock handoff --------------------------------------------------


@pytest.mark.asyncio
async def test_reaper_rechecks_zero_turn_orphan_after_lifecycle_lock_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # While the lifecycle lock is handed to a queued waiter, locked() reads False,
    # so the sweep starts an end that queues behind it. An observer attaching in
    # the meantime must stop the end once the lock is finally acquired.
    mgr = _mgr(tmp_path)
    s = _session(mgr)
    _host(mgr)
    reap = Mock()
    monkeypatch.setattr(mgr, "_reap_host_record", reap)
    lock = s._lifecycle_lock
    await lock.acquire()

    async def queued_owner() -> None:
        async with lock:
            mgr.add_subscriber("s1")
            await asyncio.sleep(0)

    waiter = asyncio.create_task(queued_owner())
    await asyncio.sleep(0)  # the waiter is queued on the lock
    lock.release()
    assert not lock.locked()  # handed off, but the waiter has not run yet

    reaped = await mgr.sweep_idle_sessions()
    await waiter

    assert reaped == 0
    assert mgr.get_session("s1") is s
    reap.assert_not_called()
    index = mgr._host_index
    assert index is not None and index.get("s1") is not None


# -- Session Host reaping KillSwitch -----------------------------------------


def test_reaping_killswitch_guid_is_registered() -> None:
    registry = Path(__file__).resolve().parents[3] / "schemas" / "killswitch-registry.json"
    data: dict[str, Any] = json.loads(registry.read_text(encoding="utf-8"))
    entries = [e for e in data["guids"] if e["guid"] == SESSION_HOST_REAPING_KILLSWITCH_GUID]
    assert len(entries) == 1 and entries[0]["component"] == "agent-bridge"


@pytest.mark.asyncio
async def test_killswitch_reverts_disconnect_reap_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = _mgr(tmp_path)
    _session(mgr, turns=1)
    _host(mgr)
    agent = BridgeAgent(mgr, default_agent="test-agent")
    stop = AsyncMock()
    monkeypatch.setattr(mgr, "stop_session", stop)

    ks.trip(SESSION_HOST_REAPING_KILLSWITCH_GUID, reason="test")
    agent._owned_sessions.add("s1")
    await agent.cleanup()
    ks.reset(SESSION_HOST_REAPING_KILLSWITCH_GUID)
    agent._owned_sessions.add("s1")
    await agent.cleanup()

    assert [c.kwargs for c in stop.await_args_list] == [
        {"reap_host": False}, {"reap_host": True},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("killed", [False, True])
async def test_killswitch_reverts_legacy_idle_reaper_live(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, killed: bool,
) -> None:
    # Tripped: no dormant Host reap and no 0-turn orphan end, while the prior
    # idle reap of a session with turns keeps running.
    mgr = _mgr(tmp_path)
    dormant, reap, stop = _dormant(mgr, monkeypatch)
    _session(mgr, "orphan")
    _session(mgr, "used", turns=1)
    end = AsyncMock()
    monkeypatch.setattr(mgr, "end_session_if_idle", end)
    if killed:
        ks.trip(SESSION_HOST_REAPING_KILLSWITCH_GUID, reason="test")

    reaped = await mgr.sweep_idle_sessions()

    assert [c.args for c in stop.await_args_list] == [("used",)]
    if killed:
        assert reaped == 1
        reap.assert_not_called()
        end.assert_not_awaited()
    else:
        assert reaped == 3
        reap.assert_called_once()
        assert end.await_args is not None and end.await_args.args == ("orphan",)
    assert dormant.status == SessionStatus.STOPPED


@pytest.mark.asyncio
@pytest.mark.parametrize(("killed", "turns", "ended", "stopped"), [
    (False, 0, True, False), (True, 0, False, False), (True, 1, False, True),
])
async def test_killswitch_reverts_v2_zero_turn_end_live(
    monkeypatch: pytest.MonkeyPatch, killed: bool, turns: int, ended: bool, stopped: bool,
) -> None:
    facade, _registry, end, stop = _v2_facade(monkeypatch, turns=turns)
    if killed:
        ks.trip(SESSION_HOST_REAPING_KILLSWITCH_GUID, reason="test")

    assert await facade.sweep_idle_sessions() == int(ended or stopped)
    assert end.await_count == int(ended)
    assert stop.await_count == int(stopped)


@pytest.mark.asyncio
async def test_cleanup_keeps_legacy_host_running_an_adopted_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A reattached legacy Host may still run a turn this bridge did not start.
    mgr = _mgr(tmp_path)
    s = _session(mgr, turns=1)
    _host(mgr)
    client = SimpleNamespace(adopted_hosted_turn=True)
    s.client = cast(Any, client)
    agent = BridgeAgent(mgr, default_agent="test-agent")
    stop = AsyncMock()
    monkeypatch.setattr(mgr, "stop_session", stop)

    agent._owned_sessions.add("s1")
    await agent.cleanup()
    client.adopted_hosted_turn = False
    agent._owned_sessions.add("s1")
    await agent.cleanup()

    assert [c.kwargs for c in stop.await_args_list] == [
        {"reap_host": False}, {"reap_host": True},
    ]


@pytest.mark.asyncio
async def test_v2_facade_forwards_extra_busy_check_to_legacy_end(tmp_path: Path) -> None:
    mgr = _mgr(tmp_path)
    s = _session(mgr)
    registry = MagicMock()
    registry.get.return_value = None
    registry.get_by_acp_session_id.return_value = None
    facade = CoreV2SessionFacade(
        legacy_manager=mgr, engine=MagicMock(), registry=registry, transport_factory=MagicMock(),
    )

    with pytest.raises(SessionBusyError):
        await facade.end_session_if_idle("s1", extra_busy_check=lambda: True)
    assert mgr.get_session("s1") is s  # the refused end left the session intact

    await facade.end_session_if_idle("s1", extra_busy_check=lambda: False)
    assert mgr.get_session("s1") is None


# -- reattached launches and work found during a reaping stop ----------------


@pytest.mark.asyncio
async def test_reattached_launch_stays_unreapable_after_its_turn_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A Host adopted across a restart may still run background sub-agents from
    # before it, even once its adopted turn settled: disconnect only detaches.
    mgr = _mgr(tmp_path)
    s = _session(mgr, turns=1)
    _host(mgr, extra={"unreapable": True})  # as a successful reattach records it
    s.client = cast(Any, SimpleNamespace(adopted_hosted_turn=False))  # the turn settled
    stop = AsyncMock()
    monkeypatch.setattr(mgr, "stop_session", stop)
    agent = BridgeAgent(mgr, default_agent="test-agent")
    agent._owned_sessions.add("s1")

    await agent.cleanup()

    stop.assert_awaited_once_with("s1", reap_host=False)


@pytest.mark.asyncio
async def test_dormant_reaper_keeps_reattached_launch_but_reaps_a_later_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Stopping clears the client (and with it the adopted mark), so the launch
    # itself carries the protection past the TTL; a new launch does not.
    mgr = _mgr(tmp_path)
    _s, reap, _stop = _dormant(mgr, monkeypatch, extra={"unreapable": True})
    index = mgr._host_index
    assert index is not None

    assert await mgr.sweep_idle_sessions() == 0
    reap.assert_not_called()
    assert index.get("s1") is not None

    index.remove("s1")
    index.register(HostRecord(session_id="s1", port=2, host_pid=2, child_pid=2))
    assert await mgr.sweep_idle_sessions() == 1
    reap.assert_called_once()


@pytest.mark.asyncio
async def test_plain_stop_of_unsettled_adopted_turn_keeps_host_past_ttl(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The stop cannot confirm the adopted turn settled (no Host inspection), then
    # clears the client: the launch itself must keep the dormant reaper away.
    mgr = _mgr(tmp_path)
    s = _session(mgr, turns=1)
    _host(mgr)
    index = mgr._host_index
    assert index is not None
    rec = index.get("s1")
    assert rec is not None
    client = AsyncMock()
    client.is_running = True
    client.adopted_hosted_turn = True
    client.session_host_client = None
    client.has_active_background_tasks = False
    client.active_background_tasks = []
    s.client = client
    monkeypatch.setattr(mgr, "_rec_host_alive", lambda _rec: True)
    remove = index.remove
    reap = Mock(side_effect=lambda r, _reason: remove(r.session_id))
    monkeypatch.setattr(mgr, "_reap_host_record", reap)

    await mgr.stop_session("s1", reap_host=False)
    assert s.client is None and s.status == SessionStatus.STOPPED
    assert is_unreapable(index.get("s1"))  # committed with the stop
    s.updated_at = time.time() - 120  # past the TTL

    assert await mgr.sweep_idle_sessions() == 0
    reap.assert_not_called()
    assert index.get("s1") is not None
    await _assert_successor_keeps_marked_launch(mgr, tmp_path, monkeypatch)


def _assert_recovery_kept(mgr: SessionManager, s: Session) -> None:
    """The stop kept the session recoverable, durably and with no stop intent left."""
    row = mgr.db.get_session(s.session_id)
    assert row is not None
    assert s.background_recovery_enabled is True
    assert row["background_recovery_enabled"] == 1 and row["cold_recovery_stop_token"] is None


async def _assert_successor_keeps_marked_launch(
    mgr: SessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restarted bridge (no in-memory marks) still keeps a marked launch's Host.

    The explicit stop left the session dormant; only the mark persisted on the
    indexed launch protects it. A fresh launch of the session is reapable.
    """
    successor = SessionManager(
        mgr.db, session_host_state_dir=str(tmp_path / "hosts"), idle_reap_ttl_seconds=60,
    )
    index = successor._host_index
    assert index is not None
    rec = index.get("s1")
    assert rec is not None and rec.extra.get("unreapable") is True
    s = successor.get_session("s1")
    assert s is not None and s.background_recovery_enabled is False
    s.updated_at = time.time() - 120  # past the TTL
    monkeypatch.setattr(successor, "_rec_host_alive", lambda _rec: True)
    remove = index.remove
    reap = Mock(side_effect=lambda r, _reason: remove(r.session_id))
    monkeypatch.setattr(successor, "_reap_host_record", reap)

    assert await successor.sweep_idle_sessions() == 0
    reap.assert_not_called()
    assert index.get("s1") is not None

    index.remove("s1")  # a fresh launch of the session starts unmarked
    index.register(HostRecord(session_id="s1", port=3, host_pid=3, child_pid=3))
    assert await successor.sweep_idle_sessions() == 1
    reap.assert_called_once()


def _busy_ready_session(
    mgr: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> tuple[Session, AsyncMock, AsyncMock]:
    """An idle local session with a live client and Host; the Host reap is spied."""
    s = _session(mgr, turns=1)
    _host(mgr)
    client = AsyncMock()
    client.is_running = True
    client.adopted_hosted_turn = False
    client.has_active_background_tasks = False
    client.active_background_tasks = []
    s.client = client
    reap = AsyncMock()
    monkeypatch.setattr(mgr, "_reap_launch", reap)
    return s, client, reap


def _start_background_task(client: AsyncMock) -> None:
    client.has_active_background_tasks = True
    client.active_background_tasks = ["bg-1"]


@pytest.mark.asyncio
async def test_reaping_stops_recheck_background_work_under_the_lifecycle_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two disconnect cleanups queue behind the lifecycle lock; work starts while
    # both wait. Both refuse before writing any stop intent.
    mgr = _mgr(tmp_path)
    s, client, reap = _busy_ready_session(mgr, monkeypatch)
    request_stop = Mock(wraps=mgr.db.request_cold_recovery_stop)
    monkeypatch.setattr(mgr.db, "request_cold_recovery_stop", request_stop)
    fenced = asyncio.Event()
    arrivals: list[str] = []

    async def hook(name: str, _context: dict[str, Any]) -> None:
        if name == "stop.fenced":
            arrivals.append(name)
            if len(arrivals) == 2:
                fenced.set()

    agents = [BridgeAgent(mgr, default_agent="test-agent") for _ in range(2)]
    for agent in agents:
        agent._owned_sessions.add("s1")
    await s._lifecycle_lock.acquire()
    uninstall = interleave_points.install(hook)
    try:
        cleanups = [asyncio.create_task(agent.cleanup()) for agent in agents]
        try:
            await asyncio.wait_for(fenced.wait(), 5)  # both passed their first check
            _start_background_task(client)
        finally:
            s._lifecycle_lock.release()
        await asyncio.wait_for(asyncio.gather(*cleanups), 5)  # both refusals caught
    finally:
        uninstall()

    reap.assert_not_awaited()
    request_stop.assert_not_called()
    assert s.client is client and s.status == SessionStatus.IDLE
    _assert_recovery_kept(mgr, s)


@pytest.mark.asyncio
async def test_unflushable_mark_keeps_the_client_and_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Work appears while the reaping stop settles, and its launch cannot be marked:
    # the stop raises before the client (which identifies the work) is detached or
    # dropped, withdraws its own stop intent, and no later sweep or restart reaps it.
    mgr = _mgr(tmp_path)
    s, client, reap = _busy_ready_session(mgr, monkeypatch)

    async def settle(_session: Session) -> None:
        _start_background_task(client)

    monkeypatch.setattr(mgr, "_settle_stopped_turn", settle)
    index, restore_storage = _break_index_storage(mgr, monkeypatch)

    with pytest.raises(LaunchFencePendingError):
        await mgr.stop_session("s1", reap_host=True)

    reap.assert_not_awaited()
    client.session_host_client.detach.assert_not_awaited()
    assert s.client is client and s.status == SessionStatus.IDLE
    _assert_recovery_kept(mgr, s)

    restore_storage()
    monkeypatch.setattr(mgr, "_rec_host_alive", lambda _rec: True)
    s.updated_at = time.time() - 120  # past the TTL
    assert await mgr.sweep_idle_sessions() == 0
    with pytest.raises(SessionBusyError):
        await mgr.stop_session("s1", reap_host=True)
    assert s.client is client and index.get("s1") is not None
    reap.assert_not_awaited()
    await _assert_successor_keeps_recoverable_host(mgr, tmp_path, monkeypatch)


@pytest.mark.asyncio
async def test_unflushable_mark_for_work_found_while_cancelling_keeps_the_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Work that appears while the local turn task is cancelled is also marked before
    # any DETACH: unmarkable, the stop raises with the client and Host untouched.
    mgr = _mgr(tmp_path)
    s, client, reap = _busy_ready_session(mgr, monkeypatch)
    monkeypatch.setattr(mgr, "_settle_stopped_turn", AsyncMock())

    async def turn() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            _start_background_task(client)
            raise

    s._prompt_task = asyncio.create_task(turn())
    await asyncio.sleep(0)  # the turn is running
    _break_index_storage(mgr, monkeypatch)

    with pytest.raises(LaunchFencePendingError):
        await mgr.stop_session("s1", reap_host=True)

    reap.assert_not_awaited()
    client.session_host_client.detach.assert_not_awaited()
    assert s.client is client and s.has_active_background_tasks
    _assert_recovery_kept(mgr, s)


@pytest.mark.asyncio
async def test_cancelled_pre_detach_unreapable_write_restores_recovery_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A cancellation that withdraws the pre-detach mark leaves no stop behind either:
    # the client and Host are kept and recovery is restored, so a restart keeps it.
    mgr = _mgr(tmp_path)
    s, client, reap = _busy_ready_session(mgr, monkeypatch)

    async def settle(_session: Session) -> None:
        _start_background_task(client)

    monkeypatch.setattr(mgr, "_settle_stopped_turn", settle)
    monkeypatch.setattr(
        mgr, "_persist_unreapable", AsyncMock(side_effect=asyncio.CancelledError()),
    )

    with pytest.raises(asyncio.CancelledError):
        await mgr.stop_session("s1", reap_host=True)

    reap.assert_not_awaited()
    client.session_host_client.detach.assert_not_awaited()
    assert s.client is client and s.status == SessionStatus.IDLE
    _assert_recovery_kept(mgr, s)
    await _assert_successor_keeps_recoverable_host(mgr, tmp_path, monkeypatch)


@pytest.mark.asyncio
async def test_unflushable_mark_keeps_an_unsettled_adopted_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A plain stop of an adopted turn that never confirmed it settled must mark its
    # launch first; unflushable, the stop raises with the adopted client still kept.
    mgr = _mgr(tmp_path)
    s, client, _reap = _busy_ready_session(mgr, monkeypatch)
    client.adopted_hosted_turn = True
    client.session_host_client = None  # the Host cannot confirm the turn settled
    index, restore_storage = _break_index_storage(mgr, monkeypatch)

    with pytest.raises(LaunchFencePendingError):
        await mgr.stop_session("s1", reap_host=False)

    assert s.client is client and client.adopted_hosted_turn is True
    assert s.status == SessionStatus.IDLE
    _assert_recovery_kept(mgr, s)

    restore_storage()
    monkeypatch.setattr(mgr, "_rec_host_alive", lambda _rec: True)
    s.updated_at = time.time() - 120  # past the TTL
    assert await mgr.sweep_idle_sessions() == 0
    await _assert_successor_keeps_recoverable_host(mgr, tmp_path, monkeypatch)

    await mgr.stop_session("s1", reap_host=False)  # the retry marks the launch
    assert s.client is None and s.status == SessionStatus.STOPPED
    assert is_unreapable(index.get("s1"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("marked", "reaped"), [(True, 0), (False, 1)])
async def test_idle_reaper_skips_a_marked_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marked: bool, reaped: int,
) -> None:
    # Even with no client left (a stop that marked the launch then failed to commit),
    # the idle reaper of a session with turns never frees a marked launch.
    mgr = _mgr(tmp_path)
    _session(mgr, turns=1)
    _host(mgr, extra={"unreapable": True} if marked else None)
    stop = AsyncMock()
    monkeypatch.setattr(mgr, "stop_session", stop)

    assert await mgr.sweep_idle_sessions() == reaped
    assert stop.await_count == reaped


def _break_index_storage(
    mgr: SessionManager, monkeypatch: pytest.MonkeyPatch,
) -> tuple[HostIndex, Callable[[], None]]:
    """Make every Host index write fail as if its storage were unavailable."""
    index = mgr._host_index
    assert index is not None
    commit = index._commit
    monkeypatch.setattr(index, "_commit", Mock(side_effect=OSError("disk full")))

    def restore() -> None:
        monkeypatch.setattr(index, "_commit", commit)

    return index, restore


async def _assert_successor_keeps_recoverable_host(
    mgr: SessionManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a restart the session is recoverable, not dormant, and its Host is kept."""
    successor = SessionManager(
        mgr.db, session_host_state_dir=str(tmp_path / "hosts"), idle_reap_ttl_seconds=60,
    )
    index = successor._host_index
    assert index is not None and index.get("s1") is not None
    s = successor.get_session("s1")
    assert s is not None and s.background_recovery_enabled is True
    s.updated_at = time.time() - 120  # past the TTL
    monkeypatch.setattr(successor, "_rec_host_alive", lambda _rec: True)
    reap = Mock()
    monkeypatch.setattr(successor, "_reap_host_record", reap)

    assert await successor.sweep_idle_sessions() == 0
    reap.assert_not_called()
    assert index.get("s1") is not None


@pytest.mark.asyncio
async def test_reaping_stop_keeps_host_with_work_found_while_settling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Work appearing after the stop committed cannot refuse it: the Host is
    # detached as not reapable and its launch marked, which outlives a restart.
    mgr = _mgr(tmp_path)
    s, client, reap = _busy_ready_session(mgr, monkeypatch)

    async def settle(_session: Session) -> None:
        _start_background_task(client)

    monkeypatch.setattr(mgr, "_settle_stopped_turn", settle)

    await mgr.stop_session("s1", reap_host=True)

    reap.assert_not_awaited()
    client.session_host_client.detach.assert_awaited_once_with(False)
    assert s.client is None and s.status == SessionStatus.STOPPED
    await _assert_successor_keeps_marked_launch(mgr, tmp_path, monkeypatch)


# -- the unreapable posture and forced stops ---------------------------------


@pytest.mark.asyncio
async def test_marked_launch_is_never_reported_reapable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A marked launch reads as not reapable everywhere: in the STATUS beat, on the
    # stop's DETACH (a legacy-policy Host would otherwise self-reap) and in sweeps.
    mgr = _mgr(tmp_path)
    s, client, reap = _busy_ready_session(mgr, monkeypatch)
    index = mgr._host_index
    assert index is not None
    index.remove("s1")
    _host(mgr, extra={"unreapable": True})
    host = client.session_host_client

    assert mgr._host_reapable(s) is False
    await mgr._notify_host_reapable(s)
    host.send_status.assert_awaited_once_with(False)

    await mgr.stop_session("s1", reap_host=False)

    host.detach.assert_awaited_once_with(False)
    reap.assert_not_awaited()
    assert s.status == SessionStatus.STOPPED and is_unreapable(index.get("s1"))


@pytest.mark.asyncio
async def test_plain_stop_keeps_host_with_work_found_while_settling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Not only a reaping stop: a plain stop that finds work while its turn settles
    # also marks the launch first and detaches it as not reapable.
    mgr = _mgr(tmp_path)
    s, client, reap = _busy_ready_session(mgr, monkeypatch)

    async def settle(_session: Session) -> None:
        _start_background_task(client)

    monkeypatch.setattr(mgr, "_settle_stopped_turn", settle)
    monkeypatch.setattr(mgr, "_rec_host_alive", lambda _rec: True)

    await mgr.stop_session("s1", reap_host=False)

    client.session_host_client.detach.assert_awaited_once_with(False)
    index = mgr._host_index
    assert index is not None and is_unreapable(index.get("s1"))
    assert s.client is None and s.status == SessionStatus.STOPPED
    s.updated_at = time.time() - 120  # past the TTL
    assert await mgr.sweep_idle_sessions() == 0
    reap.assert_not_awaited()
    await _assert_successor_keeps_marked_launch(mgr, tmp_path, monkeypatch)


@pytest.mark.asyncio
async def test_forced_reaping_stop_frees_an_unsettled_adopted_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ``force`` overrides the protection: an adopted turn that cannot confirm it
    # settled is still reaped when the caller forces the reap.
    mgr = _mgr(tmp_path)
    s, client, reap = _busy_ready_session(mgr, monkeypatch)
    client.adopted_hosted_turn = True
    client.session_host_client = None  # the Host cannot confirm the turn settled

    await mgr.stop_session("s1", force=True, reap_host=True)

    reap.assert_awaited_once()
    assert s.status == SessionStatus.STOPPED


# -- work reported during the DETACH, and real reattaches --------------------


@pytest.mark.asyncio
async def test_reaping_stop_keeps_host_with_work_reported_during_detach(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A reaping stop detaches non-reapable (it reaps the Host itself afterwards), so a
    # background task reported while the DETACH is awaited still marks the launch.
    mgr = _mgr(tmp_path)
    _s, client, reap = _busy_ready_session(mgr, monkeypatch)
    detached: list[bool] = []

    async def detach(reapable: bool) -> None:
        detached.append(reapable)
        _start_background_task(client)

    client.session_host_client.detach = AsyncMock(side_effect=detach)

    await mgr.stop_session("s1", reap_host=True)

    assert detached == [False]
    reap.assert_not_awaited()
    index = mgr._host_index
    assert index is not None and is_unreapable(index.get("s1"))
    await _assert_successor_keeps_marked_launch(mgr, tmp_path, monkeypatch)


def _reattachable(
    mgr: SessionManager, monkeypatch: pytest.MonkeyPatch, *, hosted: bool,
) -> tuple[Session, HostRecord]:
    """A stopped session whose live Host a restarted bridge reattaches (I/O faked)."""
    target = (
        SpawnTarget(type="command", spawn_command=["provider", "--stdio"]) if hosted
        else SpawnTarget(type="local", cwd="/tmp/x")
    )
    s = Session("s1", "s1", target)
    s.status, s.acp_session_id, s.turn_count = SessionStatus.STOPPED, "native-1", 1
    mgr._sessions["s1"] = s
    mgr.db.create_session(
        "s1", "s1", None, target.cwd, target.type, "stopped", time.time(),
        acp_session_id="native-1", target_json=target.to_json(),
    )
    extra: dict[str, Any] = (
        {"hosted_transport": "command", "host_process_start": "h", "child_process_start": "c"}
        if hosted else {}
    )
    rec = HostRecord(
        session_id="s1", port=49_998, host_pid=999_970, child_pid=999_971,
        host_version="test", state_file="host.json", created_at=time.time(), nonce="nonce",
        extra=extra,
    )
    index = mgr._host_index
    assert index is not None
    index.register(rec)
    host = AsyncMock()
    host.attach.return_value = SimpleNamespace(
        max_seq=0, child_pid=999_971, preference_receipt=None,
    )
    streams = SimpleNamespace(
        reader=object(), writer=object(), child_exit_code=None, aclose=AsyncMock(),
    )
    monkeypatch.setattr(mgr, "_rec_host_alive", lambda _rec: True)
    monkeypatch.setattr(mgr, "_rec_child_alive", lambda _rec: True)
    monkeypatch.setattr(mgr, "_ensure_forward", AsyncMock())
    monkeypatch.setattr(SessionHostClient, "connect", AsyncMock(return_value=host))
    monkeypatch.setattr(
        "agent_bridge.session_host.acp_adapter.open_acp_streams",
        AsyncMock(return_value=streams),
    )
    real = session_manager.AcpClient

    def adopt(**kwargs: Any) -> Any:
        client: Any = real(**kwargs)
        client.start_streams = AsyncMock()
        return client

    monkeypatch.setattr(session_manager, "AcpClient", adopt)
    return s, rec


@pytest.mark.asyncio
async def test_reattached_local_launch_is_durably_marked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A restart-adopted local agent may run sub-agents this bridge cannot see: the
    # mark is on disk before the client is published, and outlives its settled turn.
    mgr = _mgr(tmp_path)
    s, rec = _reattachable(mgr, monkeypatch, hosted=False)

    assert await mgr._reattach_one(rec, s, new_status=SessionStatus.IDLE)

    reloaded = HostIndex(tmp_path / "hosts" / "index.json")
    assert is_unreapable(reloaded.get("s1"))
    client: Any = s.client
    client.adopted_hosted_turn = False  # its adopted turn settled
    stop = AsyncMock()
    monkeypatch.setattr(mgr, "stop_session", stop)
    agent = BridgeAgent(mgr, default_agent="test-agent")
    agent._owned_sessions.add("s1")
    await agent.cleanup()
    stop.assert_awaited_once_with("s1", reap_host=False)


@pytest.mark.asyncio
async def test_reattach_publishes_nothing_when_the_mark_cannot_be_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    mgr = _mgr(tmp_path)
    s, rec = _reattachable(mgr, monkeypatch, hosted=False)
    _break_index_storage(mgr, monkeypatch)

    with pytest.raises(LaunchFencePendingError):
        await mgr._reattach_one(rec, s, new_status=SessionStatus.IDLE)

    assert s.client is None and s.status == SessionStatus.STOPPED


@pytest.mark.asyncio
async def test_reattached_hosted_command_launch_stays_unmarked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A hosted command transport runs no hidden sub-agents: its settled turn frees it.
    mgr = _mgr(tmp_path)
    s, rec = _reattachable(mgr, monkeypatch, hosted=True)

    assert await mgr._reattach_one(rec, s, new_status=SessionStatus.IDLE)

    index = mgr._host_index
    assert index is not None and not is_unreapable(index.get("s1"))
