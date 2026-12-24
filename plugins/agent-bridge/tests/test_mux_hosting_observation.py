"""Regression tests for validating local mux hosting liveness in Bridge inventory."""

from __future__ import annotations

import argparse
from types import SimpleNamespace
from typing import Any

import psutil
import pytest

from agent_bridge import bridge_listing_cli, bridge_merge
from agent_bridge.bridge_inventory import project_bridges
from agent_bridge.live_delivery_state import NativeProcess
from agent_bridge.mux_hosting_observation import (
    LocalMuxHostingObserver,
    MuxAncestorState,
    MuxServerPaneState,
    local_mux_ancestor_state,
    mux_session_name_for_worktree,
    observe_psmux_hosting,
)


def _sources() -> dict[str, Any]:
    return {
        "managed": {"availability": "available"},
        "session_host": {"availability": "available"},
        "extension": {"availability": "available"},
        "worktrees": {"completeness": "complete", "freshness": "fresh"},
    }


def _workspace(
    wid: str = "wt-alpha",
    *,
    machine: str = "host-win",
    mux_session: bool = True,
    live: bool | None = True,
) -> dict[str, Any]:
    return {
        "kind": "worktree",
        "handle": wid,
        "owner": f"demo@{machine}",
        "project": "demo",
        "worktree": {
            "id": wid,
            "machine": machine,
            "path": f"C:\\work\\{wid}",
            "kind": "worktree",
            "session_count": 1,
            "mux_session": mux_session,
            "session_bound_live": live,
            "session_lock_live": live,
            "live_session_ids": ["native-1"] if live else [],
            "last_session_id": "native-1",
            "interface": "cli",
            "status": "active",
            "title": "Keep native conversation alive",
        },
    }


def _live_registration(
    wid: str = "wt-alpha",
    *,
    machine: str = "host-win",
    pid: int = 4200,
    started: float = 100.0,
    venue: dict[str, Any] | None = None,
    cli_mode: bool = False,
) -> dict[str, Any]:
    reg: dict[str, Any] = {
        "session_id": "native-1",
        "worktree_id": wid,
        "repo": "demo",
        "machine": machine,
        "cwd": f"C:\\work\\{wid}",
        "pid": pid,
        "process_started_at": started,
        "status": "live",
        "turn_state": "idle",
        "cli_mode": cli_mode,
        "venue": venue,
    }
    return {
        "kind": "live",
        "handle": "native-1",
        "sources": ["extension"],
        "registration": reg,
        "native_process_observed": True,
    }


class _FakeProc:
    def __init__(
        self,
        pid: int,
        ppid: int,
        exe: str,
        created: float,
        *,
        running: bool = True,
        status: str = psutil.STATUS_RUNNING,
        exe_error: Exception | None = None,
    ) -> None:
        self.pid = pid
        self._ppid = ppid
        self._exe = exe
        self._created = created
        self._running = running
        self._status = status
        self._exe_error = exe_error

    def ppid(self) -> int:
        return self._ppid

    def exe(self) -> str:
        if self._exe_error is not None:
            raise self._exe_error
        return self._exe

    def create_time(self) -> float:
        return self._created

    def is_running(self) -> bool:
        return self._running

    def status(self) -> str:
        return self._status


