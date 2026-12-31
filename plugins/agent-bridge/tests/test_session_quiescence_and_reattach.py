"""Reproduction and regression tests for Bridge quiescence, async work, and startup-reattach durability."""

from __future__ import annotations

import contextlib
import types
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from acp.schema import ToolCallProgress, ToolCallStart
from fastapi import FastAPI

from agent_bridge.acp_client import AcpClient
from agent_bridge.core_v2.actor_types import SessionState
from agent_bridge.core_v2.adopted_reconcile import inspect_adopted_hosts_due
from agent_bridge.core_v2.engine import SessionEngine
from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.core_v2.reconciler import ConnectedHost, RegistrationReconciler
from agent_bridge.core_v2.session_view import SessionRegistryStore
from agent_bridge.core_v2.transports import (
    DirectTunnel,
    HostRegistration,
    TunnelHandle,
    VenueCapabilities,
)
from agent_bridge.db import Database
from agent_bridge.routes import sessions as sessions_route
from agent_bridge.session_status import SessionStatus
from agent_bridge.status_store import SelectedAgent, Selection, StatusStore

_BOOT_ID = "11111111-1111-1111-1111-111111111111"
_LAUNCH_A = "a" * 32


@dataclass
class _InspectableHost:
    turn_in_flight: bool = True
    turn_tracking_reliable: bool = True
    closed: bool = False

    async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
        return {
            "state": "responsive",
            "snapshot": {
                "turn_in_flight": self.turn_in_flight,
                "turn_tracking_reliable": self.turn_tracking_reliable,
            },
        }

    async def close(self) -> None:
        self.closed = True


@dataclass
class _Attachment:
    client: _InspectableHost
    hello: Any = field(default_factory=lambda: type("H", (), {"max_seq": 0, "child_pid": 4242})())


@dataclass
class _Transport:
    venue_id: str = "local:test"
    capabilities: VenueCapabilities = field(default_factory=VenueCapabilities)
    live_regs: list[HostRegistration] = field(default_factory=list)

    async def is_target_awake(self) -> bool | None:
        return True

    async def list_registrations(self, session_id: str) -> list[HostRegistration]:
        return [r for r in self.live_regs if r.session_id == session_id]

    async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
        return await self.list_registrations(session_id)

    async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
        return DirectTunnel("127.0.0.1", reg.remote_port)

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
    ) -> HostRegistration:
        reg = HostRegistration(session_id, launch_id, 52000, 4242, 10, _BOOT_ID)
        self.live_regs = [r for r in self.live_regs if r.session_id != session_id] + [reg]
        return reg

    async def stop_host(self, reg: HostRegistration) -> bool:
        self.live_regs = [r for r in self.live_regs if r.session_id != reg.session_id]
        return True


@dataclass
class _ExactTransport(_Transport):
    exact_stops: int = 0

    async def stop_exact_host(self, reg: HostRegistration, *, before_dispatch: Callable[[], Awaitable[None]]) -> bool:
        await before_dispatch()
        self.exact_stops += 1
        return await super().stop_host(reg)


class _FakeDriver:
    def __init__(self, connected: ConnectedHost, acp_client: Any | None = None) -> None:
        self._connected = connected
        self._sid = connected.registration.session_id
        self.last_acked = 0
        self.acp_client = acp_client if acp_client is not None else types.SimpleNamespace(
            active_background_tasks=[],
            active_background_shells=[],
            active_schedules=[],
            has_active_background_tasks=False,
            adopted_hosted_turn=False,
            _on_permission=None,
            auto_approve=True,
        )

    async def connect(self, *, adopt: bool = False) -> str:
        if adopt:
            self.acp_client.adopted_hosted_turn = True
        return f"acp-{self._sid}"

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
        return {"ok": True}

    async def interrupt(self, *, force: bool = False) -> None:
        return None

    async def close(self) -> None:
        await self._connected.close()


class _LegacyStub:
    def __init__(self, db: Database | None = None) -> None:
        self._draining = False
        self._db = db
        self.db = db if db is not None else types.SimpleNamespace(get_session=lambda _sid: None)
        self._sessions: dict[str, Any] = {}

    async def reattach_session_hosts(self, **_kw: Any) -> int:
        return 0

    def list_sessions(self) -> list[Any]:
        return []

    def get_session(self, _sid: str, **_kw: Any) -> Any:
        return None


def _make_facade(
    tmp_path: Path,
    reg: SessionRegistryStore,
    host: _InspectableHost,
    transport: _Transport,
    *,
    db: Database | None = None,
    acp_client: Any | None = None,
) -> CoreV2SessionFacade:
    async def _attach(_h: Any, _p: int | None, _reg: HostRegistration, _target: Any) -> _Attachment:
        return _Attachment(client=host)

    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_attach),
        driver_factory=lambda conn: _FakeDriver(conn, acp_client=acp_client),
    )
    return CoreV2SessionFacade(
        legacy_manager=_LegacyStub(db=db),
        engine=engine,
        registry=reg,
        transport_factory=lambda _sid, _m: transport,
        enabled=True,
    )


def _seed_record(
    reg: SessionRegistryStore,
    tmp_path: Path,
    sid: str,
    *,
    state: SessionState = SessionState.RUNNING,
    bg_recovery: bool = True,
) -> None:
    reg.upsert(
        session_id=sid,
        venue_id="local:test",
        secret_hex="ab" * 32,
        cwd=str(tmp_path),
        state=state,
        launch_id=_LAUNCH_A,
        acp_session_id=f"acp-{sid}",
        metadata={"name": sid, "target": {"type": "local", "cwd": str(tmp_path)}},
        background_recovery_enabled=bg_recovery,
    )


@pytest.mark.asyncio
async def test_startup_pre_reattach_window_never_projects_idle_or_permits_quiescent_park(
    tmp_path: Path,
) -> None:
    """Reproduces the Gen-30 startup race where HTTP opened before async reattach completed."""
    sid = "v2-pre-reattach"
    sid_idle_disk = "v2-pre-reattach-idle-disk"
    reg = SessionRegistryStore(tmp_path / "reg.db")
    # Persist RUNNING before restart (matching a live mid-turn daemon crash/cutover)
    # AND an IDLE-on-disk record (matching upgrade from an older Bridge that clobbered state).
    _seed_record(reg, tmp_path, sid, state=SessionState.RUNNING, bg_recovery=True)
    _seed_record(reg, tmp_path, sid_idle_disk, state=SessionState.IDLE, bg_recovery=True)
    host = _InspectableHost(turn_in_flight=True, turn_tracking_reliable=True)
    transport = _Transport(live_regs=[
        HostRegistration(sid, _LAUNCH_A, 52000, 4242, 10, _BOOT_ID),
        HostRegistration(sid_idle_disk, _LAUNCH_A, 52001, 4243, 10, _BOOT_ID),
    ])
    facade = _make_facade(tmp_path, reg, host, transport)
    facade.mark_startup_reattach_pending()

    app = FastAPI()
    app.include_router(sessions_route.router)
    app.state.session_manager = facade

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge.local"
    ) as client:
        # Before reattach_session_hosts() runs, GET must NOT return idle / quiescent for EITHER record.
        for target_sid in (sid, sid_idle_disk):
            before = (await client.get(f"/api/v1/sessions/{target_sid}")).json()
            assert before["status"] == "running"
            assert before["reattach_pending"] is True
            assert before["quiescent"] is False
            assert "reattach_pending" in before["busy_reasons"]

            # Conditional park MUST return 409 and keep the host alive.
            park_resp = await client.post(
                f"/api/v1/sessions/{target_sid}/stop?force=false&reap_host=true&if_quiescent=true"
            )
            assert park_resp.status_code == 409
        assert len(transport.live_regs) == 2

        # Reattach attaches to the still-running Host: reattach_pending clears, adopted_turn takes over.
        assert await facade.reattach_session_hosts(remote_recovery_timeout=2.0) == 2
        during = (await client.get(f"/api/v1/sessions/{sid}")).json()
        assert during["status"] == "running"
        assert during["reattach_pending"] is False
        assert during["quiescent"] is False
        assert "adopted_turn" in during["busy_reasons"]
        # Durable state MUST stay RUNNING while adopted turn is unsettled!
        rec = reg.get(sid)
        assert rec is not None and rec.state is SessionState.RUNNING


@pytest.mark.asyncio
async def test_double_restart_preserves_durable_running_until_host_confirms_idle(
    tmp_path: Path,
) -> None:
    """Reproduces ZDD cutover + systemd double-restart (Gen 29 -> Gen 30) durable state clobber."""
    sid = "v2-double-restart"
    reg = SessionRegistryStore(tmp_path / "reg.db")
    _seed_record(reg, tmp_path, sid, state=SessionState.RUNNING, bg_recovery=True)
    host = _InspectableHost(turn_in_flight=True, turn_tracking_reliable=True)
    transport = _Transport(live_regs=[HostRegistration(sid, _LAUNCH_A, 52000, 4242, 10, _BOOT_ID)])

    # Generation 29 reattaches to the live Host while turn is still in flight.
    gen29 = _make_facade(tmp_path, reg, host, transport)
    assert await gen29.reattach_session_hosts(remote_recovery_timeout=2.0) == 1
    persisted = reg.get(sid)
    assert persisted is not None
    assert persisted.state is SessionState.RUNNING

    # Generation 30 starts cold against the same registry BEFORE its own reattach runs.
    gen30 = _make_facade(tmp_path, reg, host, transport)
    view_before = gen30.get_session(sid)
    assert view_before is not None
    assert view_before.status == SessionStatus.RUNNING

    # Gen 30 reattaches, then Host finishes the turn -> durable state settles cleanly to IDLE.
    assert await gen30.reattach_session_hosts(remote_recovery_timeout=2.0) == 1
    host.turn_in_flight = False
    settled = await inspect_adopted_hosts_due(gen30, budget_seconds=2.0)
    assert settled == [sid]
    view_after = gen30.get_session(sid)
    assert view_after is not None and view_after.status == SessionStatus.IDLE
    persisted_after = reg.get(sid)
    assert persisted_after is not None and persisted_after.state is SessionState.IDLE


