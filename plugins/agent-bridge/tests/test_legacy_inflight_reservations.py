"""Regression tests for observable, reconcilable in-flight legacy workspace reservations (#17850)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI

from agent_bridge.core_v2 import (
    CoreV2SessionFacade,
    RegistrationReconciler,
    SessionEngine,
    SessionRegistryStore,
)
from agent_bridge.core_v2.transports import DirectTunnel, HostRegistration, VenueCapabilities
from agent_bridge.db import Database
from agent_bridge.routes.sessions import router as sessions_router
from agent_bridge.session_manager import (
    RemoteHostRecoveryPendingError,
    Session,
    SessionBusyError,
    SessionConflictError,
    SessionManager,
)
from agent_bridge.session_start_cli import _CallerContext, _SenderPreference, _start_agent_session
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


class _DummyTransport:
    venue_id = "local:dummy"
    capabilities = VenueCapabilities()

    def __init__(self) -> None:
        self._regs: dict[str, list[HostRegistration]] = {}

    async def is_target_awake(self) -> bool | None:
        return True

    async def list_registrations(self, sid: str) -> list[HostRegistration]:
        return list(self._regs.get(sid, ()))

    async def open_tunnel(self, reg: HostRegistration) -> DirectTunnel:
        return DirectTunnel("127.0.0.1", reg.remote_port)

    async def launch(self, *, session_id: str, launch_id: str, **_kw: Any) -> HostRegistration:
        reg = HostRegistration(session_id, launch_id, 55000, 1234, 1, "boot")
        self._regs[session_id] = [reg]
        return reg

    async def stop_host(self, reg: HostRegistration) -> bool:
        self._regs.pop(reg.session_id, None)
        return True


def _make_facade(tmp_path: Path, legacy: Any, *, enabled: bool = True) -> CoreV2SessionFacade:
    reg_store = SessionRegistryStore(tmp_path / "v2.db")
    reconciler = RegistrationReconciler(attach_fn=AsyncMock())
    engine = SessionEngine(
        db_path=tmp_path / "ops.db", reconciler=reconciler, driver_factory=MagicMock(),
    )
    return CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=reg_store,
        transport_factory=lambda _sid, _m: _DummyTransport(),
        enabled=enabled,
    )


def _driver_exec_target(cwd: str = "/workspace") -> SpawnTarget:
    return SpawnTarget(
        type="command",
        cwd=cwd,
        spawn_command=["agent-containers", "exec", "--stdio", "box-1"],
        subdir="apps/sample",
        plugin_policy="isolated",
        venue={"transport": "driver-exec", "workspace_folder": cwd},
    )


class _RunningClient:
    def __init__(self) -> None:
        self.is_running = True
        self.pid = 4242
        self.auto_approve = True
        self._on_permission: Any = None
        self.active_background_tasks: list[str] = []
        self.has_active_background_tasks = False
        self._prompt_in_flight = False

    def pending_ask_user(self) -> list[Any]:
        return []

    async def shutdown(self) -> None:
        self.is_running = False


@pytest.mark.asyncio
async def test_inflight_legacy_start_is_observable_canonical_and_reconciles_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    facade = _make_facade(tmp_path, legacy, enabled=True)

    hosting_entered = asyncio.Event()
    hosting_release = asyncio.Event()
    spawn_entered = asyncio.Event()
    spawn_release = asyncio.Event()
    spawn_calls = 0

    async def _gated_hosting(_target: SpawnTarget, **_kw: Any) -> None:
        hosting_entered.set()
        await hosting_release.wait()

    async def _gated_spawn(_target: Any, **_kw: Any) -> Any:
        nonlocal spawn_calls
        spawn_calls += 1
        spawn_entered.set()
        await spawn_release.wait()
        return MagicMock(proc=MagicMock(pid=4242), pid=4242, alive=True)

    fake_acp = _RunningClient()
    fake_acp.new_session = AsyncMock(return_value="acp-native-1")  # type: ignore[attr-defined]
    fake_acp.stderr_tail = lambda: ""  # type: ignore[attr-defined]

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", _gated_hosting)
    monkeypatch.setattr("agent_bridge.session_start.hostable_locally", lambda _t: False)
    monkeypatch.setattr("agent_bridge.session_manager.spawn", _gated_spawn)
    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", lambda **_kw: fake_acp)
    monkeypatch.setattr("agent_bridge.session_start.start_client", AsyncMock())

    target = _driver_exec_target()
    start_task = asyncio.create_task(
        facade.start_session(target, agent_name="container:box-1", caller_id="wt-caller-1")
    )
    await hosting_entered.wait()

    # Phase A: concurrent start sees canonical conflict ID, NOT unfindable legacy-*.
    with pytest.raises(SessionConflictError) as exc_info:
        await facade.start_session(
            target, agent_name="container:box-1", caller_id="wt-caller-2"
        )
    conflict_sid = exc_info.value.existing_session_id
    assert not conflict_sid.startswith("legacy-")

    # Observable via get_session, list_sessions, busy_sessions, and HTTP status routes.
    obs = facade.get_session(conflict_sid)
    assert obs is not None
    assert obs.session_id == conflict_sid
    assert obs.status == SessionStatus.STARTING
    assert [s.session_id for s in facade.list_sessions()] == [conflict_sid]
    assert conflict_sid in facade.busy_sessions()

    app = FastAPI()
    app.state.session_manager = facade
    app.state.ready = True
    app.include_router(sessions_router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        get_resp = await http.get(f"/api/v1/sessions/{conflict_sid}")
        assert get_resp.status_code == 200
        assert get_resp.json()["status"] == "starting"
        assert get_resp.json()["subdir"] == "apps/sample"
        assert get_resp.json()["plugin_policy"] == "isolated"

        status_resp = await http.get(f"/api/v1/sessions/{conflict_sid}/status")
        assert status_resp.status_code == 200
        assert status_resp.json()["status"] == "starting"
        assert status_resp.json()["quiescent"] is False
        assert "starting" in status_resp.json()["busy_reasons"]

        # Phase A rejects turns/messages with 409 session_starting (never 404 or phantom 202).
        msg_resp = await http.post(
            f"/api/v1/sessions/{conflict_sid}/messages",
            json={"idempotency_key": "k-phase-a", "prompt": "hello"},
        )
        assert msg_resp.status_code == 409
        assert msg_resp.json()["detail"]["code"] == "session_starting"

        turn_resp = await http.post(
            f"/api/v1/sessions/{conflict_sid}/turns",
            json={"prompt": "hello"},
        )
        assert turn_resp.status_code == 409
        assert "session_starting" in turn_resp.json()["detail"]

    # Stop is blocked in Phase A (even with force=True), and end_if_idle rejects non-idle.
    with pytest.raises(SessionBusyError):
        await facade.stop_session(conflict_sid, force=True)
    with pytest.raises(ValueError, match="not idle"):
        await facade.end_session_if_idle(conflict_sid)

    # Replacement against a live reservation must NOT overwrite it.
    with pytest.raises(SessionConflictError) as repl_exc:
        await facade.start_session(
            target,
            agent_name="container:box-1",
            replace_session_id=conflict_sid,
        )
    assert repl_exc.value.existing_session_id == conflict_sid

    # Drain sees Phase A in-flight start and refuses to report clean/drained.
    drain_res = await facade.drain(timeout=0.05, poll=0.01, force=False)
    assert drain_res["drained"] is False
    assert conflict_sid in drain_res.get("in_flight_legacy_starts", [])
    facade.set_draining(False)

    # Start same-session resume while still in Phase A.
    resume_task = asyncio.create_task(facade.resume_session(conflict_sid))
    await asyncio.sleep(0.02)
    assert not resume_task.done()

    # Advance to Phase B (real legacy Session registered as STARTING).
    hosting_release.set()
    await asyncio.wait_for(spawn_entered.wait(), timeout=5.0)
    assert legacy.get_session(conflict_sid) is not None
    assert [s.session_id for s in facade.list_sessions()] == [conflict_sid]
    with pytest.raises(SessionBusyError):
        await facade.stop_session(conflict_sid, force=True)

    # Finish startup; both start_session and same-session resume settle to exact same session.
    spawn_release.set()
    started = await start_task
    resumed = await resume_task
    assert started.session_id == conflict_sid
    assert resumed is started
    assert started.status == SessionStatus.IDLE
    assert spawn_calls == 1

    # Late same-session resume arriving just after settlement also reconciles cleanly.
    resumed_after = await facade.resume_session(conflict_sid)
    assert resumed_after is started
    assert spawn_calls == 1


@pytest.mark.asyncio
async def test_phase_a_failure_and_cancellation_report_409_on_resume_and_free_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    facade = _make_facade(tmp_path, legacy, enabled=True)

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _failing_hosting(_target: SpawnTarget, **_kw: Any) -> None:
        entered.set()
        await release.wait()
        raise RuntimeError("guest policy probe unavailable")

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", _failing_hosting)

    target = _driver_exec_target()
    start_task = asyncio.create_task(
        facade.start_session(target, agent_name="container:box-2", caller_id="wt-1")
    )
    await entered.wait()

    sid = facade.list_sessions()[0].session_id
    resume_during = asyncio.create_task(facade.resume_session(sid))
    await asyncio.sleep(0.02)

    release.set()
    with pytest.raises(RuntimeError, match="guest policy probe unavailable"):
        await start_task

    # Both concurrent and late resume report startup failure (ValueError -> HTTP 409), not 404.
    with pytest.raises(ValueError, match="did not complete startup"):
        await resume_during
    with pytest.raises(ValueError, match="did not complete startup"):
        await facade.resume_session(sid)

    # Workspace key is freed so a fresh create can proceed once hosting succeeds.
    assert not facade._reserved_ws_keys


@pytest.mark.asyncio
async def test_single_owner_end_during_inflight_start_and_unknown_outcome_fence(
    tmp_path: Path,
) -> None:
    started_ev = asyncio.Event()
    cleanup_entered = asyncio.Event()
    cleanup_release = asyncio.Event()
    end_calls = 0
    cancel_count = 0
    fail_first_end = True

    class _SlowLegacy:
        def __init__(self) -> None:
            self.is_draining = False
            self._sessions: dict[str, Any] = {}

        def set_draining(self, value: bool, **_kw: Any) -> None:
            self.is_draining = bool(value)

        def get_session(self, sid: str, **_kw: Any) -> Any:
            return self._sessions.get(sid)

        def list_sessions(self) -> list[Any]:
            return list(self._sessions.values())

        def busy_sessions(self) -> list[str]:
            return []

        @property
        def live_host_count(self) -> int:
            return 0

        async def start_session(
            self, target: SpawnTarget, *, creation_session_id: str | None = None, **kw: Any
        ) -> Any:
            nonlocal cancel_count
            sid = creation_session_id or "unexpected"
            sess = Session(sid, "calm-cedar", target, kw.get("agent_name"), preserve_target=True)
            sess.status = SessionStatus.STARTING
            self._sessions[sid] = sess
            started_ev.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancel_count += 1
                sess.status = SessionStatus.FAILED
                cleanup_entered.set()
                await cleanup_release.wait()
                raise

        async def end_session(self, sid: str, **_kw: Any) -> None:
            nonlocal end_calls, fail_first_end
            end_calls += 1
            if fail_first_end:
                fail_first_end = False
                raise RemoteHostRecoveryPendingError("remote host retirement unconfirmed")
            self._sessions.pop(sid, None)

        async def drain(self, **_kw: Any) -> dict[str, Any]:
            return {"drained": True, "clean": True}

    legacy = _SlowLegacy()
    facade = _make_facade(tmp_path, legacy, enabled=True)
    target = _driver_exec_target()

    start_task = asyncio.create_task(
        facade.start_session(target, agent_name="container:box-3")
    )
    await started_ev.wait()
    sid = legacy.list_sessions()[0].session_id

    # Two concurrent DELETEs: cancel startup once; cancelling caller 1 must not abort teardown.
    end_1 = asyncio.create_task(facade.end_session(sid))
    await cleanup_entered.wait()
    end_2 = asyncio.create_task(facade.end_session(sid))
    await asyncio.sleep(0.02)
    assert cancel_count == 1

    # Resume while DELETE is active must refuse rather than succeed.
    with pytest.raises(ValueError, match="being ended"):
        await facade.resume_session(sid)

    end_1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await end_1

    # Release cleanup: first legacy end_session raises RemoteHostRecoveryPendingError.
    cleanup_release.set()
    with pytest.raises(asyncio.CancelledError):
        await start_task
    with pytest.raises(RemoteHostRecoveryPendingError):
        await end_2
    assert end_calls == 1
    # Unknown-outcome fence keeps the workspace reservation locked against parallel creates!
    with pytest.raises(SessionConflictError) as fence_exc:
        await facade.start_session(target, agent_name="container:box-3")
    assert fence_exc.value.existing_session_id == sid

    # Retrying end_session succeeds once remote retirement confirms, releasing the workspace.
    await facade.end_session(sid)
    assert end_calls == 2
    assert not facade._reserved_ws_keys


@pytest.mark.asyncio
async def test_existing_legacy_occupant_conflicts_immediately_without_reserving(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    facade = _make_facade(tmp_path, legacy, enabled=True)

    target = _driver_exec_target()
    existing = Session("leg-existing-1", "bold-ridge", target, "container:box-4", preserve_target=True)
    existing.status = SessionStatus.IDLE
    existing.acp_session_id = "acp-existing"
    legacy._sessions[existing.session_id] = existing

    hosting_called = False

    async def _fail_if_called(_target: SpawnTarget, **_kw: Any) -> None:
        nonlocal hosting_called
        hosting_called = True

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", _fail_if_called)

    with pytest.raises(SessionConflictError) as exc_info:
        await facade.start_session(target, agent_name="container:box-4")
    assert exc_info.value.existing_session_id == "leg-existing-1"
    assert not hosting_called
    assert not facade._reserved_ws_keys


def test_cli_conflict_does_not_recurse_on_missing_status_and_forwards_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.client import BridgeClientError

    conflict = BridgeClientError(
        409,
        {
            "error": "session_conflict",
            "existing_session_id": "missing-sid",
            "agent_name": "container:box-5",
        },
    )

    class _MissingStatusClient:
        def __init__(self) -> None:
            self.start_calls = 0
            self.end_calls = 0

        def daemon_supports(self, _v: int) -> bool:
            return True

        def list_sessions(self) -> list[dict[str, Any]]:
            return []

        def start_session(self, **_kw: Any) -> dict[str, Any]:
            self.start_calls += 1
            raise conflict

        def get_session(self, _sid: str) -> dict[str, Any]:
            raise BridgeClientError(404, "not found")

        def end_session(self, _sid: str) -> None:
            self.end_calls += 1

    missing_client = _MissingStatusClient()
    with pytest.raises(BridgeClientError) as exc_info:
        _start_agent_session(
            missing_client,
            "container:box-5",
            subdir="apps/sample",
            plugin_policy="isolated",
            sender_preference=_SenderPreference("container:box-5", None),
            caller_context=_CallerContext("container:box-5", "wt-1", None, None),
        )
    assert exc_info.value is conflict
    assert missing_client.start_calls == 1
    assert missing_client.end_calls == 0

    class _FailedIncumbentClient:
        def __init__(self) -> None:
            self.starts: list[dict[str, Any]] = []
            self.ended: list[str] = []

        def daemon_supports(self, _v: int) -> bool:
            return True

        def list_sessions(self) -> list[dict[str, Any]]:
            return []

        def start_session(self, **kw: Any) -> dict[str, Any]:
            self.starts.append(kw)
            if len(self.starts) == 1:
                raise BridgeClientError(
                    409,
                    {
                        "error": "session_conflict",
                        "existing_session_id": "failed-sid",
                        "agent_name": "container:box-5",
                    },
                )
            return {"session_id": "fresh-sid", "name": "keen-spark"}

        def get_session(self, sid: str) -> dict[str, Any]:
            if sid == "failed-sid":
                return {"session_id": sid, "status": "failed"}
            return {"session_id": sid, "status": "idle"}

        def end_session(self, sid: str) -> None:
            self.ended.append(sid)

    monkeypatch.setattr("agent_bridge.__main__._wait_for_idle", lambda *_a, **_kw: None)
    retry_client = _FailedIncumbentClient()
    sid = _start_agent_session(
        retry_client,
        "container:box-5",
        subdir="apps/sample",
        plugin_policy="isolated",
        sender_preference=_SenderPreference("container:box-5", None),
        caller_context=_CallerContext("container:box-5", "wt-1", None, None),
    )
    assert sid == "fresh-sid"
    assert retry_client.ended == ["failed-sid"]
    assert len(retry_client.starts) == 2
    assert retry_client.starts[1]["subdir"] == "apps/sample"
    assert retry_client.starts[1]["plugin_policy"] == "isolated"


@pytest.mark.asyncio
async def test_v2_create_rejects_inflight_legacy_session_id_across_workspaces(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    facade = _make_facade(tmp_path, legacy, enabled=True)

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _gated_hosting(_target: SpawnTarget, **_kw: Any) -> None:
        entered.set()
        await release.wait()

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", _gated_hosting)
    monkeypatch.setattr("agent_bridge.core_v2.facade.supports_core_v2_target", lambda t, **_kw: t is not None and t.type == "local")

    legacy_target = _driver_exec_target()
    start_task = asyncio.create_task(
        facade.start_session(legacy_target, agent_name="container:box-cross", session_id="shared-sid-1")
    )
    await entered.wait()

    other_ws = tmp_path / "other-ws"
    other_ws.mkdir()
    v2_target = SpawnTarget(type="local", cwd=str(other_ws), explicit_cwd=True)

    # Rejected before effects (start_session v2 path) AND at _register_prepared_session.
    with pytest.raises(ValueError, match="already owned by an in-flight legacy start"):
        await facade.start_session(v2_target, session_id="shared-sid-1", use_core_v2=True)
    with pytest.raises(ValueError, match="already owned by legacy manager"):
        await facade._register_prepared_session("shared-sid-1", {"target": {}}, str(other_ws))

    assert facade._registry.get("shared-sid-1") is None
    assert facade.get_session("shared-sid-1") is not None

    start_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start_task


@pytest.mark.asyncio
async def test_resume_during_pending_stop_of_recent_legacy_session_queues_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    facade = _make_facade(tmp_path, legacy, enabled=True)

    async def _allow_hosting(*_a: Any, **_kw: Any) -> None:
        return None

    fake_acp = _RunningClient()
    fake_acp.new_session = AsyncMock(return_value="acp-stop-race")  # type: ignore[attr-defined]
    fake_acp.stderr_tail = lambda: ""  # type: ignore[attr-defined]

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", _allow_hosting)
    monkeypatch.setattr("agent_bridge.session_start.hostable_locally", lambda _t: False)
    monkeypatch.setattr(
        "agent_bridge.session_manager.spawn",
        AsyncMock(return_value=MagicMock(proc=MagicMock(pid=5151), pid=5151, alive=True)),
    )
    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", lambda **_kw: fake_acp)
    monkeypatch.setattr("agent_bridge.session_start.start_client", AsyncMock())

    session = await facade.start_session(_driver_exec_target(), agent_name="container:box-stop")
    assert session.status == SessionStatus.IDLE

    stop_fenced = asyncio.Event()
    stop_release = asyncio.Event()
    orig_quiesce = legacy._quiesce_session

    async def _gated_quiesce(sess: Any, **kw: Any) -> bool:
        stop_fenced.set()
        await stop_release.wait()
        return await orig_quiesce(sess, **kw)

    monkeypatch.setattr(legacy, "_quiesce_session", _gated_quiesce)
    legacy_resume_called = asyncio.Event()
    orig_resume = legacy._resume_session_admitted

    async def _observed_resume(*a: Any, **kw: Any) -> Any:
        legacy_resume_called.set()
        return await orig_resume(*a, **kw)

    monkeypatch.setattr(legacy, "_resume_session_admitted", _observed_resume)
    monkeypatch.setattr(
        "agent_bridge.hosting_policy.require_session_hosting",
        AsyncMock(return_value=MagicMock()),
    )

    stop_task = asyncio.create_task(facade.stop_session(session.session_id))
    await asyncio.wait_for(stop_fenced.wait(), timeout=5.0)

    # Resume arriving while stop is active must NOT take the live-IDLE shortcut; it must queue!
    resumed = await facade.resume_session(session.session_id)
    assert getattr(resumed, "resume_queued", False) is True

    stop_release.set()
    await stop_task
    await asyncio.wait_for(legacy_resume_called.wait(), timeout=5.0)
    pending = getattr(session, "_queued_resume_task", None)
    if pending is not None and not pending.done():
        pending.cancel()
        with pytest.raises((asyncio.CancelledError, Exception)):
            await pending


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_stage", ["pre_connect", "post_connect"])
async def test_container_start_cancellation_pre_and_post_connect_ownership_and_teardown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cancel_stage: str,
) -> None:
    db = Database(tmp_path / "sessions.db")
    mgr = SessionManager(db)

    claimed: list[tuple[str, str]] = []
    released: list[tuple[str, str]] = []

    def _fake_claim(name: str, owner: str) -> tuple[str, str]:
        claimed.append((name, owner))
        return ("ok", "")

    def _fake_release(name: str, owner: str) -> bool:
        released.append((name, owner))
        return True

    stage_entered = asyncio.Event()

    async def _ensure_ready(_ct: dict[str, Any]) -> None:
        if cancel_stage == "pre_connect":
            stage_entered.set()
            await asyncio.Future()

    async def _prepare_host(_ct: dict[str, Any], _port: Any) -> dict[str, Any]:
        return {
            "ssh": {"host": "127.0.0.1", "port": 2222, "user": "vscode"},
            "state_command": ["true"],
            "workspace_folder": "/workspace",
            "remote_env": {},
        }

    async def _connect_host(*_a: Any, **_kw: Any) -> tuple[Any, str]:
        stage_entered.set()
        await asyncio.Future()
        raise AssertionError("unreachable")

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr("agent_bridge.session_manager._claim_container", _fake_claim)
    monkeypatch.setattr("agent_bridge.session_manager._release_container_claim", _fake_release)
    monkeypatch.setattr("agent_bridge.session_host.container_transport.ensure_container_ready", _ensure_ready)
    monkeypatch.setattr("agent_bridge.session_host.container_transport.prepare_container_session_host", _prepare_host)
    monkeypatch.setattr("agent_bridge.session_host.container_transport.cleanup_container_session_host", AsyncMock(return_value=True))
    monkeypatch.setattr("agent_bridge.session_host.container_transport.build_container_spawner", lambda *_a, **_kw: MagicMock(transport=MagicMock()))
    monkeypatch.setattr("agent_bridge.venue_plugins.resolve_controller_cwd", AsyncMock(return_value=None))
    monkeypatch.setattr("agent_bridge.session_start._container_remote_child_argv", lambda *_a, **_kw: ["copilot", "--acp"])
    monkeypatch.setattr(mgr, "_acquire_container_lock", lambda sid, name: mgr._container_lock_sessions.__setitem__(sid, name))
    monkeypatch.setattr(mgr, "_connect_via_session_host", _connect_host)

    target = SpawnTarget(
        type="command",
        cwd="/workspace",
        container={"name": "box-cancel", "workspace_folder": "/workspace"},
        caller_worktree="wt-owner",
    )
    start_task = asyncio.create_task(
        mgr.start_session(target, agent_name="container:box-cancel", caller_id="wt-owner", creation_session_id=f"c-{cancel_stage}")
    )
    await asyncio.wait_for(stage_entered.wait(), timeout=5.0)
    start_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start_task

    sid = f"c-{cancel_stage}"
    sess = mgr.get_session(sid)
    assert sess is not None
    assert sess.status == SessionStatus.FAILED
    assert claimed == [("box-cancel", "wt-owner")]

    if cancel_stage == "pre_connect":
        assert sid not in mgr._container_lock_sessions
        assert released == [("box-cancel", "wt-owner")]
        assert (sess.target.container or {}).get("launch_pending_session_id") is None
    else:
        assert sid in mgr._container_lock_sessions
        assert released == []
        assert (sess.target.container or {}).get("launch_pending_session_id") == sid

        # Inconclusive teardown must retain session and lock fence.
        async def _inconclusive_recover(**_kw: Any) -> int:
            mgr._remote_recovery_inconclusive.add(sid)
            return 0

        monkeypatch.setattr(mgr, "_recover_remote_host_records", _inconclusive_recover)
        with pytest.raises(RemoteHostRecoveryPendingError):
            await mgr.end_session(sid)
        assert mgr.get_session(sid) is not None
        assert sid in mgr._container_lock_sessions
        assert (sess.target.container or {}).get("launch_pending_session_id") == sid

        # Confirmed teardown (clean recovery probe with no remote host) clears fence and lock.
        monkeypatch.setattr(mgr, "_recover_remote_host_records", AsyncMock(return_value=0))
        await mgr.end_session(sid)
        assert mgr.get_session(sid) is None
        assert sid not in mgr._container_lock_sessions


@pytest.mark.asyncio
async def test_unguarded_legacy_start_rejects_inflight_explicit_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    facade = _make_facade(tmp_path, legacy, enabled=True)

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _gated_hosting(_target: SpawnTarget, **_kw: Any) -> None:
        entered.set()
        await release.wait()

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", _gated_hosting)

    start_task = asyncio.create_task(
        facade.start_session(_driver_exec_target(), agent_name="container:box-id", session_id="dup-id-1")
    )
    await entered.wait()

    local_target = SpawnTarget(type="local", cwd=str(tmp_path), explicit_cwd=True)
    with pytest.raises(ValueError, match="already exists or is starting"):
        await facade.start_session(
            local_target, creation_session_id="dup-id-1", use_core_v2=False,
        )

    start_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start_task


@pytest.mark.asyncio
async def test_external_cancellation_retains_fence_and_delete_does_not_double_cancel(
    tmp_path: Path,
) -> None:
    started_ev = asyncio.Event()
    cleanup_entered = asyncio.Event()
    cleanup_release = asyncio.Event()
    cancel_count = 0

    class _RetainingLegacy:
        def __init__(self) -> None:
            self.is_draining = False
            self._sessions: dict[str, Any] = {}
            self._container_lock_sessions: dict[str, str] = {}

        def set_draining(self, value: bool, **_kw: Any) -> None:
            self.is_draining = bool(value)

        def get_session(self, sid: str, **_kw: Any) -> Any:
            return self._sessions.get(sid)

        def list_sessions(self) -> list[Any]:
            return list(self._sessions.values())

        def busy_sessions(self) -> list[str]:
            return []

        @property
        def live_host_count(self) -> int:
            return 0

        async def start_session(
            self, target: SpawnTarget, *, creation_session_id: str | None = None, **kw: Any
        ) -> Any:
            nonlocal cancel_count
            sid = creation_session_id or "unexpected"
            sess = Session(sid, "calm-cedar", target, kw.get("agent_name"), preserve_target=True)
            sess.status = SessionStatus.STARTING
            self._sessions[sid] = sess
            self._container_lock_sessions[sid] = "box-ext"
            started_ev.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancel_count += 1
                sess.status = SessionStatus.FAILED
                cleanup_entered.set()
                await cleanup_release.wait()
                raise

        async def end_session(self, sid: str, **_kw: Any) -> None:
            self._container_lock_sessions.pop(sid, None)
            self._sessions.pop(sid, None)

        async def drain(self, **_kw: Any) -> dict[str, Any]:
            return {"drained": True, "clean": True}

    legacy = _RetainingLegacy()
    facade = _make_facade(tmp_path, legacy, enabled=True)
    target = SpawnTarget(
        type="command",
        cwd="/workspace",
        container={"name": "box-ext", "workspace_folder": "/workspace"},
        subdir="apps/sample",
        plugin_policy="isolated",
    )

    # Case 1: external cancellation during cleanup followed by DELETE must NOT double-cancel.
    start_task = asyncio.create_task(facade.start_session(target, agent_name="container:box-ext"))
    await started_ev.wait()
    sid = legacy.list_sessions()[0].session_id

    start_task.cancel()
    await cleanup_entered.wait()
    assert cancel_count == 1

    end_task = asyncio.create_task(facade.end_session(sid))
    await asyncio.sleep(0.02)
    assert cancel_count == 1

    cleanup_release.set()
    with pytest.raises(asyncio.CancelledError):
        await start_task
    await end_task
    assert not facade._reserved_ws_keys

    # Case 2: external cancellation finishes with retained container fence -> reservation stays held!
    started_ev.clear()
    cleanup_entered.clear()
    cleanup_release.set()
    start_task2 = asyncio.create_task(facade.start_session(target, agent_name="container:box-ext"))
    await started_ev.wait()
    sid2 = legacy.list_sessions()[0].session_id
    start_task2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start_task2

    with pytest.raises(SessionConflictError) as exc_info:
        await facade.start_session(target, agent_name="container:box-ext")
    assert exc_info.value.existing_session_id == sid2

    await facade.end_session(sid2)
    assert not facade._reserved_ws_keys


@pytest.mark.asyncio
async def test_live_resume_reconciliation_enforces_post_startup_hosting_denial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from repository_policy import AgentHostingDenied

    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    facade = _make_facade(tmp_path, legacy, enabled=True)

    allow = True

    async def _policy(_target: SpawnTarget, **_kw: Any) -> None:
        if not allow:
            raise AgentHostingDenied("expose_agent: false")

    fake_acp = _RunningClient()
    fake_acp.new_session = AsyncMock(return_value="acp-deny-1")  # type: ignore[attr-defined]
    fake_acp.stderr_tail = lambda: ""  # type: ignore[attr-defined]

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", _policy)
    monkeypatch.setattr("agent_bridge.session_start.hostable_locally", lambda _t: False)
    monkeypatch.setattr(
        "agent_bridge.session_manager.spawn",
        AsyncMock(return_value=MagicMock(proc=MagicMock(pid=6161), pid=6161, alive=True)),
    )
    monkeypatch.setattr("agent_bridge.session_manager.AcpClient", lambda **_kw: fake_acp)
    monkeypatch.setattr("agent_bridge.session_start.start_client", AsyncMock())

    session = await facade.start_session(_driver_exec_target(), agent_name="container:box-deny")
    assert session.status == SessionStatus.IDLE

    allow = False
    with pytest.raises(AgentHostingDenied, match="expose_agent: false"):
        await facade.resume_session(session.session_id)


@pytest.mark.asyncio
async def test_concurrent_matching_key_v2_create_converges_while_distinct_conflicts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    reg_store = SessionRegistryStore(tmp_path / "v2.db")
    class _FakeAttachment:
        client = MagicMock(close=AsyncMock())
        hello = MagicMock(child_pid=7777, max_seq=0)

    reconciler = RegistrationReconciler(attach_fn=AsyncMock(return_value=_FakeAttachment()))

    class _FakeDriver:
        def __init__(self, _connected: Any, **_kw: Any) -> None:
            self.acp_client = None
            self.last_acked = 0

        async def connect(self, **_kw: Any) -> str:
            return "acp-v2-keyed"

        async def close(self) -> None:
            return None

    tr = _DummyTransport()
    engine = SessionEngine(
        db_path=tmp_path / "ops.db",
        reconciler=reconciler,
        driver_factory=lambda connected: _FakeDriver(connected),  # type: ignore[arg-type,return-value]
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=reg_store,
        transport_factory=lambda _sid, _m: tr,
        enabled=True,
    )

    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def _gated_hosting(_target: SpawnTarget, **_kw: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            await release.wait()

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", _gated_hosting)
    monkeypatch.setattr("agent_bridge.core_v2.facade.supports_core_v2_target", lambda *_a, **_kw: True)

    target = SpawnTarget(type="command", cwd=str(tmp_path), spawn_command=["echo", "acp"])
    t1 = asyncio.create_task(
        facade.start_session(target, agent_name="singleton-v2", dedup_key="same-key")
    )
    await entered.wait()

    # Distinct unkeyed create still conflicts with live reservation.
    with pytest.raises(SessionConflictError):
        await facade.start_session(target, agent_name="singleton-v2")

    # Concurrent matching-key create converges to the exact same session ID without conflict.
    t2 = asyncio.create_task(
        facade.start_session(target, agent_name="singleton-v2", dedup_key="same-key")
    )
    await asyncio.sleep(0.02)
    release.set()
    s1, s2 = await asyncio.gather(t1, t2)
    assert s1.session_id == s2.session_id


@pytest.mark.asyncio
async def test_managed_message_replays_accepted_receipt_during_delete_while_rejecting_new(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    facade = _make_facade(tmp_path, legacy, enabled=True)

    spawn_entered = asyncio.Event()
    cleanup_entered = asyncio.Event()
    cleanup_release = asyncio.Event()

    async def _gated_spawn(_target: Any, **_kw: Any) -> Any:
        spawn_entered.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cleanup_entered.set()
            await cleanup_release.wait()
            raise

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", AsyncMock())
    monkeypatch.setattr("agent_bridge.session_start.hostable_locally", lambda _t: False)
    monkeypatch.setattr("agent_bridge.session_manager.spawn", _gated_spawn)

    start_task = asyncio.create_task(
        facade.start_session(_driver_exec_target(), agent_name="container:box-msg")
    )
    await asyncio.wait_for(spawn_entered.wait(), timeout=5.0)
    sid = legacy.list_sessions()[0].session_id

    app = FastAPI()
    app.state.session_manager = facade
    app.state.ready = True
    app.include_router(sessions_router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        # Phase B (registered STARTING): first message is durably accepted (202).
        r1 = await http.post(
            f"/api/v1/sessions/{sid}/messages",
            json={"idempotency_key": "k-replay", "prompt": "first"},
        )
        assert r1.status_code == 202
        assert r1.json()["duplicate"] is False

        # Start DELETE (sets cancel_requested=True while cleanup is in flight).
        end_task = asyncio.create_task(facade.end_session(sid))
        await asyncio.wait_for(cleanup_entered.wait(), timeout=5.0)

        # Retry of the ALREADY-accepted key replays its receipt (202 duplicate=True)!
        r_dup = await http.post(
            f"/api/v1/sessions/{sid}/messages",
            json={"idempotency_key": "k-replay", "prompt": "first"},
        )
        assert r_dup.status_code == 202
        assert r_dup.json()["duplicate"] is True

        # Brand-new message during teardown is rejected with 409 session_teardown_active!
        r_new = await http.post(
            f"/api/v1/sessions/{sid}/messages",
            json={"idempotency_key": "k-new", "prompt": "second"},
        )
        assert r_new.status_code == 409
        assert r_new.json()["detail"]["code"] == "session_teardown_active"

    cleanup_release.set()
    with pytest.raises(asyncio.CancelledError):
        await start_task
    await end_task


@pytest.mark.asyncio
async def test_cancelling_first_matching_key_v2_starter_retains_reservation_for_second(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    reg_store = SessionRegistryStore(tmp_path / "v2.db")

    class _FakeAttachment:
        client = MagicMock(close=AsyncMock())
        hello = MagicMock(child_pid=8888, max_seq=0)

    reconciler = RegistrationReconciler(attach_fn=AsyncMock(return_value=_FakeAttachment()))

    class _FakeDriver:
        def __init__(self, _connected: Any, **_kw: Any) -> None:
            self.acp_client = None
            self.last_acked = 0

        async def connect(self, **_kw: Any) -> str:
            return "acp-v2-refcount"

        async def close(self) -> None:
            return None

    tr = _DummyTransport()
    engine = SessionEngine(
        db_path=tmp_path / "ops.db",
        reconciler=reconciler,
        driver_factory=lambda connected: _FakeDriver(connected),  # type: ignore[arg-type,return-value]
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=reg_store,
        transport_factory=lambda _sid, _m: tr,
        enabled=True,
    )

    first_entered = asyncio.Event()
    second_entered = asyncio.Event()
    second_release = asyncio.Event()
    calls = 0

    async def _gated_hosting(_target: SpawnTarget, **_kw: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_entered.set()
            await asyncio.Future()
        elif calls == 2:
            second_entered.set()
            await second_release.wait()

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", _gated_hosting)
    monkeypatch.setattr("agent_bridge.core_v2.facade.supports_core_v2_target", lambda *_a, **_kw: True)

    target = SpawnTarget(type="command", cwd=str(tmp_path), spawn_command=["echo", "acp"])
    t1 = asyncio.create_task(
        facade.start_session(target, agent_name="singleton-v2-rc", dedup_key="same-rc-key")
    )
    await first_entered.wait()

    t2 = asyncio.create_task(
        facade.start_session(target, agent_name="singleton-v2-rc", dedup_key="same-rc-key")
    )
    await second_entered.wait()

    # Local legacy start must NOT reuse the in-flight v2 session_id either.
    reserved_v2_sid = next(iter(facade._reserved_ws_keys.values()))
    local_target = SpawnTarget(type="local", cwd=str(tmp_path), explicit_cwd=True)
    with pytest.raises(ValueError, match="already exists or is starting"):
        await facade.start_session(
            local_target, creation_session_id=reserved_v2_sid, use_core_v2=False,
        )

    # Cancel Starter 1 while Starter 2 is still in preflight: reservation MUST stay held!
    t1.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t1

    with pytest.raises(SessionConflictError) as exc_info:
        await facade.start_session(target, agent_name="singleton-v2-rc", dedup_key="other-key")
    assert exc_info.value.existing_session_id == reserved_v2_sid

    second_release.set()
    s2 = await t2
    assert s2.session_id == reserved_v2_sid
    assert not facade._reserved_ws_keys


@pytest.mark.asyncio
async def test_settled_container_start_releases_reservation_and_supports_same_task_and_if_idle_end(
    tmp_path: Path,
) -> None:
    class _SettledContainerLegacy:
        def __init__(self) -> None:
            self.is_draining = False
            self._sessions: dict[str, Any] = {}
            self._container_lock_sessions: dict[str, str] = {}
            self.busy = False

        def set_draining(self, value: bool, **_kw: Any) -> None:
            self.is_draining = bool(value)

        def get_session(self, sid: str, **_kw: Any) -> Any:
            return self._sessions.get(sid)

        def list_sessions(self) -> list[Any]:
            return list(self._sessions.values())

        def busy_sessions(self) -> list[str]:
            return []

        @property
        def live_host_count(self) -> int:
            return 0

        async def start_session(
            self, target: SpawnTarget, *, creation_session_id: str | None = None, **kw: Any
        ) -> Any:
            sid = creation_session_id or "unexpected"
            sess = Session(sid, "bright-brook", target, kw.get("agent_name"), preserve_target=True)
            sess.status = SessionStatus.IDLE
            sess.client = _RunningClient()  # type: ignore[assignment]
            sess.acp_session_id = "acp-settled"
            self._sessions[sid] = sess
            self._container_lock_sessions[sid] = "box-settled"
            return sess

        async def end_session(self, sid: str, *, force: bool = False, **_kw: Any) -> None:
            if self.busy and not force:
                raise SessionBusyError(sid, ["bg-agent"])
            self._container_lock_sessions.pop(sid, None)
            self._sessions.pop(sid, None)

        async def end_session_if_idle(self, sid: str, *, force: bool = False, **_kw: Any) -> None:
            await self.end_session(sid, force=force)

        async def drain(self, **_kw: Any) -> dict[str, Any]:
            return {"drained": True, "clean": True}

    legacy = _SettledContainerLegacy()
    facade = _make_facade(tmp_path, legacy, enabled=True)
    target = SpawnTarget(
        type="command",
        cwd="/workspace",
        container={"name": "box-settled", "workspace_folder": "/workspace"},
        subdir="apps/sample",
        plugin_policy="isolated",
    )

    # Successful container start holds container lock normally, NOT an in-flight reservation.
    sess = await facade.start_session(target, agent_name="container:box-settled")
    assert not facade._reserved_ws_keys
    assert sess.session_id in legacy._container_lock_sessions

    # Same-task end_session_if_idle succeeds cleanly and allows subsequent creates.
    await facade.end_session_if_idle(sess.session_id)
    assert facade.get_session(sess.session_id) is None
    assert not facade._reserved_ws_keys

    # For a retained FAILED fence whose end_session raises SessionBusyError, cancel_requested resets.
    sess2 = await facade.start_session(target, agent_name="container:box-settled")
    sess2.status = SessionStatus.FAILED
    from agent_bridge.core_v2.legacy_inflight import InFlightLegacyStart, _in_flight_map

    done_ev = asyncio.Event()
    done_ev.set()
    entry = InFlightLegacyStart(
        session_id=sess2.session_id,
        ws_key=("agent", "container:box-settled"),
        placeholder=sess2,
        task=None,
        done=done_ev,
    )
    _in_flight_map(facade)[sess2.session_id] = entry
    facade._reserved_ws_keys[entry.ws_key] = sess2.session_id

    legacy.busy = True
    with pytest.raises(SessionBusyError):
        await facade.end_session(sess2.session_id, force=False)
    assert entry.cancel_requested is False

    legacy.busy = False
    await facade.end_session_if_idle(sess2.session_id)
    assert not facade._reserved_ws_keys
    assert sess2.session_id not in _in_flight_map(facade)


@pytest.mark.asyncio
async def test_drain_refreshes_legacy_accounting_when_inflight_start_settles_mid_drain(
    tmp_path: Path,
) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    class _DrainingLegacy:
        def __init__(self) -> None:
            self.is_draining = False
            self._sessions: dict[str, Any] = {}
            self.drain_calls = 0

        def set_draining(self, value: bool, **_kw: Any) -> None:
            self.is_draining = bool(value)

        def get_session(self, sid: str, **_kw: Any) -> Any:
            return self._sessions.get(sid)

        def list_sessions(self) -> list[Any]:
            return list(self._sessions.values())

        def busy_sessions(self) -> list[str]:
            return []

        @property
        def live_host_count(self) -> int:
            return len(self._sessions)

        async def start_session(
            self, target: SpawnTarget, *, creation_session_id: str | None = None, **kw: Any
        ) -> Any:
            sid = creation_session_id or "unexpected"
            entered.set()
            await release.wait()
            sess = Session(sid, "calm-forge", target, kw.get("agent_name"), preserve_target=True)
            sess.status = SessionStatus.RUNNING
            self._sessions[sid] = sess
            return sess

        async def drain(self, **_kw: Any) -> dict[str, Any]:
            self.drain_calls += 1
            if not self._sessions:
                return {"drained": True, "clean": True, "busy": []}
            return {"drained": False, "clean": False, "busy": list(self._sessions)}

    legacy = _DrainingLegacy()
    facade = _make_facade(tmp_path, legacy, enabled=True)
    start_task = asyncio.create_task(
        facade.start_session(_driver_exec_target(), agent_name="container:box-drain")
    )
    await entered.wait()

    async def _release_soon() -> None:
        await asyncio.sleep(0.03)
        release.set()

    rel_task = asyncio.create_task(_release_soon())
    result = await facade.drain(timeout=1.0, poll=0.01, force=False)
    await rel_task
    started = await start_task

    assert legacy.drain_calls == 2
    assert result["drained"] is False
    assert result["clean"] is False
    assert started.session_id in result["busy"]


@pytest.mark.asyncio
async def test_unguarded_legacy_explicit_id_blocks_concurrent_v2_and_legacy_starts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    facade = _make_facade(tmp_path, legacy, enabled=True)

    entered = asyncio.Event()
    release = asyncio.Event()

    async def _gated_hosting(_target: SpawnTarget, **_kw: Any) -> None:
        entered.set()
        await release.wait()

    monkeypatch.setattr("agent_bridge.hosting_policy.require_target_hosting", _gated_hosting)
    monkeypatch.setattr(
        "agent_bridge.core_v2.facade.supports_core_v2_target",
        lambda t, **_kw: t is not None and t.subdir is None,
    )

    local_subdir = SpawnTarget(type="local", cwd=str(tmp_path), explicit_cwd=True, subdir="apps/a")
    start_task = asyncio.create_task(
        facade.start_session(local_subdir, creation_session_id="local-explicit-1")
    )
    await entered.wait()

    v2_target = SpawnTarget(type="local", cwd=str(tmp_path), explicit_cwd=True)
    with pytest.raises(ValueError, match="already owned by an in-flight legacy start"):
        await facade.start_session(v2_target, session_id="local-explicit-1", use_core_v2=True)
    with pytest.raises(ValueError, match="already exists or is starting"):
        await facade.start_session(local_subdir, creation_session_id="local-explicit-1")

    start_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start_task




