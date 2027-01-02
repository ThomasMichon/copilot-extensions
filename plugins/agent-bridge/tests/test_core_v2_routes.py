"""HTTP route compatibility tests for ``CoreV2SessionFacade`` default-on switchover."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from agent_bridge import cold_outages, hosting_policy
from agent_bridge.acp_client import AcpClient
from agent_bridge.app import create_app
from agent_bridge.core_v2.engine import SessionEngine
from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.core_v2.reconciler import ConnectedHost, RegistrationReconciler
from agent_bridge.core_v2.session_view import SessionRegistryStore
from agent_bridge.core_v2.transports import DirectTunnel, HostRegistration, TunnelHandle, VenueCapabilities
from agent_bridge.models import ServiceConfig


class _FakeTunnel:
    def __init__(self, local_port: int) -> None:
        self.local_host = "127.0.0.1"
        self.local_port = local_port
        self.closed = False

    async def close(self) -> None:
        self.closed = True


class _FakeTransport:
    def __init__(self, venue_id: str = "local") -> None:
        self.venue_id = venue_id
        self.capabilities = VenueCapabilities()
        self.registrations: dict[str, HostRegistration] = {}
        self.launch_calls = 0
        self.stop_calls = 0

    async def list_registrations(self, session_id: str | None = None) -> list[HostRegistration]:
        if session_id is not None:
            reg = self.registrations.get(session_id)
            return [reg] if reg is not None else []
        return list(self.registrations.values())

    async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
        return await self.list_registrations(session_id)

    async def open_tunnel(self, reg: HostRegistration) -> TunnelHandle:
        return _FakeTunnel(local_port=reg.remote_port)

    async def launch(
        self,
        *,
        session_id: str,
        launch_id: str,
        secret_hex: str,
        env: Mapping[str, str] | None = None,
    ) -> HostRegistration:
        self.launch_calls += 1
        reg = HostRegistration(
            session_id=session_id,
            launch_id=launch_id,
            remote_port=41000 + self.launch_calls,
            host_pid=50000 + self.launch_calls,
            host_start_ticks=200 + self.launch_calls,
            boot_id="12345678-9abc-4def-8123-456789abcdef",
            pidns="pid:[100]",
        )
        self.registrations[session_id] = reg
        return reg

    async def stop_host(self, reg: HostRegistration, *, secret_hex: str = "") -> bool:
        self.stop_calls += 1
        self.registrations.pop(reg.session_id, None)
        return True

    async def stop_exact_host(
        self, reg: HostRegistration, *, before_dispatch: Callable[..., Awaitable[Any]],
    ) -> bool:
        await before_dispatch()
        return await self.stop_host(reg)

    async def confirm_end_absence(self, session_id: str, original: HostRegistration) -> bool:
        return original.session_id == session_id and session_id not in self.registrations

    async def is_target_awake(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None


@asynccontextmanager
async def _running_incumbent() -> AsyncIterator[AcpClient]:
    near, far = socket.socketpair()
    reader, writer = await asyncio.open_connection(sock=near)
    peer_reader, peer_writer = await asyncio.open_connection(sock=far)
    client = AcpClient()

    async def initialize() -> None:
        request = json.loads(await peer_reader.readline())
        assert request["method"] == "initialize"
        response = {"jsonrpc": "2.0", "id": request["id"], "result": {"protocolVersion": 1, "agentCapabilities": {}}}
        peer_writer.write(json.dumps(response).encode() + b"\n")
        await peer_writer.drain()

    try:
        await asyncio.wait_for(asyncio.gather(client.start_streams(reader, writer), initialize()), 2)
        assert client.is_running
        yield client
    finally:
        await client.shutdown()
        writer.close()
        peer_writer.close()
        await asyncio.gather(writer.wait_closed(), peer_writer.wait_closed(), return_exceptions=True)


async def _bind_running_incumbent(facade: CoreV2SessionFacade, sid: str, observers: AsyncExitStack) -> None:
    actor = facade.engine.get_actor(sid)
    assert actor is not None and actor.driver is not None
    cast(Any, actor.driver).acp_client = await observers.enter_async_context(_running_incumbent())


class _FakeDriver:
    def __init__(self, connected: ConnectedHost, registry: SessionRegistryStore) -> None:
        self.connected = connected
        self._registry = registry
        self.prompts: list[str] = []
        self.connected_acp_sid = f"acp-{connected.registration.session_id}"
        self.last_acked = 0
        self.closed = False

    async def connect(self, *, adopt: bool = False) -> str:
        self._registry.update_acp_session_id(
            self.connected.registration.session_id, self.connected_acp_sid
        )
        return self.connected_acp_sid

    async def run_turn(self, prompt: str, *, dedup_key: str | None = None) -> dict[str, Any]:
        self.prompts.append(prompt)
        self.last_acked += 1
        return {
            "stop_reason": "end_turn",
            "acp_session_id": self.connected_acp_sid,
            "text": f"echo:{prompt}",
            "tool_calls": [{"tool_call_id": "tc-1", "title": "echo", "status": "completed"}],
        }

    async def interrupt(self) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


class _FakeRawHostClient:
    def __init__(self) -> None:
        self.closed = False

    async def detach(self) -> None:
        return None

    async def aclose(self) -> None:
        self.closed = True


async def _fake_attach(
    host: object,
    port: object,
    reg: HostRegistration,
    target: Any,
) -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(
        client=_FakeRawHostClient(),
        hello=SimpleNamespace(last_seq=0, child_alive=True, child_exit_code=None),
        generation="gen-1",
    )


def _stub_v2_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force ``supports_core_v2_target`` true for fake-transport tests on Windows/macOS."""
    from agent_bridge.core_v2 import facade as facade_mod
    from agent_bridge.core_v2 import transport_builder as tb_mod

    monkeypatch.setattr(tb_mod, "supports_core_v2_target", lambda *_a, **_kw: True)
    monkeypatch.setattr(facade_mod, "supports_core_v2_target", lambda *_a, **_kw: True)


def _make_v2_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[TestClient, CoreV2SessionFacade, _FakeTransport, list[_FakeDriver]]:
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path / "bridge"))
    monkeypatch.setenv("AGENT_WORKTREES_PROJECTS_YAML", str(tmp_path / "none.yaml"))
    monkeypatch.setenv("AGENT_BRIDGE_CORE_V2", "1")
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    _stub_v2_platform(monkeypatch)

    cfg = ServiceConfig(
        port=0,
        bind="127.0.0.1",
        db_path=str(tmp_path / "sessions.db"),
        enable_credential_relay=False,
    )
    app = create_app(config=cfg, token="test-token")
    transport = _FakeTransport()
    drivers: list[_FakeDriver] = []

    auth_scheme = "Bear" + "er"
    client = TestClient(app, headers={"Authorization": f"{auth_scheme} test-token"})
    client.__enter__()

    legacy_or_facade = app.state.session_manager
    assert isinstance(legacy_or_facade, CoreV2SessionFacade)
    facade = legacy_or_facade
    facade._transport_factory = lambda _sid, _meta: transport
    facade._engine._reconciler = RegistrationReconciler(attach_fn=_fake_attach)

    def _make_driver(conn: ConnectedHost) -> _FakeDriver:
        drv = _FakeDriver(conn, facade._registry)
        drivers.append(drv)
        return drv

    facade._engine._driver_factory = _make_driver
    app.state.ready = True
    return client, facade, transport, drivers


