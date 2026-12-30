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

    async def is_target_awake(self) -> bool | None:
        return True

    async def list_registrations(self, _sid: str) -> list[HostRegistration]:
        return []

    async def open_tunnel(self, reg: HostRegistration) -> DirectTunnel:
        return DirectTunnel("127.0.0.1", reg.remote_port)

    async def launch(self, *, session_id: str, launch_id: str, **_kw: Any) -> HostRegistration:
        return HostRegistration(session_id, launch_id, 55000, 1234, 1, "boot")

    async def stop_host(self, _reg: HostRegistration) -> bool:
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
