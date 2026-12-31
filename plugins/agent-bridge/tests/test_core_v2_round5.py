"""Round 5 regression tests for all core_v2 facade, driver, transport, and cutover contracts."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from repository_policy import AgentHostingError

from agent_bridge.adopted_turn import AdoptedTurnBusyError
from agent_bridge.core_v2 import (
    AcpSessionDriver,
    CoreV2SessionFacade,
    DriverRemoteVenueTransport,
    HostRegistration,
    LocalDriverVenueTransport,
    RegistrationReconciler,
    SessionEngine,
    SessionRegistryStore,
    SessionState,
    TransportUnavailableError,
    build_venue_transport,
)
from agent_bridge.core_v2.transport_builder import supports_core_v2_target
from agent_bridge.core_v2.reconciler import ConnectedHost
from agent_bridge.core_v2.transports import DirectTunnel, VenueCapabilities
from agent_bridge.db import Database
from agent_bridge.models import ServiceConfig
from zdd.private_protocol import Deadline, PrivateIPCError
from agent_bridge.session_cold_drain import cold_drain
from agent_bridge.session_host.acp_adapter import AcpStreams
from agent_bridge.session_manager import SessionConflictError, SessionBusyError, SessionManager
from agent_bridge.session_snapshot import capture_sessions
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

_LAUNCH_1 = "a" * 32
_BOOT = "boot-r5"


class _FakeLegacy:
    def __init__(self, db: Database | None = None) -> None:
        self._db = db
        self.db = db
        self._cancel_turns_on_redeploy = False
        self.is_draining = False
        self._sessions: dict[str, Any] = {}
        self.reattach_calls: list[dict[str, Any]] = []
        self.start_calls: list[tuple[Any, dict[str, Any]]] = []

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

    async def start_session(self, target: Any = None, **kw: Any) -> Any:
        self.start_calls.append((target, dict(kw)))
        sid = kw.get("creation_session_id") or kw.get("session_id") or f"leg-{len(self.start_calls)}"
        obj = type(
            "_LegSession",
            (),
            {
                "session_id": sid,
                "status": SessionStatus.IDLE,
                "target": target or SpawnTarget(type="local", cwd="."),
                "agent_name": kw.get("agent_name"),
                "caller_id": kw.get("caller_id"),
                "acp_session_id": "acp-leg",
            },
        )()
        self._sessions[sid] = obj
        return obj

    async def end_session(self, sid: str, **_kw: Any) -> None:
        self._sessions.pop(sid, None)

    async def drain(self, **_kw: Any) -> dict[str, Any]:
        return {"drained": True, "clean": True}

    async def reattach_session_hosts(
        self,
        *,
        remote_recovery_timeout: float = 60.0,
        claim_hosts: bool = True,
        recover_cold: bool = True,
    ) -> int:
        self.reattach_calls.append({
            "remote_recovery_timeout": remote_recovery_timeout,
            "claim_hosts": claim_hosts,
            "recover_cold": recover_cold,
        })
        return 0


class _InspectableClient:
    def __init__(self, *, turn_in_flight: bool = False, reliable: bool = True) -> None:
        self.turn_in_flight = turn_in_flight
        self.reliable = reliable
        self.child_alive = True
        self.child_exit_code = 0

    async def inspect(self, *, timeout: float = 2.0) -> dict[str, Any]:
        return {
            "state": "responsive",
            "snapshot": {
                "turn_in_flight": self.turn_in_flight,
                "turn_tracking_reliable": self.reliable,
            },
        }


class _Attachment:
    def __init__(self, client: _InspectableClient) -> None:
        self.client = client
        self.hello = type("_H", (), {"child_pid": 4321})()

    async def close(self) -> None:
        return None


class _ControllableTransport:
    def __init__(self, venue_id: str = "local:r5") -> None:
        self.venue_id = venue_id
        self.capabilities = VenueCapabilities(allow_passive_probe=True, allow_wake_on_reconcile=True)
        self.regs: dict[str, list[HostRegistration]] = {}
        self.unreachable = False
        self.list_gate: asyncio.Event | None = None
        self.list_started: asyncio.Event | None = None
        self.list_calls = 0
        self.open_calls = 0
        self.launch_calls = 0
        self.stop_calls = 0

    async def is_target_awake(self) -> bool | None:
        return True

    async def list_registrations(self, session_id: str) -> list[HostRegistration]:
        self.list_calls += 1
        if self.list_started is not None:
            self.list_started.set()
        if self.list_gate is not None:
            await self.list_gate.wait()
        if self.unreachable:
            raise TransportUnavailableError("ssh-offline")
        return list(self.regs.get(session_id, ()))

    async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
        return await self.list_registrations(session_id)

    async def open_tunnel(self, reg: HostRegistration) -> DirectTunnel:
        self.open_calls += 1
        if self.unreachable:
            raise TransportUnavailableError("ssh-offline")
        return DirectTunnel("127.0.0.1", reg.remote_port)

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
    ) -> HostRegistration:
        if self.unreachable:
            raise TransportUnavailableError("ssh-offline")
        self.launch_calls += 1
        reg = HostRegistration(session_id, launch_id, 52000 + self.launch_calls, 9001, 100, _BOOT)
        self.regs[session_id] = [reg]
        return reg

    async def stop_host(self, reg: HostRegistration) -> bool:
        self.stop_calls += 1
        self.regs.pop(reg.session_id, None)
        return True


class _FakeAcpClient:
    def __init__(
        self,
        *,
        init_started: asyncio.Event | None = None,
        init_gate: asyncio.Event | None = None,
        on_event: Any = None,
        **_kw: Any,
    ) -> None:
        self._init_started = init_started
        self._init_gate = init_gate
        self._on_event = on_event
        self.adopted_hosted_turn = False
        self.adopted_ids: list[str] = []
        self.loaded_ids: list[str] = []
        self.sent_prompts: list[str] = []
        self.cancel_calls: list[bool] = []
        self._on_permission: Any = None
        self.auto_approve = True

    async def start_streams(self, *_a: Any, **_kw: Any) -> None:
        if self._init_started is not None:
            self._init_started.set()
        if self._init_gate is not None:
            await self._init_gate.wait()

    def adopt_session(self, sid: str) -> None:
        self.adopted_ids.append(sid)

    async def load_session(self, *, session_id: str, **_kw: Any) -> None:
        self.loaded_ids.append(session_id)

    async def new_session(self, **_kw: Any) -> str:
        return "acp-new-r5"

    async def send_prompt(self, prompt: str) -> dict[str, Any]:
        self.sent_prompts.append(prompt)
        return {"stop_reason": "end_turn"}

    async def cancel_prompt(self, *, force: bool = False) -> None:
        self.cancel_calls.append(force)

    async def shutdown(self) -> None:
        return None


async def _fake_streams(_client: Any, **_kw: Any) -> AcpStreams:
    class _DummyStreams:
        reader = object()
        writer = object()
        on_transport_lost = None
        on_child_exit = None

        async def aclose(self) -> None:
            return None

    return _DummyStreams()  # type: ignore[return-value]


@pytest.mark.asyncio
async def test_round5_interrupt_fences_recovery_and_connect_and_implicit_resume_adopts_survivor(
    tmp_path: Path,
) -> None:
    """Covers R5 #1 (recovery interrupt fence), #2 (implicit resume adopts survivor),
    #3 (connect() interrupt fence), and #4 (detach cancel_turn=True force-cancels adopted turn)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    legacy = _FakeLegacy()
    tr = _ControllableTransport()
    inspect_client = _InspectableClient(turn_in_flight=False, reliable=True)
    created_clients: list[_FakeAcpClient] = []
    init_started: asyncio.Event | None = None
    init_gate: asyncio.Event | None = None

    async def _attach(_t: Any, _r: Any, _s: Any, _a: Any) -> _Attachment:
        return _Attachment(inspect_client)

    def _make_client(**kw: Any) -> _FakeAcpClient:
        c = _FakeAcpClient(init_started=init_started, init_gate=init_gate, **kw)
        created_clients.append(c)
        return c

    facade_box: list[CoreV2SessionFacade] = []

    def _drv_factory(connected: ConnectedHost) -> AcpSessionDriver:
        fac = facade_box[0]
        sid = connected.registration.session_id
        actor = fac.engine.get_actor(sid)
        cfg = fac._acp_driver_config_for(
            sid,
            default_adopt=bool(actor is not None and actor.reattached_host),
        )
        return AcpSessionDriver(
            connected,
            cfg,
            acp_client_factory=_make_client,
            streams_opener=_fake_streams,
        )

    reg_store = SessionRegistryStore(tmp_path / "reg.db")
    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_attach),
        driver_factory=_drv_factory,
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=reg_store,
        transport_factory=lambda _sid, _m: tr,
        enabled=True,
    )
    facade_box.append(facade)

    try:
        # 1. Start session, then detach with cancel_turn=False while Host keeps a live turn!
        view = await facade.start_session(SpawnTarget(type="local", cwd=str(ws)), session_id="s-r5")
        assert view.acp_session_id == "acp-new-r5"
        await facade.stop_session("s-r5", cancel_turn=False, reap_host=False)
        inspect_client.turn_in_flight = True

        # Rule 1 + R5 #2: submit_prompt on a STOPPED session requires explicit resume;
        # explicit resume_session MUST adopt (NOT load_session) the surviving Host, and
        # subsequent submit_prompt raises AdoptedTurnBusyError!
        from agent_bridge.session_prompts import SessionStoppedError

        with pytest.raises(SessionStoppedError):
            await facade.submit_prompt("s-r5", "must-not-load-over-live-turn")
        await facade.resume_session("s-r5")
        with pytest.raises(AdoptedTurnBusyError):
            await facade.submit_prompt("s-r5", "must-not-load-over-live-turn")
        latest_client = created_clients[-1]
        assert latest_client.adopted_ids == ["acp-new-r5"]
        assert latest_client.loaded_ids == []
        assert latest_client.sent_prompts == []

        # R5 #4: stop_session(cancel_turn=True) on IDLE actor with adopted turn MUST force-cancel it!
        await facade.stop_session("s-r5", cancel_turn=True, reap_host=False)
        assert True in latest_client.cancel_calls

        # Rule 1 + R5 #2b: submit_or_queue_prompt on STOPPED requires explicit resume;
        # after explicit resume_session while Host is still busy, it adopts and queues!
        with pytest.raises(SessionStoppedError):
            await facade.submit_or_queue_prompt("s-r5", "queued-behind-survivor")
        await facade.resume_session("s-r5")
        queued = await facade.submit_or_queue_prompt("s-r5", "queued-behind-survivor")
        assert queued["queued"] is True
        latest_client = created_clients[-1]
        assert latest_client.adopted_ids == ["acp-new-r5"]
        assert latest_client.loaded_ids == []
        assert latest_client.sent_prompts == []
        # Clear queue and confirm idle so subsequent tests start cleanly.
        facade.clear_pending_queue("s-r5")
        inspect_client.turn_in_flight = False
        assert await facade._is_adopted_turn_live("s-r5", engine.get_actor("s-r5")) is False  # type: ignore[arg-type]

        # R5 #3: Interrupt during paused AcpSessionDriver.connect() MUST fence send_prompt()!
        await facade.stop_session("s-r5", cancel_turn=True, reap_host=False)
        actor = engine.get_actor("s-r5")
        assert actor is not None
        # Put actor in IDLE with a fresh unconnected driver whose connect() blocks on init_gate.
        init_started = asyncio.Event()
        init_gate = asyncio.Event()
        await actor.ensure()
        # Reset driver to a brand-new unconnected instance so run_turn() drives connect().
        assert actor._connected is not None
        actor._driver = _drv_factory(actor._connected)
        actor._reattached_host = False
        facade._adopted_hosts.discard("s-r5")

        turn_idx = await facade.submit_prompt("s-r5", "interrupted-mid-connect")
        await asyncio.wait_for(init_started.wait(), timeout=2.0)
        await facade.interrupt_turn("s-r5")
        init_gate.set()
        res = await facade.wait_turn("s-r5")
        assert res is not None and res.get("stop_reason") == "interrupted"
        assert created_clients[-1].sent_prompts == []
        assert turn_idx >= 0
        init_started = None
        init_gate = None

        # R5 #1: Interrupt while DISCONNECTED actor recovery is blocked awaiting SSH/reattach!
        await actor.on_disconnect("ssh-drop")
        await actor._cancel_reconnect_task()
        tr.list_started = asyncio.Event()
        tr.list_gate = asyncio.Event()
        submit_task = asyncio.create_task(
            facade.submit_prompt("s-r5", "interrupted-mid-recovery")
        )
        # Wait until passive recovery hits list_registrations.
        await asyncio.wait_for(tr.list_started.wait(), timeout=2.0)
        await facade.interrupt_turn("s-r5")
        tr.list_gate.set()
        await asyncio.wait_for(submit_task, timeout=2.0)
        await facade.wait_turn("s-r5")
        assert all("interrupted-mid-recovery" not in c.sent_prompts for c in created_clients)
    finally:
        await facade.shutdown_core_v2()