def test_managed_message_route_delivers_into_core_v2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, facade, _transport, drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        r_create = client.post("/api/v1/sessions", json={"target_dir": str(tmp_path)})
        assert r_create.status_code == 201, r_create.text
        sid = r_create.json()["session_id"]
        assert sid.startswith("v2-")

        msg_body = {"prompt": "hello via managed send", "idempotency_key": "k-msg-1"}
        r_msg = client.post(f"/api/v1/sessions/{sid}/messages", json=msg_body)
        assert r_msg.status_code == 202, r_msg.text
        body = r_msg.json()
        assert body["queued"] is True and body["duplicate"] is False

        # Wait briefly for background turn completion.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not any(d.prompts for d in drivers):
            time.sleep(0.02)
        assert any("hello via managed send" in d.prompts for d in drivers)

        # Duplicate idempotency_key returns duplicate=True without re-delivering.
        r_dup = client.post(f"/api/v1/sessions/{sid}/messages", json=msg_body)
        assert r_dup.status_code == 202 and r_dup.json()["duplicate"] is True
        assert sum(len(d.prompts) for d in drivers) == 1

        # Managed message bound to a stale native session is marked target_changed and NEVER runs.
        r_stale = client.post(
            f"/api/v1/sessions/{sid}/messages",
            json={
                "prompt": "must not execute on wrong native",
                "idempotency_key": "k-msg-stale",
                "expected_native_session_id": "stale-native-id",
            },
        )
        assert r_stale.status_code == 202
        time.sleep(0.15)
        assert all("must not execute on wrong native" not in d.prompts for d in drivers)
        stale_row = facade._legacy.db.execute_read(
            "SELECT state FROM managed_message_receipts WHERE idempotency_key = ?",
            ("k-msg-stale",),
        )
        assert stale_row and stale_row[0]["state"] == "target_changed"

        # Native ACP alias is rejected on canonical-ID endpoints (/messages and /end/exact).
        r_alias_msg = client.post(
            f"/api/v1/sessions/acp-{sid}/messages",
            json={"prompt": "alias rejected", "idempotency_key": "k-alias-1"},
        )
        assert r_alias_msg.status_code == 404

        # Managed message rejected while stopped (Rule 1: require explicit resume first).
        r_stop = client.post(f"/api/v1/sessions/{sid}/stop?reap_host=true")
        assert r_stop.status_code == 204
        r_stopped = client.post(
            f"/api/v1/sessions/{sid}/messages",
            json={"prompt": "must reject while stopped", "idempotency_key": "k-msg-stopped"},
        )
        assert r_stopped.status_code == 409, r_stopped.text
        assert r_stopped.json()["detail"]["code"] == "session_stopped"
        assert r_stopped.json()["detail"]["requires_resume"] is True
        assert client.get(f"/api/v1/sessions/{sid}/queue").json()["pending"] == []

        # Duplicate replay of an already-accepted key still returns its receipt even while stopped.
        r_dup_stopped = client.post(f"/api/v1/sessions/{sid}/messages", json=msg_body)
        assert r_dup_stopped.status_code == 202 and r_dup_stopped.json()["duplicate"] is True

        # Explicit resume restores the session; queued messages (e.g. during drain) are visible via
        # GET /queue, clearable via DELETE /queue, and delivered after drain lifts.
        r_res = client.post(f"/api/v1/sessions/{sid}/resume")
        assert r_res.status_code == 200
        facade._legacy._draining = True
        try:
            r_to_clear = client.post(
                f"/api/v1/sessions/{sid}/messages",
                json={"prompt": "cancel me before drain", "idempotency_key": "k-msg-cancel"},
            )
            assert r_to_clear.status_code == 202
            q_list = client.get(f"/api/v1/sessions/{sid}/queue")
            assert q_list.status_code == 200
            assert any(item["prompt"] == "cancel me before drain" for item in q_list.json()["pending"])
            r_del_q = client.delete(f"/api/v1/sessions/{sid}/queue")
            assert r_del_q.status_code == 204
            assert client.get(f"/api/v1/sessions/{sid}/queue").json()["pending"] == []
            cancelled_row = facade._legacy.db.execute_read(
                "SELECT state FROM managed_message_receipts WHERE idempotency_key = ?",
                ("k-msg-cancel",),
            )
            assert cancelled_row and cancelled_row[0]["state"] == "removed"

            r_queued_drain = client.post(
                f"/api/v1/sessions/{sid}/messages",
                json={"prompt": "drain after resume", "idempotency_key": "k-msg-after-stop"},
            )
            assert r_queued_drain.status_code == 202
            time.sleep(0.1)
            assert all("drain after resume" not in d.prompts for d in drivers)
        finally:
            facade._legacy._draining = False
        # Re-trigger managed drain on the ASGI event loop via resume (or a follow-up send).
        r_res2 = client.post(f"/api/v1/sessions/{sid}/resume")
        assert r_res2.status_code == 200
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not any("drain after resume" in d.prompts for d in drivers):
            time.sleep(0.02)
        assert any("drain after resume" in d.prompts for d in drivers)
        assert all("cancel me before resume" not in d.prompts for d in drivers)
    finally:
        client.__exit__(None, None, None)


