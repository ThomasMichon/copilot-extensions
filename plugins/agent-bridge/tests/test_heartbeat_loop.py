"""Idle heartbeat: in-memory ticks while no session has maintenance work."""

from __future__ import annotations

import asyncio
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from zdd import routing

from agent_bridge import app as app_module
from agent_bridge import cold_outages
from agent_bridge.heartbeat_loop import HeartbeatHooks, heartbeat_idle, run_heartbeat_loop
from agent_bridge.session_manager import Session, SessionManager
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget


def _session(status: SessionStatus, *, running: bool | None) -> Session:
    session = Session("s1", "calm-lake", SpawnTarget(type="local", cwd="/wt"))
    session.status = status
    client: Any = None if running is None else SimpleNamespace(is_running=running)
    session.client = client
    return session


def _manager(sessions: dict[str, Session], records: list[str] | None = None) -> SessionManager:
    manager: Any = SessionManager.__new__(SessionManager)  # no database or startup work
    manager._sessions = sessions
    manager._host_index = None if records is None else SimpleNamespace(
        all=lambda: [SimpleNamespace(session_id=record) for record in records],
    )
    return manager  # type: ignore[no-any-return]


class TestHeartbeatWorkPending:
    def test_idle_daemon_has_no_heartbeat_work(self) -> None:
        assert not _manager({}).heartbeat_work_pending()
        assert not _manager({}, records=[]).heartbeat_work_pending()
        sessions = {
            "i": _session(SessionStatus.IDLE, running=None),
            "e": _session(SessionStatus.ENDED, running=None),
            "f": _session(SessionStatus.FAILED, running=None),
        }
        assert not _manager(sessions, records=["e", "f", "gone"]).heartbeat_work_pending()

    @pytest.mark.parametrize(("status", "running"), [
        (SessionStatus.RUNNING, None),
        (SessionStatus.IDLE, False),
        (SessionStatus.IDLE, True),
    ])
    def test_running_or_client_backed_session_is_pending(
        self, status: SessionStatus, running: bool | None,
    ) -> None:
        assert _manager({"s": _session(status, running=running)}).heartbeat_work_pending()

    def test_retained_host_record_is_pending(self) -> None:
        stopped = _session(SessionStatus.STOPPED, running=None)
        assert _manager({"s": stopped}, records=["s"]).heartbeat_work_pending()

    def test_a_due_remote_retirement_is_pending(self) -> None:
        manager: Any = _manager({}, records=[])
        book = manager._retirement_book()
        book.note(SimpleNamespace(session_id="orphan", nonce="n", host_pid=1, child_pid=2))
        assert manager.heartbeat_work_pending()

    @pytest.mark.parametrize(("retry_in", "enabled", "pending"), [
        (-1.0, True, True),
        (60.0, True, False),
        (-1.0, False, False),
    ], ids=["due", "backing-off", "recovery-disabled"])
    def test_only_a_due_queue_recovery_without_a_client_is_pending(
        self, retry_in: float, enabled: bool, pending: bool,
    ) -> None:
        stopped = _session(SessionStatus.STOPPED, running=None)
        stopped._queue_recovery = (1, time.time() + retry_in)  # type: ignore[attr-defined]
        stopped.background_recovery_enabled = enabled
        assert _manager({"s": stopped}, records=[]).heartbeat_work_pending() is pending


class _Sessions:
    def __init__(self) -> None:
        self.pending = False
        self.calls: list[str] = []
        self.fail: set[str] = set()

    def heartbeat_work_pending(self) -> bool:
        return self.pending

    def _record(self, name: str) -> None:
        self.calls.append(name)
        if name in self.fail:
            raise RuntimeError(name)

    def note_heartbeats(self, now: float | None = None) -> int:
        self._record("heartbeat")
        return 0

    async def recover_disconnected_hosts(self) -> int:
        self._record("reattach")
        return 0

    async def retry_remote_retirements(self) -> int:
        self._record("retirements")
        return 0

    async def refresh_host_reapable(self) -> None:
        self._record("reapable")

    async def reconcile_wedged_running(self, now: float | None = None) -> int:
        self._record("wedged")
        return 0


_ALL_STEPS = ["heartbeat", "reattach", "retirements", "reapable", "wedged"]