@pytest.mark.asyncio
async def test_round5_workspace_conflict_hosting_policy_cold_drain_and_cutover_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers R5 #5 (workspace-key guard), #7 (cold_drain/accounting), #9 (hosting policy),
    #14/#15/#16/#17/#18 (transport_builder), and #19 (facade-aware capture_sessions)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    db = Database(tmp_path / "bridge.db")
    legacy = _FakeLegacy(db)
    tr = _ControllableTransport()
    inspect_client = _InspectableClient(turn_in_flight=False, reliable=True)

    async def _attach(_t: Any, _r: Any, _s: Any, _a: Any) -> _Attachment:
        return _Attachment(inspect_client)

    facade_box: list[CoreV2SessionFacade] = []

    def _drv_factory(connected: ConnectedHost) -> AcpSessionDriver:
        fac = facade_box[0]
        return AcpSessionDriver(
            connected,
            fac._acp_driver_config_for(connected.registration.session_id),
            acp_client_factory=lambda **kw: _FakeAcpClient(**kw),
            streams_opener=_fake_streams,
        )

    reg_store = SessionRegistryStore(tmp_path / "reg.db")
    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_attach),
        driver_factory=_drv_factory,
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=reg_store,
        transport_factory=lambda _sid, _m: tr,
        enabled=True,
    )
    facade_box.append(facade)

    try:
        # R5 #5: Single-checkout workspace-key conflict across v2+v2 and v2+legacy!
        async def _allow_hosting(*_a: Any, **_kw: Any) -> None:
            return None

        with monkeypatch.context() as mp:
            mp.setattr("agent_bridge.hosting_policy.require_target_hosting", _allow_hosting)
            cmd_target = SpawnTarget(type="command", cwd=str(ws), spawn_command=["echo", "acp"])
            v1 = await facade.start_session(cmd_target, agent_name="singleton-agent", session_id="s-ws-1")
            with pytest.raises(SessionConflictError) as exc_info:
                await facade.start_session(cmd_target, agent_name="singleton-agent", session_id="s-ws-2")
            assert exc_info.value.existing_session_id == v1.session_id
            # Legacy delegation path ALSO refuses when v2 holds the same workspace key!
            with pytest.raises(SessionConflictError):
                await facade.start_session(
                    cmd_target, agent_name="singleton-agent", session_id="s-ws-leg", use_core_v2=False
                )

        # R5 #7: busy_sessions / live_host_count reflect v2; cold_drain refuses while v2 exists!
        assert facade.live_host_count >= 1
        with pytest.raises(ValueError, match="core_v2"):
            await cold_drain(
                facade,  # type: ignore[arg-type]
                timeout=1.0,
                poll=0.05,
                source="test",
                reason="test",
                exclude_session_id=None,
            )

        # R5 #9: Installation-qualified hosting_policy check rejects denied overlay repo on launch!
        denied_repo = tmp_path / "denied-repo"
        (denied_repo / ".git").mkdir(parents=True)
        cfg_root = denied_repo / ".copilot-extensions" / "agent-worktrees"
        (cfg_root / "marketplaces" / "denied-mkt").mkdir(parents=True)
        (cfg_root / "config.yaml").write_text("expose_agent: true\n", encoding="utf-8")
        (cfg_root / "marketplaces" / "denied-mkt" / "config.yaml").write_text(
            "expose_agent: false\n",
            encoding="utf-8",
        )
        monkeypatch.setattr("agent_bridge.hosting_policy.marketplace_id", lambda: "denied-mkt")
        with pytest.raises(AgentHostingError):
            await facade.start_session(
                SpawnTarget(type="local", cwd=str(denied_repo)),
                session_id="s-denied",
            )
        assert facade.get_session("s-denied") is None
        monkeypatch.setattr("agent_bridge.hosting_policy.marketplace_id", lambda: "")

        # R5 #14, #15, #16, #17, #18: transport_builder delegation & forwarding!
        prep_target = SpawnTarget(
            type="local",
            cwd=str(ws),
            local_plugin_preparation=True,
            static_plugin_args={"base": ["--allow-all"], "automatic": ["--plugin-dir", "/old"]},
            copilot_args=["--allow-all", "--plugin-dir", "/old"],
        )
        assert supports_core_v2_target(prep_target, platform="linux") is True
        assert supports_core_v2_target(prep_target, platform="win32") is False
        assert supports_core_v2_target(
            SpawnTarget(type="local", cwd=str(ws), local_plugin_preparation=True, elevated=True),
            platform="linux",
        ) is False
        prep_tr = build_venue_transport(
            "s-prep",
            {
                "target": json.loads(prep_target.to_json()),
                "cwd": str(ws),
                "copilot_args": ["--model", "model-a"],
                "caller_id": "wt-caller-1",
                "caller_owner_ref": "host/proj/wt-caller-1#sess-qual-1",
                "caller_session_id": "sess-qual-1",
            },
        )
        assert isinstance(prep_tr, LocalDriverVenueTransport)
        assert prep_tr._prepare_target is not None
        assert prep_tr._prepare_target.caller_worktree == "wt-caller-1"
        assert prep_tr._prepare_target.caller_owner_ref == "host/proj/wt-caller-1#sess-qual-1"
        from agent_bridge.spawn_target import REQUEST_OVERRIDES_KEY

        prov = (prep_tr._prepare_target.venue or {}).get(REQUEST_OVERRIDES_KEY, {})
        assert prov.get("controller_worktree_origin") == "affinity"
        assert prov.get("controller_session_id") == "sess-qual-1"
        seen_prep_args: list[str] = []

        async def _fake_prepare(target_arg: Any, work_dir: str, env_arg: dict[str, str], *, prepared_context: dict[str, Any]) -> list[str]:
            seen_prep_args.append(work_dir)
            env_arg["PREPARED_PLUGIN_TEST"] = "1"
            prepared_context["applicable"] = True
            return ["--plugin-dir", "/prepared-new"]

        custom_copilot = ws / "custom-copilot"
        custom_copilot.write_text("#!/bin/sh\n", encoding="utf-8")
        custom_copilot.chmod(0o755)
        monkeypatch.setattr("agent_bridge.venue_plugins.prepare_local_plugins", _fake_prepare)
        resolved_argv, resolved_env = await prep_tr._resolve_launch_inputs(
            {"COPILOT_PATH": str(custom_copilot)}
        )
        assert seen_prep_args == [str(ws)]
        assert resolved_argv == (
            str(custom_copilot),
            "--acp",
            "--allow-all",
            "--plugin-dir",
            "/prepared-new",
            "--model",
            "model-a",
        )
        assert resolved_env is not None and resolved_env.get("PREPARED_PLUGIN_TEST") == "1"

        # Targets without explicit --allow-all get launch-only preapproval unless manual permission is requested.
        unapproved_target = SpawnTarget(
            type="local",
            cwd=str(ws),
            local_plugin_preparation=True,
            static_plugin_args={"base": [], "automatic": ["--plugin-dir", "/old"]},
            copilot_args=["--plugin-dir", "/old"],
        )
        auto_tr = build_venue_transport(
            "s-prep-auto",
            {"target": json.loads(unapproved_target.to_json()), "cwd": str(ws)},
        )
        assert isinstance(auto_tr, LocalDriverVenueTransport)
        auto_argv, _ = await auto_tr._resolve_launch_inputs({"COPILOT_PATH": str(custom_copilot)})
        assert "--allow-all" in auto_argv

        manual_tr = build_venue_transport(
            "s-prep-manual",
            {
                "target": json.loads(unapproved_target.to_json()),
                "cwd": str(ws),
                "requires_manual_permission": True,
            },
        )
        assert isinstance(manual_tr, LocalDriverVenueTransport)
        manual_argv, _ = await manual_tr._resolve_launch_inputs(
            {"COPILOT_PATH": str(custom_copilot)}
        )
        assert "--allow-all" not in manual_argv

        # Preparation failure on start_session raises LocalLaunchPreparationError with zero retained session row.
        from agent_bridge.local_launch_preparation import LocalLaunchPreparationError

        async def _failing_prepare(*_a: Any, **_kw: Any) -> list[str]:
            raise RuntimeError("plugin prepare boom")

        monkeypatch.setattr("agent_bridge.venue_plugins.prepare_local_plugins", _failing_prepare)
        prep_reg = SessionRegistryStore(tmp_path / "prep_fail_reg.db")
        prep_facade = CoreV2SessionFacade(
            legacy_manager=legacy,
            engine=SessionEngine(tmp_path / "prep_fail_ops.db", driver_factory=_drv_factory),
            registry=prep_reg,
            transport_factory=build_venue_transport,
            enabled=True,
        )
        try:
            with pytest.raises(LocalLaunchPreparationError, match="plugin prepare boom"):
                await prep_facade.start_session(unapproved_target, session_id="s-prep-fail")
            assert prep_facade.get_session("s-prep-fail") is None
            assert prep_reg.get("s-prep-fail") is None
            assert prep_facade.live_host_count == 0
        finally:
            await prep_facade.shutdown_core_v2()

        # Interleaved concurrent starts for the same session_id do not overwrite first transport/metadata,
        # and stop(reap_host=True) -> resume(permission_callback=...) recomputes posture to drop --allow-all.
        monkeypatch.setattr("agent_bridge.venue_plugins.prepare_local_plugins", _fake_prepare)
        gate_started = asyncio.Event()
        release_second = asyncio.Event()
        created_transports: list[LocalDriverVenueTransport] = []
        launched_argvs: list[tuple[str, ...]] = []

        class _TrackingLocalTransport(LocalDriverVenueTransport):
            def __init__(self, inner: LocalDriverVenueTransport, tag: str) -> None:
                super().__init__(
                    child_argv=inner._child_argv,
                    venue_id=inner.venue_id,
                    cwd=inner._cwd,
                    policy_context=inner._policy_context,
                    base_env=inner._base_env,
                    prepare_target=inner._prepare_target,
                    manual_permissions=inner._manual_permissions,
                )
                self.tag = tag
                self._regs: list[HostRegistration] = []

            async def prepare_launch(self) -> None:
                if self.tag == "second":
                    gate_started.set()
                    await release_second.wait()
                await super().prepare_launch()

            async def list_registrations(
                self, session_id: str, *, require_complete: bool = False,
            ) -> list[HostRegistration]:
                return list(self._regs)

            async def launch(
                self,
                *,
                session_id: str,
                launch_id: str,
                secret_hex: str,
                env: Mapping[str, str] | None = None,
                before_dispatch: Callable[[], Awaitable[None]] | None = None,
            ) -> HostRegistration:
                cached = self._prepared_once
                self._prepared_once = None
                if cached is not None and env is None:
                    argv, _ = cached
                else:
                    argv, _ = await self._resolve_launch_inputs({"COPILOT_PATH": str(custom_copilot)})
                if before_dispatch is not None:
                    await before_dispatch()
                launched_argvs.append(argv)
                reg = HostRegistration(
                    session_id=session_id,
                    launch_id=launch_id,
                    remote_port=41000 + len(launched_argvs),
                    host_pid=9000 + len(launched_argvs),
                    host_start_ticks=1234,
                    boot_id="boot-local",
                )
                self._regs = [reg]
                return reg

            async def stop_host(self, reg: HostRegistration) -> bool:
                self._regs = []
                return True

        call_no = 0

        def _tracking_factory(sid: str, meta: Mapping[str, Any]) -> Any:
            nonlocal call_no
            call_no += 1
            base_tr = build_venue_transport(sid, meta)
            assert isinstance(base_tr, LocalDriverVenueTransport)
            tr_wrapped = _TrackingLocalTransport(base_tr, "first" if call_no == 1 else "second")
            created_transports.append(tr_wrapped)
            return tr_wrapped

        ws2 = tmp_path / "ws-alt"
        ws2.mkdir()
        alt_target = SpawnTarget(
            type="local",
            cwd=str(ws2),
            local_plugin_preparation=True,
            static_plugin_args={"base": [], "automatic": ["--plugin-dir", "/old"]},
            copilot_args=["--plugin-dir", "/old"],
        )
        race_reg = SessionRegistryStore(tmp_path / "race_reg.db")
        race_facade = CoreV2SessionFacade(
            legacy_manager=legacy,
            engine=SessionEngine(
                tmp_path / "race_ops.db",
                reconciler=facade.engine._reconciler,
                driver_factory=_drv_factory,
            ),
            registry=race_reg,
            transport_factory=_tracking_factory,
            enabled=True,
        )
        try:
            monkeypatch.setenv("COPILOT_PATH", str(custom_copilot))
            # Start second first so it blocks inside prepare_launch(), then let first register, then release second.
            call_no = 1  # next factory call gets tag="second"
            t_second = asyncio.create_task(
                race_facade.start_session(alt_target, session_id="s-race")
            )
            await gate_started.wait()
            call_no = 0  # next factory call gets tag="first"
            await race_facade.start_session(unapproved_target, session_id="s-race")
            release_second.set()
            await t_second
            stored = race_reg.get("s-race")
            assert stored is not None and stored.cwd == str(ws)
            active_tr = race_facade._transports["s-race"]
            assert isinstance(active_tr, _TrackingLocalTransport) and active_tr.tag == "first"
            assert launched_argvs and "--allow-all" in launched_argvs[0]

            # Stop with reap_host=True, then resume with manual permission_callback -> drops --allow-all!
            await race_facade.stop_session("s-race", reap_host=True)
            await race_facade.resume_session("s-race", permission_callback=lambda *_a: True)
            assert len(launched_argvs) >= 2
            assert "--allow-all" not in launched_argvs[-1]

            # Persisted automatic session resumed or reused on a FRESH facade (empty _transports)
            # with a permission_callback persists requires_manual_permission and omits --allow-all.
            await race_facade.stop_session("s-race", reap_host=True)
            race_reg.merge_metadata("s-race", {"requires_manual_permission": False})
        finally:
            await race_facade.shutdown_core_v2()

        race_reg2 = SessionRegistryStore(tmp_path / "race_reg.db")
        fresh_facade = CoreV2SessionFacade(
            legacy_manager=legacy,
            engine=SessionEngine(
                tmp_path / "race_ops2.db",
                reconciler=facade.engine._reconciler,
                driver_factory=_drv_factory,
            ),
            registry=race_reg2,
            transport_factory=_tracking_factory,
            enabled=True,
        )
        try:
            call_no = 0
            await fresh_facade.resume_session("s-race", permission_callback=lambda *_a: True)
            assert "--allow-all" not in launched_argvs[-1]
            rec_after_resume = race_reg2.get("s-race")
            assert rec_after_resume is not None
            assert rec_after_resume.metadata.get("requires_manual_permission") is True
            await fresh_facade.stop_session("s-race", reap_host=True)
            race_reg2.merge_metadata("s-race", {"requires_manual_permission": False})
        finally:
            await fresh_facade.shutdown_core_v2()

        race_reg3 = SessionRegistryStore(tmp_path / "race_reg.db")
        fresh_start_facade = CoreV2SessionFacade(
            legacy_manager=legacy,
            engine=SessionEngine(
                tmp_path / "race_ops3.db",
                reconciler=facade.engine._reconciler,
                driver_factory=_drv_factory,
            ),
            registry=race_reg3,
            transport_factory=_tracking_factory,
            enabled=True,
        )
        try:
            call_no = 0
            await fresh_start_facade.start_session(
                unapproved_target,
                session_id="s-race",
                permission_callback=lambda *_a: True,
            )
            assert "--allow-all" not in launched_argvs[-1]
            persisted_after_start = race_reg3.get("s-race")
            assert persisted_after_start is not None
            assert persisted_after_start.metadata.get("requires_manual_permission") is True
        finally:
            await fresh_start_facade.shutdown_core_v2()
        assert supports_core_v2_target(
            SpawnTarget(
                type="ssh",
                host="box",
                cwd="/ws",
                auth_hooks=[{"name": "credential-relay", "local_port": 9857}],
            ),
            platform="linux",
        ) is False
        assert supports_core_v2_target(
            SpawnTarget(type="command", cwd="/ws", codespace={"name": "cs-1", "repo": "o/r"}),
            platform="linux",
        ) is False
        from ssh_manager.generated_profile import GeneratedHostProfile
        from agent_bridge.core_v2.mesh_profile import IDENTITY_KEY, KEY

        ssh_tr = build_venue_transport("s-ssh", {
            "target": SpawnTarget(type="ssh", host="box", cwd="/ws", ssh_shell="zsh").__dict__,
            "cwd": "/ws",
            KEY: GeneratedHostProfile(
                "box", "a" * 64, b"Host box\n  User fixture\n  StrictHostKeyChecking yes\n",
            ).payload(),
            IDENTITY_KEY: ["/home/fixture", "a" * 32],
        })
        assert isinstance(ssh_tr, DriverRemoteVenueTransport)
        assert ssh_tr._login_shell == "zsh"
        assert ssh_tr._policy_context is not None
        local_tr = build_venue_transport(
            "s-loc",
            {"target": SpawnTarget(type="local", cwd=str(ws)).__dict__, "cwd": str(ws)},
        )
        assert isinstance(local_tr, LocalDriverVenueTransport)
        assert local_tr._policy_context is not None
    finally:
        await facade.shutdown_core_v2()
        db.close()

    # R5 #19: capture_sessions accepts CoreV2SessionFacade with zero v2 sessions and rejects when v2 exists!
    real_db = Database(tmp_path / "real-bridge.db")
    cfg = ServiceConfig(db_path=str(tmp_path / "real-bridge.db"))
    real_mgr = SessionManager(real_db, context_thresholds=cfg.context_thresholds)
    reg2 = SessionRegistryStore(tmp_path / "reg2.db")
    eng2 = SessionEngine(tmp_path / "ops2.db", driver_factory=_drv_factory)
    wrapped = CoreV2SessionFacade(
        legacy_manager=real_mgr,
        engine=eng2,
        registry=reg2,
        transport_factory=lambda _s, _m: tr,
        enabled=True,
    )
    try:
        snap = capture_sessions(wrapped, {}, Deadline(time.monotonic() + 5.0))  # type: ignore[arg-type]
        assert snap["schema"] == 1
        # Once a v2 session exists, capture_sessions refuses cleanly with PrivateIPCError!
        reg2.upsert(
            session_id="v2-block",
            venue_id="local",
            secret_hex="ab" * 32,
            cwd=str(ws),
            state=SessionState.IDLE,
        )
        with pytest.raises(PrivateIPCError):
            capture_sessions(wrapped, {}, Deadline(time.monotonic() + 5.0))  # type: ignore[arg-type]
    finally:
        await wrapped.shutdown_core_v2()
        real_db.close()