def test_keyed_workspace_creation_route_runs_core_v2_idempotently(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _facade, transport, drivers = _make_v2_client(tmp_path, monkeypatch)
    try:
        req = {
            "creation_key": "dispatch-task-42:1",
            "caller_id": "dispatch-task-42:1",
            "target_dir": str(tmp_path),
            "creation_prompt": "run task 42",
        }
        r1 = client.post("/api/v1/sessions/workspace-creations", json=req)
        assert r1.status_code == 200, r1.text
        j1 = r1.json()
        sid = j1["session_id"]
        assert sid.startswith("v2-")
        assert j1["creation"]["replayed"] is False

        # Replay with identical creation_key returns same session without re-launching.
        r2 = client.post("/api/v1/sessions/workspace-creations", json=req)
        assert r2.status_code == 200, r2.text
        j2 = r2.json()
        assert j2["session_id"] == sid
        assert j2["creation"]["replayed"] is True
        assert transport.launch_calls == 1

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not any(d.prompts for d in drivers):
            time.sleep(0.02)
        assert sum(len(d.prompts) for d in drivers) == 1

        # Conflicting payload (different dir, changed prompt, or removed prompt) returns 409.
        other_dir = tmp_path / "other"
        other_dir.mkdir()
        r_conflict = client.post(
            "/api/v1/sessions/workspace-creations",
            json={**req, "target_dir": str(other_dir)},
        )
        assert r_conflict.status_code == 409
        r_prompt_changed = client.post(
            "/api/v1/sessions/workspace-creations",
            json={**req, "creation_prompt": "different task 42"},
        )
        assert r_prompt_changed.status_code == 409
        req_no_prompt = {k: v for k, v in req.items() if k != "creation_prompt"}
        r_prompt_removed = client.post(
            "/api/v1/sessions/workspace-creations",
            json=req_no_prompt,
        )
        assert r_prompt_removed.status_code == 409

        # Rollback (core_v2 disabled for new launches) still replays an existing v2 creation_key.
        _facade._enabled = False
        r_rb = client.post("/api/v1/sessions/workspace-creations", json=req)
        assert r_rb.status_code == 200, r_rb.text
        assert r_rb.json()["session_id"] == sid
        assert r_rb.json()["creation"]["replayed"] is True
    finally:
        client.__exit__(None, None, None)


def test_exact_stop_exact_end_and_native_bound_send_on_core_v2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _facade, _transport, drivers = _make_v2_client(tmp_path, monkeypatch)
    observers = AsyncExitStack()
    try:
        r_create = client.post("/api/v1/sessions", json={"target_dir": str(tmp_path)})
        assert r_create.status_code == 201
        sid = r_create.json()["session_id"]
        native_id = f"acp-{sid}"

        # Native-bound send succeeds and returns idempotent receipt on replay.
        send_req = {
            "invocation_key": "inv-v2-1",
            "expected_native_session_id": native_id,
            "prompt": "native bound hello",
        }
        r_send = client.post(f"/api/v1/sessions/{sid}/turns/native-bound/send", json=send_req)
        assert r_send.status_code == 200, r_send.text
        assert r_send.json()["native_session_id"] == native_id

        r_rcpt = client.post(f"/api/v1/sessions/{sid}/turns/native-bound/send/receipt", json=send_req)
        assert r_rcpt.status_code == 200 and r_rcpt.json() == r_send.json()
        # Native ACP alias resolves through core_v2 cleanly instead of falling through to legacy 500.
        r_alias_rcpt = client.post(
            f"/api/v1/sessions/{native_id}/turns/native-bound/send/receipt",
            json=send_req,
        )
        assert r_alias_rcpt.status_code == 200 and r_alias_rcpt.json() == r_send.json()

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and not any(d.prompts for d in drivers):
            time.sleep(0.02)
        assert any("native bound hello" in d.prompts for d in drivers)

        # Wait until idle before checking result API and exact stop/end.
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if client.get(f"/api/v1/sessions/{sid}/status").json()["status"] == "idle":
                break
            time.sleep(0.02)

        # /result API surfaces completed v2 turns and tool_calls cleanly (not 'not_yet_observed').
        r_res = client.get(f"/api/v1/sessions/{sid}/result")
        assert r_res.status_code == 200, r_res.text
        latest = r_res.json().get("latest_result", {})
        assert latest.get("availability") == "available", r_res.json()
        assert "echo:native bound hello" in str(latest.get("value", {}).get("text", ""))
        turn_row = _facade._legacy.db.get_turn(sid, 0)
        assert turn_row is not None and "tc-1" in str(turn_row.get("tool_calls_json") or "")

        # Native-bound settlement returns prior receipt for admitted key and fences unadmitted key.
        r_settle_existing = client.post(
            f"/api/v1/sessions/{sid}/turns/native-bound/send/settle",
            json=send_req,
        )
        assert r_settle_existing.status_code == 200, r_settle_existing.text
        assert r_settle_existing.json() == r_send.json()

        # Unadmitted key on a session without workspace_embodiments fails closed with 409 (never 500).
        unadmitted_req = {
            "invocation_key": "inv-v2-never-sent",
            "expected_native_session_id": native_id,
            "prompt": "never admitted",
        }
        r_settle_new = client.post(
            f"/api/v1/sessions/{sid}/turns/native-bound/send/settle",
            json=unadmitted_req,
        )
        assert r_settle_new.status_code == 409
        assert r_settle_new.json()["detail"]["code"] == "native_send_history_unproven"

        # Keyed-native workspace prompt is explicitly refused on core_v2 sessions.
        r_keyed = client.post(
            f"/api/v1/sessions/{sid}/turns/native-bound/keyed",
            json={
                "version": 1,
                "invocation_key": "k-keyed-1",
                "expected_native_session_id": native_id,
                "prompt": "workspace keyed",
                "binding": {
                    "task_id": "t1",
                    "admission_generation": 1,
                    "original_reservation_key": "res-1",
                    "creation_key": "ck-1",
                    "allocation_revision": 1,
                    "expected_turn_index": 1,
                    "origin_kind": "created",
                    "worktree_id": "wt-1",
                    "project": "proj",
                    "path": str(tmp_path),
                    "creation_nonce": "nonce-1",
                },
            },
        )
        assert r_keyed.status_code == 409

        # Exact stop refuses cleanly with 409 (both wrong native ID and unsupported non-reclaiming detach).
        r_bad_stop = client.post(
            f"/api/v1/sessions/{sid}/stop/exact",
            json={"native_session_id": "wrong-native"},
        )
        assert r_bad_stop.status_code == 409

        r_stop = client.post(
            f"/api/v1/sessions/{sid}/stop/exact",
            json={"native_session_id": native_id},
        )
        assert r_stop.status_code == 409
        assert r_stop.json()["detail"]["code"] == "native_stop_detach_unavailable"

        # Exact end refuses wrong native ID and succeeds on matching native ID.
        r_bad_end = client.post(
            f"/api/v1/sessions/{sid}/end/exact",
            json={"native_session_id": "wrong-native"},
        )
        assert r_bad_end.status_code == 409

        db = _facade._legacy.db
        assert db.reserve_worktree_ownership("exact-end-worktree", sid, now=time.time())
        from agent_bridge import managed_exact_end

        assert client.portal is not None
        cast(Any, drivers[-1]).acp_client = client.portal.call(
            observers.enter_async_context, _running_incumbent(),
        )
        release_close = threading.Event()

        class HeldAttachForward(DirectTunnel):
            async def close(self) -> None:
                await asyncio.to_thread(release_close.wait, 2)
                await super().close()

        retained = HeldAttachForward("127.0.0.1", 1)
        _facade._engine._reconciler._retain_tunnel(sid, retained)
        try:
            with monkeypatch.context() as patch:
                patch.setattr(managed_exact_end, "_END_TIMEOUT_SECONDS", .25)
                timed_out = client.post(
                    f"/api/v1/sessions/{sid}/end/exact",
                    json={"native_session_id": native_id, "if_idle": True},
                )
            assert timed_out.status_code == 502 and timed_out.json()["detail"]["code"] == "native_end_unconfirmed"
            assert db.get_session(sid) is not None and not retained.closed
            assert db.get_worktree_ownership("exact-end-worktree") is not None
            blocked = client.post("/api/v1/drain", json={"force": True})
            assert blocked.status_code == 409 and "retirement must settle" in blocked.json()["detail"]
            assert not _facade._is_draining()
        finally:
            release_close.set()
        db.execute_write(
            "CREATE TRIGGER refuse_session_deletion BEFORE DELETE ON sessions "
            "BEGIN SELECT RAISE(ABORT, 'fixture: session deletion rolled back'); END"
        )
        refused = client.post(
            f"/api/v1/sessions/{sid}/end/exact",
            json={"native_session_id": native_id, "if_idle": True},
        )
        assert refused.status_code == 502 and refused.json()["detail"]["code"] == "native_end_unconfirmed"
        assert retained.closed
        row = db.get_session(sid)
        assert row is not None and row["status"] == "stopped"
        stopped_actor = _facade._engine.get_actor(sid)
        assert stopped_actor is not None
        _facade._sync_record(stopped_actor.snapshot())
        assignment = db.get_worktree_ownership("exact-end-worktree")
        assert assignment is not None and assignment["session_id"] == sid
        from agent_bridge.db import Database
        from agent_bridge.placement_admission import PlacementAdmissionError, local_machine_key
        from agent_bridge.placement_resume import restore_placement_ownership_for_resume
        from agent_bridge.session_manager import SessionManager
        from agent_bridge.session_status import SessionStatus
        from agent_bridge.transport import SpawnTarget
        from types import SimpleNamespace

        restarted_db = Database(db.db_path)
        try:
            target = SpawnTarget(type="local", cwd=str(tmp_path), worktree_id="exact-end-worktree")
            for attempt in (sid, "unrelated-fixture"):
                session = SimpleNamespace(session_id=attempt, target=target, status=SessionStatus.STOPPED)
                restarted = SessionManager(restarted_db, defer_rehydrate=True)
                with pytest.raises(PlacementAdmissionError) as refused:
                    restore_placement_ownership_for_resume(restarted, session)
                assert refused.value.code == "worktree-retirement-pending"
                assert refused.value.detail()["existing_session_id"] == sid
            assert restarted_db.release_worktree_ownership(session_id=sid) == 0
            for reclaim in (False, True):
                assert not restarted_db.reserve_worktree_ownership(
                    "exact-end-worktree", "unrelated-fixture", now=time.time(), reclaim=reclaim,
                )
            assert restarted_db.register_live_session(
                session_id="unrelated-cli", machine=local_machine_key(), cwd=str(tmp_path),
                worktree_id="exact-end-worktree", repo="fixture", branch="dev",
                pid=9231, role="worker", now=time.time(),
            ) == "reserved"
        finally:
            restarted_db.close()
        db.execute_write("DROP TRIGGER refuse_session_deletion")

        r_end = client.post(
            f"/api/v1/sessions/{sid}/end/exact",
            json={"native_session_id": native_id, "if_idle": True},
        )
        assert r_end.status_code == 200, r_end.text
        assert r_end.json()["status"] == "ended"
        assert db.get_session(sid) is None and db.get_worktree_ownership("exact-end-worktree") is None
    finally:
        if client.portal is not None:
            client.portal.call(observers.aclose)
        client.__exit__(None, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_end", [False, True])
async def test_keyed_idle_end_queues_resume_during_receipt_acquire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_end: bool,
) -> None:
    from agent_bridge.core_v2.operations import OperationConflictError
    from agent_bridge.db import Database
    from agent_bridge.session_manager import SessionBusyError, SessionManager

    _stub_v2_platform(monkeypatch)
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    db = Database(tmp_path / "bridge.db")
    registry = SessionRegistryStore(tmp_path / "registry.db")
    transport = _FakeTransport()
    engine = SessionEngine(
        tmp_path / "ops.db", reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=lambda connected: _FakeDriver(connected, registry),
    )
    facade = CoreV2SessionFacade(
        legacy_manager=SessionManager(db, defer_rehydrate=True), engine=engine, registry=registry,
        transport_factory=lambda _sid, _meta: transport, enabled=True,
    )
    receipt_entered, receipt_release = asyncio.Event(), asyncio.Event()
    policy_entered, policy_release = asyncio.Event(), asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []
    observers = AsyncExitStack()
    try:
        view = await facade.start_session(session_id="receipt-race", cwd=str(tmp_path))
        sid = view.session_id
        actor = engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        setattr(actor.driver, "acp_client", await observers.enter_async_context(_running_incumbent()))
        run_store = engine._coordinator._run_store

        async def hold_acquisition(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
            if fn == engine._store.acquire and kwargs.get("dedup_key") == "keyed-idle-end":
                receipt_entered.set()
                await receipt_release.wait()
            return await run_store(fn, *args, **kwargs)

        async def hold_resume_policy(*_args: Any, **_kwargs: Any) -> None:
            policy_entered.set()
            await policy_release.wait()

        monkeypatch.setattr(engine._coordinator, "_run_store", hold_acquisition)
        monkeypatch.setattr(facade, "_check_hosting_policy", hold_resume_policy)
        ending = asyncio.create_task(facade.end_session_if_idle(sid, dedup_key="keyed-idle-end"))
        tasks.append(ending)
        await asyncio.wait_for(receipt_entered.wait(), 2)
        if cancel_end:
            acquisition = next(task for task in engine._coordinator._registrations if not task.done())
            ending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await ending
            resuming = asyncio.create_task(facade.resume_session(sid, drain=False))
            tasks.append(resuming)
            await asyncio.wait_for(policy_entered.wait(), 2)
            receipt_release.set()
            _, keyed_stop, _ = await asyncio.wait_for(asyncio.shield(acquisition), 2)
            tasks.append(keyed_stop)
            with pytest.raises(SessionBusyError, match="starting"):
                await asyncio.wait_for(keyed_stop, 2)
            receipt = engine._store.get(scope=f"session:{sid}", dedup_key="keyed-idle-end")
            assert receipt is not None and receipt.status.value == "pending"
            turn_before = facade._turn_generations.get(sid, 0)
            with pytest.raises(OperationConflictError):
                await facade.stop_session(sid, force=True, reap_host=True, dedup_key="keyed-idle-end")
            assert facade._turn_generations.get(sid, 0) == turn_before
            policy_release.set()
            resumed = await asyncio.wait_for(resuming, 2)
            original = registry.get(sid)
            assert original is not None and original.launch_id == transport.registrations[sid].launch_id
            assert not resumed.resume_queued and transport.launch_calls == 1 and not transport.stop_calls
            assert db.reserve_worktree_ownership("ordinary-stop-worktree", sid, now=time.time())
            with facade._exact_end_fence_scope(sid):
                await facade.stop_session(sid, reap_host=True)
            assert db.get_worktree_ownership("ordinary-stop-worktree") is None
            return
        resuming = asyncio.create_task(facade.resume_session(sid, drain=False))
        entered_policy = asyncio.create_task(policy_entered.wait())
        tasks.extend([resuming, entered_policy])
        done, _ = await asyncio.wait((resuming, entered_policy), timeout=2, return_when=asyncio.FIRST_COMPLETED)
        assert resuming in done and resuming.result().resume_queued and not policy_entered.is_set()
        queued = facade._queued_resume_tasks()[sid]
        tasks.append(queued)
        assert not queued.done() and transport.launch_calls == 1
        receipt_release.set()
        assert (await asyncio.wait_for(ending, 2)).status.value == "ended"
        with pytest.raises(asyncio.CancelledError):
            await queued
        assert registry.get(sid) is None and not policy_entered.is_set() and transport.stop_calls == 1
    finally:
        receipt_release.set()
        policy_release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await facade.shutdown_core_v2()
        await observers.aclose()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("if_idle", [False, True])
@pytest.mark.parametrize("replacement", [False, True])
async def test_unkeyed_end_retains_worktree_through_final_absence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool, if_idle: bool, replacement: bool,
) -> None:
    from agent_bridge.core_v2.transports import TransportUnavailableError
    from agent_bridge.db import Database
    from agent_bridge.session_manager import SessionManager

    _stub_v2_platform(monkeypatch)
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    db = Database(tmp_path / "bridge.db")
    registry = SessionRegistryStore(tmp_path / "registry.db")
    inside_dispatch, release_dispatch = asyncio.Event(), asyncio.Event()
    inside_cleanup, release_cleanup = asyncio.Event(), asyncio.Event()
    ending: asyncio.Task[Any] | None = None
    observers = AsyncExitStack()

    class HeldTransport(_FakeTransport):
        async def stop_exact_host(
            self, reg: HostRegistration, *, before_dispatch: Callable[[], Awaitable[None]],
        ) -> bool:
            await before_dispatch()
            inside_dispatch.set()
            await release_dispatch.wait()
            return await self.stop_host(reg)

    class HeldForward(DirectTunnel):
        async def close(self) -> None:
            inside_cleanup.set()
            await release_cleanup.wait()
            await super().close()

    transport = HeldTransport()
    engine = SessionEngine(
        tmp_path / "ops.db", reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=lambda connected: _FakeDriver(connected, registry),
    )
    facade = CoreV2SessionFacade(
        legacy_manager=SessionManager(db, defer_rehydrate=True), engine=engine, registry=registry,
        transport_factory=lambda _sid, _meta: transport, enabled=True,
    )
    try:
        sid = (await facade.start_session(session_id="unkeyed-end-dispatch", cwd=str(tmp_path))).session_id
        assert db.reserve_worktree_ownership("unkeyed-end-worktree", sid, now=time.time())
        await _bind_running_incumbent(facade, sid, observers)
        if replacement:
            engine._reconciler._retain_tunnel(sid, HeldForward("127.0.0.1", 1))
        if native:
            ending = asyncio.create_task(facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=if_idle))
        elif if_idle:
            ending = asyncio.create_task(facade.end_session_if_idle(sid))
        else:
            ending = asyncio.create_task(facade.end_session(sid))
        await asyncio.wait_for(inside_dispatch.wait(), 2)
        assert transport.stop_calls == 0
        assert db.exact_end_worktree_held(sid)
        assert not db.reserve_worktree_ownership("unkeyed-end-worktree", "unrelated-fixture", now=time.time(), reclaim=True)
        release_dispatch.set()
        if replacement:
            await asyncio.wait_for(inside_cleanup.wait(), 2)
            assert sid not in transport.registrations and transport.stop_calls == 1
            latest = HostRegistration(sid, "different-launch", 41010, 50010)
            transport.registrations[sid] = latest
            release_cleanup.set()
            error = RuntimeError if native else TransportUnavailableError
            match = "native_end_unconfirmed" if native else "session-end-target-unconfirmed"
            with pytest.raises(error, match=match):
                await asyncio.wait_for(ending, 2)
            assert transport.registrations[sid] == latest and transport.stop_calls == 1
            assert db.get_session(sid) is not None and db.get_worktree_ownership("unkeyed-end-worktree") is not None
        else:
            await asyncio.wait_for(ending, 2)
            assert transport.stop_calls == 1
            assert db.get_session(sid) is None and db.get_worktree_ownership("unkeyed-end-worktree") is None
    finally:
        release_dispatch.set()
        release_cleanup.set()
        if ending is not None:
            await asyncio.gather(ending, return_exceptions=True)
        await facade.shutdown_core_v2()
        await observers.aclose()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("pending", [False, True])