def _emit_settled_tool(
    client: AcpClient,
    *,
    tool_call_id: str,
    title: str,
    raw_input: Any = None,
    output_text: str = "",
    raw_output: Any = None,
    status: Literal["pending", "in_progress", "completed", "failed"] = "completed",
) -> None:
    prev = client._prompt_in_flight
    client._prompt_in_flight = True
    try:
        client._handle_session_update(ToolCallStart(
            session_update="tool_call",
            tool_call_id=tool_call_id,
            title=title,
            kind="other",
            status="pending",
            raw_input=raw_input,
        ))
        client._handle_session_update(ToolCallProgress(
            session_update="tool_call_update",
            tool_call_id=tool_call_id,
            status=status,
            raw_output=output_text if raw_output is None else raw_output,
        ))
    finally:
        client._prompt_in_flight = prev


def test_acp_client_tracks_background_shells_and_schedules() -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    client = AcpClient(on_event=lambda kind, data: events.append((kind, data)))

    # Attached async bash shell starts -> active_background_shells non-empty.
    _emit_settled_tool(
        client,
        tool_call_id="tc-sh-1",
        title="bash",
        raw_input={"command": "sleep 60", "mode": "async"},
        output_text="Command started in background with shellId: sh-42",
    )
    assert client.active_background_shells == ["sh-42"]
    assert client.has_active_background_tasks is True

    # Detached background shell stays excluded even after a subsequent read_bash running report!
    _emit_settled_tool(
        client,
        tool_call_id="tc-sh-det",
        title="bash",
        raw_input={"command": "serve", "mode": "async", "detach": True},
        output_text="Command started in background with shellId: sh-detached",
    )
    _emit_settled_tool(
        client,
        tool_call_id="tc-sh-det-read",
        title="read_bash",
        raw_input={"shellId": "sh-detached"},
        output_text="<shellId: sh-detached running>",
    )
    assert client.active_background_shells == ["sh-42"]

    # Non-shell tools (view/grep) AND sync bash command stdout quoting shell markers MUST be ignored!
    _emit_settled_tool(
        client,
        tool_call_id="tc-view-launch",
        title="view",
        raw_input={"path": "/tmp/test.py"},
        output_text="Command started in background with shellId: sh-phantom\n<shellId: sh-42 completed with exit code 0>",
    )
    _emit_settled_tool(
        client,
        tool_call_id="tc-bash-cat",
        title="bash",
        raw_input={"command": "cat tests/test_session_quiescence_and_reattach.py", "mode": "sync"},
        output_text="line 1\nCommand started in background with shellId: sh-stdout\n<shellId: sh-42 completed with exit code 0>\nend of file",
    )
    # Mixed stdout + running trailer on read_bash MUST NOT clear sh-42!
    _emit_settled_tool(
        client,
        tool_call_id="tc-read-mixed",
        title="read_bash",
        raw_input={"shellId": "sh-42"},
        output_text="status: completed\n<shellId: sh-42 running>",
    )
    assert client.active_background_shells == ["sh-42"]

    # SDK mapping rawOutput containing textual shell launch marker MUST be unwrapped and tracked!
    client._handle_session_update(ToolCallStart(
        session_update="tool_call", tool_call_id="tc-sdk-sh", title="bash",
        kind="other", status="pending", raw_input={"command": "sleep 30", "mode": "async"},
    ))
    client._handle_session_update(ToolCallProgress(
        session_update="tool_call_update", tool_call_id="tc-sdk-sh", status="completed",
        raw_output={"content": "Command started in background with shellId: sh-sdk"},
    ))
    assert "sh-sdk" in client.active_background_shells

    # Cancelled stop_bash, manage_schedule(stop), and stop_agent MUST preserve tracked obligations!
    client._activity.scan_settled_tool(
        "tc-sh-cancel", None, "", tool_title="stop_bash", raw_input={"shellId": "sh-sdk"}, tool_status="cancelled",
    )
    assert "sh-sdk" in client.active_background_shells
    _emit_settled_tool(
        client, tool_call_id="tc-sh-sdk-stop", title="stop_bash", raw_input={"shellId": "sh-sdk"}, output_text="stopped",
    )
    assert "sh-sdk" not in client.active_background_shells

    # Failed stop_bash / stop_powershell MUST preserve the shell obligation.
    _emit_settled_tool(
        client, tool_call_id="tc-sh-stop-fail", title="stop_bash",
        raw_input={"shellId": "sh-42"}, output_text="error stopping shell", status="failed",
    )
    assert client.active_background_shells == ["sh-42"]

    # Completing sh-42 clears it.
    _emit_settled_tool(
        client,
        tool_call_id="tc-sh-read",
        title="read_bash",
        raw_input={"shellId": "sh-42"},
        output_text="<shellId: sh-42 completed with exit code 0>",
    )
    assert client.active_background_shells == []
    assert client.has_active_background_tasks is False

    # Native schedule armed via manage_schedule (including Python dict raw_output!).
    _emit_settled_tool(
        client,
        tool_call_id="tc-sched-dict",
        title="manage_schedule",
        raw_input={"action": "create", "interval": "5m", "prompt": "check CI"},
        output_text="",
    )
    client._handle_session_update(ToolCallStart(
        session_update="tool_call", tool_call_id="tc-sched-1", title="manage_schedule",
        kind="other", status="pending", raw_input={"action": "create", "interval": "5m", "prompt": "check CI"},
    ))
    client._handle_session_update(ToolCallProgress(
        session_update="tool_call_update", tool_call_id="tc-sched-1", status="completed",
        raw_output={"id": 7, "status": "created"},
    ))
    assert "7" in client.active_schedules
    assert client.has_active_background_tasks is True

    # Non-empty schedule list whose prompt contains "no active schedules" MUST NOT clear active schedules!
    _emit_settled_tool(
        client,
        tool_call_id="tc-sched-list-nonempty",
        title="manage_schedule",
        raw_input={"action": "list"},
        output_text='[{"id": 7, "prompt": "Report no active schedules after cleanup"}]',
    )
    assert "7" in client.active_schedules

    # Cancelled manage_schedule(stop) MUST NOT clear schedule 7!
    client._activity.scan_settled_tool(
        "tc-sched-cancel", None, "", tool_title="manage_schedule",
        raw_input={"action": "stop", "id": 7}, tool_status="cancelled",
    )
    assert "7" in client.active_schedules

    # Stopping schedule 7 clears it cleanly (not stranded under tool_call_id).
    _emit_settled_tool(
        client,
        tool_call_id="tc-sched-stop",
        title="manage_schedule",
        raw_input={"action": "stop", "id": 7},
        output_text='{"id": 7, "status": "stopped"}',
    )
    assert "7" not in client.active_schedules
    # Clean up tc-sched-dict fallback via list -> no active schedules.
    _emit_settled_tool(
        client, tool_call_id="tc-sched-list", title="manage_schedule",
        raw_input={"action": "list"}, output_text="No active schedules",
    )
    assert client.active_schedules == []
    assert client.has_active_background_tasks is False

    # Failed stop_agent MUST preserve the background sub-agent; succeeded stop_agent clears it.
    _emit_settled_tool(
        client,
        tool_call_id="tc-sub-1",
        title="task",
        output_text="Agent started in background with agent_id: worker-9.",
    )
    assert client.active_background_tasks == ["worker-9"]
    _emit_settled_tool(
        client,
        tool_call_id="tc-sub-stop-fail",
        title="stop_agent",
        raw_input={"agent_id": "worker-9"},
        output_text="permission denied",
        status="failed",
    )
    assert client.active_background_tasks == ["worker-9"]
    _emit_settled_tool(
        client,
        tool_call_id="tc-sub-stop",
        title="stop_agent",
        raw_input={"agent_id": "worker-9"},
        output_text="Stopped agent worker-9.",
    )
    assert client.active_background_tasks == []
    assert client.has_active_background_tasks is False


@pytest.mark.asyncio
async def test_turn_idle_session_with_shell_schedule_or_subscription_is_not_quiescent(
    tmp_path: Path,
) -> None:
    """Turn-idle sessions holding shells, schedules, or status subscriptions must refuse conditional park."""
    sid = "v2-async-work"
    db = Database(tmp_path / "sessions.db")
    reg = SessionRegistryStore(tmp_path / "reg.db")
    _seed_record(reg, tmp_path, sid, state=SessionState.IDLE, bg_recovery=True)
    host = _InspectableHost(turn_in_flight=False, turn_tracking_reliable=True)
    transport = _Transport(live_regs=[HostRegistration(sid, _LAUNCH_A, 52000, 4242, 10, _BOOT_ID)])
    acp_client = AcpClient()
    facade = _make_facade(tmp_path, reg, host, transport, db=db, acp_client=acp_client)

    assert await facade.reattach_session_hosts(remote_recovery_timeout=2.0) == 1

    app = FastAPI()
    app.include_router(sessions_route.router)
    app.state.session_manager = facade

    status_store = StatusStore(db)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge.local"
    ) as http:
        # Initially quiescent once Host confirmed turn_in_flight=False.
        base = (await http.get(f"/api/v1/sessions/{sid}")).json()
        assert base["status"] == "idle"
        assert base["quiescent"] is True
        assert base["busy_reasons"] == []

        # 1. Background shell makes turn-idle session non-quiescent and blocks conditional stop.
        _emit_settled_tool(
            acp_client, tool_call_id="s1", title="bash",
            raw_input={"mode": "async"},
            output_text="Command started in background with shellId: sh-99",
        )
        info = (await http.get(f"/api/v1/sessions/{sid}")).json()
        assert info["status"] == "idle"
        assert info["quiescent"] is False
        assert info["active_background_shells"] == ["sh-99"]
        assert "background_shells" in info["busy_reasons"]
        assert (await http.post(f"/api/v1/sessions/{sid}/stop?force=false&reap_host=true&if_quiescent=true")).status_code == 409

        _emit_settled_tool(
            acp_client, tool_call_id="s2", title="stop_bash", raw_input={"shellId": "sh-99"}, output_text="stopped",
        )

        # 2. Native schedule makes turn-idle session non-quiescent and blocks conditional stop.
        _emit_settled_tool(
            acp_client, tool_call_id="m1", title="manage_schedule",
            raw_input={"action": "create", "interval": "10m", "prompt": "poll"},
            output_text='{"id": 12}',
        )
        info = (await http.get(f"/api/v1/sessions/{sid}")).json()
        assert info["status"] == "idle"
        assert info["quiescent"] is False
        assert info["active_schedules"] == ["12"]
        assert "active_schedules" in info["busy_reasons"]
        assert (await http.post(f"/api/v1/sessions/{sid}/stop?force=false&reap_host=true&if_quiescent=true")).status_code == 409

        _emit_settled_tool(
            acp_client, tool_call_id="m2", title="manage_schedule",
            raw_input={"action": "stop", "id": 12}, output_text="stopped",
        )

        # 3. Bridge status subscription makes turn-idle session non-quiescent and blocks conditional stop.
        status_store.subscribe(
            "sub-watch-1",
            Selection(
                watcher=sid,
                agents=[SelectedAgent(host="local", session_id="peer-1")],
                events=["idle"],
            ),
        )
        info = (await http.get(f"/api/v1/sessions/{sid}")).json()
        assert info["status"] == "idle"
        assert info["quiescent"] is False
        assert info["active_subscriptions"] == ["sub-watch-1"]
        assert "active_subscriptions" in info["busy_reasons"]
        assert (await http.post(f"/api/v1/sessions/{sid}/stop?force=false&reap_host=true&if_quiescent=true")).status_code == 409

        # Clearing subscription restores full quiescence -> conditional park succeeds (204).
        status_store.remove("sub-watch-1")
        info = (await http.get(f"/api/v1/sessions/{sid}")).json()
        assert info["quiescent"] is True
        assert (await http.post(f"/api/v1/sessions/{sid}/stop?force=false&reap_host=true&if_quiescent=true")).status_code == 204
    db.close()