class _Loop:
    """Drives ``run_heartbeat_loop`` one tick at a time."""

    def __init__(self, *, ready: bool = True, idle_interval: float = 60.0) -> None:
        self.sessions = _Sessions()
        self.state = SimpleNamespace(cold_recovery_ready=ready)
        self.idle_interval = idle_interval
        self.checkpoints: list[str] = []
        self.back_off_at: set[str] = set()
        self.cold = 0
        self.ticks = 0
        self.limit = 0
        self._done = asyncio.Event()
        self.hooks = HeartbeatHooks(
            interval=self._interval,
            idle_interval=lambda: self.idle_interval,
            backoff=self._backoff,
            recover_cold=self._recover_cold,
            maintenance_ready=lambda: True,
        )

    async def _backoff(self, checkpoint: str) -> bool:
        self.checkpoints.append(checkpoint)
        return checkpoint in self.back_off_at

    async def _recover_cold(self) -> int:
        self.cold += 1
        if self.state.cold_recovery_ready:
            self.state.cold_recovery_full_pass_at = time.monotonic()
        return 0

    def _interval(self) -> float:
        if self.ticks >= self.limit:
            self._done.set()
            return 3600.0  # parked until cancelled
        self.ticks += 1
        return 0.0

    async def run(self, ticks: int) -> None:
        self.ticks, self.limit = 0, ticks
        self._done.clear()
        task = asyncio.create_task(run_heartbeat_loop(self.sessions, self.state, self.hooks))
        try:
            await asyncio.wait_for(self._done.wait(), 5)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


@pytest.mark.asyncio
async def test_idle_ticks_skip_cold_recovery_and_maintenance() -> None:
    loop = _Loop()
    await loop.run(ticks=20)
    assert loop.cold == 1
    assert loop.checkpoints == [
        "iteration-boundary:heartbeat", "pre-mutation:recover-disconnected-hosts",
    ]
    assert loop.sessions.calls == []


@pytest.mark.asyncio
async def test_cold_recovery_repeats_once_idle_interval_elapses() -> None:
    loop = _Loop(idle_interval=0.0)
    await loop.run(ticks=5)
    assert loop.cold == 5
    assert loop.sessions.calls == []


@pytest.mark.asyncio
async def test_cold_recovery_runs_every_tick_until_ready() -> None:
    loop = _Loop(ready=False)
    await loop.run(ticks=4)
    assert loop.cold == 4
    assert loop.sessions.calls == []


@pytest.mark.asyncio
async def test_pending_work_runs_every_step_each_tick() -> None:
    loop = _Loop()
    loop.sessions.pending = True
    await loop.run(ticks=3)
    assert loop.cold == 3
    assert loop.sessions.calls == _ALL_STEPS * 3
    assert loop.checkpoints[:7] == [
        "iteration-boundary:heartbeat",
        "pre-mutation:recover-disconnected-hosts",
        "pre-mutation:heartbeat",
        "pre-mutation:recover-disconnected-hosts",
        "pre-mutation:retry-remote-retirements",
        "pre-mutation:refresh-host-reapable",
        "pre-mutation:reconcile-wedged-running",
    ]


@pytest.mark.asyncio
async def test_step_failure_is_isolated_and_backoff_ends_the_tick() -> None:
    loop = _Loop()
    loop.sessions.pending = True
    loop.sessions.fail = {"reattach"}
    await loop.run(ticks=1)
    assert loop.sessions.calls == _ALL_STEPS

    loop.sessions.calls.clear()
    loop.back_off_at = {"pre-mutation:refresh-host-reapable"}
    await loop.run(ticks=1)
    assert loop.sessions.calls == ["heartbeat", "reattach", "retirements"]


def test_idle_gate_needs_a_ready_full_pass() -> None:
    sessions = _Sessions()
    assert not heartbeat_idle(sessions, SimpleNamespace(cold_recovery_ready=True), 60.0)
    stale = SimpleNamespace(cold_recovery_ready=False, cold_recovery_full_pass_at=100.0)
    assert not heartbeat_idle(sessions, stale, 60.0, now=110.0)
    fresh = SimpleNamespace(cold_recovery_ready=True, cold_recovery_full_pass_at=100.0)
    assert heartbeat_idle(sessions, fresh, 60.0, now=159.0)
    assert not heartbeat_idle(sessions, fresh, 60.0, now=160.0)
    sessions.pending = True
    assert not heartbeat_idle(sessions, fresh, 60.0, now=110.0)


def _owned_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, ready: bool) -> FastAPI:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    endpoint = routing.publish_active(
        tmp_path, bind="127.0.0.1", port=44003, pid=os.getpid(), version="fixture",
    )
    app = FastAPI()
    app.state.session_manager = SimpleNamespace(is_draining=False)
    app.state.bound_port = endpoint.port
    app.state.ready = True
    app.state.cold_recovery_ready = ready
    return app