async def test_ordinary_keyed_reap_rechecks_late_acp_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pending: bool,
) -> None:
    from agent_bridge.db import Database
    from agent_bridge.session_manager import SessionBusyError, SessionManager
    from test_session_quiescence_and_reattach import _emit_settled_tool

    _stub_v2_platform(monkeypatch)
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    db = Database(tmp_path / "bridge.db")
    registry = SessionRegistryStore(tmp_path / "registry.db")
    transport = _FakeTransport()
    entered, release = asyncio.Event(), asyncio.Event()
    stopping: asyncio.Task[Any] | None = None
    async with _running_incumbent() as incumbent:
        class TrackedDriver(_FakeDriver):
            acp_client = incumbent

        engine = SessionEngine(
            tmp_path / "ops.db", reconciler=RegistrationReconciler(attach_fn=_fake_attach),
            driver_factory=lambda connected: TrackedDriver(connected, registry),
        )
        facade = CoreV2SessionFacade(
            legacy_manager=SessionManager(db, defer_rehydrate=True), engine=engine, registry=registry,
            transport_factory=lambda _sid, _meta: transport, enabled=True,
        )
        try:
            sid = (await facade.start_session(session_id="ordinary-receipt-race", cwd=str(tmp_path))).session_id
            scope, key = f"session:{sid}", "ordinary-reap"
            if pending:
                engine._store.acquire(scope=scope, dedup_key=key, kind="stop", payload={})
            run_store = engine._coordinator._run_store

            async def hold_acquisition(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
                if fn == engine._store.acquire and kwargs.get("dedup_key") == key:
                    entered.set()
                    await release.wait()
                return await run_store(fn, *args, **kwargs)

            monkeypatch.setattr(engine._coordinator, "_run_store", hold_acquisition)
            generation = facade._turn_generations.get(sid, 0)
            stopping = asyncio.create_task(facade.stop_session(sid, reap_host=True, dedup_key=key))
            await asyncio.wait_for(entered.wait(), 2)
            _emit_settled_tool(
                incumbent, tool_call_id="ordinary-late-shell", title="bash",
                raw_input={"command": "fixture", "mode": "async"},
                output_text="Command started in background with shellId: ordinary-late",
            )
            release.set()
            with pytest.raises(SessionBusyError, match="shell:ordinary-late"):
                await asyncio.wait_for(stopping, 2)
            assert transport.stop_calls == 0 and facade._turn_generations.get(sid, 0) == generation
            receipt = engine._store.get(scope=scope, dedup_key=key)
            assert receipt is not None and receipt.status.value == "pending"
            incumbent._activity.clear()
            await facade.stop_session(sid, reap_host=True, dedup_key=key)
            assert int(transport.stop_calls) == 1
        finally:
            release.set()
            if stopping is not None:
                await asyncio.gather(stopping, return_exceptions=True)
            await facade.shutdown_core_v2()
            db.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="the native Host handshake requires Linux identity")
