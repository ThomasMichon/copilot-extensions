"""Restart and rollback controls for an exact end with durable custody."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from test_core_v2_routes import _fake_attach, _FakeDriver, _FakeTransport

from agent_bridge import hosting_policy
from agent_bridge.core_v2.actor import SessionState, SessionStoppedError
from agent_bridge.core_v2.engine import SessionEngine
from agent_bridge.core_v2.facade import CoreV2SessionFacade
from agent_bridge.core_v2.reconciler import RegistrationReconciler
from agent_bridge.core_v2.session_view import SessionRegistryStore
from agent_bridge.core_v2.transport_builder import build_venue_transport
from agent_bridge.core_v2.transports import (
    DirectTunnel,
    HostRegistration,
    TransportUnavailableError,
)
from agent_bridge.db import Database
from agent_bridge.placement_admission import PlacementAdmissionError
from agent_bridge.session_manager import SessionBusyError, SessionManager


@pytest.fixture
def reopen_facade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]]:
    from agent_bridge.core_v2 import facade as facade_module

    monkeypatch.setattr(facade_module, "supports_core_v2_target", lambda *_a, **_kw: True)
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)

    def reopen(transport: _FakeTransport) -> tuple[CoreV2SessionFacade, Database]:
        db = Database(tmp_path / "bridge.db")
        registry = SessionRegistryStore(tmp_path / "registry.db")
        engine = SessionEngine(
            tmp_path / "ops.db", reconciler=RegistrationReconciler(attach_fn=_fake_attach),
            driver_factory=lambda connected: _FakeDriver(connected, registry),
        )
        return CoreV2SessionFacade(
            legacy_manager=SessionManager(db, defer_rehydrate=True),
            engine=engine, registry=registry,
            transport_factory=lambda _sid, _meta: transport, enabled=True,
        ), db

    return reopen


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["regular", "idle", "sweep", "public-delete", "native-exact", "native-idle"],
)
async def test_restart_recovers_attempted_end_without_reattaching_or_stopping_again(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, mode: str,
) -> None:
    class LostStopReply(_FakeTransport):
        async def stop_exact_host(
            self, reg: HostRegistration, *, before_dispatch: Callable[[], Awaitable[None]],
        ) -> bool:
            await before_dispatch()
            await self.stop_host(reg)
            raise OSError("fixture: lost stop reply")

        async def confirm_end_absence(self, sid: str, original: HostRegistration) -> bool:
            assert original.session_id == sid
            return not await self.list_registrations_for_end(sid)

    transport = LostStopReply()
    before, db = reopen_facade(transport)
    try:
        sid = (await before.start_session(session_id="lost-reply", cwd=str(tmp_path))).session_id
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        key = await before._idle_retirement_key(before._require_record(sid))
        assert key is not None
        if mode.startswith("native"):
            with pytest.raises(RuntimeError, match="native_end_unconfirmed"):
                await before.end_session_exact_v2(sid, f"acp-{sid}", if_idle=mode == "native-idle")
        else:
            with pytest.raises(TransportUnavailableError, match="lost stop reply"):
                if mode == "public-delete":
                    await before.end_session(sid)
                else:
                    await before.end_session(sid, force=True, dedup_key=key)
        assert before._require_record(sid).state is SessionState.IDLE
        assert db.exact_end_worktree_held(sid)
    finally:
        await before.shutdown_core_v2()
        db.close()

    after, db = reopen_facade(transport)
    try:
        after.mark_startup_reattach_pending()
        assert sid in after._reattach_pending
        assert await after.reattach_session_hosts() == 0
        assert sid in after._reattach_pending and after.engine.get_actor(sid) is None
        actor = await after._ensure_actor_for_record(after._require_record(sid))
        with pytest.raises(SessionStoppedError):
            await actor.ensure()
        assert await actor.try_reattach(passive=True) is None and not actor.last_reattach_absent
        if mode == "sweep":
            after.legacy_manager._idle_reap_ttl_seconds = 10
            assert await after.sweep_idle_sessions(now=time.time() + 100) == 1
        elif mode == "idle":
            replacement = HostRegistration(sid, "replacement", 41010, 50010)
            transport.registrations[sid] = replacement
            with pytest.raises(TransportUnavailableError, match="stop-unconfirmed"):
                await after.end_session_if_idle(sid, dedup_key=key)
            assert transport.registrations.pop(sid) == replacement
            assert sid in after._reattach_pending and db.exact_end_worktree_held(sid)
            assert (await after.end_session_if_idle(sid, dedup_key=key)).status.value == "ended"
        elif mode == "public-delete":
            assert (await after.end_session(sid)).status.value == "ended"
        elif mode.startswith("native"):
            exact = await after.end_session_exact_v2(
                sid, f"acp-{sid}", if_idle=mode == "native-idle",
            )
            assert exact.session_id == sid and exact.native_session_id == f"acp-{sid}"
        else:
            assert (await after.end_session(sid, dedup_key=key)).status.value == "ended"
        assert sid not in after._reattach_pending and after._registry.is_ended(sid)
        assert db.get_worktree_ownership("retained") is None
        assert transport.launch_calls == transport.stop_calls == 1
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_uncleared_stop_witness_keeps_rollback_and_resume_fenced(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    try:
        sid = (await facade.start_session(session_id="refused-stop", cwd=str(tmp_path))).session_id
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        store = facade.engine._store
        persist = store.set_end_stop_attempted

        def persist_or_refuse_withdrawal(
            *, scope: str, dedup_key: str, registration: dict[str, object] | None,
        ) -> None:
            if registration is None:
                raise OSError("fixture: witness write failed")
            persist(scope=scope, dedup_key=dedup_key, registration=registration)

        def refuse_preparation(*args: object, **kwargs: object) -> None:
            raise RuntimeError("fixture: stop preparation refused")

        monkeypatch.setattr(store, "set_end_stop_attempted", persist_or_refuse_withdrawal)
        monkeypatch.setattr(facade, "_admit_stop_turn", refuse_preparation)
        with pytest.raises(TransportUnavailableError, match="witness-unconfirmed"):
            await facade.end_session(sid, force=True, dedup_key="refused")
        receipt = store.get(scope=f"session:{sid}", dedup_key="refused")
        assert receipt is not None and receipt.status.value == "pending"
        assert receipt.result is not None
        assert receipt.result["attempted"]["launch_id"] == transport.registrations[sid].launch_id
        assert db.exact_end_worktree_held(sid)
        with pytest.raises(PlacementAdmissionError, match="Finish the exact end"):
            await facade.resume_session(sid)
        raw = facade._registry._conn.execute(
            "SELECT metadata_json FROM v2_sessions WHERE session_id=?", (sid,),
        ).fetchone()
        with pytest.raises(ValueError, match="Unsupported core_v2 target shape"):
            build_venue_transport(sid, json.loads(raw["metadata_json"]))
        with pytest.raises(sqlite3.IntegrityError, match="exact end retains placement"):
            db.execute_write("DELETE FROM worktree_ownership WHERE session_id=?", (sid,))
        with pytest.raises(sqlite3.IntegrityError, match="exact end retains placement"):
            db.execute_write(
                "INSERT OR REPLACE INTO worktree_ownership (worktree_id, session_id, updated_at) "
                "VALUES (?, ?, ?)",
                ("retained", "replacement", time.time()),
            )
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_failed_registry_commit_never_reopens_a_legacy_deleted_end(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    try:
        sid = (await before.start_session(session_id="split-commit", cwd=str(tmp_path))).session_id
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        before._registry._conn.execute(
            "CREATE TRIGGER fail_delete BEFORE DELETE ON v2_sessions "
            "BEGIN SELECT RAISE(ABORT, 'fixture: registry commit failed'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="registry commit failed"):
            await before.end_session(sid)
        assert db.get_session(sid) is None and db.get_worktree_ownership("retained") is None
        assert before._require_record(sid).exact_end_phase == "deleting"
        with pytest.raises(PlacementAdmissionError, match="Finish the exact end"):
            await before.resume_session(sid)
    finally:
        await before.shutdown_core_v2()
        db.close()

    after, db = reopen_facade(transport)
    try:
        with pytest.raises(PlacementAdmissionError, match="Finish the exact end"):
            await after.resume_session(sid)
        after._registry._conn.execute("DROP TRIGGER fail_delete")
        after.mark_startup_reattach_pending()
        assert await after.reattach_session_hosts() == 0
        assert after._registry.get(sid) is None and after._registry.is_ended(sid)
        assert db.get_session(sid) is None and transport.launch_calls == transport.stop_calls == 1
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
async def test_unkeyed_idle_end_refuses_incomplete_discovery_before_dispatch(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    try:
        session = await facade.start_session(session_id="unproven-venue", cwd=str(tmp_path))
        sid = session.session_id
        monkeypatch.setattr(transport, "list_registrations_for_end", None)
        if native:
            with pytest.raises(RuntimeError, match="native_end_unconfirmed"):
                await facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True)
        else:
            with pytest.raises(TransportUnavailableError, match="complete-list-unavailable"):
                await facade.end_session_if_idle(sid)
        assert transport.stop_calls == 0 and sid in transport.registrations
        assert facade._require_record(sid).exact_end_phase is None
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_native_idle_end_revalidates_subscriber_after_forward_cleanup(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    blocked, resume_cleanup = asyncio.Event(), asyncio.Event()

    class HeldForward(DirectTunnel):
        async def close(self) -> None:
            blocked.set()
            await resume_cleanup.wait()
            await super().close()

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    ending = None
    try:
        session = await facade.start_session(session_id="watched-during-end", cwd=str(tmp_path))
        sid = session.session_id
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        facade.engine._reconciler._retain_tunnel(sid, HeldForward("127.0.0.1", 1))
        ending = asyncio.create_task(facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True))
        await asyncio.wait_for(blocked.wait(), 2)
        facade.add_subscriber(sid)
        resume_cleanup.set()
        with pytest.raises(ValueError, match="native_end_not_idle"):
            await ending
        assert facade._registry.get(sid) is not None and db.exact_end_worktree_held(sid)
        assert transport.stop_calls == 1
        facade.remove_subscriber(sid)
        result = await facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True)
        assert result.session_id == sid
        assert facade._registry.is_ended(sid) and transport.stop_calls == 1
    finally:
        resume_cleanup.set()
        if ending is not None:
            await asyncio.gather(ending, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("unreadable", [False, True])
async def test_disconnected_idle_end_does_not_adopt_between_strict_reads(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, native: bool, unreadable: bool,
) -> None:
    class ChangingDiscovery(_FakeTransport):
        checking_end = False
        strict_reads = 0
        permissive_reads = 0

        async def list_registrations(
            self, session_id: str | None = None,
        ) -> list[HostRegistration]:
            if self.checking_end:
                self.permissive_reads += 1
                return []
            return await super().list_registrations(session_id)

        async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
            self.strict_reads += 1
            if self.strict_reads == 1:
                return []
            if unreadable:
                raise TransportUnavailableError("fixture: registrar became unreadable")
            return [self.registrations[session_id]]

    transport = ChangingDiscovery()
    before, db = reopen_facade(transport)
    try:
        session = await before.start_session(session_id="end-discovery-drift", cwd=str(tmp_path))
        sid = session.session_id
    finally:
        await before.shutdown_core_v2()
        db.close()

    facade, db = reopen_facade(transport)
    try:
        transport.checking_end = True
        actor = await facade._ensure_actor_for_record(facade._require_record(sid))
        fail_work = Mock(wraps=actor._fail_queued)
        monkeypatch.setattr(actor, "_fail_queued", fail_work)
        error: type[Exception]
        if native:
            error = RuntimeError if unreadable else ValueError
            match = "native_end_unconfirmed" if unreadable else "native_end_not_idle"
            with pytest.raises(error, match=match):
                await facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True)
        else:
            error = TransportUnavailableError if unreadable else SessionBusyError
            match = "registrar became unreadable" if unreadable else "hosted_activity_unavailable"
            with pytest.raises(error, match=match):
                await facade.end_session_if_idle(sid)
        assert transport.strict_reads == 2 and transport.permissive_reads == 0
        assert actor.snapshot().state is SessionState.DISCONNECTED and actor.driver is None
        assert actor._registration is None
        assert transport.stop_calls == 0 and sid in transport.registrations
        assert facade._require_record(sid).exact_end_phase is None
        fail_work.assert_not_called()
    finally:
        await facade.shutdown_core_v2()
        db.close()