def test_local_mux_ancestor_state_distinguishes_live_orphaned_recycled_and_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Healthy chain: copilot.exe -> python.exe -> pwsh.exe -> psmux.exe
    healthy = {
        200: _FakeProc(200, 150, "copilot.exe", 50.0),
        150: _FakeProc(150, 120, "python.exe", 45.0),
        120: _FakeProc(120, 100, "pwsh.exe", 40.0),
        100: _FakeProc(100, 50, "psmux.exe", 10.0),
    }

    def lookup(table: dict[int, _FakeProc]) -> Any:
        def _get(pid: int) -> _FakeProc:
            if pid not in table:
                raise psutil.NoSuchProcess(pid)
            return table[pid]

        return _get

    monkeypatch.setattr(psutil, "Process", lookup(healthy))
    assert local_mux_ancestor_state(200, 50.0) == "live"

    # Dead parent PID after hibernate-resume: copilot.exe survives, parent 150 is gone.
    orphaned = {200: _FakeProc(200, 150, "copilot.exe", 50.0)}
    monkeypatch.setattr(psutil, "Process", lookup(orphaned))
    assert local_mux_ancestor_state(200, 50.0) == "orphaned"

    # Recycled parent PID started AFTER copilot.exe (even within 2s tolerance with psmux.exe).
    recycled = {
        200: _FakeProc(200, 150, "copilot.exe", 50.0),
        150: _FakeProc(150, 10, "psmux.exe", 51.0),
    }
    monkeypatch.setattr(psutil, "Process", lookup(recycled))
    assert local_mux_ancestor_state(200, 50.0) == "orphaned"

    # AccessDenied on parent exe -> fail closed to unknown.
    denied = {
        200: _FakeProc(200, 150, "copilot.exe", 50.0),
        150: _FakeProc(150, 10, "elevated.exe", 40.0, exe_error=psutil.AccessDenied(150)),
    }
    monkeypatch.setattr(psutil, "Process", lookup(denied))
    assert local_mux_ancestor_state(200, 50.0) == "unknown"


def test_observe_psmux_hosting_requires_live_non_dead_pane(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_remote_driver import mux_observation
    from agent_remote_driver.mux_observation_types import Observation, Pane

    monkeypatch.setattr(
        mux_observation,
        "observe_psmux_many",
        lambda names, timeout=1.0: {
            "wt-live": Observation("present", clients=1, panes=(Pane("%1", False, True, "C:\\w"),)),
            "wt-dead-pane": Observation("present", clients=0, panes=(Pane("%1", True, True, "C:\\w"),)),
            "wt-gone": Observation("absent"),
            "wt-unknown": Observation("unknown", "native-query-unavailable"),
        },
    )
    states = observe_psmux_hosting(["wt-live", "wt-dead-pane", "wt-gone", "wt-unknown"])
    assert states == {
        "wt-live": "live",
        "wt-dead-pane": "dead_pane",
        "wt-gone": "dead",
        "wt-unknown": "unknown",
    }


@pytest.mark.asyncio
async def test_orphaned_psmux_cli_head_reports_running_without_mux_and_preserves_conversation() -> None:
    """When the PSMux server exits (e.g. after hibernate-resume) while copilot.exe survives,
    Bridge preserves the running registered native conversation without classifying it as mux."""
    ws = _workspace("my.wt")
    reg = _live_registration("my.wt")
    expected_mux = mux_session_name_for_worktree("my.wt")
    assert expected_mux == "wt-my_wt"

    observer = LocalMuxHostingObserver(
        mux_probe=lambda names: {name: "dead" for name in names},
        ancestor_probe=lambda _pid, _started: "orphaned",
        enabled=True,
    )
    targets = [ws, reg]
    await observer.observe(
        targets,
        local_host="HOST-WIN",
        raw_registrations={"native-1": reg["registration"]},
        native_processes={"native-1": NativeProcess(100.0, 4200, 100.0)},
    )
    (row,) = project_bridges(targets, _sources(), project="demo")["bridges"]
    assert row["status"] == "running"
    assert row["live"] is True
    assert row["active"] is True
    assert row["control"] == "registered"
    assert row["session_id"] == "native-1"
    assert row["hosting"] == "cli"
    assert row["hosting_reason"] == "mux_server_dead"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_state", "ancestor_state", "expected_hosting", "expected_reason"),
    [
        ("live", "live", "mux", None),
        ("live", "orphaned", "cli", "mux_host_process_missing"),
        ("live", "unknown", "unknown", "mux_host_process_unverified"),
        ("unknown", "orphaned", "cli", "mux_host_process_missing"),
        ("unknown", "unknown", "unknown", "mux_verification_unavailable"),
        ("unknown", "live", "unknown", "mux_verification_unavailable"),
        ("dead_pane", "live", "cli", "mux_pane_dead"),
        ("dead", "live", "cli", "mux_server_dead"),
    ],
)
async def test_mux_hosting_matrix_projects_exact_hosting_and_reason(
    server_state: MuxServerPaneState,
    ancestor_state: MuxAncestorState,
    expected_hosting: str,
    expected_reason: str | None,
) -> None:
    ws = _workspace("wt-alpha")
    reg = _live_registration("wt-alpha")
    observer = LocalMuxHostingObserver(
        mux_probe=lambda names: {name: server_state for name in names},
        ancestor_probe=lambda _pid, _started: ancestor_state,
        enabled=True,
    )
    targets = [ws, reg]
    await observer.observe(
        targets,
        local_host="host-win",
        raw_registrations={"native-1": reg["registration"]},
        native_processes={"native-1": NativeProcess(100.0, 4200, 100.0)},
    )
    (row,) = project_bridges(targets, _sources(), project="demo")["bridges"]
    assert row["hosting"] == expected_hosting
    assert row["hosting_reason"] == expected_reason
    assert row["live"] is True
    assert row["control"] == "registered"