@pytest.mark.asyncio
async def test_inconclusive_reattach_timeout_keeps_idle_record_non_quiescent_until_resolved(
    tmp_path: Path,
) -> None:
    """Timed-out or unreachable reattach on an IDLE-on-disk record must stay reattach_pending."""
    from agent_bridge.core_v2.transports import TransportUnavailableError

    sid = "v2-timeout-reattach"
    reg = SessionRegistryStore(tmp_path / "reg.db")
    _seed_record(reg, tmp_path, sid, state=SessionState.IDLE, bg_recovery=True)
    host = _InspectableHost(turn_in_flight=False, turn_tracking_reliable=True)

    class _FlakyTransport(_Transport):
        fail_discovery: bool = True

        async def list_registrations(self, session_id: str) -> list[HostRegistration]:
            if self.fail_discovery:
                raise TransportUnavailableError("remote venue unreachable")
            return await super().list_registrations(session_id)

    transport = _FlakyTransport(live_regs=[HostRegistration(sid, _LAUNCH_A, 52000, 4242, 10, _BOOT_ID)])
    facade = _make_facade(tmp_path, reg, host, transport)
    facade.mark_startup_reattach_pending()

    app = FastAPI()
    app.include_router(sessions_route.router)
    app.state.session_manager = facade

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge.local"
    ) as http:
        assert await facade.reattach_session_hosts(remote_recovery_timeout=0.5) == 0
        # Still non-quiescent after inconclusive startup reattach!
        info = (await http.get(f"/api/v1/sessions/{sid}")).json()
        assert info["status"] == "running"
        assert info["reattach_pending"] is True
        assert info["quiescent"] is False
        assert (
            await http.post(f"/api/v1/sessions/{sid}/stop?force=false&reap_host=true&if_quiescent=true")
        ).status_code == 409

        # Once the venue recovers, heartbeat rediscovery attaches and settles cleanly.
        transport.fail_discovery = False
        settled = await inspect_adopted_hosts_due(facade, budget_seconds=2.0)
        assert settled == [sid]
        after = (await http.get(f"/api/v1/sessions/{sid}")).json()
        assert after["status"] == "idle"
        assert after["reattach_pending"] is False
        assert after["quiescent"] is True


@pytest.mark.asyncio
async def test_reattach_restores_acknowledged_shells_and_schedules_on_fresh_client(
    tmp_path: Path,
) -> None:
    """Reattaching a fresh ACP client must restore durable EventLog shell/schedule obligations."""
    sid = "v2-restart-activity"
    db = Database(tmp_path / "sessions.db")
    reg = SessionRegistryStore(tmp_path / "reg.db")
    _seed_record(reg, tmp_path, sid, state=SessionState.IDLE, bg_recovery=True)
    host = _InspectableHost(turn_in_flight=False, turn_tracking_reliable=True)
    transport = _Transport(live_regs=[HostRegistration(sid, _LAUNCH_A, 52000, 4242, 10, _BOOT_ID)])

    # Gen 1 records shell + schedule launches in durable EventLog.
    gen1 = _make_facade(tmp_path, reg, host, transport, db=db)
    ev_log = gen1._event_log_for(sid)
    ev_log.append("background_shell_started", {"shell_id": "sh-survive", "tool_call_id": "t1"})
    ev_log.append("schedule_started", {"schedule_id": "9", "tool_call_id": "t2"})
    db.flush()

    # Gen 2 reattaches with a brand-new AcpClient against the surviving Host (foreground idle).
    fresh_client = AcpClient()
    gen2 = _make_facade(tmp_path, reg, host, transport, db=db, acp_client=fresh_client)
    assert await gen2.reattach_session_hosts(remote_recovery_timeout=2.0) == 1

    app = FastAPI()
    app.include_router(sessions_route.router)
    app.state.session_manager = gen2

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge.local"
    ) as http:
        info = (await http.get(f"/api/v1/sessions/{sid}")).json()
        assert info["status"] == "idle"
        assert info["quiescent"] is False
        assert info["active_background_shells"] == ["sh-survive"]
        assert info["active_schedules"] == ["9"]
        assert (
            await http.post(f"/api/v1/sessions/{sid}/stop?force=false&reap_host=true&if_quiescent=true")
        ).status_code == 409
    db.close()


@pytest.mark.asyncio
async def test_legacy_session_conditional_stop_succeeds_when_quiescent(tmp_path: Path) -> None:
    """Legacy stop_session(if_quiescent=True) must not reject its own stopping_scope marker."""
    from agent_bridge.events import EventLog
    from agent_bridge.session_manager import Session, SessionManager
    from agent_bridge.transport import SpawnTarget

    db = Database(tmp_path / "legacy.db")
    mgr = SessionManager(db, defer_rehydrate=True)
    sid = "legacy-q-1"
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    db.create_session(sid, sid, None, str(tmp_path), "local", "idle", 100.0, target_json=target.to_json())
    sess = Session(session_id=sid, name=sid, target=target)
    sess.event_log = EventLog.from_db(db, sid)
    sess.status = SessionStatus.IDLE
    sess.created_at = 100.0
    mgr._sessions[sid] = sess

    await mgr.stop_session(sid, force=False, reap_host=True, if_quiescent=True)
    assert sess.status == SessionStatus.STOPPED
    # Crash-boundary retry: repeating conditional reaping stop after reap is idempotent!
    await mgr.stop_session(sid, force=False, reap_host=True, if_quiescent=True)
    assert sess.status == SessionStatus.STOPPED
    db.close()


@pytest.mark.asyncio
async def test_conditional_reaping_stop_idempotent_after_reap_and_rejects_detached_host(
    tmp_path: Path,
) -> None:
    """Crash-boundary idempotency: retrying quiescent reaping stop succeeds once Host is reaped,
    while rejecting a non-reaping detach whose live Host still exists (V2 HTTP + V1 parity)."""
    import asyncio
    from types import SimpleNamespace

    from agent_bridge.session_activity import assert_not_busy_for_stop
    from agent_bridge.session_manager import SessionBusyError

    sid_reaped = "v2-stop-reaped"
    sid_detached = "v2-stop-detached"
    reg = SessionRegistryStore(tmp_path / "reg_stop.db")
    _seed_record(reg, tmp_path, sid_reaped, state=SessionState.STOPPED, bg_recovery=False)
    _seed_record(reg, tmp_path, sid_detached, state=SessionState.STOPPED, bg_recovery=True)
    host = _InspectableHost(turn_in_flight=False, turn_tracking_reliable=True)
    transport = _Transport(live_regs=[
        HostRegistration(sid_detached, _LAUNCH_A, 52010, 4343, 10, _BOOT_ID),
    ])
    facade = _make_facade(tmp_path, reg, host, transport)

    app = FastAPI()
    app.include_router(sessions_route.router)
    app.state.session_manager = facade

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge.local"
    ) as client:
        # Already-reaped STOPPED session (no live Host registration): retrying conditional
        # reaping stop after a supervisor crash MUST return 204 idempotently!
        r_reaped_1 = await client.post(
            f"/api/v1/sessions/{sid_reaped}/stop?force=false&reap_host=true&if_quiescent=true"
        )
        assert r_reaped_1.status_code == 204
        r_reaped_2 = await client.post(
            f"/api/v1/sessions/{sid_reaped}/stop?force=false&reap_host=true&if_quiescent=true"
        )
        assert r_reaped_2.status_code == 204

        # Non-reaping detach (STOPPED with live Host registration still present): conditional
        # reaping stop MUST return 409 without force-stopping the retained Host!
        r_detached = await client.post(
            f"/api/v1/sessions/{sid_detached}/stop?force=false&reap_host=true&if_quiescent=true"
        )
        assert r_detached.status_code == 409
        assert len(transport.live_regs) == 1

        # Child-exit with retained live Host: even if on_child_exit() set _confirmed_stopped=True,
        # transport still reports a live Host -> MUST return 409!
        det_actor = await facade._ensure_actor_for_record(facade._require_record(sid_detached))
        det_actor._confirmed_stopped = True
        r_child_exit = await client.post(
            f"/api/v1/sessions/{sid_detached}/stop?force=false&reap_host=true&if_quiescent=true"
        )
        assert r_child_exit.status_code == 409

        # Concurrent launch in progress (actor STOPPED while _ensure_lock/_in_flight_launch active):
        # MUST return 409 (starting) and MUST NOT falsely confirm retirement!
        reaped_actor = await facade._ensure_actor_for_record(facade._require_record(sid_reaped))
        launch_fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        reaped_actor._in_flight_launch = launch_fut
        try:
            r_launching = await client.post(
                f"/api/v1/sessions/{sid_reaped}/stop?force=false&reap_host=true&if_quiescent=true"
            )
            assert r_launching.status_code == 409
        finally:
            reaped_actor._in_flight_launch = None
            launch_fut.set_result(None)

        # Retry after interrupted _sync_record(): registry still records RUNNING + bg_recovery=True
        # while actor is STOPPED and Host is gone -> retry MUST return 204 AND persist STOPPED
        # with background_recovery_enabled=False!
        sid_interrupted = "v2-stop-interrupted-sync"
        _seed_record(reg, tmp_path, sid_interrupted, state=SessionState.RUNNING, bg_recovery=True)
        int_actor = await facade._ensure_actor_for_record(facade._require_record(sid_interrupted))
        int_actor._state = SessionState.STOPPED
        r_settled = await client.post(
            f"/api/v1/sessions/{sid_interrupted}/stop?force=false&reap_host=true&if_quiescent=true"
        )
        assert r_settled.status_code == 204
        persisted = reg.get(sid_interrupted)
        assert persisted is not None
        assert persisted.state is SessionState.STOPPED
        assert persisted.background_recovery_enabled is False

    # V1 parity: assert_not_busy_for_stop accepts STOPPED with no live Host, rejects live Host.
    stopped_session = SimpleNamespace(
        session_id="v1-stop",
        acp_session_id=None,
        status=SessionStatus.STOPPED,
        client=None,
        pending_queue=[],
        _stop_requested=False,
        public_state=lambda: (SessionStatus.STOPPED, True, "stopped"),
    )
    mgr_reaped = SimpleNamespace(
        _live_host_records=lambda: [],
        _reattach_pending=set(),
        _adopted_turns=set(),
        _foreground_prompts=set(),
        _db=None,
    )
    assert_not_busy_for_stop(stopped_session, mgr_reaped, if_quiescent=True, reap_host=True)

    mgr_detached = SimpleNamespace(
        _live_host_records=lambda: [SimpleNamespace(session_id="v1-stop")],
        _reattach_pending=set(),
        _adopted_turns=set(),
        _foreground_prompts=set(),
        _db=None,
    )
    with pytest.raises(SessionBusyError):
        assert_not_busy_for_stop(stopped_session, mgr_detached, if_quiescent=True, reap_host=True)


