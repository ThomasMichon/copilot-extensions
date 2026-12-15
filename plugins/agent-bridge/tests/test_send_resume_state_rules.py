"""Focused tests for Rules 1 & 2: state-gated sends and queued resume while stopping."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from agent_bridge import hosting_policy
from agent_bridge.core_v2.engine import SessionEngine
from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.core_v2.reconciler import ConnectedHost, RegistrationReconciler
from agent_bridge.core_v2.session_view import SessionRegistryStore
from agent_bridge.core_v2.transports import HostRegistration, VenueCapabilities
from agent_bridge.db import Database
from agent_bridge.routes.sessions import router as sessions_router
from agent_bridge.session_manager import SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


class _GatedTunnel:
    def __init__(self, port: int) -> None:
        self.local_host = "127.0.0.1"
        self.local_port = port

    async def close(self) -> None:
        return None


class _GatedTransport:
    def __init__(self) -> None:
        self.venue_id = "local"
        self.capabilities = VenueCapabilities()
        self.registrations: dict[str, HostRegistration] = {}
        self.launch_calls = 0
        self.stop_calls = 0
        self.launch_entered: asyncio.Event | None = None
        self.launch_gate: asyncio.Event | None = None
        self.stop_entered: asyncio.Event | None = None
        self.stop_gate: asyncio.Event | None = None

    async def list_registrations(self, session_id: str | None = None) -> list[HostRegistration]:
        if session_id is not None:
            reg = self.registrations.get(session_id)
            return [reg] if reg is not None else []
        return list(self.registrations.values())

    async def open_tunnel(self, reg: HostRegistration) -> _GatedTunnel:
        return _GatedTunnel(reg.remote_port)

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
    ) -> HostRegistration:
        self.launch_calls += 1
        if self.launch_entered is not None:
            self.launch_entered.set()
        if self.launch_gate is not None:
            await self.launch_gate.wait()
        reg = HostRegistration(
            session_id=session_id,
            launch_id=launch_id,
            remote_port=42000 + self.launch_calls,
            host_pid=52000 + self.launch_calls,
        )
        self.registrations[session_id] = reg
        return reg

    async def stop_host(self, reg: HostRegistration, *, secret_hex: str = "") -> bool:
        self.stop_calls += 1
        if self.stop_entered is not None:
            self.stop_entered.set()
        if self.stop_gate is not None:
            await self.stop_gate.wait()
        self.registrations.pop(reg.session_id, None)
        return True

    async def is_target_awake(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


class _GatedDriver:
    def __init__(self, connected: ConnectedHost, registry: SessionRegistryStore) -> None:
        self.connected = connected
        self._registry = registry
        self.prompts: list[str] = []
        self.last_acked = 0
        self.acp_sid = f"acp-{connected.registration.session_id}"
        self.turn_entered: asyncio.Event | None = None
        self.turn_gate: asyncio.Event | None = None

    async def connect(self, *, adopt: bool = False) -> str:
        self._registry.update_acp_session_id(self.connected.registration.session_id, self.acp_sid)
        return self.acp_sid

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
        self.prompts.append(prompt)
        if self.turn_entered is not None:
            self.turn_entered.set()
        if self.turn_gate is not None:
            await self.turn_gate.wait()
        self.last_acked += 1
        return {"stop_reason": "end_turn", "acp_session_id": self.acp_sid, "text": f"ok:{prompt}"}

    async def interrupt(self) -> None:
        return None

    async def close(self) -> None:
        return None


async def _fake_attach(host: str, port: int, reg: HostRegistration, target: Any) -> Any:
    raw = SimpleNamespace(detach=AsyncMock(), aclose=AsyncMock(), close=AsyncMock())
    hello = SimpleNamespace(last_seq=0, child_alive=True, child_exit_code=None, child_pid=reg.host_pid)
    return SimpleNamespace(client=raw, hello=hello, generation="gen-1")


async def _build_v2_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[FastAPI, CoreV2SessionFacade, _GatedTransport, list[_GatedDriver]]:
    from agent_bridge.core_v2 import facade as facade_mod, transport_builder as tb_mod

    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    monkeypatch.setattr(tb_mod, "supports_core_v2_target", lambda *_a, **_kw: True)
    monkeypatch.setattr(facade_mod, "supports_core_v2_target", lambda *_a, **_kw: True)

    db = Database(tmp_path / "sessions.db")
    legacy = SessionManager(db)
    registry = SessionRegistryStore(tmp_path / "v2.db")
    transport = _GatedTransport()
    drivers: list[_GatedDriver] = []

    def _make_driver(conn: ConnectedHost) -> _GatedDriver:
        drv = _GatedDriver(conn, registry)
        drivers.append(drv)
        return drv

    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=_make_driver,
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=registry,
        transport_factory=lambda _sid, _meta: transport,
        enabled=True,
    )
    app = FastAPI()
    app.state.session_manager = facade
    app.state.db = db
    app.state.ready = True
    app.include_router(sessions_router)
    return app, facade, transport, drivers


@pytest.mark.asyncio
async def test_core_v2_rule1_and_rule2_full_state_matrix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, facade, transport, drivers = await _build_v2_app(tmp_path, monkeypatch)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge",
        ) as client:
            # 1. Start session and verify STARTED (IDLE + RUNNING) accepts & queues.
            view = await facade.start_session(
                SpawnTarget(type="local", cwd=str(tmp_path)), session_id="v2-rules"
            )
            sid = view.session_id
            assert view.status is SessionStatus.IDLE

            # Block first turn so the session stays RUNNING while a second send queues.
            drivers[-1].turn_entered = asyncio.Event()
            drivers[-1].turn_gate = asyncio.Event()
            r1 = await client.post(
                f"/api/v1/sessions/{sid}/messages",
                json={"prompt": "first", "idempotency_key": "k-1"},
            )
            assert r1.status_code == 202 and r1.json()["queued"] is True
            await asyncio.wait_for(drivers[-1].turn_entered.wait(), timeout=2.0)

            r2 = await client.post(
                f"/api/v1/sessions/{sid}/messages",
                json={"prompt": "second-while-running", "idempotency_key": "k-2"},
            )
            assert r2.status_code == 202 and r2.json()["queued"] is True
            drivers[-1].turn_gate.set()
            for _ in range(100):
                if "second-while-running" in drivers[-1].prompts:
                    break
                await asyncio.sleep(0.02)
            assert drivers[-1].prompts == ["first", "second-while-running"]

            # 2. Gate stop_host so the session stays STOPPING.
            transport.stop_entered = asyncio.Event()
            transport.stop_gate = asyncio.Event()
            stop_task = asyncio.create_task(facade.stop_session(sid, reap_host=True))
            await asyncio.wait_for(transport.stop_entered.wait(), timeout=2.0)

            # GET status exposes stopping=True additively while keeping legacy-compatible live status.
            st = await client.get(f"/api/v1/sessions/{sid}")
            assert st.status_code == 200
            assert st.json()["stopping"] is True
            assert st.json()["status"] == "idle"

            # Rule 1 (STOPPING): both /messages and /turns reject with 409 session_stopping.
            r_stopping_msg = await client.post(
                f"/api/v1/sessions/{sid}/messages",
                json={"prompt": "nope-stopping", "idempotency_key": "k-stopping"},
            )
            assert r_stopping_msg.status_code == 409
            assert r_stopping_msg.json()["detail"]["code"] == "session_stopping"
            assert r_stopping_msg.json()["detail"]["requires_resume"] is True

            r_stopping_turn = await client.post(
                f"/api/v1/sessions/{sid}/turns",
                json={"prompt": "nope-stopping-turn", "queue": True},
            )
            assert r_stopping_turn.status_code == 409
            assert "session_stopping:" in str(r_stopping_turn.json()["detail"])

            # Rule 2 (Resume while STOPPING): queues & coalesces resume, returns 202.
            transport.launch_entered = asyncio.Event()
            transport.launch_gate = asyncio.Event()
            launches_before = transport.launch_calls

            r_res1 = await client.post(f"/api/v1/sessions/{sid}/resume")
            r_res2 = await client.post(f"/api/v1/sessions/{sid}/resume")
            assert r_res1.status_code == 202 and r_res1.json()["resume_queued"] is True
            assert r_res1.json()["stopping"] is True
            assert r_res2.status_code == 202 and r_res2.json()["resume_queued"] is True

            # Release stop -> queued resume begins automatically and enters STARTING.
            transport.stop_gate.set()
            await stop_task
            await asyncio.wait_for(transport.launch_entered.wait(), timeout=2.0)

            st_starting = await client.get(f"/api/v1/sessions/{sid}")
            assert st_starting.status_code == 200 and st_starting.json()["status"] == "starting"

            # Rule 1 (STARTING): both /messages and /turns accept, queue, and report queued status!
            r_start_msg = await client.post(
                f"/api/v1/sessions/{sid}/messages",
                json={"prompt": "queued-during-starting-msg", "idempotency_key": "k-start-msg"},
            )
            assert r_start_msg.status_code == 202 and r_start_msg.json()["queued"] is True

            r_start_turn = await client.post(
                f"/api/v1/sessions/{sid}/turns",
                json={"prompt": "queued-during-starting-turn", "queue": False},
            )
            assert r_start_turn.status_code == 202
            assert r_start_turn.json()["queued"] is True
            assert r_start_turn.json()["status"] == "starting"

            # Release launch -> transitions to IDLE and drains both queued prompts!
            transport.launch_gate.set()
            for _ in range(150):
                if (
                    len(drivers) >= 2
                    and "queued-during-starting-msg" in drivers[-1].prompts
                    and "queued-during-starting-turn" in drivers[-1].prompts
                ):
                    break
                await asyncio.sleep(0.02)
            assert transport.launch_calls == launches_before + 1  # coalesced into 1 resume!
            assert "queued-during-starting-msg" in drivers[-1].prompts
            assert "queued-during-starting-turn" in drivers[-1].prompts

            # 3. Stop cleanly (no queued resume) and verify Rule 1 (STOPPED) rejects.
            transport.stop_entered = None
            transport.stop_gate = None
            transport.launch_entered = None
            transport.launch_gate = None
            await facade.stop_session(sid, reap_host=True)

            r_stopped_msg = await client.post(
                f"/api/v1/sessions/{sid}/messages",
                json={"prompt": "nope-stopped", "idempotency_key": "k-stopped"},
            )
            assert r_stopped_msg.status_code == 409
            assert r_stopped_msg.json()["detail"]["code"] == "session_stopped"
            assert r_stopped_msg.json()["detail"]["requires_resume"] is True

            r_stopped_turn = await client.post(
                f"/api/v1/sessions/{sid}/turns",
                json={"prompt": "nope-stopped-turn", "queue": True},
            )
            assert r_stopped_turn.status_code == 409
            assert "session_stopped:" in str(r_stopped_turn.json()["detail"])

            # Duplicate replay of earlier accepted message still returns 202 duplicate=True.
            r_dup = await client.post(
                f"/api/v1/sessions/{sid}/messages",
                json={"prompt": "first", "idempotency_key": "k-1"},
            )
            assert r_dup.status_code == 202 and r_dup.json()["duplicate"] is True
    finally:
        await facade.shutdown_core_v2()
        facade._legacy.db.close()


@pytest.mark.asyncio
async def test_legacy_rule2_resume_while_stopping_queues_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    db = Database(tmp_path / "legacy.db")
    mgr = SessionManager(db)
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    from agent_bridge.session_manager import Session

    session = Session("leg-1", "leg-1", target)
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-leg-1"
    stop_entered = asyncio.Event()
    stop_gate = asyncio.Event()

    async def slow_shutdown() -> None:
        stop_entered.set()
        await stop_gate.wait()

    client = MagicMock()
    client.is_running = True
    client.has_active_background_tasks = False
    client._prompt_in_flight = False
    client.shutdown = AsyncMock(side_effect=slow_shutdown)
    client.cancel_prompt = AsyncMock()
    session.client = client
    mgr._sessions["leg-1"] = session
    db.create_session(
        session_id="leg-1",
        name="leg-1",
        agent_name=None,
        caller_id=None,
        target_dir=str(tmp_path),
        target_type="local",
        status="idle",
        now=1.0,
        target_json=target.to_json(),
        acp_session_id="acp-leg-1",
    )

    resumed_called = asyncio.Event()

    async def fake_resume_admitted(*_a: Any, **_kw: Any) -> Session:
        session.status = SessionStatus.IDLE
        fresh = MagicMock()
        fresh.is_running = True
        session.client = fresh
        resumed_called.set()
        return session

    monkeypatch.setattr(hosting_policy, "require_session_hosting", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(mgr, "_resume_session_admitted", fake_resume_admitted)

    app = FastAPI()
    app.state.session_manager = mgr
    app.state.db = db
    app.include_router(sessions_router)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge",
        ) as http_client:
            stop_task = asyncio.create_task(mgr.stop_session("leg-1"))
            await asyncio.wait_for(stop_entered.wait(), timeout=2.0)

            # Send rejected with 409 session_stopping while stopping.
            r_msg = await http_client.post(
                "/api/v1/sessions/leg-1/messages",
                json={"prompt": "too early", "idempotency_key": "k-leg-1"},
            )
            assert r_msg.status_code == 409
            assert r_msg.json()["detail"]["code"] == "session_stopping"

            # Resume while stopping queues and returns 202 with stopping=True.
            r_res = await http_client.post("/api/v1/sessions/leg-1/resume")
            assert r_res.status_code == 202
            assert r_res.json()["stopping"] is True
            assert r_res.json()["resume_queued"] is True

            # Release stop -> queued resume runs after stop completes!
            stop_gate.set()
            await stop_task
            await asyncio.wait_for(resumed_called.wait(), timeout=2.0)
            assert session.status is SessionStatus.IDLE
    finally:
        db.close()


@pytest.mark.asyncio
async def test_core_v2_stopped_with_retained_backlog_returns_session_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, facade, _transport, _drivers = await _build_v2_app(tmp_path, monkeypatch)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge",
        ) as client:
            view = await facade.start_session(
                SpawnTarget(type="local", cwd=str(tmp_path)), session_id="v2-backlog-stop"
            )
            sid = view.session_id
            facade._registry.enqueue_pending_prompt(sid, "retained-prompt", caller_id="c1")
            await facade.stop_session(sid, reap_host=True)

            r_turn = await client.post(
                f"/api/v1/sessions/{sid}/turns",
                json={"prompt": "direct-after-stop", "queue": False},
            )
            assert r_turn.status_code == 409
            assert "session_stopped:" in str(r_turn.json()["detail"])
    finally:
        await facade.shutdown_core_v2()
        facade._legacy.db.close()


@pytest.mark.asyncio
async def test_core_v2_queued_resume_stop_a_resume_a_stop_b_and_resume_b(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, facade, transport, _drivers = await _build_v2_app(tmp_path, monkeypatch)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge",
        ) as client:
            view = await facade.start_session(
                SpawnTarget(type="local", cwd=str(tmp_path)), session_id="v2-seq"
            )
            sid = view.session_id

            # Sequence 1: Stop A -> Resume A -> Stop B (no Resume B) => newer stop cancels Resume A.
            transport.stop_entered = asyncio.Event()
            transport.stop_gate = asyncio.Event()
            stop_a = asyncio.create_task(facade.stop_session(sid, reap_host=True))
            await asyncio.wait_for(transport.stop_entered.wait(), timeout=2.0)

            launches_before = transport.launch_calls
            r_res_a = await client.post(f"/api/v1/sessions/{sid}/resume")
            assert r_res_a.status_code == 202 and r_res_a.json()["resume_queued"] is True

            # Start overlapping Stop B before Stop A settles, with NO subsequent Resume B.
            stop_b = asyncio.create_task(facade.stop_session(sid, reap_host=True))
            await asyncio.sleep(0)
            transport.stop_gate.set()
            await asyncio.gather(stop_a, stop_b)
            await asyncio.sleep(0.05)
            assert transport.launch_calls == launches_before
            st_after_cancel = await client.get(f"/api/v1/sessions/{sid}")
            assert st_after_cancel.json()["status"] == "stopped"

            # Sequence 2: Stop A -> Resume A -> Stop B -> Resume B => refreshes intent and resumes once!
            await facade.resume_session(sid)
            transport.stop_entered = asyncio.Event()
            transport.stop_gate = asyncio.Event()
            stop_a2 = asyncio.create_task(facade.stop_session(sid, reap_host=True))
            await asyncio.wait_for(transport.stop_entered.wait(), timeout=2.0)

            launches_before_2 = transport.launch_calls
            assert (await client.post(f"/api/v1/sessions/{sid}/resume")).status_code == 202
            stop_b2 = asyncio.create_task(facade.stop_session(sid, reap_host=True))
            await asyncio.sleep(0)
            r_res_b = await client.post(f"/api/v1/sessions/{sid}/resume")
            assert r_res_b.status_code == 202 and r_res_b.json()["resume_queued"] is True

            transport.stop_gate.set()
            await asyncio.gather(stop_a2, stop_b2)
            for _ in range(100):
                if transport.launch_calls == launches_before_2 + 1:
                    st_live = await client.get(f"/api/v1/sessions/{sid}")
                    if st_live.json()["status"] == "idle":
                        break
                await asyncio.sleep(0.02)
            assert transport.launch_calls == launches_before_2 + 1
            assert (await client.get(f"/api/v1/sessions/{sid}")).json()["status"] == "idle"
    finally:
        await facade.shutdown_core_v2()
        facade._legacy.db.close()


@pytest.mark.asyncio
async def test_legacy_resume_while_stopping_rejects_draining_with_503(
    tmp_path: Path,
) -> None:
    from unittest.mock import MagicMock
    from agent_bridge.session_manager import Session

    db = Database(tmp_path / "legacy-drain.db")
    mgr = SessionManager(db)
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    session = Session("leg-drain", "leg-drain", target)
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-leg-drain"
    stop_entered = asyncio.Event()
    stop_gate = asyncio.Event()

    async def slow_shutdown() -> None:
        stop_entered.set()
        await stop_gate.wait()

    client = MagicMock()
    client.is_running = True
    client.has_active_background_tasks = False
    client._prompt_in_flight = False
    client.shutdown = AsyncMock(side_effect=slow_shutdown)
    client.cancel_prompt = AsyncMock()
    session.client = client
    mgr._sessions["leg-drain"] = session
    db.create_session(
        session_id="leg-drain",
        name="leg-drain",
        agent_name=None,
        caller_id=None,
        target_dir=str(tmp_path),
        target_type="local",
        status="idle",
        now=1.0,
        target_json=target.to_json(),
        acp_session_id="acp-leg-drain",
    )
    app = FastAPI()
    app.state.session_manager = mgr
    app.state.db = db
    app.include_router(sessions_router)

    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge",
        ) as http_client:
            stop_task = asyncio.create_task(mgr.stop_session("leg-drain"))
            await asyncio.wait_for(stop_entered.wait(), timeout=2.0)
            mgr._draining = True
            r_res = await http_client.post("/api/v1/sessions/leg-drain/resume")
            assert r_res.status_code == 503
            stop_gate.set()
            await stop_task
    finally:
        db.close()


def test_cooperative_stop_continues_provider_stop_on_session_stopping() -> None:
    from agent_bridge.client import BridgeClientError
    from agent_bridge.session_stop import SESSION_STOPPING, run_stop

    class _Client:
        def __init__(self) -> None:
            self.stopped_calls: list[tuple[str, bool, bool]] = []
            self._stopped = False

        def daemon_supports(self, _ver: int) -> bool:
            return True

        def get_session(self, sid: str) -> dict[str, Any]:
            return {
                "session_id": sid,
                "status": "stopped" if self._stopped else "idle",
                "turn_count": 1,
            }

        def submit_stop_notice(self, sid: str, _prompt: str) -> dict[str, Any]:
            raise BridgeClientError(409, f"{SESSION_STOPPING}: Session {sid} is stopping")

        def stop_session(self, sid: str, *, force: bool = False, reap_host: bool = False) -> None:
            self.stopped_calls.append((sid, force, reap_host))
            self._stopped = True

    c = _Client()
    res = run_stop(c, "s-1", grace=5.0, reap_host=True, sleep=lambda _s: None)
    assert res["outcome"] == "stopped"
    assert res["acknowledged"] is False
    assert c.stopped_calls == [("s-1", False, True)]


@pytest.mark.asyncio
async def test_core_v2_interrupted_queued_resume_preserves_newer_resume_b(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, facade, transport, _drivers = await _build_v2_app(tmp_path, monkeypatch)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge",
        ) as client:
            view = await facade.start_session(
                SpawnTarget(type="local", cwd=str(tmp_path)), session_id="v2-interrupt-b"
            )
            sid = view.session_id

            # Stop A -> Resume A begins launching and pauses at transport.launch.
            transport.stop_entered = asyncio.Event()
            transport.stop_gate = asyncio.Event()
            stop_a = asyncio.create_task(facade.stop_session(sid, reap_host=True))
            await asyncio.wait_for(transport.stop_entered.wait(), timeout=2.0)

            launch_a_entered = asyncio.Event()
            launch_a_gate = asyncio.Event()
            transport.launch_entered = launch_a_entered
            transport.launch_gate = launch_a_gate
            assert (await client.post(f"/api/v1/sessions/{sid}/resume")).status_code == 202

            transport.stop_gate.set()
            await stop_a
            await asyncio.wait_for(launch_a_entered.wait(), timeout=2.0)

            # While Resume A is mid-launch, Stop B arrives and blocks on stop_host (waiting on launch_a).
            # Then Resume B arrives while Stop B is stopping and refreshes intent!
            transport.stop_entered = asyncio.Event()
            transport.stop_gate = asyncio.Event()
            stop_b = asyncio.create_task(facade.stop_session(sid, reap_host=True))
            await asyncio.sleep(0)
            r_res_b = await client.post(f"/api/v1/sessions/{sid}/resume")
            assert r_res_b.status_code == 202 and r_res_b.json()["resume_queued"] is True

            # Unblock Launch A (invalidated by Stop B) and Stop B; Resume B MUST execute and land IDLE!
            transport.launch_entered = None
            transport.launch_gate = None
            launch_a_gate.set()
            transport.stop_gate.set()
            await stop_b

            for _ in range(150):
                st = await client.get(f"/api/v1/sessions/{sid}")
                if st.json()["status"] == "idle" and st.json()["stopping"] is False:
                    break
                await asyncio.sleep(0.02)
            st_final = (await client.get(f"/api/v1/sessions/{sid}")).json()
            assert st_final["status"] == "idle"
            assert st_final["stopping"] is False
    finally:
        await facade.shutdown_core_v2()
        facade._legacy.db.close()


@pytest.mark.asyncio
async def test_core_v2_queued_resume_revalidates_stop_seq_after_hosting_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, facade, transport, _drivers = await _build_v2_app(tmp_path, monkeypatch)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge",
        ) as client:
            view = await facade.start_session(
                SpawnTarget(type="local", cwd=str(tmp_path)), session_id="v2-policy-fence"
            )
            sid = view.session_id

            # Stop A -> Resume A queued.
            transport.stop_entered = asyncio.Event()
            transport.stop_gate = asyncio.Event()
            stop_a = asyncio.create_task(facade.stop_session(sid, reap_host=True))
            await asyncio.wait_for(transport.stop_entered.wait(), timeout=2.0)
            assert (await client.post(f"/api/v1/sessions/{sid}/resume")).status_code == 202

            policy_entered = asyncio.Event()
            policy_gate = asyncio.Event()
            orig_policy = facade._check_hosting_policy

            async def gated_policy(*args: Any, **kwargs: Any) -> None:
                if kwargs.get("operation") == "resume":
                    policy_entered.set()
                    await policy_gate.wait()
                await orig_policy(*args, **kwargs)

            monkeypatch.setattr(facade, "_check_hosting_policy", gated_policy)

            # Finish Stop A -> Resume A enters _check_hosting_policy and pauses.
            launches_before = transport.launch_calls
            transport.stop_gate.set()
            await stop_a
            await asyncio.wait_for(policy_entered.wait(), timeout=2.0)

            # Stop B runs to completion while Resume A is paused in hosting policy!
            transport.stop_entered = None
            transport.stop_gate = None
            await facade.stop_session(sid, reap_host=True)

            # Sends after Stop B completes (before Resume A's policy check returns) MUST
            # receive 409 session_stopped, NOT 202 queued under stale STARTING!
            r_msg_after_b = await client.post(
                f"/api/v1/sessions/{sid}/messages",
                json={"prompt": "must-not-queue-after-stop-b", "idempotency_key": "k-after-b"},
            )
            assert r_msg_after_b.status_code == 409
            assert r_msg_after_b.json()["detail"]["code"] == "session_stopped"

            # Release hosting policy -> Resume A MUST see stale stop_seq and NOT launch!
            policy_gate.set()
            await asyncio.sleep(0.05)
            assert transport.launch_calls == launches_before
            st = (await client.get(f"/api/v1/sessions/{sid}")).json()
            assert st["status"] == "stopped"
    finally:
        await facade.shutdown_core_v2()
        facade._legacy.db.close()


@pytest.mark.asyncio
async def test_legacy_waiting_stop_b_cancels_queued_resume_a(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock
    from agent_bridge.session_manager import Session

    db = Database(tmp_path / "legacy-stop-b.db")
    mgr = SessionManager(db)
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    session = Session("leg-b", "leg-b", target)
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-leg-b"
    stop_a_entered = asyncio.Event()
    stop_a_gate = asyncio.Event()

    async def slow_shutdown() -> None:
        stop_a_entered.set()
        await stop_a_gate.wait()

    client = MagicMock()
    client.is_running = True
    client.has_active_background_tasks = False
    client._prompt_in_flight = False
    client.shutdown = AsyncMock(side_effect=slow_shutdown)
    client.cancel_prompt = AsyncMock()
    session.client = client
    mgr._sessions["leg-b"] = session
    db.create_session(
        session_id="leg-b",
        name="leg-b",
        agent_name=None,
        caller_id=None,
        target_dir=str(tmp_path),
        target_type="local",
        status="idle",
        now=1.0,
        target_json=target.to_json(),
        acp_session_id="acp-leg-b",
    )

    resumed_calls: list[str] = []

    async def fake_resume_admitted(sid: str, *_a: Any, **_kw: Any) -> Session:
        resumed_calls.append(sid)
        session.status = SessionStatus.IDLE
        return session

    monkeypatch.setattr(hosting_policy, "require_session_hosting", AsyncMock(return_value=MagicMock()))
    monkeypatch.setattr(mgr, "_resume_session_admitted", fake_resume_admitted)

    try:
        stop_a = asyncio.create_task(mgr.stop_session("leg-b"))
        await asyncio.wait_for(stop_a_entered.wait(), timeout=2.0)

        # Queue Resume A while Stop A holds _lifecycle_lock.
        res_a = await mgr.resume_session("leg-b")
        assert getattr(res_a, "resume_queued", False) is True

        # Start Stop B waiting behind Stop A on _lifecycle_lock (NO Resume B!).
        stop_b = asyncio.create_task(mgr.stop_session("leg-b"))
        await asyncio.sleep(0)

        stop_a_gate.set()
        await asyncio.gather(stop_a, stop_b)
        await asyncio.sleep(0.05)

        assert resumed_calls == []
        assert session.status is SessionStatus.STOPPED
    finally:
        db.close()


@pytest.mark.asyncio
async def test_legacy_idle_dead_client_with_backlog_recovers_on_queued_send(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock
    from agent_bridge.session_manager import Session

    db = Database(tmp_path / "legacy-idle-backlog.db")
    mgr = SessionManager(db)
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    session = Session("leg-idle", "leg-idle", target)
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-leg-idle"
    dead_client = MagicMock()
    dead_client.is_running = False
    session.client = dead_client
    mgr._sessions["leg-idle"] = session
    db.create_session(
        session_id="leg-idle",
        name="leg-idle",
        agent_name=None,
        caller_id=None,
        target_dir=str(tmp_path),
        target_type="local",
        status="idle",
        now=1.0,
        target_json=target.to_json(),
        acp_session_id="acp-leg-idle",
    )
    db.enqueue_prompt("leg-idle", "earlier-backlog", 1.0)

    resumed_calls: list[str] = []

    async def fake_resume(sid: str, *_a: Any, **_kw: Any) -> Session:
        resumed_calls.append(sid)
        return session

    monkeypatch.setattr(mgr, "resume_session", fake_resume)
    try:
        res = await mgr.submit_or_queue_prompt("leg-idle", "new-queued")
        assert res["queued"] is True
        assert resumed_calls == ["leg-idle"]
        assert db.count_pending_prompts("leg-idle") == 2
    finally:
        db.close()


@pytest.mark.asyncio
async def test_shutdown_cancels_and_awaits_legacy_queued_resume_tasks(
    tmp_path: Path,
) -> None:
    from unittest.mock import MagicMock
    from agent_bridge.queued_resume import cancel_all_queued_resumes, has_queued_resume
    from agent_bridge.session_manager import Session

    db = Database(tmp_path / "legacy-shutdown.db")
    mgr = SessionManager(db)
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    session = Session("leg-shut", "leg-shut", target)
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-leg-shut"
    stop_entered = asyncio.Event()
    stop_gate = asyncio.Event()

    async def slow_shutdown() -> None:
        stop_entered.set()
        await stop_gate.wait()

    client = MagicMock()
    client.is_running = True
    client.has_active_background_tasks = False
    client._prompt_in_flight = False
    client.shutdown = AsyncMock(side_effect=slow_shutdown)
    client.cancel_prompt = AsyncMock()
    session.client = client
    mgr._sessions["leg-shut"] = session
    db.create_session(
        session_id="leg-shut",
        name="leg-shut",
        agent_name=None,
        caller_id=None,
        target_dir=str(tmp_path),
        target_type="local",
        status="idle",
        now=1.0,
        target_json=target.to_json(),
        acp_session_id="acp-leg-shut",
    )

    try:
        stop_task = asyncio.create_task(mgr.stop_session("leg-shut"))
        await asyncio.wait_for(stop_entered.wait(), timeout=2.0)

        res = await mgr.resume_session("leg-shut")
        assert getattr(res, "resume_queued", False) is True
        assert has_queued_resume(mgr, "leg-shut") is True
        queued_task = getattr(mgr, "_queued_resumes")["leg-shut"]

        # Shutdown cancels and awaits legacy queued-resume tasks before closing DB,
        # and tolerates bare non-manager doubles (e.g. object()) cleanly.
        await cancel_all_queued_resumes(object())
        await cancel_all_queued_resumes(mgr)
        assert queued_task.done() is True
        assert has_queued_resume(mgr, "leg-shut") is False

        stop_gate.set()
        await stop_task
    finally:
        db.close()


@pytest.mark.asyncio
async def test_core_v2_stop_completing_during_adopted_inspection_rejects_with_session_stopped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.session_prompts import SessionStoppedError

    app, facade, _transport, _drivers = await _build_v2_app(tmp_path, monkeypatch)
    try:
        view = await facade.start_session(
            SpawnTarget(type="local", cwd=str(tmp_path)), session_id="v2-insp-race"
        )
        sid = view.session_id

        async def stop_during_inspect(_sid: str, _actor: Any, **_kw: Any) -> bool:
            await facade.stop_session(sid, reap_host=True)
            return False

        monkeypatch.setattr(facade, "_is_adopted_turn_live", stop_during_inspect)

        with pytest.raises(SessionStoppedError):
            await facade.submit_prompt(sid, "must-reject-direct")

        # Restart and test the queued path too.
        await facade.resume_session(sid)
        with pytest.raises(SessionStoppedError):
            await facade.submit_or_queue_prompt(sid, "must-reject-queued")
        assert facade.list_pending_queue(sid) == []
    finally:
        await facade.shutdown_core_v2()
        facade._legacy.db.close()


def test_legacy_session_info_projects_idle_during_relay_cleanup_window(tmp_path: Path) -> None:
    from agent_bridge.queued_resume import stopping_scope
    from agent_bridge.routes.sessions import _session_info
    from agent_bridge.session_manager import Session

    session = Session("leg-relay", "leg-relay", SpawnTarget(type="local", cwd=str(tmp_path)))
    # Simulate commit_stopped() having published STOPPED while detached relay cleanup
    # still executes inside stopping_scope(session).
    with stopping_scope(session):
        session.status = SessionStatus.STOPPED
        info = _session_info(session)
        assert info.status is SessionStatus.IDLE
        assert info.stopping is True
    info_after = _session_info(session)
    assert info_after.status is SessionStatus.STOPPED
    assert info_after.stopping is False


@pytest.mark.asyncio
async def test_legacy_refused_end_session_preserves_queued_resume(tmp_path: Path) -> None:
    from unittest.mock import MagicMock
    from agent_bridge.queued_resume import has_queued_resume, stopping_scope
    from agent_bridge.runtime_custody import RuntimeCustodyError
    from agent_bridge.session_manager import Session

    db = Database(tmp_path / "legacy-refused-end.db")
    mgr = SessionManager(db)
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    session = Session("leg-refuse-end", "leg-refuse-end", target)
    session.status = SessionStatus.IDLE
    session.acp_session_id = "acp-leg-refuse-end"
    client = MagicMock()
    client.is_running = True
    session.client = client
    mgr._sessions["leg-refuse-end"] = session
    db.create_session(
        session_id="leg-refuse-end",
        name="leg-refuse-end",
        agent_name=None,
        caller_id=None,
        target_dir=str(tmp_path),
        target_type="local",
        status="idle",
        now=1.0,
        target_json=target.to_json(),
        acp_session_id="acp-leg-refuse-end",
    )
    mgr._db.retained_recovery_held = lambda session_id: True  # type: ignore[method-assign]
    try:
        with stopping_scope(session):
            await mgr.resume_session("leg-refuse-end")
            assert has_queued_resume(mgr, "leg-refuse-end") is True
            with pytest.raises(RuntimeCustodyError):
                await mgr.end_session("leg-refuse-end")
            assert has_queued_resume(mgr, "leg-refuse-end") is True
    finally:
        from agent_bridge.queued_resume import cancel_all_queued_resumes

        await cancel_all_queued_resumes(mgr)
        db.close()


@pytest.mark.asyncio
async def test_core_v2_same_key_stop_replay_preserves_queued_resume(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, facade, transport, _drivers = await _build_v2_app(tmp_path, monkeypatch)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://bridge",
        ) as client:
            view = await facade.start_session(
                SpawnTarget(type="local", cwd=str(tmp_path)), session_id="v2-stop-replay"
            )
            sid = view.session_id

            transport.stop_entered = asyncio.Event()
            transport.stop_gate = asyncio.Event()
            stop_1 = asyncio.create_task(
                facade.stop_session(sid, reap_host=True, dedup_key="stop-k-1")
            )
            await asyncio.wait_for(transport.stop_entered.wait(), timeout=2.0)

            launches_before = transport.launch_calls
            r_res = await client.post(f"/api/v1/sessions/{sid}/resume")
            assert r_res.status_code == 202 and r_res.json()["resume_queued"] is True

            # Retry Stop A with the exact SAME dedup_key before settling.
            stop_1_retry = asyncio.create_task(
                facade.stop_session(sid, reap_host=True, dedup_key="stop-k-1")
            )
            await asyncio.sleep(0)
            transport.stop_gate.set()
            await asyncio.gather(stop_1, stop_1_retry)

            for _ in range(100):
                if transport.launch_calls == launches_before + 1:
                    st = (await client.get(f"/api/v1/sessions/{sid}")).json()
                    if st["status"] == "idle" and st["stopping"] is False:
                        break
                await asyncio.sleep(0.02)
            assert transport.launch_calls == launches_before + 1
            st_final = (await client.get(f"/api/v1/sessions/{sid}")).json()
            assert st_final["status"] == "idle"

            # Interleaved historical key retry: Stop A (kA) completes, Stop B (kB) starts,
            # Resume B is queued, then historical retry of kA arrives -> must NOT invalidate Resume B!
            transport.stop_entered = None
            transport.stop_gate = None
            await facade.stop_session(sid, reap_host=True, dedup_key="stop-kA")
            await facade.resume_session(sid)

            transport.stop_entered = asyncio.Event()
            transport.stop_gate = asyncio.Event()
            stop_b = asyncio.create_task(
                facade.stop_session(sid, reap_host=True, dedup_key="stop-kB")
            )
            await asyncio.wait_for(transport.stop_entered.wait(), timeout=2.0)

            launches_before_b = transport.launch_calls
            r_res_b = await client.post(f"/api/v1/sessions/{sid}/resume")
            assert r_res_b.status_code == 202 and r_res_b.json()["resume_queued"] is True

            # Historical retry of already-completed kA while Stop B is stopping!
            await facade.stop_session(sid, reap_host=True, dedup_key="stop-kA")

            transport.stop_gate.set()
            await stop_b
            for _ in range(100):
                if transport.launch_calls == launches_before_b + 1:
                    st_b = (await client.get(f"/api/v1/sessions/{sid}")).json()
                    if st_b["status"] == "idle" and st_b["stopping"] is False:
                        break
                await asyncio.sleep(0.02)
            assert transport.launch_calls == launches_before_b + 1
            assert (await client.get(f"/api/v1/sessions/{sid}")).json()["status"] == "idle"
    finally:
        await facade.shutdown_core_v2()
        facade._legacy.db.close()


@pytest.mark.asyncio
async def test_legacy_remote_acp_queued_resume_cancelled_by_newer_stop(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock
    from agent_bridge import remote_acp_sessions, remote_relationships
    from agent_bridge.queued_resume import cancel_all_queued_resumes, stopping_scope
    from agent_bridge.session_manager import Session

    db = Database(tmp_path / "legacy-remote.db")
    mgr = SessionManager(db)
    target = SpawnTarget(type="remote-acp", cwd="/remote")
    session = Session("leg-rem", "leg-rem", target, agent_name="remote-acp:peer")
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "acp-rem-1"
    mgr._sessions["leg-rem"] = session
    db.create_session(
        session_id="leg-rem",
        name="leg-rem",
        agent_name="remote-acp:peer",
        caller_id=None,
        target_dir="/remote",
        target_type="remote-acp",
        status="stopped",
        now=1.0,
        target_json=target.to_json(),
        acp_session_id="acp-rem-1",
    )

    policy_entered = asyncio.Event()
    policy_gate = asyncio.Event()

    async def gated_hosting(*_a: Any, **_kw: Any) -> Any:
        policy_entered.set()
        await policy_gate.wait()
        return MagicMock()

    connect_mock = AsyncMock()
    monkeypatch.setattr(hosting_policy, "require_session_hosting", gated_hosting)
    monkeypatch.setattr(remote_acp_sessions, "connect_remote_session", connect_mock)
    monkeypatch.setattr(remote_relationships, "owned", lambda _s: True)

    try:
        with stopping_scope(session):
            res = await mgr.resume_session("leg-rem")
            assert getattr(res, "resume_queued", False) is True

        # Queued Resume A wakes after Stop A and pauses inside require_session_hosting.
        await asyncio.wait_for(policy_entered.wait(), timeout=2.0)

        # Stop B arrives and advances _stop_seq while Resume A is paused!
        with stopping_scope(session):
            pass

        policy_gate.set()
        await asyncio.sleep(0.05)
        connect_mock.assert_not_awaited()
        assert session.status is SessionStatus.STOPPED
    finally:
        await cancel_all_queued_resumes(mgr)
        db.close()


@pytest.mark.asyncio
async def test_legacy_stale_queued_resume_paused_before_requeue_does_not_revive_after_stop_b(
    tmp_path: Path,
) -> None:
    from agent_bridge.queued_resume import (
        _EXPECTED_STOP_SEQ,
        has_queued_resume,
        maybe_queue_resume_after_stop,
        stopping_scope,
    )
    from agent_bridge.session_manager import Session
    from agent_bridge.turn_admission import TeardownRacedError

    db = Database(tmp_path / "legacy-requeue-stale.db")
    mgr = SessionManager(db)
    target = SpawnTarget(type="local", cwd=str(tmp_path))
    session = Session("leg-stale-rq", "leg-stale-rq", target)
    session.status = SessionStatus.STOPPED
    session.acp_session_id = "acp-leg-stale"
    mgr._sessions["leg-stale-rq"] = session
    try:
        # Stop A completes (stop_seq = 1).
        with stopping_scope(session):
            pass
        # Queued Resume A enters resume_session with expected_stop_seq=1, pauses in
        # session_writer verification, and Stop B starts (stop_seq = 2).
        tok = _EXPECTED_STOP_SEQ.set(1)
        try:
            with stopping_scope(session):
                with pytest.raises(TeardownRacedError):
                    maybe_queue_resume_after_stop(mgr, session)
                assert has_queued_resume(mgr, "leg-stale-rq") is False
        finally:
            _EXPECTED_STOP_SEQ.reset(tok)
    finally:
        db.close()