@pytest.mark.asyncio
async def test_dormant_worktree_with_stale_mux_flag_and_dead_server_is_not_reported_as_mux() -> None:
    ws = _workspace("wt-dormant", mux_session=True, live=False)
    observer = LocalMuxHostingObserver(
        mux_probe=lambda names: {name: "dead" for name in names},
        enabled=True,
    )
    targets = [ws]
    await observer.observe(targets, local_host="host-win")
    (row,) = project_bridges(targets, _sources(), project="demo")["bridges"]
    assert row["status"] == "dormant"
    assert row["live"] is False
    assert row["hosting"] == "unknown"
    assert row["hosting_reason"] == "mux_server_dead"


@pytest.mark.asyncio
async def test_local_venue_mux_registration_validated_while_remote_venue_and_foreign_host_skipped() -> None:
    probed: list[str] = []

    def mux_probe(names: list[str]) -> dict[str, MuxServerPaneState]:
        probed.extend(names)
        return {name: "dead" for name in names}

    local_venue = _live_registration(
        "wt-local",
        machine="host-win",
        venue={"kind": "local", "target": "host-win", "mux_session_name": "wt-custom"},
    )
    remote_venue = _live_registration(
        "wt-cs",
        machine="host-win",
        venue={"kind": "codespace", "target": "cs-1", "mux_session_name": "wt-cs"},
    )
    remote_venue["registration"]["session_id"] = "native-cs"
    remote_venue["handle"] = "native-cs"
    foreign_ws = _workspace("wt-remote", machine="other-host", mux_session=True)

    observer = LocalMuxHostingObserver(
        mux_probe=mux_probe,
        ancestor_probe=lambda _pid, _started: "orphaned",
        enabled=True,
    )
    targets = [local_venue, remote_venue, foreign_ws]
    await observer.observe(
        targets,
        local_host="host-win",
        native_processes={"native-1": NativeProcess(100.0, 4200, 100.0)},
    )
    assert probed == ["wt-custom"]
    assert local_venue["mux_hosting"]["state"] == "orphaned"
    assert "mux_hosting" not in remote_venue
    assert "mux_hosting" not in foreign_ws