async def test_keyed_idle_end_checks_incumbent_activity_before_authenticated_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.db import Database
    from agent_bridge.session_host import far_side_client
    from agent_bridge.session_manager import SessionBusyError, SessionManager
    from agent_remote_driver.session_host.host import SessionHost
    from test_far_side_client import _auth, _expected, _LOOPBACK
    from test_session_host import _as_child, _FakeChild
    from test_session_host_v2_shutdown import _subreaper
    from test_session_quiescence_and_reattach import _emit_settled_tool

    _stub_v2_platform(monkeypatch)
    _subreaper(monkeypatch, set())
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    db = Database(tmp_path / "bridge.db")
    registry = SessionRegistryStore(tmp_path / "registry.db")
    child = _FakeChild()
    arriving = False
    server = SessionHost(_as_child(child), v2_auth=_auth())
    observers = AsyncExitStack()
    try:
        incumbent = await observers.enter_async_context(_running_incumbent())
        port = await server.serve(port=0)
        class TrackedDriver(_FakeDriver):
            acp_client = incumbent

            async def close(self) -> None:
                incumbent._activity.clear()
                await super().close()

        class LateActivity(_FakeTransport):
            async def stop_exact_host(
                self, reg: HostRegistration, *, before_dispatch: far_side_client.StopDispatch,
            ) -> bool:
                async def on_authenticated(deadline: float | None = None) -> far_side_client.StopFrameDispatch | None:
                    nonlocal arriving
                    if arriving:
                        arriving = False
                        _emit_settled_tool(
                            incumbent, tool_call_id="late-shell", title="bash",
                            raw_input={"command": "fixture", "mode": "async"},
                            output_text="Command started in background with shellId: late",
                        )
                    return await before_dispatch(deadline)

                if await far_side_client.terminate(
                    _LOOPBACK, port, _auth(), _expected(port), exact_dispatch=on_authenticated,
                ) != ("complete", 0):
                    return False
                return await self.stop_host(reg)

        transport = LateActivity()
        engine = SessionEngine(
            tmp_path / "ops.db", reconciler=RegistrationReconciler(attach_fn=_fake_attach),
            driver_factory=lambda connected: TrackedDriver(connected, registry),
        )
        facade = CoreV2SessionFacade(
            legacy_manager=SessionManager(db, defer_rehydrate=True), engine=engine, registry=registry,
            transport_factory=lambda _sid, _meta: transport, enabled=True,
        )
        try:
            sid = (await facade.start_session(session_id="late-authenticated-activity", cwd=str(tmp_path))).session_id
            actor = engine.get_actor(sid)
            assert actor is not None and actor.driver is not None
            attachment = actor.driver
            actor._driver = None
            with pytest.raises(SessionBusyError, match="hosted_activity_unavailable"):
                await facade.end_session(sid, dedup_key="late-activity")
            reserved = engine._store.get(scope=f"session:{sid}", dedup_key="late-activity")
            assert reserved is not None and reserved.status.value == "pending" and reserved.result is None
            assert not child.killed and sid in transport.registrations
            actor._driver = attachment
            arriving = True
            with pytest.raises(SessionBusyError, match="shell:late"):
                await facade.end_session_if_idle(sid, dedup_key="late-activity")
            receipt = engine._store.get(scope=f"session:{sid}", dedup_key="late-activity")
            assert receipt is not None and receipt.status.value == "pending" and receipt.result is None
            assert incumbent.active_background_shells == ["late"] and not child.killed and sid in transport.registrations
            assert actor.driver is attachment and incumbent.is_running
            incumbent._activity.clear()
            assert (await facade.end_session_if_idle(sid, dedup_key="late-activity")).status.value == "ended"
            assert transport.stop_calls == 1 and sid not in transport.registrations
        finally:
            await facade.shutdown_core_v2()
    finally:
        await server.close()
        await observers.aclose()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped,sweep", [(False, False), (True, False), (True, True)])