@pytest.mark.asyncio
async def test_round2_guards_placement_incomplete_connect_reap_resume_legacy_history_and_retire(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Round-2 review invariants: placement guard, incomplete connect, auto-reap fence,
    explicit resume restoration, legacy tool_call history restoration, and host_child_retired reset."""
    from agent_bridge import hosting_policy, placement_resume
    from agent_bridge.session_manager import SessionBusyError

    # 1. Placement conflict on heartbeat retry refuses attach and preserves reattach_pending.
    sid_place = "v2-place-guard"
    reg = SessionRegistryStore(tmp_path / "reg.db")
    _seed_record(reg, tmp_path, sid_place, state=SessionState.IDLE, bg_recovery=True)
    host = _InspectableHost(turn_in_flight=False, turn_tracking_reliable=True)
    transport = _Transport(live_regs=[HostRegistration(sid_place, _LAUNCH_A, 52000, 4242, 10, _BOOT_ID)])
    facade = _make_facade(tmp_path, reg, host, transport)
    facade.mark_startup_reattach_pending()

    @contextlib.contextmanager
    def _deny_placement(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("workspace owned by another session")
        yield

    monkeypatch.setattr(placement_resume, "v2_resume_placement_guard", _deny_placement)
    assert await inspect_adopted_hosts_due(facade, budget_seconds=1.0) == []
    assert sid_place in facade._reattach_pending

    # 2. Non-forced Host reaping (both _automatic_reap and Dispatch park) is refused while reattach_pending.
    with pytest.raises(SessionBusyError):
        await facade.stop_session(sid_place, force=False, reap_host=True, _automatic_reap=True)
    with pytest.raises(SessionBusyError):
        await facade.stop_session(sid_place, force=False, reap_host=True)
    assert len(transport.live_regs) == 1

    # 2b. Unmarked DISCONNECTED actor (after transport loss) MUST refuse conditional park!
    sid_disc = "v2-disconnected-park"
    _seed_record(reg, tmp_path, sid_disc, state=SessionState.DISCONNECTED, bg_recovery=True)
    f_disc = _make_facade(tmp_path, reg, host, transport)
    with pytest.raises(SessionBusyError):
        await f_disc.stop_session(sid_disc, force=False, reap_host=True, if_quiescent=True)

    # 2c. end_session_exact_v2(if_idle=True) refuses shell-only and schedule-only obligations!
    monkeypatch.setattr(placement_resume, "v2_resume_placement_guard", lambda *_a, **_kw: contextlib.nullcontext())
    sid_exact = "v2-exact-end-busy"
    _seed_record(reg, tmp_path, sid_exact, state=SessionState.IDLE, bg_recovery=True)
    t_exact = _Transport(live_regs=[HostRegistration(sid_exact, _LAUNCH_A, 52012, 4252, 10, _BOOT_ID)])
    c_exact = AcpClient()
    f_exact = _make_facade(tmp_path, reg, host, t_exact, acp_client=c_exact)
    assert await f_exact.reattach_session_hosts(remote_recovery_timeout=2.0) == 1
    _emit_settled_tool(
        c_exact, tool_call_id="ex-1", title="bash", raw_input={"mode": "async"},
        output_text="Command started in background with shellId: sh-exact",
    )
    with pytest.raises(ValueError, match="native_end_not_idle") as refusal:
        await f_exact.end_session_exact_v2(sid_exact, f"acp-{sid_exact}", if_idle=True)
    assert isinstance(refusal.value.__cause__, SessionBusyError)
    assert len(t_exact.live_regs) == 1

    # 3. Incomplete ACP driver connect keeps sid in _reattach_pending until connect succeeds.
    sid_conn = "v2-conn-fail"
    _seed_record(reg, tmp_path, sid_conn, state=SessionState.IDLE, bg_recovery=True)
    transport.live_regs.append(HostRegistration(sid_conn, _LAUNCH_A, 52001, 4243, 10, _BOOT_ID))

    class _FlakyConnectDriver(_FakeDriver):
        fail_connect: bool = True

        async def connect(self, *, adopt: bool = False) -> str:
            if self.fail_connect:
                raise TimeoutError("acp handshake timed out")
            return await super().connect(adopt=adopt)

    flaky_drivers: list[_FlakyConnectDriver] = []

    async def _attach_conn(_h: Any, _p: int | None, _r: HostRegistration, _t: Any) -> _Attachment:
        return _Attachment(client=host)

    def _make_flaky(conn: ConnectedHost) -> _FlakyConnectDriver:
        drv = _FlakyConnectDriver(conn)
        flaky_drivers.append(drv)
        return drv

    eng_conn = SessionEngine(
        tmp_path / "ops_conn.db",
        reconciler=RegistrationReconciler(attach_fn=_attach_conn),
        driver_factory=_make_flaky,
    )
    f_conn = CoreV2SessionFacade(
        legacy_manager=_LegacyStub(), engine=eng_conn, registry=reg,
        transport_factory=lambda _s, _m: transport, enabled=True,
    )
    f_conn._reattach_pending.add(sid_conn)
    await f_conn.reattach_session_hosts(remote_recovery_timeout=1.0)
    assert sid_conn in f_conn._reattach_pending  # connect failed -> MUST stay pending!
    # _is_adopted_turn_live MUST NOT clear _reattach_pending before activity is restored!
    conn_actor = f_conn._engine.get_actor(sid_conn)
    assert conn_actor is not None
    assert await f_conn._is_adopted_turn_live(sid_conn, conn_actor) is True
    assert sid_conn in f_conn._reattach_pending

    # 3b. Driver replacement during a heartbeat reattach retry MUST NOT clear the replacement's mark!
    import asyncio as _asyncio

    sid_swap = "v2-driver-swap"
    _seed_record(reg, tmp_path, sid_swap, state=SessionState.IDLE, bg_recovery=True)
    probe_entered = _asyncio.Event()
    release_probe = _asyncio.Event()

    class _SlowInspectHost(_InspectableHost):
        async def inspect(self, *, timeout: float = 1.0) -> dict[str, Any]:
            probe_entered.set()
            await release_probe.wait()
            return {"state": "responsive", "snapshot": {"turn_in_flight": False, "turn_tracking_reliable": True}}

    slow_host = _SlowInspectHost()
    t_swap = _Transport(live_regs=[HostRegistration(sid_swap, _LAUNCH_A, 52009, 4249, 10, _BOOT_ID)])
    f_swap = _make_facade(tmp_path, reg, slow_host, t_swap)
    f_swap._reattach_pending.add(sid_swap)
    retry_task = _asyncio.create_task(inspect_adopted_hosts_due(f_swap, budget_seconds=5.0))
    await _asyncio.wait_for(probe_entered.wait(), timeout=2.0)
    swap_actor = f_swap._engine.get_actor(sid_swap)
    assert swap_actor is not None
    replacement_driver = types.SimpleNamespace(
        acp_client=types.SimpleNamespace(adopted_hosted_turn=True),
    )
    swap_actor._driver = replacement_driver
    release_probe.set()
    assert await retry_task == []
    assert sid_swap in f_swap._adopted_hosts
    assert replacement_driver.acp_client.adopted_hosted_turn is True

    # 4. Legacy pre-upgrade tool_call_start/tool_call_update history + explicit detach/resume + retire boundary.
    db = Database(tmp_path / "upgrade.db")
    reg_u = SessionRegistryStore(tmp_path / "reg_u.db")
    sid_u = "v2-upgrade-resume"
    _seed_record(reg_u, tmp_path, sid_u, state=SessionState.IDLE, bg_recovery=True)
    t_u = _Transport(live_regs=[HostRegistration(sid_u, _LAUNCH_A, 52002, 4244, 10, _BOOT_ID)])
    f_u1 = _make_facade(tmp_path, reg_u, host, t_u, db=db)
    ev = f_u1._event_log_for(sid_u)
    # Seed ONLY legacy tool_call_start/tool_call_update events (no explicit shell/schedule events)
    # PLUS a detached shell launch followed by read_bash running.
    ev.append("tool_call_start", {"tool_call_id": "t1", "title": "bash", "raw_input": {"command": "w", "mode": "async"}})
    ev.append("tool_call_update", {"tool_call_id": "t1", "status": "completed", "content": [], "raw_output": "Command started in background with shellId: sh-legacy"})
    ev.append("tool_call_start", {"tool_call_id": "t2", "title": "bash", "raw_input": {"command": "srv", "mode": "async", "detach": True}})
    ev.append("tool_call_update", {"tool_call_id": "t2", "status": "completed", "content": [], "raw_output": "Command started in background with shellId: sh-det-u"})
    ev.append("tool_call_start", {"tool_call_id": "t3", "title": "read_bash", "raw_input": {"shellId": "sh-det-u"}})
    ev.append("tool_call_update", {"tool_call_id": "t3", "status": "completed", "content": [], "raw_output": "<shellId: sh-det-u running>"})
    ev.append("tool_call_start", {"tool_call_id": "t4", "title": "manage_schedule", "raw_input": {"action": "create", "interval": "5m", "prompt": "p"}})
    ev.append("tool_call_update", {"tool_call_id": "t4", "status": "completed", "content": [], "raw_output": {"id": 21}})
    db.flush()

    # Explicit resume_session() against surviving Host restores legacy obligations (excluding detached shell).
    async def _allow_host(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(hosting_policy, "require_target_hosting", _allow_host)
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    fresh_u = AcpClient()
    f_u2 = _make_facade(tmp_path, reg_u, host, t_u, db=db, acp_client=fresh_u)
    view_resumed = await f_u2.resume_session(sid_u, drain=False)
    assert view_resumed.active_background_shells == ["sh-legacy"]
    assert view_resumed.active_schedules == ["21"]

    # Force reap_host=True emits host_child_retired -> fresh Host restart must NOT resurrect old work!
    await f_u2.stop_session(sid_u, force=True, reap_host=True)
    db.flush()
    t_u.live_regs = [HostRegistration(sid_u, "b" * 32, 52003, 4245, 11, _BOOT_ID)]
    reg_u.update_runtime(sid_u, state=SessionState.IDLE, launch_id="b" * 32, last_acked=0, background_recovery_enabled=True)
    fresh_u3 = AcpClient()
    f_u3 = _make_facade(tmp_path, reg_u, host, t_u, db=db, acp_client=fresh_u3)
    assert await f_u3.reattach_session_hosts(remote_recovery_timeout=2.0) == 1
    assert fresh_u3.active_background_shells == []
    assert fresh_u3.active_schedules == []

    # 5. Dead Host while offline -> fresh resume_session() launches new Host -> later Bridge restart
    # MUST NOT resurrect the dead Host's shells/schedules!
    sid_dead = "v2-dead-host-resume"
    _seed_record(reg_u, tmp_path, sid_dead, state=SessionState.IDLE, bg_recovery=True)
    t_dead = _Transport(live_regs=[])  # Host disappeared while Bridge was offline!
    f_dead1 = _make_facade(tmp_path, reg_u, host, t_dead, db=db)
    f_dead1._event_log_for(sid_dead).append("background_shell_started", {"shell_id": "sh-old-dead", "tool_call_id": "d1"})
    f_dead1._event_log_for(sid_dead).append("schedule_started", {"schedule_id": "88", "tool_call_id": "d2"})
    db.flush()

    f_dead2 = _make_facade(tmp_path, reg_u, host, t_dead, db=db, acp_client=AcpClient())
    await f_dead2.resume_session(sid_dead, drain=False)  # spawns fresh Host & records host_child_retired!
    db.flush()
    fresh_dead3 = AcpClient()
    f_dead3 = _make_facade(tmp_path, reg_u, host, t_dead, db=db, acp_client=fresh_dead3)
    assert await f_dead3.reattach_session_hosts(remote_recovery_timeout=2.0) == 1
    assert fresh_dead3.active_background_shells == []
    assert fresh_dead3.active_schedules == []

    # 6. Tool started before restart and completing after reattach retains start metadata!
    sid_span = "v2-span-tool"
    _seed_record(reg_u, tmp_path, sid_span, state=SessionState.IDLE, bg_recovery=True)
    t_span = _Transport(live_regs=[HostRegistration(sid_span, _LAUNCH_A, 52010, 4250, 10, _BOOT_ID)])
    f_span1 = _make_facade(tmp_path, reg_u, host, t_span, db=db)
    f_span1._event_log_for(sid_span).append(
        "tool_call_start",
        {"tool_call_id": "span-tc-1", "title": "manage_schedule", "raw_input": {"action": "create", "interval": "5m", "prompt": "p"}},
    )
    db.flush()
    fresh_span = AcpClient()
    f_span2 = _make_facade(tmp_path, reg_u, host, t_span, db=db, acp_client=fresh_span)
    assert await f_span2.reattach_session_hosts(remote_recovery_timeout=2.0) == 1
    # Completion arrives on fresh client with NO prior ToolCallStart on this client!
    fresh_span._handle_session_update(ToolCallProgress(
        session_update="tool_call_update", tool_call_id="span-tc-1", status="completed", raw_output={"id": 33},
    ))
    assert fresh_span.active_schedules == ["33"]

    # 7. Runtime _adopt_if_reattached failure sets and retains _reattach_pending!
    sid_rt = "v2-rt-adopt"
    _seed_record(reg_u, tmp_path, sid_rt, state=SessionState.IDLE, bg_recovery=True)
    f_rt = CoreV2SessionFacade(
        legacy_manager=_LegacyStub(), engine=eng_conn, registry=reg_u,
        transport_factory=lambda _s, _m: t_span, enabled=True,
    )
    rt_actor = await f_rt._ensure_actor_for_record(reg_u.get(sid_rt))  # type: ignore[arg-type]
    rt_actor._reattached_host = True
    rt_actor._driver = _FlakyConnectDriver(ConnectedHost(HostRegistration(sid_rt, _LAUNCH_A, 52010, 4250, 10, _BOOT_ID), DirectTunnel("127.0.0.1", 52010), _Attachment(client=host)))
    await f_rt._adopt_if_reattached(sid_rt, rt_actor, acp_session_id=f"acp-{sid_rt}")
    assert sid_rt in f_rt._reattach_pending
    db.close()


def test_round7_display_title_shells_schedule_list_reconcile_and_bg_alias() -> None:
    """Covers custom ACP display titles, schedule list add/remove reconcile, and _background_tasks alias."""
    events: list[tuple[str, dict[str, Any]]] = []
    client = AcpClient(on_event=lambda k, d: events.append((k, d)))

    # Custom ACP display title ("Build") with canonical shell raw_input is tracked; view is rejected.
    _emit_settled_tool(
        client, tool_call_id="sh-build-1", title="Build",
        raw_input={"command": "make -j", "mode": "async"},
        output_text="Command started in background with shellId: sh-build",
    )
    _emit_settled_tool(
        client, tool_call_id="view-fake", title="view",
        raw_input={"path": "notes.txt"},
        output_text="Command started in background with shellId: sh-fake",
    )
    assert client.active_background_shells == ["sh-build"]
    _emit_settled_tool(
        client, tool_call_id="sh-build-done", title="Wait for build",
        raw_input={"shellId": "sh-build", "delay": 5},
        output_text="ok\n<shellId: sh-build completed with exit code 0>",
    )
    assert client.active_background_shells == []

    # manage_schedule(list) reconciles BOTH additions (7) and removals (9) with durable events.
    _emit_settled_tool(
        client, tool_call_id="sc-9", title="manage_schedule",
        raw_input={"action": "create", "interval": "5m", "prompt": "p"},
        raw_output={"id": 9},
    )
    assert client.active_schedules == ["9"]
    events.clear()
    _emit_settled_tool(
        client, tool_call_id="sc-list-1", title="manage_schedule",
        raw_input={"action": "list"},
        raw_output={"schedules": [{"id": 7}]},
    )
    assert client.active_schedules == ["7"]
    assert ("schedule_stopped", {"schedule_id": "9", "active_schedules": []}) in events
    assert any(k == "schedule_started" and d.get("schedule_id") == "7" for k, d in events)

    # Assigning client._background_tasks keeps _activity.background_tasks synchronized.
    client._background_tasks = {"agent-restored": "tc-0"}
    assert client.active_background_tasks == ["agent-restored"]
    assert client._activity.background_tasks is client._background_tasks


@pytest.mark.asyncio
async def test_round7_reattach_unreachable_driver_swap_and_legacy_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers unreachable STOPPED non-retirement, concurrent driver swap during adoption, and legacy reattach restore."""
    import asyncio as _asyncio
    from agent_bridge.core_v2.adopted_reconcile import complete_reattached_host_adoption
    from agent_bridge.core_v2.transports import TransportUnavailableError
    from agent_bridge.events import EventLog
    from agent_bridge.session_manager import Session, SessionManager
    from agent_bridge.transport import SpawnTarget

    # 1. Recoverable STOPPED record with UNREACHABLE venue MUST NOT record host_child_retired!
    db = Database(tmp_path / "r7.db")
    reg = SessionRegistryStore(tmp_path / "reg_r7.db")
    sid_unr = "v2-stopped-unreachable"
    _seed_record(reg, tmp_path, sid_unr, state=SessionState.STOPPED, bg_recovery=True)
    host = _InspectableHost(turn_in_flight=False, turn_tracking_reliable=True)

    class _UnreachableTransport(_Transport):
        async def list_registrations(self, session_id: str) -> list[HostRegistration]:
            raise TransportUnavailableError("venue unreachable")

    f_unr = _make_facade(tmp_path, reg, host, _UnreachableTransport(), db=db)
    f_unr._event_log_for(sid_unr).append("background_shell_started", {"shell_id": "sh-keep", "tool_call_id": "t1"})
    f_unr.mark_startup_reattach_pending()
    assert await f_unr.reattach_session_hosts(remote_recovery_timeout=0.5) == 0
    assert sid_unr in f_unr._reattach_pending
    assert not any(ev.event == "host_child_retired" for ev in f_unr._event_log_for(sid_unr).get_events(0))

    # 2. Concurrent driver replacement during complete_reattached_host_adoption MUST NOT touch replacement or clear pending!
    sid_sw = "v2-adopt-swap"
    _seed_record(reg, tmp_path, sid_sw, state=SessionState.IDLE, bg_recovery=True)
    t_sw = _Transport(live_regs=[HostRegistration(sid_sw, _LAUNCH_A, 52020, 4260, 10, _BOOT_ID)])
    entered, release = _asyncio.Event(), _asyncio.Event()
    replacement_client = AcpClient()

    class _BlockingConnectDriver(_FakeDriver):
        async def connect(self, *, adopt: bool = False) -> str:
            entered.set()
            await release.wait()
            return await super().connect(adopt=adopt)

    async def _att(_h: Any, _p: int | None, _r: HostRegistration, _t: Any) -> _Attachment:
        return _Attachment(client=host)

    eng_sw = SessionEngine(
        tmp_path / "ops_sw.db",
        reconciler=RegistrationReconciler(attach_fn=_att),
        driver_factory=lambda c: _BlockingConnectDriver(c),
    )
    f_sw = CoreV2SessionFacade(
        legacy_manager=_LegacyStub(), engine=eng_sw, registry=reg,
        transport_factory=lambda _s, _m: t_sw, enabled=True,
    )
    f_sw._event_log_for(sid_sw).append("background_shell_started", {"shell_id": "sh-stale", "tool_call_id": "s1"})
    actor_sw = await f_sw._ensure_actor_for_record(reg.get(sid_sw))  # type: ignore[arg-type]
    assert await actor_sw.try_reattach(passive=True) is not None
    adopt_task = _asyncio.create_task(
        complete_reattached_host_adoption(f_sw, sid_sw, actor_sw, f"acp-{sid_sw}")
    )
    await _asyncio.wait_for(entered.wait(), timeout=2.0)
    actor_sw._driver = types.SimpleNamespace(acp_client=replacement_client)
    release.set()
    _acp, ok = await adopt_task
    assert ok is False
    assert sid_sw in f_sw._reattach_pending
    assert replacement_client.active_background_shells == []

    # 3. Legacy session_host_reattach._reattach_one restores durable shell & schedule activity before publish!
    from agent_remote_driver.session_host.client import SessionHostClient
    from agent_bridge.session_host import acp_adapter

    mgr = SessionManager(db, defer_rehydrate=True)
    sid_leg = "legacy-reattach-act"
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    db.create_session(sid_leg, sid_leg, None, str(tmp_path), "local", "idle", 100.0, target_json=target.to_json(), acp_session_id="acp-leg")
    sess = Session(session_id=sid_leg, name=sid_leg, target=target)
    sess.acp_session_id = "acp-leg"
    sess.event_log = EventLog.from_db(db, sid_leg)
    sess.event_log.append("background_shell_started", {"shell_id": "sh-leg", "tool_call_id": "l1"})
    sess.event_log.append("schedule_started", {"schedule_id": "44", "tool_call_id": "l2"})
    sess.status = SessionStatus.STOPPED
    mgr._sessions[sid_leg] = sess

    class _DummySock:
        async def attach(self, _c: int, nonce: bytes = b"") -> Any:
            return types.SimpleNamespace(child_pid=9999)
        async def close(self) -> None:
            return None

    class _DummyStreams:
        reader = None
        writer = None
        child_exit_code = None
        on_transport_lost = None
        on_child_exit = None
        async def aclose(self) -> None:
            return None

    async def _fake_connect(*_a: Any, **_kw: Any) -> _DummySock:
        return _DummySock()

    async def _fake_open(_s: Any) -> _DummyStreams:
        return _DummyStreams()

    async def _fake_start_streams(self: AcpClient, *_a: Any, **_kw: Any) -> None:
        self._host_mode = True
        self._host_transport_alive = True

    monkeypatch.setattr(SessionHostClient, "connect", staticmethod(_fake_connect))
    monkeypatch.setattr(acp_adapter, "open_acp_streams", _fake_open)
    monkeypatch.setattr(AcpClient, "start_streams", _fake_start_streams)
    monkeypatch.setattr(mgr, "_ensure_forward", lambda *_a, **_kw: _asyncio.sleep(0))
    from agent_bridge.session_host.host_index import HostRecord

    rec_leg = HostRecord(
        session_id=sid_leg, port=52030, host_pid=8888, child_pid=9999,
        host_version="0.4.0", protocol_version=1, state_file=str(tmp_path / "leg.json"),
        created_at=100.0, nonce="n1", boundary="local", extra={"unreapable": True},
    )
    if mgr._host_index is not None:
        mgr._host_index.register(rec_leg)
    assert await mgr._reattach_one(rec_leg, sess, new_status=SessionStatus.IDLE) is True
    assert sess.client is not None
    assert sess.client.active_background_shells == ["sh-leg"]
    assert sess.client.active_schedules == ["44"]

    # 4. Legacy forced reap + fresh launch boundary clears retired shells/schedules on later reattach.
    async def _fake_reap_launch(_r: Any, _reason: str) -> None:
        return None

    monkeypatch.setattr(mgr, "_reap_launch", _fake_reap_launch)
    await mgr.stop_session(sid_leg, force=True, reap_host=True)
    rec_leg2 = HostRecord(
        session_id=sid_leg, port=52031, host_pid=8889, child_pid=9998,
        host_version="0.4.0", protocol_version=1, state_file=str(tmp_path / "leg2.json"),
        created_at=200.0, nonce="n2", boundary="local", extra={"unreapable": True},
    )
    if mgr._host_index is not None:
        mgr._host_index.register(rec_leg2)
    sess.client = None
    assert await mgr._reattach_one(rec_leg2, sess, new_status=SessionStatus.IDLE) is True
    assert sess.client is not None
    assert sess.client.active_background_shells == []
    assert sess.client.active_schedules == []

    # 5. Content-only tool completion (raw_output=None) after reattach reconstructs ToolCallRecord from pending_tool_starts.
    from acp.schema import ContentToolCallContent, TextContentBlock

    c_content = AcpClient()
    c_content._activity.pending_tool_starts["tc-content-1"] = (
        "Build", {"command": "make", "mode": "async"},
    )
    c_content._handle_session_update(ToolCallProgress(
        session_update="tool_call_update",
        tool_call_id="tc-content-1",
        status="completed",
        content=[ContentToolCallContent(
            type="content",
            content=TextContentBlock(
                type="text",
                text="Command started in background with shellId: sh-content-only",
            ),
        )],
        raw_output=None,
    ))
    assert c_content.active_background_shells == ["sh-content-only"]

    # 6. Explicit non-reaping stop with an initially unconnected driver connects ACP & cancels Host turn.
    sid_stop = "v2-stop-unconnected"
    _seed_record(reg, tmp_path, sid_stop, state=SessionState.RUNNING, bg_recovery=True)
    t_stop = _Transport(live_regs=[HostRegistration(sid_stop, _LAUNCH_A, 52025, 4265, 10, _BOOT_ID)])
    cancel_calls: list[bool] = []
    connect_calls: list[bool] = []

    class _InitiallyUnconnectedDriver:
        def __init__(self, conn: ConnectedHost) -> None:
            self._connected = conn
            self.last_acked = 0
            self.acp_client: AcpClient | None = None
            self.fail_connect = False

        async def connect(self, *, adopt: bool = False) -> str:
            connect_calls.append(adopt)
            if self.fail_connect:
                raise TimeoutError("connect failed")
            self.acp_client = AcpClient()
            return f"acp-{sid_stop}"

        async def interrupt(self, *, force: bool = False) -> None:
            if self.acp_client is not None:
                cancel_calls.append(force)

        async def close(self) -> None:
            await self._connected.close()

    drivers_stop: list[_InitiallyUnconnectedDriver] = []

    def _mk_stop_drv(c: ConnectedHost) -> _InitiallyUnconnectedDriver:
        d = _InitiallyUnconnectedDriver(c)
        drivers_stop.append(d)
        return d

    eng_stop = SessionEngine(
        tmp_path / "ops_stop.db",
        reconciler=RegistrationReconciler(attach_fn=_att),
        driver_factory=_mk_stop_drv,
    )
    f_stop = CoreV2SessionFacade(
        legacy_manager=_LegacyStub(), engine=eng_stop, registry=reg,
        transport_factory=lambda _s, _m: t_stop, enabled=True,
    )
    await f_stop.stop_session(sid_stop, force=False, reap_host=False, cancel_turn=True)
    assert connect_calls == [True]
    assert cancel_calls == [True]
    db.close()


@pytest.mark.asyncio
async def test_round9_cross_turn_late_input_permissions_stop_race_and_end_if_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers Round 8 findings: cross-turn tool starts, late rawInput, local/remote permissions,
    stale-stop-seq adoption race, and observer-free end_session_if_idle refusal."""
    import asyncio as _asyncio
    from agent_bridge.core_v2.adopted_reconcile import complete_reattached_host_adoption
    from agent_bridge.events import EventLog
    from agent_bridge.session_activity import evaluate_session_quiescence, restore_client_activity_from_event_log
    from agent_bridge.session_manager import Session, SessionBusyError
    from agent_bridge.transport import SpawnTarget

    # 1. Cross-turn tool completion survives client._reset_buffers().
    ev_log = EventLog()

    def _rec_ev(k: str, d: dict[str, Any]) -> None:
        ev_log.append(k, d)

    client = AcpClient(on_event=_rec_ev)
    client._handle_session_update(ToolCallStart(
        session_update="tool_call", tool_call_id="cross-1", title="Build",
        kind="execute", status="pending", raw_input={"command": "make", "mode": "async"},
    ))
    client._reset_buffers()
    assert client._tool_calls == {}
    client._handle_session_update(ToolCallProgress(
        session_update="tool_call_update", tool_call_id="cross-1", status="completed",
        raw_output="Command started in background with shellId: sh-cross",
    ))
    assert client.active_background_shells == ["sh-cross"]

    # 2. Late rawInput on ToolCallProgress is applied live AND on EventLog replay.
    client._handle_session_update(ToolCallStart(
        session_update="tool_call", tool_call_id="late-1", title="manage_schedule",
        kind="other", status="pending", raw_input=None,
    ))
    client._handle_session_update(ToolCallProgress(
        session_update="tool_call_update", tool_call_id="late-1", status="completed",
        raw_input={"action": "create", "interval": "5m", "prompt": "poll"},
        raw_output={"id": 77},
    ))
    assert client.active_schedules == ["77"]
    replayed = AcpClient()
    restore_client_activity_from_event_log(replayed, ev_log)
    assert replayed.active_schedules == ["77"]
    assert replayed.active_background_shells == ["sh-cross"]

    # Replay recognizes all live terminal status aliases (complete, success, succeeded).
    ev_aliases = EventLog()
    for idx, alias in enumerate(("complete", "success", "succeeded")):
        tc_id = f"alias-{idx}"
        ev_aliases.append("tool_call_start", {"tool_call_id": tc_id, "title": "view", "raw_input": {"path": "x"}})
        ev_aliases.append("tool_call_update", {"tool_call_id": tc_id, "status": alias, "content": [], "raw_output": "ok"})
    c_alias = AcpClient()
    restore_client_activity_from_event_log(c_alias, ev_aliases)
    assert c_alias._activity.pending_tool_starts == {}

    # 3. Unresolved local _pending_permission_future and remote _remote_answers permission block quiescence.
    loop = _asyncio.get_running_loop()
    sess = Session(session_id="perm-s1", name="perm-s1", target=SpawnTarget(type="local", cwd=str(tmp_path)))
    sess.status = SessionStatus.IDLE
    perm_client = AcpClient()
    perm_client._pending_permission_future = loop.create_future()
    sess.client = perm_client
    q_local = evaluate_session_quiescence(sess)
    assert q_local.quiescent is False and "pending_interaction" in q_local.busy_reasons
    perm_client._pending_permission_future.set_result(None)  # type: ignore[arg-type]
    assert evaluate_session_quiescence(sess).quiescent is True

    rem_fut: _asyncio.Future[Any] = loop.create_future()
    perm_client._remote_answers = {"req-1": {"kind": "permission", "future": rem_fut}}
    q_remote = evaluate_session_quiescence(sess)
    assert q_remote.quiescent is False and "pending_interaction" in q_remote.busy_reasons
    rem_fut.set_result(None)
    assert evaluate_session_quiescence(sess).quiescent is True

    # 4. Stale expected_stop_seq must NOT re-add _adopted_hosts or _reattach_pending.
    db = Database(tmp_path / "r9.db")
    reg = SessionRegistryStore(tmp_path / "reg_r9.db")
    sid_race = "v2-stop-race"
    _seed_record(reg, tmp_path, sid_race, state=SessionState.IDLE, bg_recovery=True)
    host = _InspectableHost(turn_in_flight=False, turn_tracking_reliable=True)
    t_race = _Transport(live_regs=[HostRegistration(sid_race, _LAUNCH_A, 52040, 4270, 10, _BOOT_ID)])
    f_race = _make_facade(tmp_path, reg, host, t_race, db=db)
    actor_race = await f_race._ensure_actor_for_record(reg.get(sid_race))  # type: ignore[arg-type]
    assert await actor_race.try_reattach(passive=True) is not None
    f_race._stop_seqs()[sid_race] = 1
    f_race._adopted_hosts.discard(sid_race)
    f_race._reattach_pending.discard(sid_race)
    _acp, ok = await complete_reattached_host_adoption(
        f_race, sid_race, actor_race, f"acp-{sid_race}", expected_stop_seq=0,
    )
    assert ok is False
    assert sid_race not in f_race._adopted_hosts
    assert sid_race not in f_race._reattach_pending

    # 5. Disconnected idle end refuses a live Host without attaching to recover activity.
    sid_idle = "v2-disc-end-idle"
    _seed_record(reg, tmp_path, sid_idle, state=SessionState.DISCONNECTED, bg_recovery=True)
    t_idle = _Transport(live_regs=[HostRegistration(sid_idle, _LAUNCH_A, 52041, 4271, 10, _BOOT_ID)])
    f_idle = _make_facade(tmp_path, reg, host, t_idle, db=db, acp_client=AcpClient())
    f_idle._event_log_for(sid_idle).append("background_shell_started", {"shell_id": "sh-durable", "tool_call_id": "e1"})
    db.flush()
    with pytest.raises(SessionBusyError):
        await f_idle.end_session_if_idle(sid_idle)
    unobserved = f_idle.engine.get_snapshot(sid_idle)
    assert len(t_idle.live_regs) == 1 and unobserved is not None
    assert unobserved.state is SessionState.DISCONNECTED

    # 6. Restored unfinished tool call blocks quiescence & conditional parking before completion arrives.
    pend_dir = tmp_path / "pend"
    pend_dir.mkdir()
    db_p = Database(pend_dir / "s.db")
    reg_p = SessionRegistryStore(pend_dir / "reg_pend.db")
    sid_pend = "v2-pending-tool-park"
    _seed_record(reg_p, pend_dir, sid_pend, state=SessionState.IDLE, bg_recovery=True)
    t_pend = _Transport(live_regs=[HostRegistration(sid_pend, _LAUNCH_A, 52042, 4272, 10, _BOOT_ID)])
    c_pend = AcpClient()
    f_pend = _make_facade(pend_dir, reg_p, host, t_pend, db=db_p, acp_client=c_pend)
    f_pend._event_log_for(sid_pend).append(
        "tool_call_start",
        {"tool_call_id": "pend-tc-1", "title": "manage_schedule", "raw_input": {"action": "create", "interval": "5m", "prompt": "p"}},
    )
    db_p.flush()
    assert await f_pend.reattach_session_hosts(remote_recovery_timeout=2.0) == 1
    q_pend = evaluate_session_quiescence(f_pend.get_session(sid_pend), f_pend)
    assert q_pend.quiescent is False and "pending_tools" in q_pend.busy_reasons
    with pytest.raises(SessionBusyError):
        await f_pend.stop_session(sid_pend, force=False, reap_host=True, if_quiescent=True)
    with pytest.raises(SessionBusyError):
        await f_pend.stop_session(sid_pend, force=False, reap_host=True)

    # 7. Auto-woken parent out-of-turn continuation blocks quiescence & parking even after background work clears.
    c_pend._activity.pending_tool_starts.clear()
    c_pend._out_of_turn_open = True
    q_cont = evaluate_session_quiescence(f_pend.get_session(sid_pend), f_pend)
    assert q_cont.quiescent is False and "out_of_turn_continuation" in q_cont.busy_reasons
    with pytest.raises(SessionBusyError):
        await f_pend.stop_session(sid_pend, force=False, reap_host=True, if_quiescent=True)
    c_pend._out_of_turn_open = False
    assert evaluate_session_quiescence(f_pend.get_session(sid_pend), f_pend).quiescent is True

    # 8. Already-attached driver with acp_client=None lets explicit non-reaping stop connect & cancel turn.
    sid_att = "v2-attached-unconnected"
    _seed_record(reg_p, pend_dir, sid_att, state=SessionState.RUNNING, bg_recovery=True)
    t_att = _Transport(live_regs=[HostRegistration(sid_att, _LAUNCH_A, 52043, 4273, 10, _BOOT_ID)])
    att_connects: list[bool] = []
    att_cancels: list[bool] = []

    class _AttachedUnconnectedDriver:
        def __init__(self, conn: ConnectedHost) -> None:
            self._connected = conn
            self.last_acked = 0
            self.acp_client: AcpClient | None = None

        async def connect(self, *, adopt: bool = False) -> str:
            att_connects.append(adopt)
            self.acp_client = AcpClient()
            return f"acp-{sid_att}"

        async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
            _ = (prompt, dedup_key)
            return {"stop_reason": "end_turn"}

        async def interrupt(self, *, force: bool = False) -> None:
            if self.acp_client is not None:
                att_cancels.append(force)

        async def close(self) -> None:
            await self._connected.close()

    async def _att_fn(_h: Any, _p: int | None, _r: HostRegistration, _t: Any) -> _Attachment:
        return _Attachment(client=host)

    eng_att = SessionEngine(
        pend_dir / "ops_att.db",
        reconciler=RegistrationReconciler(attach_fn=_att_fn),
        driver_factory=lambda c: _AttachedUnconnectedDriver(c),
    )
    f_att = CoreV2SessionFacade(
        legacy_manager=_LegacyStub(), engine=eng_att, registry=reg_p,
        transport_factory=lambda _s, _m: t_att, enabled=True,
    )
    actor_att = await f_att._ensure_actor_for_record(reg_p.get(sid_att))  # type: ignore[arg-type]
    assert await actor_att.try_reattach(passive=True) is not None
    assert actor_att.driver is not None and getattr(actor_att.driver, "acp_client", None) is None
    await f_att.stop_session(sid_att, force=False, reap_host=False, cancel_turn=True)
    assert att_connects == [True]
    assert att_cancels == [True]

    # 9. v2 idle reaper refuses to reap an idle session holding a parked permission/ask_user waiter.
    c_pend._pending_permission_future = loop.create_future()
    f_pend._legacy._idle_reap_ttl_seconds = 1.0
    reg_p.update_runtime(sid_pend, state=SessionState.IDLE, launch_id=_LAUNCH_A, last_acked=0)
    reaped_busy = await f_pend.sweep_idle_sessions(now=9999999999.0)
    assert reaped_busy == 0
    assert len(t_pend.live_regs) == 1
    c_pend._pending_permission_future.set_result(None)  # type: ignore[arg-type]

    # 10. Sync shell timeout-to-background (multiline stdout + unbracketed trailer) & duplicated content/raw_output.
    c_sync = AcpClient()
    _emit_settled_tool(
        c_sync, tool_call_id="sync-to-1", title="bash",
        raw_input={"command": "make all", "mode": "sync"},
        output_text="compiling step 1\ncompiling step 2\nCommand started in background with shellId: sh-sync-to",
    )
    assert c_sync.active_background_shells == ["sh-sync-to"]
    c_sync._handle_session_update(ToolCallStart(
        session_update="tool_call", tool_call_id="dup-1", title="bash",
        kind="execute", status="pending", raw_input={"command": "sleep 60"},
    ))
    from acp.schema import ContentToolCallContent as _CTCC, TextContentBlock as _TCB

    c_sync._handle_session_update(ToolCallProgress(
        session_update="tool_call_update", tool_call_id="dup-1", status="completed",
        content=[_CTCC(type="content", content=_TCB(type="text", text="Command started in background with shellId: sh-dup"))],
        raw_output="Command started in background with shellId: sh-dup",
    ))
    assert c_sync.active_background_shells == ["sh-dup", "sh-sync-to"]

    # 11. Quiet interval inside an unfinished auto-woken native turn stays non-quiescent after _out_of_turn_open expires.
    c_pend._acp_session_id = f"acp-{sid_pend}"
    c_pend._out_of_turn_open = False
    c_pend._prompt_in_flight = False
    c_pend._subagent_attr.handle_raw_event({
        "sessionId": f"acp-{sid_pend}", "type": "assistant.turn_start", "data": {},
    })
    q_quiet = evaluate_session_quiescence(f_pend.get_session(sid_pend), f_pend)
    assert q_quiet.quiescent is False and "out_of_turn_continuation" in q_quiet.busy_reasons
    with pytest.raises(SessionBusyError):
        await f_pend.stop_session(sid_pend, force=False, reap_host=True, if_quiescent=True)
    # Subagent session.idle does NOT clear main-agent native_turn_active.
    c_pend._subagent_attr.handle_raw_event({
        "sessionId": f"acp-{sid_pend}", "type": "session.idle", "agentId": "child-1", "data": {},
    })
    assert evaluate_session_quiescence(f_pend.get_session(sid_pend), f_pend).quiescent is False
    # Main-agent session.idle clears native_turn_active -> quiescent again.
    c_pend._subagent_attr.handle_raw_event({
        "sessionId": f"acp-{sid_pend}", "type": "session.idle", "data": {},
    })
    assert evaluate_session_quiescence(f_pend.get_session(sid_pend), f_pend).quiescent is True

    # 12. Restart during an active auto-woken native turn (no pending tools) restores native_turn_active!
    r13_dir = tmp_path / "r13"
    r13_dir.mkdir()
    db_13 = Database(r13_dir / "s.db")
    reg_13 = SessionRegistryStore(r13_dir / "reg.db")
    sid_nt = "v2-native-turn-restart"
    _seed_record(reg_13, r13_dir, sid_nt, state=SessionState.IDLE, bg_recovery=True)
    t_nt = _ExactTransport(live_regs=[HostRegistration(sid_nt, _LAUNCH_A, 52050, 4280, 10, _BOOT_ID)])
    f_nt1 = _make_facade(r13_dir, reg_13, host, t_nt, db=db_13)
    f_nt1._event_log_for(sid_nt).append("native_turn_started", {})
    db_13.flush()
    c_nt2 = AcpClient()
    f_nt2 = _make_facade(r13_dir, reg_13, host, t_nt, db=db_13, acp_client=c_nt2)
    assert await f_nt2.reattach_session_hosts(remote_recovery_timeout=2.0) == 1
    assert c_nt2._subagent_attr.native_turn_active is True
    q_nt = evaluate_session_quiescence(f_nt2.get_session(sid_nt), f_nt2)
    assert q_nt.quiescent is False and "out_of_turn_continuation" in q_nt.busy_reasons
    with pytest.raises(SessionBusyError):
        await f_nt2.stop_session(sid_nt, force=False, reap_host=True, if_quiescent=True)
    # Live session.idle clears the restored native_turn_active flag -> quiescent again!
    c_nt2._acp_session_id = f"acp-{sid_nt}"
    c_nt2._subagent_attr.handle_raw_event({
        "sessionId": f"acp-{sid_nt}", "type": "session.idle", "data": {},
    })
    assert evaluate_session_quiescence(f_nt2.get_session(sid_nt), f_nt2).quiescent is True

    # 13. Ordinary foreground prompt (_prompt_in_flight=True) does NOT block explicit non-forced stop/exact-end!
    c_nt2._prompt_in_flight = True
    c_nt2._activity.pending_tool_starts["fg-tc"] = ("bash", {"command": "sleep 5"})
    await f_nt2.end_session_exact_v2(sid_nt, f"acp-{sid_nt}", if_idle=False)
    assert t_nt.live_regs == [] and t_nt.exact_stops == 1

    # 14. Stalled authoritative discovery obeys the native exact-end deadline.
    from agent_bridge import managed_exact_end

    sid_stall = "v2-exact-stall"
    _seed_record(reg_13, r13_dir, sid_stall, state=SessionState.DISCONNECTED, bg_recovery=True)
    class _StallingDiscovery(_Transport):
        async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
            await _asyncio.sleep(30.0)
            return await super().list_registrations_for_end(session_id)

    t_stall = _StallingDiscovery()
    eng_st = SessionEngine(
        r13_dir / "ops_st.db",
        reconciler=RegistrationReconciler(attach_fn=_att_fn),
        driver_factory=lambda c: _FakeDriver(c),
    )
    f_st = CoreV2SessionFacade(
        legacy_manager=_LegacyStub(), engine=eng_st, registry=reg_13,
        transport_factory=lambda _s, _m: t_stall, enabled=True,
    )
    orig_timeout = managed_exact_end._END_TIMEOUT_SECONDS
    managed_exact_end._END_TIMEOUT_SECONDS = 0.2
    try:
        with pytest.raises(RuntimeError, match="native_end_unconfirmed"):
            await f_st.end_session_exact_v2(sid_stall, f"acp-{sid_stall}", if_idle=True)
    finally:
        managed_exact_end._END_TIMEOUT_SECONDS = orig_timeout

    # 15. Interrupted turn_complete after native_turn_started MUST NOT clear native_turn_active on replay!
    ev_int = EventLog()
    ev_int.append("native_turn_started", {})
    ev_int.append("turn_complete", {"stop_reason": "interrupted"})
    c_int = AcpClient()
    restore_client_activity_from_event_log(c_int, ev_int)
    assert c_int._subagent_attr.native_turn_active is True
    ev_int.append("native_turn_ended", {"reason": "session.idle"})
    c_int2 = AcpClient()
    restore_client_activity_from_event_log(c_int2, ev_int)
    assert c_int2._subagent_attr.native_turn_active is False

    # 16. Real connected+VerifiedHostReceipt continuation test: succeeds when idle, refuses after
    # restoring native_turn_started, then succeeds again after live session.idle clears both flags!
    from agent_bridge.acp_continuation import capture_idle_continuation
    from test_acp_idle_continuation import connected
    from zdd.private_protocol import Deadline, PrivateIPCError

    async with connected(monkeypatch) as (cap_client, cap_events, cap_receipt, _cap_send, _cap_reader):
        assert capture_idle_continuation(cap_client, cap_receipt(), cap_events, Deadline(2.0))["schema"] == 1
        replay_nt = EventLog()
        replay_nt.append("native_turn_started", {})
        restore_client_activity_from_event_log(cap_client, replay_nt)
        assert cap_client._subagent_attr.native_turn_active is True
        assert cap_client._activity.native_turn_active is True
        with pytest.raises(PrivateIPCError):
            capture_idle_continuation(cap_client, cap_receipt(), cap_events, Deadline(2.0))
        cap_client._subagent_attr.handle_raw_event({
            "sessionId": cap_client.acp_session_id, "type": "session.idle", "data": {},
        })
        assert cap_client._subagent_attr.native_turn_active is False
        assert cap_client._activity.native_turn_active is False
        assert capture_idle_continuation(cap_client, cap_receipt(), cap_events, Deadline(2.0))["schema"] == 1

    # 17. handoff_session() refuses an idle predecessor holding a live shell BEFORE creating any successor!
    ho_dir = tmp_path / "ho"
    ho_dir.mkdir()
    db_ho = Database(ho_dir / "s.db")
    reg_ho = SessionRegistryStore(ho_dir / "reg.db")
    sid_ho = "v2-handoff-busy"
    _seed_record(reg_ho, ho_dir, sid_ho, state=SessionState.IDLE, bg_recovery=True)
    t_ho = _Transport(live_regs=[HostRegistration(sid_ho, _LAUNCH_A, 52052, 4282, 10, _BOOT_ID)])
    c_ho = AcpClient()
    f_ho = _make_facade(ho_dir, reg_ho, host, t_ho, db=db_ho, acp_client=c_ho)
    f_ho._event_log_for(sid_ho).append("background_shell_started", {"shell_id": "sh-ho", "tool_call_id": "h1"})
    db_ho.flush()
    assert await f_ho.reattach_session_hosts(remote_recovery_timeout=2.0) == 1
    before_ids = {r.session_id for r in reg_ho.list_all()}
    with pytest.raises(SessionBusyError):
        await f_ho.handoff_session(sid_ho, seed=False)
    assert {r.session_id for r in reg_ho.list_all()} == before_ids
    # 18. Reusing a previously detached shellId for a new attached launch tracks it live AND on replay!
    ev_reuse = EventLog()

    def _rec_reuse(k: str, d: dict[str, Any]) -> None:
        ev_reuse.append(k, d)

    c_reuse = AcpClient(on_event=_rec_reuse)
    _emit_settled_tool(
        c_reuse, tool_call_id="r-det", title="bash",
        raw_input={"command": "srv", "mode": "async", "detach": True, "shellId": "sh-reuse"},
        output_text="Command started in background with shellId: sh-reuse",
    )
    assert c_reuse.active_background_shells == []
    _emit_settled_tool(
        c_reuse, tool_call_id="r-att", title="bash",
        raw_input={"command": "build", "mode": "async", "shellId": "sh-reuse"},
        output_text="Command started in background with shellId: sh-reuse",
    )
    assert c_reuse.active_background_shells == ["sh-reuse"]
    c_reuse_replay = AcpClient()
    restore_client_activity_from_event_log(c_reuse_replay, ev_reuse)
    assert c_reuse_replay.active_background_shells == ["sh-reuse"]

    # 19. Real AcpSessionDriver.connect(adopt=True) binds acp_session_id & restores native_turn_active
    # BEFORE start_streams(), so a buffered session.idle arriving during connect() clears it cleanly!
    from agent_bridge.core_v2.acp_driver import AcpDriverConfig, AcpSessionDriver

    ev_drv = EventLog()
    ev_drv.append("native_turn_started", {})

    def _rec_drv(k: str, d: dict[str, Any]) -> None:
        ev_drv.append(k, d)

    drv_client = AcpClient(on_event=_rec_drv)
    observed_during_start: list[tuple[str | None, bool]] = []

    async def _start_streams_with_buffered_idle(
        _reader: Any, _writer: Any, *, child_pid: int | None = None, **_kw: Any,
    ) -> None:
        _ = child_pid
        observed_during_start.append((drv_client.acp_session_id, drv_client._subagent_attr.native_turn_active))
        drv_client._subagent_attr.handle_raw_event({
            "sessionId": "acp-drv-1", "type": "session.idle", "data": {},
        })

    drv_client.start_streams = _start_streams_with_buffered_idle

    async def _open_dummy_streams(_tracking: Any, **_kw: Any) -> Any:
        return types.SimpleNamespace(
            reader=None, writer=None, on_transport_lost=None, on_child_exit=None,
            aclose=lambda: _asyncio.sleep(0),
        )

    drv_conn = ConnectedHost(
        HostRegistration("v2-drv-adopt", _LAUNCH_A, 52055, 4285, 10, _BOOT_ID),
        DirectTunnel("127.0.0.1", 52055),
        _Attachment(client=host),
    )
    drv_cfg = AcpDriverConfig(
        cwd=str(ho_dir),
        acp_session_id="acp-drv-1",
        on_before_adopt_streams=lambda cl: restore_client_activity_from_event_log(cl, ev_drv),
    )
    real_drv = AcpSessionDriver(
        drv_conn, drv_cfg,
        acp_client_factory=lambda **_kw: drv_client,
        streams_opener=_open_dummy_streams,
    )
    assert await real_drv.connect(adopt=True) == "acp-drv-1"
    assert observed_during_start == [("acp-drv-1", True)]
    assert drv_client._subagent_attr.native_turn_active is False
    assert drv_client._activity.native_turn_active is False
    assert any(ev.event == "native_turn_ended" for ev in ev_drv.get_events(0))
    db_ho.close()
    db_13.close()
    db_p.close()
    db.close()