@pytest.mark.asyncio
@pytest.mark.parametrize("ready", [True, False])
async def test_owned_cold_recovery_stamps_only_a_full_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, ready: bool,
) -> None:
    confirmed: list[bool] = []

    async def recover(
        _manager: object, *, automatic: bool, confirmed_only: bool, still_owner: Callable[[], Awaitable[bool]],
    ) -> int:
        assert await still_owner()
        confirmed.append(confirmed_only)
        return 0

    monkeypatch.setattr(cold_outages, "recover", recover)
    app = _owned_app(tmp_path, monkeypatch, ready=ready)
    before = time.monotonic()
    from agent_bridge.app_supersession import recover_owned_cold

    assert await recover_owned_cold(app, automatic=True) == 0
    assert confirmed == [not ready]
    stamp = getattr(app.state, "cold_recovery_full_pass_at", None)
    assert (stamp is not None and stamp >= before) is ready


@pytest.mark.asyncio
async def test_failed_cold_recovery_does_not_defer_the_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cold_outages, "recover", AsyncMock(side_effect=OSError("busy")))
    app = _owned_app(tmp_path, monkeypatch, ready=True)
    from agent_bridge.app_supersession import recover_owned_cold

    assert await recover_owned_cold(app, automatic=True) == 0
    assert getattr(app.state, "cold_recovery_full_pass_at", None) is None


async def _eventually(predicate: Callable[[], bool]) -> None:
    async def wait() -> None:
        while not predicate():
            await asyncio.sleep(.01)

    await asyncio.wait_for(wait(), 5)


@pytest.mark.asyncio
async def test_daemon_heartbeat_wires_the_idle_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.agent_registry_resolver import AgentResolver
    from agent_bridge.models import ServiceConfig

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("AGENT_BRIDGE_SELF_RETIRE", "0")
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "absent.yaml"))
    monkeypatch.setattr(app_module, "_HEARTBEAT_INTERVAL_S", .01)
    monkeypatch.setattr(app_module, "_HEARTBEAT_IDLE_INTERVAL_S", 3600.0)
    monkeypatch.setattr(app_module, "daemon_resolver", lambda _cfg: AgentResolver({}, {}))
    monkeypatch.setattr(app_module, "start_agent_roster_cache", AsyncMock())
    monkeypatch.setattr(app_module, "stop_agent_roster_cache", AsyncMock())
    monkeypatch.setattr(app_module, "start_worktree_cache", lambda *_a: None)
    monkeypatch.setattr(app_module, "stop_worktree_cache", AsyncMock())
    monkeypatch.setattr(app_module, "_start_credential_relay", AsyncMock(return_value=None))
    monkeypatch.setattr(app_module, "shutdown_ssh", AsyncMock())
    cold: list[float] = []
    maintenance: list[str] = []
    pending = {"work": False}

    async def governance(_governance: object, _checkpoint: str, *, loop_name: str) -> bool:
        return False

    async def recover_cold(app: FastAPI, *_args: object, automatic: bool = False) -> int:
        if automatic:
            cold.append(time.monotonic())
            if app.state.cold_recovery_ready:
                app.state.cold_recovery_full_pass_at = time.monotonic()
        return 0

    def maintain(name: str) -> Callable[[SessionManager], Awaitable[None]]:
        async def run(_self: SessionManager) -> None:
            maintenance.append(name)
        return run

    monkeypatch.setattr(app_module, "_governance_backoff", governance)
    monkeypatch.setattr(app_module, "_recover_owned_cold", recover_cold)
    monkeypatch.setattr(SessionManager, "heartbeat_work_pending", lambda _self: pending["work"])
    monkeypatch.setattr(
        SessionManager, "note_heartbeats", lambda _self: maintenance.append("heartbeat"),
    )
    for method in ("recover_disconnected_hosts", "retry_remote_retirements",
                   "refresh_host_reapable", "reconcile_wedged_running"):
        monkeypatch.setattr(SessionManager, method, maintain(method))
    app = app_module.create_app(
        config=ServiceConfig(port=0, db_path=str(tmp_path / "idle.db"),
                             enable_credential_relay=False),
        token="synthetic",
    )
    async with app.router.lifespan_context(app):
        await _eventually(lambda: len(cold) == 1)
        await asyncio.sleep(.2)  # ~20 idle ticks
        assert len(cold) == 1
        assert maintenance == []

        pending["work"] = True
        await _eventually(lambda: "reconcile_wedged_running" in maintenance)
        assert len(cold) >= 2