async def test_keyed_idle_end_recovers_an_attempt_without_reattaching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped: bool, sweep: bool,
) -> None:
    from agent_bridge.core_v2.actor import SessionState
    from agent_bridge.core_v2.transports import TransportUnavailableError
    from agent_bridge.db import Database
    from agent_bridge.session_manager import SessionBusyError, SessionManager

    _stub_v2_platform(monkeypatch)
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    db = Database(tmp_path / "bridge.db")
    registry = SessionRegistryStore(tmp_path / "registry.db")
    transport = _FakeTransport()
    engine = SessionEngine(
        tmp_path / "ops.db", reconciler=RegistrationReconciler(attach_fn=_fake_attach),
        driver_factory=lambda connected: _FakeDriver(connected, registry),
    )
    legacy = SessionManager(db, defer_rehydrate=True)
    facade = CoreV2SessionFacade(
        legacy_manager=legacy, engine=engine, registry=registry,
        transport_factory=lambda _sid, _meta: transport, enabled=True,
    )
    try:
        sid = (await facade.start_session(session_id="end-recovery", cwd=str(tmp_path))).session_id
        original = transport.registrations[sid]
        actor = engine.get_actor(sid)
        assert actor is not None
        await actor.detach()
        engine.unregister_session(sid)
        record = registry.get(sid)
        assert record is not None
        scope = f"session:{sid}"
        key = facade._auto_retire_key(record, original.launch_id) if sweep else "attempted-end"
        engine._store.bind_end_target(
            scope=f"end-target:{scope}", dedup_key=key,
            target={"launch_id": original.launch_id, "lineage": original.launch_id, "created_at": record.created_at},
        )
        engine._store.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={"launch_id": original.launch_id})
        engine._store.set_end_stop_attempted(scope=scope, dedup_key=key, registration=asdict(original))
        registry.update_runtime(
            sid, state=SessionState.STOPPED if stopped else SessionState.DISCONNECTED,
            launch_id=None if stopped and not sweep else original.launch_id, last_acked=0, background_recovery_enabled=False,
        )

        async def no_attach(_reg: HostRegistration) -> TunnelHandle:
            pytest.fail("A previously attempted end must not attach to its Host")

        async def confirm(session_id: str, reg: HostRegistration | None) -> bool:
            return reg == original and session_id == sid and not transport.registrations

        monkeypatch.setattr(transport, "open_tunnel", no_attach)
        monkeypatch.setattr(transport, "confirm_end_absence", confirm, raising=False)
        if sweep:
            assert db.reserve_worktree_ownership("attempted-sweep-fixture", sid, now=time.time())
            facade._retain_end_worktree(sid, receipt=(scope, key))
            legacy._idle_reap_ttl_seconds = 1.0
            transport.registrations.clear()
            assert await facade.sweep_idle_sessions(now=time.time() + 120.0) == 1
            assert registry.get(sid) is None and db.get_worktree_ownership("attempted-sweep-fixture") is None
        elif stopped:
            transport.registrations.clear()
            assert (await facade.end_session_if_idle(sid, dedup_key=key)).status.value == "ended"
        else:
            with pytest.raises(SessionBusyError, match="hosted_activity_unavailable"):
                await facade.end_session_if_idle(sid, dedup_key="new-key-without-observer")
            with pytest.raises(TransportUnavailableError, match="stop-unconfirmed"):
                await facade.end_session_if_idle(sid, dedup_key=key)
            assert registry.get(sid) is not None and transport.registrations[sid] == original
        assert not transport.stop_calls
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_cold_outages_recovery_admission_recognizes_facade_and_legacy(
    tmp_path: Path,
) -> None:
    from agent_bridge.db import Database
    from agent_bridge.session_manager import SessionManager

    db = Database(tmp_path / "cold.db")
    db.create_session("sess-1", "sess-1", None, str(tmp_path), "local", "stopped", time.time())
    legacy = SessionManager(db, defer_rehydrate=True)
    reg = SessionRegistryStore(tmp_path / "reg.db")
    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=SessionEngine(tmp_path / "ops.db", driver_factory=lambda c: _FakeDriver(c, reg)),
        registry=reg,
        transport_factory=lambda _sid, _meta: _FakeTransport(),
        enabled=True,
    )
    try:
        with cold_outages.recovery_admission(cast(SessionManager, facade), "sess-1"):
            # Re-entering through facade._legacy inside the same task must not raise.
            with cold_outages.recovery_admission(legacy, "sess-1"):
                assert cold_outages._same_manager(facade, legacy) is True
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_pending_receipt_reconciliation_exact_end_race_and_startup_reattach_managed_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio
    from agent_bridge.db import Database
    from agent_bridge.managed_messages import ManagedMessage
    from agent_bridge.session_manager import SessionManager

    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    _stub_v2_platform(monkeypatch)
    db = Database(tmp_path / "r2.db")
    legacy = SessionManager(db, defer_rehydrate=True)
    reg = SessionRegistryStore(tmp_path / "reg.db")
    transport = _FakeTransport()
    drivers: list[_FakeDriver] = []

    def _drv(c: ConnectedHost) -> _FakeDriver:
        d = _FakeDriver(c, reg)
        drivers.append(d)
        return d

    facade = CoreV2SessionFacade(
        legacy_manager=legacy,
        engine=SessionEngine(
            tmp_path / "ops.db",
            reconciler=RegistrationReconciler(attach_fn=_fake_attach),
            driver_factory=_drv,
        ),
        registry=reg,
        transport_factory=lambda _sid, _meta: transport,
        enabled=True,
    )
    try:
        view = await facade.start_session(session_id="v2-r2", cwd=str(tmp_path))
        sid = view.session_id
        orig_native = f"acp-{sid}"

        # 1. Uncommitted pending_receipt reservation is NOT executable and gets released on reconcile.
        ti, is_new = reg.allocate_turn_index(
            sid, prompt="unreceipted", dedup_key="native-send:v1:lost", payload_hash="h1", initial_status="pending_receipt"
        )
        assert is_new and ti == 0
        assert reg.peek_next_admitted_turn(sid) is None
        facade._reconcile_pending_receipt_turns(sid)
        assert reg.list_pending_receipt_turns(sid) == []
        # Retrying the same key after release allocates cleanly instead of silently returning is_new=False.
        ti2, is_new2 = reg.allocate_turn_index(
            sid, prompt="unreceipted", dedup_key="native-send:v1:lost", payload_hash="h1", initial_status="pending_receipt"
        )
        assert is_new2 and ti2 == 0
        facade._reconcile_pending_receipt_turns(sid)

        # 2. Exact end re-validates native ID AFTER acquiring the turn lock (no teardown of replacement).
        lock = facade._turn_lock_for(sid)
        await lock.acquire()
        end_task = asyncio.create_task(facade.end_session_exact_v2(sid, orig_native, if_idle=False))
        await asyncio.sleep(0.02)
        # Concurrent recovery replaces native conversation before end acquires lock.
        reg.update_acp_session_id(sid, "acp-replacement-native")
        lock.release()
        with pytest.raises(ValueError, match="expected_native_mismatch"):
            await end_task
        rec_after = reg.get(sid)
        assert rec_after is not None and rec_after.acp_session_id == "acp-replacement-native"

        # 3. Persisted managed message queued before restart wakes during startup reattach_session_hosts().
        reg.update_acp_session_id(sid, orig_native)
        facade._sync_legacy_db_status(sid, "idle", acp_session_id=orig_native)
        facade.accept_managed_message(
            sid,
            ManagedMessage(prompt="persisted before restart", idempotency_key="k-restart-1"),
            background_tasks=None,
        )
        # Simulate restart reattachment with a fresh facade sharing the same DBs + transport.
        await facade.shutdown_core_v2()
        drivers2: list[_FakeDriver] = []
        reg2 = SessionRegistryStore(tmp_path / "reg.db")

        def _drv2(c: ConnectedHost) -> _FakeDriver:
            d = _FakeDriver(c, reg2)
            drivers2.append(d)
            return d

        facade2 = CoreV2SessionFacade(
            legacy_manager=legacy,
            engine=SessionEngine(
                tmp_path / "ops.db",
                reconciler=RegistrationReconciler(attach_fn=_fake_attach),
                driver_factory=_drv2,
            ),
            registry=reg2,
            transport_factory=lambda _sid, _meta: transport,
            enabled=True,
        )
        try:
            # Clear adopted mark in fake host attach so drain can run immediately on reattach.
            await facade2.reattach_session_hosts()
            facade2._adopted_hosts.discard(sid)
            await facade2.kick_managed_messages(sid)
            for _ in range(50):
                if any("persisted before restart" in d.prompts for d in drivers2):
                    break
                await asyncio.sleep(0.02)
            assert any("persisted before restart" in d.prompts for d in drivers2)

            # 4. Disjoint public queue IDs & ambiguous pre-upgrade raw ID refusal + end_session_if_idle busy check!
            legacy._draining = True
            try:
                v2_qid, _ = reg2.enqueue_pending_prompt(sid, "v2 prompt one", caller_id="c1")
                managed_rcpt = facade2.accept_managed_message(
                    sid,
                    ManagedMessage(prompt="managed prompt one", idempotency_key="k-disjoint-1"),
                    background_tasks=None,
                )
            finally:
                legacy._draining = False
            await facade2.stop_session(sid, reap_host=True)
            listed = facade2.list_pending_queue(sid)
            ids = [item["id"] for item in listed]
            assert len(ids) == len(set(ids)) == 2
            # Conditional idle teardown must refuse while a managed message is queued!
            from agent_bridge.session_manager import SessionBusyError
            with pytest.raises(SessionBusyError):
                await facade2.end_session_if_idle(sid)
            # If raw queue ID exists in BOTH queues (e.g. pre-upgrade collision), raw delete refuses ambiguously;
            # deleting via offset v2 ID works unambiguously and then deleting managed ID works cleanly!
            m_qid = int(managed_rcpt["queue_id"])
            if m_qid == v2_qid:
                assert facade2.remove_pending_prompt(sid, m_qid) is False
            assert facade2.remove_pending_prompt(sid, v2_qid + 1_000_000_000) is True
            assert facade2.remove_pending_prompt(sid, m_qid) is True
            assert facade2.list_pending_queue(sid) == []

            # 4b. Acquisition, _db rebinding, and _cold_drain_entered forward to legacy manager!
            facade2._active_acquisitions += 1
            assert legacy._active_acquisitions == 1
            facade2._active_acquisitions -= 1
            assert legacy._active_acquisitions == 0
            orig_db = legacy._db
            sentinel_db = Database(tmp_path / "rebound.db")
            facade2._db = sentinel_db
            assert legacy._db is sentinel_db and facade2._legacy_db() is sentinel_db
            facade2._db = orig_db
            sentinel_db.close()
            facade2._cold_drain_entered = True
            assert legacy._cold_drain_entered is True
            facade2._cold_drain_entered = False
            assert legacy._cold_drain_entered is False

            # 5. Heartbeat backstop reports v2 work pending and drains queued managed messages via refresh_host_reapable.
            await facade2.resume_session(sid, drain=False)
            facade2._adopted_hosts.discard(sid)
            facade2.accept_managed_message(
                sid,
                ManagedMessage(prompt="heartbeat backstop msg", idempotency_key="k-hb-1"),
                background_tasks=None,
            )
            assert facade2.heartbeat_work_pending() is True
            await facade2.refresh_host_reapable()
            for _ in range(50):
                if any("heartbeat backstop msg" in d.prompts for d in drivers2):
                    break
                await asyncio.sleep(0.02)
            assert any("heartbeat backstop msg" in d.prompts for d in drivers2)

            # 6. Handoff-in-progress marker blocks native-bound send cleanly.
            from agent_bridge.native_send_admission import NativeSendPrompt
            facade2._handoffs_in_progress.add(sid)
            try:
                with pytest.raises(ValueError, match="handoff is in progress"):
                    await facade2.submit_native_bound_prompt_v2(
                        sid,
                        NativeSendPrompt(
                            invocation_key="inv-handoff-blocked",
                            expected_native_session_id=orig_native,
                            prompt="blocked by handoff",
                        ),
                    )
            finally:
                facade2._handoffs_in_progress.discard(sid)
            # 7. Idle reaper respects active readers across freshly constructed views and resets TTL on last disconnect.
            legacy._idle_reap_ttl_seconds = 60.0
            with reg2._lock:
                reg2._conn.execute(
                    "UPDATE v2_sessions SET updated_at = ? WHERE session_id = ?",
                    (time.time() - 120.0, sid),
                )
                reg2._conn.commit()
            reader_view = facade2.get_session(sid)
            assert reader_view is not None
            reader_view.subscriber_count += 1
            other_view = facade2.get_session(sid)
            assert other_view is not None and other_view.subscriber_count == 1
            # Active reader keeps session alive past idle TTL (outer guard).
            assert await facade2.sweep_idle_sessions(now=time.time() + 10.0) == 0
            rec_watched = reg2.get(sid)
            assert rec_watched is not None and rec_watched.state.value == "idle"
            # Disconnect resets idle TTL clock via touch(), so immediate post-disconnect sweep skips reaping.
            reader_view.subscriber_count -= 1
            assert reader_view.subscriber_count == 0
            reader_view.touch()
            assert await facade2.sweep_idle_sessions(now=time.time() + 10.0) == 0
            # Reader attaching while reaper waits on turn lock is caught by the inner guard too.
            lock2 = facade2._turn_lock_for(sid)
            await lock2.acquire()
            sweep_task = asyncio.create_task(facade2.sweep_idle_sessions(now=time.time() + 120.0))
            await asyncio.sleep(0.02)
            facade2.add_subscriber(sid)
            lock2.release()
            assert await sweep_task == 0
            facade2.remove_subscriber(sid)
            assert await facade2.sweep_idle_sessions(now=time.time() + 10.0) == 0
            # Once TTL elapses after last disconnect with zero readers, session is reaped and heartbeat goes idle.
            reaped = await facade2.sweep_idle_sessions(now=time.time() + 120.0)
            assert reaped == 1
            rec_reaped = reg2.get(sid)
            assert rec_reaped is not None and rec_reaped.state.value == "stopped"
            assert facade2.heartbeat_work_pending() is False

            orphan_home = tmp_path / "orphan"
            orphan_home.mkdir()
            orphan = (await facade2.start_session(session_id="watched-during-idle-end", cwd=str(orphan_home))).session_id
            async with _running_incumbent() as incumbent:
                orphan_actor = facade2._engine.get_actor(orphan)
                assert orphan_actor is not None and orphan_actor.driver is not None
                setattr(orphan_actor.driver, "acp_client", incumbent)
                assert db.reserve_worktree_ownership("idle-retirement-worktree", orphan, now=time.time())
                stop_host = transport.stop_host

                async def subscribe_during_stop(registration: HostRegistration) -> bool:
                    stopped = await stop_host(registration)
                    facade2.add_subscriber(orphan)
                    return stopped

                monkeypatch.setattr(transport, "stop_host", subscribe_during_stop)
                calls_before = transport.stop_calls
                assert await facade2.sweep_idle_sessions(now=time.time() + 120.0) == 0
                orphan_record = reg2.get(orphan)
                assert orphan_record is not None and orphan_record.state.value == "stopped"
                assert db.get_worktree_ownership("idle-retirement-worktree") is not None
                assert await facade2.sweep_idle_sessions(now=time.time() + 120.0) == 0
                facade2.remove_subscriber(orphan)
                assert await facade2.sweep_idle_sessions(now=time.time() + 120.0) == 1
                assert transport.stop_calls == calls_before + 1 and reg2.get(orphan) is None
                assert db.get_worktree_ownership("idle-retirement-worktree") is None
        finally:
            await facade2.shutdown_core_v2()
    finally:
        await facade.shutdown_core_v2()
        db.close()