@pytest.mark.asyncio
async def test_round5_end_if_idle_passive_inspect_recovery_restore_handoff_links_reattach_budget_and_adopted_drain(
    tmp_path: Path,
) -> None:
    """Covers R5 #6 (end_session_if_idle passive inspect), #8 (adopted-turn drain),
    #10 (restore STOPPED+recovery as DISCONNECTED), #11/#12 (DB succession link + rolled_to),
    and #13 (reattach_session_hosts deadline + isolation)."""
    ws = tmp_path / "ws"
    ws.mkdir()
    db = Database(tmp_path / "bridge.db")
    legacy = _FakeLegacy(db)
    tr_ok = _ControllableTransport("local:ok")
    tr_slow = _ControllableTransport("local:slow")
    tr_fail = _ControllableTransport("local:fail")
    inspect_client = _InspectableClient(turn_in_flight=True, reliable=True)
    created_clients: list[_FakeAcpClient] = []

    async def _attach(_t: Any, _r: Any, _s: Any, _a: Any) -> _Attachment:
        return _Attachment(inspect_client)

    reg_db = tmp_path / "reg.db"
    reg_store = SessionRegistryStore(reg_db)
    # 1. Restored RUNNING session (no driver yet) with live Host -> end_session_if_idle must passively inspect!
    reg_store.upsert(
        session_id="s-restored-run",
        venue_id="local:ok",
        secret_hex="11" * 32,
        cwd=str(ws),
        state=SessionState.RUNNING,
        launch_id=_LAUNCH_1,
        metadata={"target": {"type": "local", "cwd": str(ws)}},
        background_recovery_enabled=True,
    )
    tr_ok.regs["s-restored-run"] = [
        HostRegistration("s-restored-run", _LAUNCH_1, 53001, 7001, 10, _BOOT)
    ]
    # 2. Restored STOPPED session with background_recovery_enabled=True -> restores as DISCONNECTED!
    reg_store.upsert(
        session_id="s-bg-rec",
        venue_id="local:fail",
        secret_hex="22" * 32,
        cwd=str(ws),
        state=SessionState.STOPPED,
        launch_id=_LAUNCH_1,
        metadata={"target": {"type": "local", "cwd": str(ws)}},
        background_recovery_enabled=True,
    )
    tr_fail.unreachable = True
    # 3. Slow Host that blocks beyond budget!
    reg_store.upsert(
        session_id="s-slow",
        venue_id="local:slow",
        secret_hex="33" * 32,
        cwd=str(ws),
        state=SessionState.DISCONNECTED,
        launch_id=_LAUNCH_1,
        metadata={"target": {"type": "local", "cwd": str(ws)}},
        background_recovery_enabled=True,
    )
    tr_slow.list_gate = asyncio.Event()

    facade_box: list[CoreV2SessionFacade] = []

    def _drv_factory(connected: ConnectedHost) -> AcpSessionDriver:
        fac = facade_box[0]
        c_list = created_clients

        def _mk(**kw: Any) -> _FakeAcpClient:
            c = _FakeAcpClient(**kw)
            c_list.append(c)
            return c

        return AcpSessionDriver(
            connected,
            fac._acp_driver_config_for(connected.registration.session_id, default_adopt=True),
            acp_client_factory=_mk,
            streams_opener=_fake_streams,
        )

    def _transport_for(sid: str, _meta: Mapping[str, Any]) -> _ControllableTransport:
        if sid == "s-slow":
            return tr_slow
        if sid == "s-bg-rec":
            return tr_fail
        return tr_ok

    engine = SessionEngine(
        tmp_path / "ops.db",
        reconciler=RegistrationReconciler(attach_fn=_attach),
        driver_factory=_drv_factory,
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=reg_store,
        transport_factory=_transport_for,
        enabled=True,
    )
    facade_box.append(facade)

    try:
        # R5 #6a: Before reattach_session_hosts, end_session_if_idle(force=False) refuses when Host unreachable!
        tr_ok.unreachable = True
        with pytest.raises(TransportUnavailableError, match="ssh-offline"):
            await facade.end_session_if_idle("s-restored-run", force=False)
        assert tr_ok.stop_calls == tr_ok.open_calls == 0

        # R5 #6b: A reachable Host without an incumbent observer still refuses idle end.
        tr_ok.unreachable = False
        with pytest.raises(SessionBusyError):
            await facade.end_session_if_idle("s-restored-run", force=False)
        assert tr_ok.stop_calls == tr_ok.open_calls == 0

        # R5 #13a: Zero timeout performs NO v2 Host recovery and forwards 0.0 to legacy!
        before_calls = tr_ok.list_calls
        reattached_zero = await facade.reattach_session_hosts(remote_recovery_timeout=0.0)
        assert reattached_zero == 0
        assert tr_ok.list_calls == before_calls
        assert legacy.reattach_calls[-1]["remote_recovery_timeout"] == 0.0

        # R5 #13b + #10: Bounded reattach isolates slow/failing Hosts, attaches healthy Host,
        # and schedules background reconnect on s-bg-rec (STOPPED + background_recovery_enabled=True)!
        t0 = time.monotonic()
        reattached = await facade.reattach_session_hosts(remote_recovery_timeout=0.15)
        elapsed = time.monotonic() - t0
        assert reattached == 1
        assert elapsed < 1.0
        bg_actor = engine.get_actor("s-bg-rec")
        assert bg_actor is not None
        assert bg_actor.snapshot().state is SessionState.DISCONNECTED
        assert bg_actor._reconnect_task is not None

        # R5 #8: drain() with cancel_turns_on_redeploy=True force-interrupts adopted busy turn
        # and reports drained=False while turn_in_flight stays True!
        legacy._cancel_turns_on_redeploy = True
        drain_res = await facade.drain(timeout=0.05, poll=0.01)
        assert drain_res["drained"] is False
        assert "s-restored-run" in drain_res.get("v2_busy", [])
        assert any(True in c.cancel_calls for c in created_clients)
        # Once Host reports idle, drain succeeds cleanly!
        inspect_client.turn_in_flight = False
        drain_ok = await facade.drain(timeout=0.2, poll=0.01)
        assert drain_ok["drained"] is True
        legacy.set_draining(False)

        # R5 #11 & #12: handoff_session publishes DB successor_id/predecessor_id link AND rolled_to!
        succ = await facade.handoff_session("s-restored-run", reason="context-limit", seed=False)
        pred_row = db.get_session("s-restored-run")
        succ_row = db.get_session(succ.session_id)
        assert pred_row is not None and pred_row["successor_id"] == succ.session_id
        assert succ_row is not None and succ_row["predecessor_id"] == "s-restored-run"
        handoff_evts = [
            e for e in facade._event_log_for("s-restored-run").get_events(0) if e.event == "session_handoff"
        ]
        assert handoff_evts
        assert handoff_evts[-1].data["rolled_to"] == succ.session_id
        assert handoff_evts[-1].data["successor_id"] == succ.session_id
    finally:
        if tr_slow.list_gate is not None:
            tr_slow.list_gate.set()
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_round6_send_boundary_disconnected_stop_meta_detach_busy_guards_and_singleton_handoff(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Covers all 5 Round 6 findings:
    #1 send_boundary scheduling window between send_prompt() entry and send task enqueue,
    #2 stop_session(cancel_turn=True, reap_host=False) on driver-less DISCONNECTED session,
    #3 owner-loop atomic metadata batch detach + reschedule for concurrent events,
    #4 restored DISCONNECTED actor busy guards on submit_prompt/submit_or_queue/resync/handoff,
    #5 reject in-place handoff on single-checkout command agents."""
    from agent_bridge.turn_admission import PromptSendDropped, check_send_boundary

    ws = tmp_path / "ws-r6"
    ws.mkdir()

    # 1. R6 #1: Schedule window between send_prompt() creating its send task and check_send_boundary()!
    sent_rpc: list[str] = []
    send_task_scheduled = asyncio.Event()
    allow_send_task = asyncio.Event()

    class _WindowAcpClient(_FakeAcpClient):
        async def send_prompt(self, prompt: str) -> dict[str, Any]:
            async def _send_inner() -> dict[str, Any]:
                await allow_send_task.wait()
                check_send_boundary()
                sent_rpc.append(prompt)
                return {"stop_reason": "end_turn"}

            fut = asyncio.ensure_future(_send_inner())
            send_task_scheduled.set()
            try:
                return await fut
            except PromptSendDropped:
                return {"stop_reason": "cancelled"}

    tr = _ControllableTransport("local:r6")
    inspect_client = _InspectableClient(turn_in_flight=False, reliable=True)
    window_clients: list[_WindowAcpClient] = []

    async def _attach(_t: Any, _r: Any, _s: Any, _a: Any) -> _Attachment:
        return _Attachment(inspect_client)

    legacy = _FakeLegacy()
    facade_box: list[CoreV2SessionFacade] = []

    def _drv_factory(connected: ConnectedHost) -> AcpSessionDriver:
        fac = facade_box[0]

        def _mk(**kw: Any) -> _WindowAcpClient:
            c = _WindowAcpClient(**kw)
            window_clients.append(c)
            return c

        return AcpSessionDriver(
            connected,
            fac._acp_driver_config_for(connected.registration.session_id, default_adopt=True),
            acp_client_factory=_mk,
            streams_opener=_fake_streams,
        )

    reg_store = SessionRegistryStore(tmp_path / "reg-r6.db")
    engine = SessionEngine(
        tmp_path / "ops-r6.db",
        reconciler=RegistrationReconciler(attach_fn=_attach),
        driver_factory=_drv_factory,
    )
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=engine,
        registry=reg_store,
        transport_factory=lambda _sid, _m: tr,
        enabled=True,
    )
    facade_box.append(facade)

    try:
        await facade.start_session(SpawnTarget(type="local", cwd=str(ws)), session_id="s-win")
        await facade.submit_prompt("s-win", "must-drop-at-send-boundary")
        await asyncio.wait_for(send_task_scheduled.wait(), timeout=2.0)
        # Interrupt fires AFTER send_prompt() started and BEFORE _send_inner() hits check_send_boundary()!
        await facade.interrupt_turn("s-win")
        allow_send_task.set()
        res = await facade.wait_turn("s-win")
        assert res is not None and res.get("stop_reason") in {"cancelled", "interrupted"}
        assert sent_rpc == []

        # 2. R6 #3: Atomic owner-loop detach preserves patches arriving during worker-thread write!
        write_started = asyncio.Event()
        release_write = asyncio.Event()
        orig_write = facade._write_meta_batch_sync

        def _slow_write(batch: dict[str, dict[str, Any]]) -> None:
            loop_ref.call_soon_threadsafe(write_started.set)
            # Block worker thread briefly while another session's patch arrives on the event loop.
            import time as _t

            _t.sleep(0.15)
            orig_write(batch)

        loop_ref = asyncio.get_running_loop()
        facade._write_meta_batch_sync = _slow_write  # type: ignore[method-assign]
        facade._reduce_acp_event("s-win", "usage_update", {"context_size": 1000, "context_used": 100})
        await asyncio.wait_for(write_started.wait(), timeout=2.0)
        # Patch arrives while worker thread is writing batch 1!
        facade._reduce_acp_event("s-win", "usage_update", {"context_size": 1000, "context_used": 250})
        release_write.set()
        # Wait for rescheduled second flush to complete.
        for _ in range(40):
            rec_now = reg_store.get("s-win")
            if rec_now is not None and rec_now.metadata.get("context_used") == 250:
                break
            await asyncio.sleep(0.05)
        rec_final = reg_store.get("s-win")
        assert rec_final is not None and rec_final.metadata.get("context_used") == 250
        facade._write_meta_batch_sync = orig_write  # type: ignore[method-assign]

        # 3. R6 #2 & #4: Restored DISCONNECTED driver-less actor with live Host turn:
        # - submit_prompt raises AdoptedTurnBusyError
        # - submit_or_queue_prompt queues instead of sending
        # - resync_session and handoff_session refuse as busy
        # - stop_session(cancel_turn=True, reap_host=False) raises TransportUnavailableError when
        #   unreachable, and passively recovers + force-cancels when reachable!
        reg_store.upsert(
            session_id="s-disc-busy",
            venue_id="local:r6",
            secret_hex="44" * 32,
            cwd=str(ws),
            acp_session_id="acp-disc-1",
            state=SessionState.DISCONNECTED,
            launch_id=_LAUNCH_1,
            metadata={"target": {"type": "local", "cwd": str(ws)}},
            background_recovery_enabled=True,
        )
        tr.regs["s-disc-busy"] = [
            HostRegistration("s-disc-busy", _LAUNCH_1, 54001, 8001, 20, _BOOT)
        ]
        inspect_client.turn_in_flight = True

        # Unreachable -> stop_session(cancel_turn=True, reap_host=False) refuses instead of claiming STOPPED!
        tr.unreachable = True
        with pytest.raises(TransportUnavailableError):
            await facade.stop_session("s-disc-busy", cancel_turn=True, reap_host=False)
        assert reg_store.get("s-disc-busy").state is SessionState.DISCONNECTED  # type: ignore[union-attr]

        # Reachable with live turn -> submit_prompt, resync, handoff all refuse; submit_or_queue queues!
        tr.unreachable = False
        # Reset actor to fresh restored driver-less DISCONNECTED state for each guard check.
        engine.unregister_session("s-disc-busy")
        with pytest.raises(AdoptedTurnBusyError):
            await facade.submit_prompt("s-disc-busy", "blocked-by-live-turn")

        engine.unregister_session("s-disc-busy")
        facade._adopted_hosts.discard("s-disc-busy")
        with pytest.raises(ValueError, match="running"):
            await facade.resync_session("s-disc-busy")

        engine.unregister_session("s-disc-busy")
        facade._adopted_hosts.discard("s-disc-busy")
        with pytest.raises(ValueError, match="running"):
            await facade.handoff_session("s-disc-busy", seed=False)

        engine.unregister_session("s-disc-busy")
        facade._adopted_hosts.discard("s-disc-busy")
        q_res = await facade.submit_or_queue_prompt("s-disc-busy", "queued-while-disc-busy")
        assert q_res["queued"] is True
        facade.clear_pending_queue("s-disc-busy")

        # Reachable -> stop_session(cancel_turn=True, reap_host=False) passively recovers & force-cancels!
        engine.unregister_session("s-disc-busy")
        facade._adopted_hosts.discard("s-disc-busy")
        before_clients = len(window_clients)
        stopped_v = await facade.stop_session("s-disc-busy", cancel_turn=True, reap_host=False)
        assert stopped_v.status is SessionStatus.STOPPED
        assert len(window_clients) > before_clients
        assert True in window_clients[-1].cancel_calls

        # 4. R6 #5: Single-checkout command agent rejects in-place handoff_session()!
        async def _allow_hosting(*_a: Any, **_kw: Any) -> None:
            return None

        with monkeypatch.context() as mp:
            mp.setattr("agent_bridge.hosting_policy.require_target_hosting", _allow_hosting)
            cmd_target = SpawnTarget(type="command", cwd=str(ws), spawn_command=["echo", "acp"])
            await facade.start_session(cmd_target, agent_name="cmd-singleton", session_id="s-cmd-ho")
            with pytest.raises(ValueError, match="single-checkout"):
                await facade.handoff_session("s-cmd-ho", seed=False)
    finally:
        await facade.shutdown_core_v2()