def test_bridge_merge_and_listing_cli_surface_hosting_reason(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    primary = {
        "handle": "wt-alpha",
        "session_id": "native-1",
        "worktree_id": "wt-alpha",
        "project": "demo",
        "machine": "host-win",
        "status": "running",
        "live": True,
        "active": True,
        "activity_reason": None,
        "hosting": "cli",
        "hosting_reason": "mux_server_dead",
        "transport": "local",
        "control": "registered",
        "sources": ["extension", "worktrees"],
        "route": {"host": "host-win", "kind": "live"},
    }
    merged, conflict = bridge_merge.merge_rows([primary])
    assert not conflict
    assert merged["hosting"] == "cli"
    assert merged["hosting_reason"] == "mux_server_dead"

    fake_client = SimpleNamespace(
        list_bridges=lambda **_kw: {"bridges": [primary], "complete": True},
        resolve_bridge=lambda _target, **_kw: {"bridge": primary, "complete": True},
    )
    from agent_bridge import __main__ as core

    monkeypatch.setattr(core, "_get_client", lambda: fake_client)
    monkeypatch.setattr(core, "_sender_repo", lambda: "demo")
    bridge_listing_cli.command(argparse.Namespace(
        project="demo", all_projects=False, fleet=False, machine=None, namespace=None,
        status=None, live=False, hosts=None, active=False, excluded_hosts=None,
        archived=False, worktree_id=None, json=False,
    ))
    list_out = capsys.readouterr().out
    assert "cli(mux_server_dead)/local" in list_out

    bridge_listing_cli.show(argparse.Namespace(
        target="wt-alpha", project="demo", all_projects=False, fleet=False,
        machine=None, namespace=None, hosts=None, json=False,
    ))
    show_out = capsys.readouterr().out
    assert "hosting: cli" in show_out
    assert "hosting_reason: mux_server_dead" in show_out


@pytest.mark.asyncio
async def test_app_state_mux_hosting_observer_integrates_with_bridge_inventory(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end target_inventory -> bridge_inventory read validates local mux
    registrations via app.state.mux_hosting_observer without replacing or dropping
    the surviving native conversation."""
    import time

    from agent_bridge import bridge_inventory, bridge_observations
    from agent_bridge.agent_registry import AgentConfig
    from agent_bridge.db import Database
    from agent_bridge.live_delivery_state import DeliveryStateObservation, LiveDeliveryState
    from agent_bridge.session_host import registered_inventory

    db = Database(tmp_path / "bridge.db")
    try:
        now = time.time()
        db.register_live_session(
            "native-orphaned",
            machine="host-win",
            cwd="C:\\work\\wt-orphaned",
            worktree_id="wt-orphaned",
            repo="demo",
            branch="main",
            pid=4200,
            role=None,
            process_started_at=100.0,
            now=now,
        )
        delivery = LiveDeliveryState()
        monkeypatch.setattr(
            "agent_bridge.live_delivery_state.local_copilot_process",
            lambda pid, started: NativeProcess(100.0, pid, 100.0) if pid == 4200 else None,
        )
        await delivery.publish_local(
            "native-orphaned",
            DeliveryStateObservation(pid=4200, process_started_at=100.0, generation="g1", complete=True),
        )

        async def fake_observe_hosts(_state: Any) -> tuple[list[dict[str, Any]], dict[str, Any], Any]:
            from agent_bridge.inventory_freshness import Snapshot

            snap = Snapshot(30.0)
            ev: dict[str, Any] = {"availability": "available"}
            snap.finish(ev)
            return [], ev, snap

        monkeypatch.setattr(registered_inventory, "observe_registered_hosts", fake_observe_hosts)

        async def fake_local_worktrees(
            _req: Any, *, report_sample: bool = False, transport_free: bool = False,
        ) -> dict[str, Any]:
            return {
                "groups": {
                    "demo-owner": [{
                        "id": "wt-orphaned",
                        "machine": "host-win",
                        "path": "C:\\work\\wt-orphaned",
                        "kind": "worktree",
                        "status": "active",
                        "session_count": 1,
                        "mux_session": True,
                        "session_bound_live": True,
                        "session_lock_live": True,
                        "live_session_ids": ["native-orphaned"],
                        "last_session_id": "native-orphaned",
                    }],
                },
                "discovery": {
                    "completeness": "complete",
                    "freshness": "fresh",
                    "sources": {"demo-owner": {"completeness": "complete", "freshness": "fresh"}},
                },
                "sampled_at": time.monotonic(),
            }

        monkeypatch.setattr(bridge_observations, "local_worktrees", fake_local_worktrees)
        owner_cfg = AgentConfig(name="demo-owner", project="demo", worktree_discovery=True)
        resolver = SimpleNamespace(
            agents={"demo-owner": owner_cfg},
            inventory_sources={},
            _local_machine=SimpleNamespace(key="host-win"),
        )
        manager = SimpleNamespace(db=db, list_sessions=lambda: [], _host_index=None)
        state = SimpleNamespace(
            session_manager=manager,
            resolver=resolver,
            live_delivery_state=delivery,
            mux_hosting_observer=LocalMuxHostingObserver(
                mux_probe=lambda names: {name: "dead" for name in names},
                ancestor_probe=lambda _pid, _started: "orphaned",
                enabled=True,
            ),
        )
        request = SimpleNamespace(app=SimpleNamespace(state=state))

        report = await bridge_inventory.inventory(request, local_only=True, project="demo")
        (row,) = report["bridges"]
        assert row["session_id"] == "native-orphaned"
        assert row["status"] == "running"
        assert row["live"] is True
        assert row["active"] is True
        assert row["control"] == "registered"
        assert row["hosting"] == "cli"
        assert row["hosting_reason"] == "mux_server_dead"
        # Native conversation preserved; registration untouched.
        assert db.get_live_session("native-orphaned") is not None
    finally:
        db.close()


@pytest.mark.asyncio
async def test_live_registration_with_unverifiable_native_process_reports_unknown_not_mux() -> None:
    """When native-process verification returns None (e.g. access denied or birth
    mismatch), a live pane alone must not report verified mux hosting for a live
    registration; only worktree-only rows accept a live server without ancestry."""
    ws = _workspace("wt-alpha")
    reg = _live_registration("wt-alpha")
    observer = LocalMuxHostingObserver(
        mux_probe=lambda names: {name: "live" for name in names},
        copilot_probe=lambda _pid, _started: None,
        ancestor_probe=lambda _pid, _started: pytest.fail("ancestor probe should not run without native process"),
        enabled=True,
    )
    targets = [ws, reg]
    await observer.observe(
        targets,
        local_host="host-win",
        raw_registrations={"native-1": reg["registration"]},
        native_processes={},
    )
    (row,) = project_bridges(targets, _sources(), project="demo")["bridges"]
    assert row["hosting"] == "unknown"
    assert row["hosting_reason"] == "mux_host_process_unverified"

    # Worktree-only observation (no live registration) still accepts a verified live server.
    ws_only = [_workspace("wt-only")]
    await observer.observe(ws_only, local_host="host-win")
    (ws_row,) = project_bridges(ws_only, _sources(), project="demo")["bridges"]
    assert ws_row["hosting"] == "mux"
    assert ws_row["hosting_reason"] is None


@pytest.mark.asyncio
async def test_joined_worktree_dead_canonical_session_does_not_override_healthy_custom_venue() -> None:
    """A registration explicitly naming a healthy wt-custom mux session must not be
    overridden by its joined worktree's dead canonical wt-<id> observation."""
    ws = _workspace("wt-alpha", mux_session=True, live=True)
    reg = _live_registration(
        "wt-alpha",
        venue={"kind": "local", "target": "host-win", "mux_session_name": "wt-custom"},
    )
    observer = LocalMuxHostingObserver(
        mux_probe=lambda names: {
            name: ("live" if name == "wt-custom" else "dead") for name in names
        },
        ancestor_probe=lambda _pid, _started: "live",
        enabled=True,
    )
    targets = [ws, reg]
    await observer.observe(
        targets,
        local_host="host-win",
        raw_registrations={"native-1": reg["registration"]},
        native_processes={"native-1": NativeProcess(100.0, 4200, 100.0)},
    )
    (row,) = project_bridges(targets, _sources(), project="demo")["bridges"]
    assert row["hosting"] == "mux"
    assert row["hosting_reason"] is None


def test_bridge_merge_clears_stale_hosting_reason_when_older_peer_wins_execution_mode() -> None:
    primary = {
        "handle": "wt-alpha",
        "session_id": "native-1",
        "registered_session_id": "native-1",
        "worktree_id": "wt-alpha",
        "project": "demo",
        "machine": "host-win",
        "status": "running",
        "live": True,
        "active": True,
        "activity_reason": None,
        "hosting": "cli",
        "hosting_reason": "mux_server_dead",
        "transport": "local",
        "control": "registered",
        "sources": ["extension", "worktrees"],
        "route": {"host": "host-win", "kind": "live"},
    }
    older_peer_managed = {
        "handle": "wt-alpha",
        "session_id": "native-1",
        "managed_session_id": "managed-1",
        "worktree_id": "wt-alpha",
        "project": "demo",
        "machine": "host-win",
        "status": "running",
        "live": True,
        "active": True,
        "activity_reason": None,
        "hosting": "acp",  # older peer omits hosting_reason
        "transport": "local",
        "control": "registered",
        "sources": ["managed"],
        "route": {"host": "host-peer", "kind": "managed"},
    }
    merged, conflict = bridge_merge.merge_rows([primary, older_peer_managed])
    assert not conflict
    assert merged["hosting"] == "acp"
    assert merged["hosting_reason"] is None


@pytest.mark.asyncio
async def test_observer_caches_coalesces_inflight_backs_off_unknown_and_invalidates_on_pid_change() -> None:
    """Repeated inventory calls within TTL and overlapping concurrent requests share
    one bounded probe; unavailable targets back off while staying unknown; a new
    process identity invalidates cached ancestry immediately."""
    import asyncio
    import threading

    now = 1000.0
    mux_calls: list[list[str]] = []
    anc_calls: list[tuple[int, float]] = []
    entered = threading.Event()
    release = threading.Event()
    mux_result: MuxServerPaneState = "live"

    def mux_probe(names: list[str]) -> dict[str, MuxServerPaneState]:
        mux_calls.append(list(names))
        entered.set()
        release.wait(timeout=2.0)
        return {name: mux_result for name in names}

    def anc_probe(pid: int, started: float) -> MuxAncestorState:
        anc_calls.append((pid, started))
        return "live"

    observer = LocalMuxHostingObserver(
        mux_probe=mux_probe,
        ancestor_probe=anc_probe,
        enabled=True,
        cache_ttl=10.0,
        unavailable_backoff=15.0,
        clock=lambda: now,
    )

    # 1. Two overlapping concurrent requests coalesce onto one probe batch.
    t1 = [_workspace("wt-alpha"), _live_registration("wt-alpha")]
    t2 = [_workspace("wt-alpha"), _live_registration("wt-alpha")]
    proc = {"native-1": NativeProcess(100.0, 4200, 100.0)}
    task1 = asyncio.create_task(observer.observe(t1, local_host="host-win", native_processes=proc))
    await asyncio.to_thread(entered.wait, 2.0)
    task2 = asyncio.create_task(observer.observe(t2, local_host="host-win", native_processes=proc))
    await asyncio.sleep(0.02)
    release.set()
    await asyncio.gather(task1, task2)
    assert len(mux_calls) == 1
    assert len(anc_calls) == 1
    assert t1[1]["mux_hosting"]["state"] == "live"
    assert t2[1]["mux_hosting"]["state"] == "live"

    # 2. Repeated call within 10s TTL (e.g. 5s coverage tick) performs zero extra probes.
    now += 5.0
    t3 = [_workspace("wt-alpha"), _live_registration("wt-alpha")]
    await observer.observe(t3, local_host="host-win", native_processes=proc)
    assert len(mux_calls) == 1
    assert len(anc_calls) == 1
    assert t3[1]["mux_hosting"]["state"] == "live"

    # 3. Process reincarnation (new PID/start time) immediately re-probes ancestry.
    t4 = [_workspace("wt-alpha"), _live_registration("wt-alpha", pid=5500, started=250.0)]
    await observer.observe(
        t4, local_host="host-win",
        native_processes={"native-1": NativeProcess(250.0, 5500, 250.0)},
    )
    assert len(mux_calls) == 1
    assert anc_calls == [(4200, 100.0), (5500, 250.0)]

    # 4. After TTL expiry, unavailable target backs off for 15s and never serves stale live.
    now += 6.0  # past 10s TTL
    mux_result = "unknown"
    t5 = [_workspace("wt-alpha"), _live_registration("wt-alpha")]
    await observer.observe(t5, local_host="host-win", native_processes=proc)
    assert len(mux_calls) == 2
    assert t5[1]["mux_hosting"]["state"] == "unknown"
    assert t5[1]["mux_hosting"]["reason"] == "mux_verification_unavailable"

    # Within 15s backoff window, still unknown with zero extra mux probes.
    now += 12.0
    t6 = [_workspace("wt-alpha"), _live_registration("wt-alpha")]
    await observer.observe(t6, local_host="host-win", native_processes=proc)
    assert len(mux_calls) == 2
    assert t6[1]["mux_hosting"]["state"] == "unknown"

    # After 15s backoff expires, retries and recovers.
    now += 4.0
    mux_result = "live"
    t7 = [_workspace("wt-alpha"), _live_registration("wt-alpha")]
    await observer.observe(t7, local_host="host-win", native_processes=proc)
    assert len(mux_calls) == 3
    assert t7[1]["mux_hosting"]["state"] == "live"


@pytest.mark.asyncio
async def test_joined_remote_venue_registration_does_not_inherit_local_worktree_dead_mux() -> None:
    """When a selected registration has a remote venue (e.g. codespace), the local
    observer skips it; a joined local worktree's dead canonical mux observation must
    not project mux_server_dead onto that remote registration."""
    ws = _workspace("wt-cs", machine="host-win", mux_session=True, live=True)
    remote_reg = _live_registration(
        "wt-cs",
        machine="host-win",
        venue={"kind": "codespace", "target": "cs-1", "mux_session_name": "wt-cs"},
    )
    observer = LocalMuxHostingObserver(
        mux_probe=lambda names: {name: "dead" for name in names},
        enabled=True,
    )
    targets = [ws, remote_reg]
    await observer.observe(targets, local_host="host-win")
    assert ws["mux_hosting"]["state"] == "dead"
    assert "mux_hosting" not in remote_reg
    (row,) = project_bridges(targets, _sources(), project="demo")["bridges"]
    assert row["hosting"] == "mux"
    assert row["hosting_reason"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("server_state", "expected_hosting", "expected_reason"),
    [
        ("dead", "cli", "mux_server_dead"),
        ("dead_pane", "cli", "mux_pane_dead"),
        ("unknown", "unknown", "mux_verification_unavailable"),
        ("live", "unknown", "mux_host_process_unverified"),
    ],
)
async def test_unqualified_legacy_local_registration_retains_worktree_mux_evidence(
    server_state: MuxServerPaneState,
    expected_hosting: str,
    expected_reason: str,
) -> None:
    """A legacy local registration missing machine/worktree_id joins its worktree
    via the native owner head; dead/unknown worktree mux evidence must still hold
    and a live server without verified ancestry must report unknown, not mux."""
    ws = _workspace("wt-legacy", machine="host-win", mux_session=True, live=True)
    legacy_reg = _live_registration("wt-legacy", machine="host-win")
    for key in ("machine", "worktree_id", "repo"):
        legacy_reg["registration"].pop(key)
    observer = LocalMuxHostingObserver(
        mux_probe=lambda names: {name: server_state for name in names},
        enabled=True,
    )
    targets = [ws, legacy_reg]
    await observer.observe(targets, local_host="host-win")
    assert "mux_hosting" not in legacy_reg
    (row,) = project_bridges(targets, _sources(), project="demo")["bridges"]
    assert row["session_id"] == "native-1"
    assert row["control"] == "registered"
    assert row["hosting"] == expected_hosting
    assert row["hosting_reason"] == expected_reason


