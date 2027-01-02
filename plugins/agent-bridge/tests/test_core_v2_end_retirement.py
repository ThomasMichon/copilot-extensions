"""Restart and rollback controls for an exact end with durable custody."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import threading
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager, closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from test_core_v2_routes import _bind_running_incumbent, _fake_attach, _FakeDriver, _FakeTransport, _running_incumbent
from zdd.private_protocol import PrivateIPCError, Refusal

from agent_bridge import hosting_policy
from agent_bridge.core_v2.actor import SessionState, SessionStoppedError
from agent_bridge.core_v2.end_retirement import persist_fence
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
from agent_bridge.native_send_admission import NativeSendBusy, NativeSendPrompt
from agent_bridge.placement_admission import PlacementAdmissionError
from agent_bridge.runtime_controls import RuntimeControls
from agent_bridge.session_manager import SessionBusyError, SessionManager


@pytest.fixture
def reopen_facade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]]:
    from agent_bridge.core_v2 import facade as facade_module

    monkeypatch.setattr(facade_module, "supports_core_v2_target", lambda *_a, **_kw: True)
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)

    def reopen(transport: _FakeTransport, *, shared_core: bool = False) -> tuple[CoreV2SessionFacade, Database]:
        db = Database(tmp_path / "bridge.db")
        registry = SessionRegistryStore(tmp_path / ("core_v2.db" if shared_core else "registry.db"))
        engine = SessionEngine(
            tmp_path / ("core_v2.db" if shared_core else "ops.db"),
            reconciler=RegistrationReconciler(attach_fn=_fake_attach),
            driver_factory=lambda connected: _FakeDriver(connected, registry),
        )
        return CoreV2SessionFacade(
            legacy_manager=SessionManager(db, defer_rehydrate=True),
            engine=engine, registry=registry,
            transport_factory=lambda _sid, _meta: transport, enabled=True,
        ), db

    return reopen


@pytest.mark.asyncio
async def test_private_drain_refuses_a_restarted_preparation_without_registry_fence(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]], tmp_path: Path,
) -> None:
    sid, key = "private-drain-durable-preparation", "key"
    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        store = before.engine._store
        scope, alternate = f"session:{sid}", f"unkeyed-end:{sid}"
        store.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={})
        assert store.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key=key, owner="other")
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        assert after._require_record(sid).exact_end_phase is None
        assert not after.engine._coordinator.has_pending_end_stop()
        control = cast(RuntimeControls, SimpleNamespace(_app=SimpleNamespace(state=SimpleNamespace(session_manager=after))))
        with pytest.raises(PrivateIPCError, match=Refusal.CAPACITY.value):
            RuntimeControls._drain(control)
        assert not after._is_draining() and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="requires renaming open SQLite files")
@pytest.mark.parametrize("evidence", ["registry", "operation"])
async def test_private_drain_refuses_empty_store_replaced_while_owner_is_open(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, evidence: str,
) -> None:
    from agent_bridge.core_v2.end_retirement import registry_retirement_blocked
    from agent_bridge.core_v2.operations import OperationStore

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid, key = "retained-on-original-store", "end-key"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert not facade.exact_end_cutover_blocked()
        if evidence == "registry":
            persist_fence(facade._registry, sid, "stopping")
            path = tmp_path / "registry.db"
        else:
            path = tmp_path / "ops.db"
            operations = facade.engine._store
            scope = f"session:{sid}"
            operations.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={})
            assert operations.reserve_end_preparation(
                scope=scope, alternate=f"unkeyed-end:{sid}", dedup_key=key, owner="original",
            )
        assert facade.exact_end_cutover_blocked()
        family = [path.with_name(path.name + suffix) for suffix in ("", "-wal", "-shm")]
        retained, incoming = tmp_path / "retained", tmp_path / "incoming"
        retained.mkdir()
        incoming.mkdir()
        for file in family:
            if file.exists():
                file.rename(retained / file.name)
        try:
            if evidence == "registry":
                registry = SessionRegistryStore(path)
                try:
                    assert not registry_retirement_blocked(registry)
                finally:
                    registry.close()
            else:
                with OperationStore(path) as operations:
                    assert not operations.has_retirement_witness()
            control = cast(RuntimeControls, SimpleNamespace(_app=SimpleNamespace(state=SimpleNamespace(session_manager=facade))))
            with pytest.raises(PrivateIPCError, match=Refusal.CAPACITY.value):
                RuntimeControls._drain(control)
            assert not facade._is_draining() and transport.stop_calls == 0
        finally:
            for file in family:
                if file.exists():
                    file.rename(incoming / file.name)
                original = retained / file.name
                if original.exists():
                    original.rename(file)
        assert facade.exact_end_cutover_blocked()
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_post_exit_recovery_defers_when_unsent_preparation_remains(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import end_startup

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid, key = "recover-receipt-still-owns-preparation", "key"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        facade._registry.update_runtime(
            sid, state=SessionState.STOPPED, launch_id=None, last_acked=0, background_recovery_enabled=False,
        )
        store = facade.engine._store
        scope, alternate = f"session:{sid}", f"unkeyed-end:{sid}"
        store.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={})
        assert store.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key=key, owner="other")
        revision = persist_fence(facade._registry, sid, "stopping", receipt=(scope, key))
        assert db.retain_worktree_for_exact_end(sid, revision=revision)
        monkeypatch.setattr(end_startup, "_claim_dead_preparation", Mock(return_value=None))
        assert not await end_startup.recover_startup_end_fences(facade, timeout=1)
        assert db.exact_end_worktree_held(sid)
        assert store.pending_end_preparation_scopes([scope]) == {scope}
        assert transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("ownership", ["ours", "prior", "replaced"])
async def test_late_drain_refusal_restores_only_the_gate_opened_by_that_request(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    monkeypatch: pytest.MonkeyPatch, ownership: str,
) -> None:
    facade, db = reopen_facade(_FakeTransport())
    legacy = facade.legacy_manager
    blocks = False

    async def late_refusal(**_kwargs: Any) -> dict[str, Any]:
        nonlocal blocks
        if ownership == "replaced":
            legacy.set_draining(False, source="original-released")
            legacy.set_draining(True, source="another-drain")
        blocks = True
        return {"drained": True}

    monkeypatch.setattr(facade, "exact_end_cutover_blocked", lambda: blocks)
    monkeypatch.setattr(legacy, "drain", late_refusal)
    try:
        if ownership == "prior":
            legacy.set_draining(True, source="existing-drain")
        reply = await facade.drain(timeout=0)
        assert reply["reason"] == "exact_end_retirement_pending"
        assert facade._is_draining() is (ownership != "ours")
        if ownership != "ours":
            assert legacy.drain_status()["source"] == ("existing-drain" if ownership == "prior" else "another-drain")
    finally:
        legacy.set_draining(False)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("prior_gate", [False, True])
async def test_real_legacy_drain_does_not_reopen_gate_after_release_in_v2_wait(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    monkeypatch: pytest.MonkeyPatch, prior_gate: bool,
) -> None:
    facade, db = reopen_facade(_FakeTransport())
    legacy = facade.legacy_manager
    blocks = False

    async def release_during_v2(**_kwargs: Any) -> list[str]:
        nonlocal blocks
        assert legacy.is_draining
        legacy.set_draining(False, source="watchdog-auto-release")
        blocks = True
        return []

    monkeypatch.setattr(facade, "exact_end_cutover_blocked", lambda: blocks)
    monkeypatch.setattr(facade, "_v2_running_session_ids_async", release_during_v2)
    monkeypatch.setattr(legacy, "graceful_cancel_for_redeploy", AsyncMock())
    try:
        if prior_gate:
            legacy.set_draining(True, source="earlier-request")
        result = await facade.drain(timeout=0)
        assert result["reason"] == "exact_end_retirement_pending"
        assert not legacy.is_draining
    finally:
        legacy.set_draining(False)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_turns", [False, True])
async def test_overlapping_drain_refuses_success_after_gate_owner_rolls_back(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    monkeypatch: pytest.MonkeyPatch, cancel_turns: bool,
) -> None:
    facade, db = reopen_facade(_FakeTransport())
    legacy = facade.legacy_manager
    entered, other_entered, leave_owner, leave_other = (asyncio.Event() for _ in range(4))
    owner: asyncio.Task[Any] | None = None
    other: asyncio.Task[Any] | None = None
    blocked = False

    async def graceful(**_kwargs: Any) -> dict[str, Any]:
        if asyncio.current_task() is owner:
            entered.set()
            await leave_owner.wait()
        else:
            other_entered.set()
            await leave_other.wait()
        return {}

    async def interrupt_first(*, force: bool) -> None:
        assert not force
        other_entered.set()
        await leave_other.wait()

    second_interrupt = AsyncMock()
    if cancel_turns:
        get_actor = facade.engine.get_actor
        actors = {
            "first": SimpleNamespace(driver=None, reattached_host=False, interrupt=interrupt_first),
            "second": SimpleNamespace(driver=None, reattached_host=False, interrupt=second_interrupt),
        }
        monkeypatch.setattr(legacy, "_cancel_turns_on_redeploy", True)
        monkeypatch.setattr(facade.engine, "get_actor", lambda sid: actors.get(sid) or get_actor(sid))

        async def running(**_kwargs: Any) -> list[str]:
            return ["first", "second"] if asyncio.current_task() is other and not leave_other.is_set() else []

        monkeypatch.setattr(facade, "_v2_running_session_ids_async", running)
    monkeypatch.setattr(legacy, "graceful_cancel_for_redeploy", graceful)
    monkeypatch.setattr(facade, "exact_end_cutover_blocked", lambda: blocked and asyncio.current_task() is owner)
    try:
        owner = asyncio.create_task(facade.drain(timeout=0))
        await asyncio.wait_for(entered.wait(), 2)
        other = asyncio.create_task(facade.drain(timeout=0))
        await asyncio.wait_for(other_entered.wait(), 2)
        blocked = True
        leave_owner.set()
        assert (await asyncio.wait_for(owner, 2))["reason"] == "exact_end_retirement_pending"
        assert not legacy.is_draining
        leave_other.set()
        result = await asyncio.wait_for(other, 2)
        assert result["drained"] is False and result["reason"] == "drain_gate_changed"
        second_interrupt.assert_not_awaited()
        assert not legacy.is_draining
    finally:
        leave_owner.set()
        leave_other.set()
        await asyncio.gather(*(task for task in (owner, other) if task is not None), return_exceptions=True)
        legacy.set_draining(False)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_ordinary_drain_cannot_interrupt_turns_during_private_drain(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    facade, db = reopen_facade(_FakeTransport())
    legacy = facade.legacy_manager
    interrupts = AsyncMock()
    monkeypatch.setattr(legacy, "_cancel_turns_on_redeploy", True)
    monkeypatch.setattr(facade, "_v2_running_session_ids_async", AsyncMock(return_value=["active"]))
    monkeypatch.setattr(facade.engine, "get_actor", lambda _: SimpleNamespace(
        driver=None, reattached_host=False, interrupt=interrupts,
    ))
    legacy.set_private_draining(True)
    revision = legacy.drain_gate_revision
    try:
        assert (await facade.drain(timeout=0))["reason"] == "drain_gate_changed"
        assert legacy.is_draining and legacy.drain_gate_revision == revision
        interrupts.assert_not_awaited()
    finally:
        legacy.set_private_draining(False)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_child_exit_keeps_pending_exact_end_and_queue_until_receipt_settles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import facade as facade_module, wiring
    from agent_bridge.core_v2.actor_types import _QueuedPrompt

    sid, key = "notice-with-lost-stop-reply", "key"
    db = Database(tmp_path / "bridge.db")
    handled = asyncio.Event()
    queued: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
    facade: CoreV2SessionFacade

    class ObservedDriver(_FakeDriver):
        def __init__(
            self, connected: Any, _config: object, *, on_child_exit: Callable[[int], None], **_kwargs: Any,
        ) -> None:
            super().__init__(connected, facade._registry)
            self.child_exit = on_child_exit

    class LostStopReply(_FakeTransport):
        async def stop_exact_host(self, reg: HostRegistration, *, before_dispatch: Any) -> bool:
            await before_dispatch()
            actor = facade.engine.get_actor(sid)
            assert actor is not None and isinstance(actor.driver, ObservedDriver)
            actor._queue.append(_QueuedPrompt(1, "keep queued", None, queued))
            await self.stop_host(reg)
            actor.driver.child_exit(17)
            raise OSError("fixture: lost stop reply")

    transport = LostStopReply()
    monkeypatch.setattr(facade_module, "supports_core_v2_target", lambda *_a, **_kw: True)
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    monkeypatch.setattr(wiring, "AcpSessionDriver", ObservedDriver)
    facade = wiring.create_core_v2_facade(
        legacy_manager=SessionManager(db, defer_rehydrate=True),
        db_path=tmp_path / "registry.db", enabled=True, transport_factory=lambda *_: transport,
    )
    monkeypatch.setattr(facade.engine._reconciler, "_attach_fn", _fake_attach)
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        on_exit = actor.on_child_exit

        async def track_exit(*args: Any, **kwargs: Any) -> Any:
            try:
                return await on_exit(*args, **kwargs)
            finally:
                handled.set()

        monkeypatch.setattr(actor, "on_child_exit", track_exit)
        with pytest.raises(TransportUnavailableError, match="lost stop reply"):
            await facade.end_session(sid, force=True, dedup_key=key)
        await asyncio.wait_for(handled.wait(), 2)
        assert facade._require_record(sid).state is SessionState.IDLE
        snap = actor.snapshot()
        assert snap.state is SessionState.IDLE and snap.last_error == "child-exited:17"
        assert not queued.done() and snap.queued_prompts == 1
        receipt = facade.engine._store.get(scope=f"session:{sid}", dedup_key=key)
        assert receipt is not None and receipt.status.value == "pending" and db.exact_end_worktree_held(sid)
        assert (await facade.end_session(sid, force=True, dedup_key=key)).status.value == "ended"
        with pytest.raises(SessionStoppedError):
            await queued
        assert transport.stop_calls == 1 and not db.exact_end_worktree_held(sid)
    finally:
        await facade.shutdown_core_v2()
        queued.cancel()
        await asyncio.gather(queued, return_exceptions=True)
        db.close()


@pytest.mark.asyncio
async def test_old_child_exit_does_not_publish_over_concurrent_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import facade as facade_module, wiring

    sid = "resume-during-old-child-close"
    transport = _FakeTransport()
    db = Database(tmp_path / "bridge.db")
    closing, release, handled = asyncio.Event(), asyncio.Event(), asyncio.Event()
    facade: CoreV2SessionFacade

    class ObservedDriver(_FakeDriver):
        def __init__(
            self, connected: Any, _config: object, *, on_child_exit: Callable[[int], None], **_kwargs: Any,
        ) -> None:
            super().__init__(connected, facade._registry)
            self.child_exit = on_child_exit

    monkeypatch.setattr(facade_module, "supports_core_v2_target", lambda *_a, **_kw: True)
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    monkeypatch.setattr(wiring, "AcpSessionDriver", ObservedDriver)
    facade = wiring.create_core_v2_facade(
        legacy_manager=SessionManager(db, defer_rehydrate=True),
        db_path=tmp_path / "registry.db", enabled=True, transport_factory=lambda *_: transport,
    )
    monkeypatch.setattr(facade.engine._reconciler, "_attach_fn", _fake_attach)
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None and isinstance(actor.driver, ObservedDriver)
        old_driver = actor.driver
        old_launch = transport.registrations.pop(sid).launch_id
        on_exit = actor.on_child_exit
        log = facade._event_log_for(sid)
        append = Mock(wraps=log.append)
        monkeypatch.setattr(log, "append", append)

        async def hold_close() -> None:
            closing.set()
            await release.wait()
            await _FakeDriver.close(old_driver)

        async def track_exit(*args: Any, **kwargs: Any) -> Any:
            try:
                return await on_exit(*args, **kwargs)
            finally:
                handled.set()

        monkeypatch.setattr(old_driver, "close", hold_close)
        monkeypatch.setattr(actor, "on_child_exit", track_exit)
        old_driver.child_exit(17)
        await asyncio.wait_for(closing.wait(), 2)
        await asyncio.wait_for(facade.resume_session(sid), 2)
        new_launch = facade._require_record(sid).launch_id
        assert new_launch is not None and new_launch != old_launch and actor.driver is not old_driver
        release.set()
        await asyncio.wait_for(handled.wait(), 2)
        record = facade._require_record(sid)
        assert record.launch_id == new_launch and record.state is SessionState.IDLE
        assert record.background_recovery_enabled and old_driver.closed
        assert not any(call.args[0] == "session_state_changed" for call in append.call_args_list)
    finally:
        release.set()
        if closing.is_set():
            await asyncio.wait_for(handled.wait(), 2)
        await facade.shutdown_core_v2()
        db.close()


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
    observers = AsyncExitStack()
    try:
        sid = (await before.start_session(session_id="lost-reply", cwd=str(tmp_path))).session_id
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        key = await before._idle_retirement_key(before._require_record(sid))
        assert key is not None
        if mode == "public-delete" or mode.startswith("native"):
            await _bind_running_incumbent(before, sid, observers)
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
        await observers.aclose()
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
        draining = False

        def persist_or_refuse_withdrawal(
            *, scope: str, dedup_key: str, registration: dict[str, object] | None,
            owner: str | None = None,
        ) -> None:
            nonlocal draining
            if registration is None:
                raise OSError("fixture: witness write failed")
            persist(scope=scope, dedup_key=dedup_key, registration=registration, owner=owner)
            draining = True

        monkeypatch.setattr(store, "set_end_stop_attempted", persist_or_refuse_withdrawal)
        monkeypatch.setattr(facade, "_is_draining", lambda: draining)
        with pytest.raises(TransportUnavailableError, match="witness-unconfirmed"):
            await facade.end_session(sid, force=True, dedup_key="refused")
        draining = False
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
        async with AsyncExitStack() as observers:
            await _bind_running_incumbent(before, sid, observers)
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
async def test_ordinary_deletion_cannot_release_an_unprepared_exact_end(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid, worktree = "unprepared-deletion", "retirement-owned"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership(worktree, sid, now=time.time())
        monkeypatch.setattr(facade.engine._reconciler, "settle_retained_tunnels", AsyncMock(side_effect=[False, True]))
        with pytest.raises(TransportUnavailableError, match="hosted-forward-cleanup-pending"):
            await facade.end_session(sid, force=True)
        db.append_event(sid, 2000, "retained-history", {}, time.time())

        with pytest.raises(RuntimeError, match="Exact end must prepare retirement"):
            db.delete_session(sid, release_ownership=True)
        db.delete_session(sid, release_ownership=True, prepare_retirement=lambda _: False)
        assert db.exact_end_worktree_held(sid)
        assert (db.get_worktree_ownership(worktree) or {})["session_id"] == sid
        assert [event["event_type"] for event in db.get_events(sid, after=1999)] == ["retained-history"]

        assert (await facade.end_session(sid, force=True)).status.value == "ended"
        assert db.get_session(sid) is None and db.get_worktree_ownership(worktree) is None
        assert not db.get_events(sid) and transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["ended", "split", "changed"])
async def test_history_parent_insert_rechecks_core_custody_after_the_legacy_probe(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    from agent_bridge.core_v2.end_retirement import commit_end_retirement

    facade, db = reopen_facade(_FakeTransport())
    sid = "stale-history-parent"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        await facade.stop_session(sid, force=True, reap_host=True, allow_background_recovery=False)
        stale = facade._require_record(sid)
        assert stale.exact_end_phase is None and db.get_session(sid) is not None
        if outcome == "changed":
            db.delete_session(sid)
        else:
            assert facade._retain_end_worktree(sid)
        if outcome == "split":
            facade._registry._conn.execute(
                "CREATE TRIGGER pause_retirement BEFORE DELETE ON v2_sessions "
                "BEGIN SELECT RAISE(ABORT, 'fixture: registry commit failed'); END"
            )
        lookup, create = db.get_session, db.create_session

        def change_before_insert(*args: Any, **kwargs: Any) -> None:
            facade._registry.merge_metadata(sid, {"name": "new history name"})
            create(*args, **kwargs)

        def finish_before_legacy_probe(session_id: str) -> dict[str, Any] | None:
            assert session_id == sid
            if outcome == "split":
                with pytest.raises(sqlite3.IntegrityError, match="registry commit failed"):
                    commit_end_retirement(facade, facade._require_record(sid))
            else:
                commit_end_retirement(facade, facade._require_record(sid))
            return lookup(sid)

        with monkeypatch.context() as patch:
            if outcome == "changed":
                patch.setattr(db, "create_session", change_before_insert)
            else:
                patch.setattr(db, "get_session", finish_before_legacy_probe)
            facade._ensure_db_session_row(db, stale, sid)
        assert db.get_session(sid) is None
        if outcome == "split":
            assert facade._require_record(sid).exact_end_phase == "deleting"
            facade._registry._conn.execute("DROP TRIGGER pause_retirement")
            commit_end_retirement(facade, facade._require_record(sid))
        if outcome == "changed":
            facade._ensure_db_session_row(db, facade._require_record(sid), sid)
            assert (db.get_session(sid) or {})["name"] == "new history name"
        else:
            assert facade._registry.is_ended(sid)
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_unforced_delete_without_incumbent_keeps_host_and_queues(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    from fastapi import FastAPI, HTTPException, Request

    from agent_bridge.routes.sessions import end_session as delete_route

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "delete-disconnected-incumbent"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        async with AsyncExitStack() as observers:
            await _bind_running_incumbent(facade, sid, observers)
        facade._registry.enqueue_pending_prompt(sid, "retain direct work", caller_id=None)
        db.enqueue_prompt(sid, "retain managed work", time.time())
        original = transport.registrations[sid]
        app = FastAPI()
        app.state.session_manager = facade
        request = Request({"type": "http", "app": app})
        with pytest.raises(HTTPException) as exc:
            await delete_route(sid, request)
        assert exc.value.status_code == 409 and "hosted_activity_unavailable" in exc.value.detail
        assert transport.registrations[sid] == original and transport.stop_calls == 0
        assert facade._registry.count_pending_prompts(sid) == db.count_pending_prompts(sid) == 1
        assert not db.exact_end_worktree_held(sid)
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_delete_cleanup_deadline_returns_retryable_conflict_without_repeating_stop(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI, HTTPException, Request

    from agent_bridge.routes.sessions import end_session as delete_route

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "delete-cleanup-deadline"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        app = FastAPI()
        app.state.session_manager = facade
        request = Request({"type": "http", "app": app})
        with monkeypatch.context() as patch:
            patch.setattr(actor, "_verify_unbound_end_absence", AsyncMock(side_effect=TimeoutError))
            with pytest.raises(HTTPException) as exc:
                await delete_route(sid, request, force=True)
        assert exc.value.status_code == 409 and exc.value.detail == "session-end-cleanup-deadline"
        assert db.exact_end_worktree_held(sid) and transport.stop_calls == 1
        await delete_route(sid, request, force=True)
        assert facade._registry.is_ended(sid) and transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["deadline", "event-queue", "subscriber"])
async def test_native_final_delete_rechecks_admission_after_sqlite_contention(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str,
) -> None:
    from agent_bridge import managed_exact_end
    from agent_bridge.core_v2 import end_retirement_worker
    from agent_bridge.core_v2.end_retirement import commit_end_retirement

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    loop = asyncio.get_running_loop()
    entered, first_attempt_done, try_writer = asyncio.Event(), asyncio.Event(), threading.Event()
    sid = "native-final-delete-contention"
    ending = None

    def observe_writer(*args: Any, **kwargs: Any) -> None:
        loop.call_soon_threadsafe(entered.set)
        if not try_writer.wait(2):
            raise TimeoutError("fixture failed to release the writer")
        try:
            commit_end_retirement(*args, **kwargs)
        finally:
            loop.call_soon_threadsafe(first_attempt_done.set)

    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        async with AsyncExitStack() as observers:
            await _bind_running_incumbent(facade, sid, observers)
            with monkeypatch.context() as patch:
                patch.setattr(managed_exact_end, "_END_TIMEOUT_SECONDS", .75)
                patch.setattr(end_retirement_worker, "commit_end_retirement", observe_writer)
                ending = asyncio.create_task(facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True))
                await asyncio.wait_for(entered.wait(), 2)
                with closing(sqlite3.connect(db.db_path, isolation_level=None, timeout=0)) as busy:
                    busy.execute("BEGIN IMMEDIATE")
                    if reason == "event-queue":
                        db.append_event(sid, 2000, "queued-before-retirement", {}, time.time())
                    try_writer.set()
                    if reason != "event-queue":
                        await asyncio.wait_for(first_attempt_done.wait(), .4)
                    assert not ending.done()
                    if reason != "subscriber":
                        with pytest.raises(RuntimeError, match="native_end_unconfirmed"):
                            await asyncio.wait_for(ending, 1)
                    else:
                        facade.add_subscriber(sid)
                        busy.rollback()
                        with pytest.raises(ValueError, match="native_end_not_idle"):
                            await asyncio.wait_for(ending, 1)
                        facade.remove_subscriber(sid)
        if reason == "event-queue":
            events = await asyncio.to_thread(db.get_events, sid, after=1999)
            assert [item["event_type"] for item in events] == ["queued-before-retirement"]
        assert db.get_session(sid) is not None and db.exact_end_worktree_held(sid)
        assert not facade._registry.is_ended(sid) and transport.stop_calls == 1
        assert (await facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True)).session_id == sid
        assert facade._registry.is_ended(sid) and transport.stop_calls == 1
    finally:
        try_writer.set()
        if ending is not None:
            await asyncio.gather(ending, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("rollback", [False, True])
async def test_idle_retirement_seals_both_watch_routes_until_deletion_or_rollback(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rollback: bool,
) -> None:
    from fastapi import FastAPI, Request

    from agent_bridge.routes.session_observations import observations
    from agent_bridge.routes.sessions import _sse_event_stream
    from agent_bridge.session_observation_contract import ReadRequest, Selection

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    loop = asyncio.get_running_loop()
    admitted, release = asyncio.Event(), threading.Event()
    delete = db.delete_session
    sid = "watch-admission-during-idle-retirement"

    def hold_commit(session_id: str, **kwargs: Any) -> None:
        prepare = kwargs.pop("prepare_retirement")

        def held(conn: sqlite3.Connection) -> bool:
            assert prepare(conn)
            loop.call_soon_threadsafe(admitted.set)
            if not release.wait(3):
                raise TimeoutError("fixture failed to release retirement")
            if rollback:
                raise RuntimeError("fixture rollback before deletion")
            return True

        delete(session_id, prepare_retirement=held, **kwargs)

    async def raw_frame(session: Any) -> str:
        stream = cast(AsyncGenerator[str, None], _sse_event_stream(
            session, 0, server=None, is_disconnected=None, mgr=facade,
        ))
        try:
            return await asyncio.wait_for(anext(stream), 1)
        finally:
            await stream.aclose()

    ending: asyncio.Task[Any] | None = None
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        view = facade.get_session(sid)
        assert view is not None
        app = FastAPI()
        app.state.session_manager = facade
        app.state.db = db
        monkeypatch.setattr(facade, "_generation_id", "fixture", raising=False)
        request = Request({"type": "http", "app": app})
        monkeypatch.setattr(request, "is_disconnected", AsyncMock(return_value=False))
        read = ReadRequest(Selection(sid, view.target.project, view.target.worktree_id, None), False, True, None, 10, False, False)

        async def observation_frame() -> bytes:
            stream = observations(request, read)
            try:
                return await asyncio.wait_for(anext(stream), 1)
            finally:
                await stream.aclose()

        async with AsyncExitStack() as incumbent:
            await _bind_running_incumbent(facade, sid, incumbent)
            monkeypatch.setattr(db, "delete_session", hold_commit)
            ending = asyncio.create_task(facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True))
            await asyncio.wait_for(admitted.wait(), 2)
            assert "the session is being retired" in await raw_frame(view)
            assert b"the session is being retired" in await observation_frame()
            assert view.subscriber_count == 0
            release.set()
            if rollback:
                with pytest.raises(RuntimeError, match="native_end_unconfirmed") as refused:
                    await asyncio.wait_for(ending, 2)
                assert str(refused.value.__cause__) == "fixture rollback before deletion"
                assert db.get_session(sid) is not None and not facade._registry.is_ended(sid)
                assert "the session is being retired" not in await raw_frame(view)
                assert b"the session is being retired" not in await observation_frame()
            else:
                await asyncio.wait_for(ending, 2)
                assert db.get_session(sid) is None and facade._registry.is_ended(sid)
                assert "the session is being retired" in await raw_frame(view)
    finally:
        release.set()
        if ending is not None:
            await asyncio.gather(ending, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_cancellation_keeps_final_delete_owned_through_commit(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    loop = asyncio.get_running_loop()
    admitted, release = asyncio.Event(), threading.Event()
    delete = db.delete_session
    sid = "final-delete-commit-owned"
    ending = None

    def hold_commit(session_id: str, **kwargs: Any) -> None:
        prepare = kwargs.pop("prepare_retirement")

        def held(conn: sqlite3.Connection) -> bool:
            assert prepare(conn)
            loop.call_soon_threadsafe(admitted.set)
            if not release.wait(2):
                raise TimeoutError("fixture failed to release the admitted transaction")
            return True

        delete(session_id, prepare_retirement=held, **kwargs)

    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        monkeypatch.setattr(db, "delete_session", hold_commit)
        ending = asyncio.create_task(facade.end_session(sid, force=True))
        await asyncio.wait_for(admitted.wait(), 2)
        ending.cancel()
        await asyncio.sleep(0)
        assert not ending.done() and facade._is_stopping(sid)
        assert facade.engine.get_actor(sid) is not None
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(ending, 2)
        assert facade.engine.get_actor(sid) is None and facade._registry.is_ended(sid)
        assert db.get_session(sid) is None and transport.stop_calls == 1
    finally:
        release.set()
        if ending is not None:
            await asyncio.gather(ending, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_turn", [False, True])
async def test_unrelated_turn_settles_after_an_admitted_retirement_write(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cancel_turn: bool,
) -> None:
    from agent_bridge.core_v2 import end_retirement_worker
    from agent_bridge.core_v2.end_retirement import commit_end_retirement

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    loop = asyncio.get_running_loop()
    turn_running, finish_turn, settling, retiring = (
        asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event(),
    )
    release = threading.Event()
    sid, other = "retirement-writer", "concurrent-turn"
    ending: asyncio.Task[Any] | None = None
    turning: asyncio.Task[dict[str, Any]] | None = None
    settle = facade._settle_turn

    async def delayed_turn(*args: Any, **kwargs: Any) -> dict[str, Any]:
        turn_running.set()
        await finish_turn.wait()
        return {"stop_reason": "end_turn", "text": "retained result"}

    async def observe_settlement(*args: Any, **kwargs: Any) -> None:
        if args[0] == other:
            settling.set()
        await settle(*args, **kwargs)

    def held_retirement(*args: Any, admit: Callable[[], None], **kwargs: Any) -> None:
        def held() -> None:
            admit()
            loop.call_soon_threadsafe(retiring.set)
            if not release.wait(3):
                raise TimeoutError("fixture failed to release the registry writer")

        commit_end_retirement(*args, admit=held, **kwargs)

    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        other_dir = tmp_path / "concurrent"
        other_dir.mkdir()
        await facade.start_session(session_id=other, cwd=str(other_dir))
        actor = facade.engine.get_actor(other)
        assert actor is not None and actor.driver is not None
        monkeypatch.setattr(actor.driver, "run_turn", delayed_turn)
        monkeypatch.setattr(facade, "_settle_turn", observe_settlement)
        monkeypatch.setattr(end_retirement_worker, "commit_end_retirement", held_retirement)
        turn_index = await facade.submit_prompt(other, "finish during the registry write")
        turning = facade._turn_tasks[other]
        await asyncio.wait_for(turn_running.wait(), 2)
        assert facade._registry.list_turns_by_status(other, "dispatched")
        ending = asyncio.create_task(facade.end_session(sid, force=True))
        await asyncio.wait_for(retiring.wait(), 2)

        finish_turn.set()
        await asyncio.wait_for(settling.wait(), 1)
        if cancel_turn:
            turning.cancel()
        await asyncio.sleep(0)
        assert not turning.done() and not ending.done()
        assert facade._registry.list_turns_by_status(other, "dispatched")
        release.set()
        await asyncio.wait_for(ending, 2)
        if cancel_turn:
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(turning, 2)
        else:
            assert (await asyncio.wait_for(turning, 2))["text"] == "retained result"
        completed, = facade._registry.list_turns_by_status(other, "completed")
        assert completed["turn_index"] == turn_index
        assert not facade._registry.list_turns_by_status(other, "dispatched")
        assert (db.get_turn(other, turn_index) or {})["response_text"] == "retained result"
    finally:
        finish_turn.set()
        release.set()
        await asyncio.gather(*(task for task in (ending, turning) if task is not None), return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupt_connect", [False, True])
async def test_session_route_remains_responsive_during_an_unrelated_terminal_update(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt_connect: bool,
) -> None:
    import httpx
    from fastapi import FastAPI

    from agent_bridge import elevated
    from agent_bridge.core_v2 import end_retirement
    from agent_bridge.core_v2.acp_driver import AcpDriverConfig, AcpSessionDriver
    from agent_bridge.core_v2.operations import OperationConflictError
    from agent_bridge.routes import sessions
    from agent_bridge.turn_admission import admit_send_boundary

    facade, db = reopen_facade(_FakeTransport())
    loop = asyncio.get_running_loop()
    running, finish_turn, contended, admitted, timer = [asyncio.Event() for _ in range(5)]
    connecting, resume_connect, dispatch_ready = [asyncio.Event() for _ in range(3)]
    release = threading.Event()
    sid, other, delayed = "terminal-writer", "unaffected-during-settlement", "dispatch-after-connect"
    delivered: list[str] = []
    turning: asyncio.Task[dict[str, Any]] | None = None
    connecting_turn: asyncio.Task[dict[str, Any]] | None = None
    interrupting: asyncio.Task[Any] | None = None
    observers = AsyncExitStack()
    commit, write = end_retirement.commit_turn_status, facade._registry._write_turn_status

    async def delayed_turn(*args: Any, **kwargs: Any) -> dict[str, Any]:
        running.set()
        await finish_turn.wait()
        return {"stop_reason": "end_turn", "text": "completed output"}

    def observe_contention(*args: Any, **kwargs: Any) -> bool:
        try:
            return commit(*args, **kwargs)
        except sqlite3.OperationalError:
            loop.call_soon_threadsafe(contended.set)
            raise

    def pause_terminal_write(conn: sqlite3.Connection, session_id: str, index: int, status: str) -> bool:
        result = write(conn, session_id, index, status)
        if session_id == sid and status == "completed":
            assert conn.in_transaction
            loop.call_soon_threadsafe(admitted.set)
            if not release.wait(3):
                raise TimeoutError("fixture failed to release the admitted terminal update")
        return result

    async def delayed_connect(**_kwargs: Any) -> str:
        connecting.set()
        await resume_connect.wait()
        return f"acp-{delayed}"

    async def send_after_connect(text: str) -> dict[str, Any]:
        dispatch_ready.set()
        await admit_send_boundary()
        delivered.append(text)
        return {"stop_reason": "end_turn", "text": "one dispatch"}

    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        other_dir = tmp_path / "unaffected"
        other_dir.mkdir()
        await facade.start_session(session_id=other, cwd=str(other_dir))
        delayed_dir = tmp_path / "dispatch"
        delayed_dir.mkdir()
        await facade.start_session(session_id=delayed, cwd=str(delayed_dir))
        delayed_actor = facade.engine.get_actor(delayed)
        assert delayed_actor is not None and isinstance(delayed_actor.driver, _FakeDriver)
        driver = AcpSessionDriver(delayed_actor.driver.connected, AcpDriverConfig(cwd=str(delayed_dir)))
        incumbent = await observers.enter_async_context(_running_incumbent())
        driver._acp_client = incumbent
        delayed_actor._driver = driver
        monkeypatch.setattr(driver, "connect", delayed_connect)
        monkeypatch.setattr(incumbent, "send_prompt", send_after_connect)
        monkeypatch.setattr(incumbent, "cancel_prompt", AsyncMock())
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        monkeypatch.setattr(actor.driver, "run_turn", delayed_turn)
        monkeypatch.setattr(end_retirement, "commit_turn_status", observe_contention)
        monkeypatch.setattr(facade._registry, "_write_turn_status", pause_terminal_write)
        monkeypatch.setattr(elevated, "is_subdaemon", lambda: True)
        app = FastAPI()
        app.state.session_manager = facade
        app.include_router(sessions.router)
        prompt = "finish under writer contention"
        index = await facade.submit_prompt(sid, prompt, dedup_key="terminal-write")
        turning = facade._turn_tasks[sid]
        await asyncio.wait_for(running.wait(), 2)
        delayed_index = await facade.submit_prompt(delayed, "resume from connect", dedup_key="connect-gate")
        connecting_turn = facade._turn_tasks[delayed]
        await asyncio.wait_for(connecting.wait(), 2)

        with closing(sqlite3.connect(facade._registry._db_path, isolation_level=None, timeout=0)) as busy:
            busy.execute("BEGIN IMMEDIATE")
            finish_turn.set()
            await asyncio.wait_for(contended.wait(), 1)
            assert not turning.done()
            busy.rollback()
        await asyncio.wait_for(admitted.wait(), 2)
        resume_connect.set()
        await asyncio.wait_for(dispatch_ready.wait(), 1)
        if interrupt_connect:
            interrupting = asyncio.create_task(facade.interrupt_turn(delayed))

            async def fenced() -> None:
                while not facade._turn_handles[delayed].interrupted:
                    await asyncio.sleep(.01)

            await asyncio.wait_for(fenced(), 1)
        started = loop.time()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as api:
            tick = loop.call_later(.01, timer.set)
            try:
                listing, newcomer = await asyncio.wait_for(asyncio.gather(
                    api.get("/api/v1/sessions"),
                    api.post(f"/api/v1/sessions/{other}/turns", json={"prompt": "new prompt"}),
                ), 1)
                listing.raise_for_status()
                assert other in {item["session_id"] for item in listing.json()["sessions"]}
                assert newcomer.status_code == 409 and "registry_write_pending" in newcomer.json()["detail"]
                assert await facade.submit_prompt(sid, prompt, dedup_key="terminal-write") == index
                with pytest.raises(OperationConflictError):
                    await facade.submit_prompt(sid, "different prompt", dedup_key="terminal-write")
                await asyncio.wait_for(timer.wait(), 1)
                assert loop.time() - started < 1 and not turning.done()
                assert facade._registry.list_turns_by_status(sid, "dispatched")
                delayed_row, = facade._registry.list_turns_by_status(delayed, "admitted")
                assert delayed_row["turn_index"] == delayed_index and not delivered
            finally:
                tick.cancel()
                release.set()
        await asyncio.wait_for(turning, 2)
        assert facade._registry.list_turns_by_status(sid, "completed")
        assert (db.get_turn(sid, index) or {})["response_text"] == "completed output"
        connection_result = await asyncio.wait_for(connecting_turn, 2)
        if interrupting is not None:
            await asyncio.wait_for(interrupting, 2)
            assert connection_result["stop_reason"] == "interrupted" and not delivered
        else:
            assert delivered == ["resume from connect"]
        delayed_row, = facade._registry.list_turns_by_status(delayed, "interrupted" if interrupt_connect else "completed")
        assert delayed_row["turn_index"] == delayed_index
    finally:
        finish_turn.set()
        release.set()
        resume_connect.set()
        await asyncio.gather(*(task for task in (turning, connecting_turn, interrupting) if task is not None), return_exceptions=True)
        await facade.shutdown_core_v2()
        await observers.aclose()
        db.close()


@pytest.mark.asyncio
async def test_busy_terminal_outcome_survives_shutdown_and_reconciles_on_startup(
    reopen_facade: Callable[..., tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2.end_startup import mark_startup_receipt_debt, reconcile_startup_receipts
    from agent_bridge.core_v2.turn_outcomes import retained_turn_status

    transport = _FakeTransport()
    before, legacy = reopen_facade(transport, shared_core=True)
    sid = "turn-outcome-at-shutdown"
    running, complete = asyncio.Event(), asyncio.Event()
    turning: asyncio.Task[dict[str, Any]] | None = None

    async def delayed_turn(*args: Any, **kwargs: Any) -> dict[str, Any]:
        running.set()
        await complete.wait()
        return {"stop_reason": "end_turn", "text": "durable output across restart"}

    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        actor = before.engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        monkeypatch.setattr(actor.driver, "run_turn", delayed_turn)
        index = await before.submit_prompt(sid, "finish before shutdown")
        turning = before._turn_tasks[sid]
        await asyncio.wait_for(running.wait(), 2)
        turn, = before._registry.list_turns_by_status(sid, "dispatched")
        record = before._require_record(sid)
        with closing(sqlite3.connect(before._registry._db_path, isolation_level=None, timeout=0)) as busy:
            busy.execute("BEGIN IMMEDIATE")
            complete.set()

            async def retained() -> None:
                while retained_turn_status(legacy, record, turn) is None:
                    await asyncio.sleep(.01)

            await asyncio.wait_for(retained(), 2)
            assert retained_turn_status(legacy, replace(record, created_at=record.created_at - 1), turn) is None
            assert not turning.done() and before._registry.list_turns_by_status(sid, "dispatched")
            before._pending_meta_patches[sid] = {"last_output_at": time.time()}
            await asyncio.wait_for(before.shutdown_core_v2(), 2)
            assert turning.cancelled()
            busy.rollback()
    finally:
        complete.set()
        if not before._closed:
            await before.shutdown_core_v2()
        legacy.close()

    after, legacy = reopen_facade(transport, shared_core=True)
    try:
        record = after._require_record(sid)
        mark_startup_receipt_debt(after, [record])
        assert await reconcile_startup_receipts(
            after, record, timeout=1, restore_progress=False, is_current=lambda: True,
        )
        finished, = after._registry.list_turns_by_status(sid, "completed")
        assert finished["turn_index"] == index
        assert not after._registry.list_turns_by_status(sid, "unknown_interrupted")
        assert (legacy.get_turn(sid, index) or {})["response_text"] == "durable output across restart"
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        legacy.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["fence", "tombstone"])
async def test_session_route_stays_responsive_during_final_registry_write(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    import httpx
    from fastapi import FastAPI

    from agent_bridge import elevated
    from agent_bridge.core_v2 import end_retirement, end_retirement_worker
    from agent_bridge.routes import sessions

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    loop = asyncio.get_running_loop()
    entered, timer = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    sid, other = "retiring-registry-row", "unaffected-registry-row"
    ending = None
    commit, delete = end_retirement.commit_end_retirement, end_retirement.delete_registry_session

    def pause() -> None:
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(3):
            raise TimeoutError("fixture failed to release the registry transaction")

    def fence(*args: Any, admit: Callable[[], None], **kwargs: Any) -> None:
        def held() -> None:
            admit()
            pause()

        commit(*args, admit=held, **kwargs)

    def tombstone(conn: sqlite3.Connection, session_id: str, *, before_write: Callable[[], None] | None = None) -> None:
        def held() -> None:
            assert before_write is not None
            before_write()
            pause()

        delete(conn, session_id, before_write=held)

    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        other_cwd = tmp_path / "unaffected"
        other_cwd.mkdir()
        await facade.start_session(session_id=other, cwd=str(other_cwd))
        if phase == "fence":
            monkeypatch.setattr(end_retirement_worker, "commit_end_retirement", fence)
        else:
            monkeypatch.setattr(end_retirement, "delete_registry_session", tombstone)
        monkeypatch.setattr(elevated, "is_subdaemon", lambda: True)
        app = FastAPI()
        app.state.session_manager = facade
        app.include_router(sessions.router)
        ending = asyncio.create_task(facade.end_session(sid, force=True))
        await asyncio.wait_for(entered.wait(), 2)
        started = loop.time()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as api:
            tick = loop.call_later(.01, timer.set)
            try:
                listing = await asyncio.wait_for(api.get("/api/v1/sessions"), 1)
                listing.raise_for_status()
                assert other in {item["session_id"] for item in listing.json()["sessions"]}
                await asyncio.wait_for(timer.wait(), 1)
                with pytest.raises(sqlite3.OperationalError, match="locked"):
                    facade._registry.merge_metadata(other, {"name": "retry when writable"})
                assert loop.time() - started < 1 and not ending.done()
            finally:
                tick.cancel()
                release.set()
        await asyncio.wait_for(ending, 2)
        assert facade._registry.is_ended(sid)
        facade._registry.merge_metadata(other, {"name": "unaffected"})
        assert facade._require_record(other).metadata["name"] == "unaffected"
    finally:
        release.set()
        if ending is not None:
            await asyncio.gather(ending, return_exceptions=True)
        await facade.shutdown_core_v2()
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
    observers = AsyncExitStack()
    try:
        session = await facade.start_session(session_id="watched-during-end", cwd=str(tmp_path))
        sid = session.session_id
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        cast(Any, actor.driver).acp_client = await observers.enter_async_context(
            _running_incumbent(),
        )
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
        await observers.aclose()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_route", ["delete", "native", "keyed"])
async def test_switching_end_routes_cannot_dispatch_around_a_pending_witness(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, first_route: str,
) -> None:
    class LostReplyWithLiveHost(_FakeTransport):
        async def stop_exact_host(
            self, reg: HostRegistration, *, before_dispatch: Callable[[], Awaitable[None]],
        ) -> bool:
            await before_dispatch()
            self.stop_calls += 1
            raise OSError("fixture: lost reply with original Host still listed")

        async def confirm_end_absence(self, sid: str, original: HostRegistration) -> bool:
            assert original.session_id == sid
            return not await self.list_registrations_for_end(sid)

    transport = LostReplyWithLiveHost()
    facade, db = reopen_facade(transport)
    try:
        session = await facade.start_session(session_id="competing-stop-key", cwd=str(tmp_path))
        sid = session.session_id
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())

        async def first_end() -> None:
            if first_route == "native":
                await facade.end_session_exact_v2(sid, f"acp-{sid}")
            else:
                await facade.end_session(
                    sid, force=first_route == "keyed",
                    dedup_key="original" if first_route == "keyed" else None,
                )

        match = "native_end_unconfirmed" if first_route == "native" else "lost reply"
        async with AsyncExitStack() as observers:
            await _bind_running_incumbent(facade, sid, observers)
            with pytest.raises(RuntimeError, match=match):
                await first_end()
        with pytest.raises(TransportUnavailableError, match="another-attempt-pending"):
            await facade.end_session(
                sid, force=True, dedup_key=None if first_route == "keyed" else "competing-key",
            )
        with pytest.raises(SessionBusyError, match="exact_end_retirement"):
            await facade.stop_session(sid, reap_host=True, force=True)
        with pytest.raises(SessionBusyError, match="exact_end_retirement"):
            await facade.stop_session(sid, reap_host=True, if_quiescent=True)
        request = NativeSendPrompt(
            invocation_key="held-native-send", expected_native_session_id=f"acp-{sid}",
            prompt="fixture", no_resume=True,
        )
        with pytest.raises(NativeSendBusy, match="native_session_retiring"):
            await facade.submit_native_bound_prompt_v2(sid, request)
        assert facade.read_native_bound_receipt_v2(sid, request) is None
        assert facade._require_record(sid).turn_count == 0
        assert transport.stop_calls == 1 and sid in transport.registrations
        assert db.exact_end_worktree_held(sid)

        transport.registrations.pop(sid)
        await first_end()
        assert facade._registry.is_ended(sid) and transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_public_end_binding_is_disjoint_from_a_colon_session_id(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    try:
        for sid in ("example", "example:end-target"):
            cwd = tmp_path / sid.replace(":", "-")
            cwd.mkdir()
            await facade.start_session(session_id=sid, cwd=str(cwd))
        await facade.stop_session("example:end-target", dedup_key="shared", reap_host=True)
        result = await facade.end_session("example", dedup_key="shared", force=True)
        assert result.status.value == "ended"
        store = facade.engine._store
        ordinary = store.get(scope="session:example:end-target", dedup_key="shared")
        binding = store.get(scope="end-target:session:example", dedup_key="shared")
        assert ordinary is not None and ordinary.kind == "stop"
        assert binding is not None and binding.kind == "end-target"
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
async def test_idle_end_refuses_a_driver_whose_acp_connection_drops_during_discovery(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, native: bool,
) -> None:
    discovery, release = asyncio.Event(), asyncio.Event()

    class HeldDiscovery(_FakeTransport):
        async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
            discovery.set()
            await release.wait()
            return await super().list_registrations_for_end(session_id)

    transport = HeldDiscovery()
    facade, db = reopen_facade(transport)
    ending = None
    try:
        session = await facade.start_session(session_id="lost-observer", cwd=str(tmp_path))
        sid = session.session_id
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        driver = actor.driver
        async with _running_incumbent() as incumbent:
            cast(Any, driver).acp_client = incumbent
            ending = asyncio.create_task(
                facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True)
                if native else facade.end_session_if_idle(sid)
            )
            await asyncio.wait_for(discovery.wait(), 2)
            await incumbent.shutdown()
            assert actor.driver is driver and not incumbent.is_running
            release.set()
            error = ValueError if native else SessionBusyError
            with pytest.raises(error):
                await ending
        assert actor.snapshot().state is SessionState.IDLE and transport.stop_calls == 0
        assert sid in transport.registrations and not db.exact_end_worktree_held(sid)
    finally:
        release.set()
        if ending is not None:
            await asyncio.gather(ending, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_cancelled_end_stays_fenced_through_queued_hold_and_refuses_drain_race(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    facade, db = reopen_facade(transport := _FakeTransport())
    loop = asyncio.get_running_loop()
    inside = asyncio.Event()
    release = threading.Event()
    retain = facade._retain_end_worktree
    ending = None

    def held_retain(sid: str, *, receipt: tuple[str, str] | None = None) -> int:
        loop.call_soon_threadsafe(inside.set)
        if not release.wait(2):
            raise TimeoutError("fixture failed to release retained work")
        return retain(sid, receipt=receipt)

    async def settled() -> None:
        while facade.engine._coordinator.has_pending_end_stop():
            await asyncio.sleep(.01)

    try:
        session = await facade.start_session(session_id="cancel-before-hold", cwd=str(tmp_path))
        sid = session.session_id
        monkeypatch.setattr(facade, "_retain_end_worktree", held_retain)
        ending = asyncio.create_task(facade.end_session(sid, dedup_key="cancel", force=True))
        await asyncio.wait_for(inside.wait(), 2)
        ending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await ending
        assert not facade.__dict__["_exact_end_fence_counts"]
        assert not db.exact_end_worktree_held(sid)
        assert facade.exact_end_cutover_blocked()
        graceful = await facade.drain(force=True, timeout=0)
        assert not graceful["drained"] and not facade._is_draining()
        controls = cast(
            RuntimeControls,
            SimpleNamespace(_app=SimpleNamespace(state=SimpleNamespace(session_manager=facade))),
        )
        with pytest.raises(PrivateIPCError, match=Refusal.CAPACITY.value):
            RuntimeControls._drain(controls)
        assert not facade._is_draining()
        facade.legacy_manager.set_draining(True, source="fixture")
        release.set()
        await asyncio.wait_for(settled(), 2)
        receipt = facade.engine._store.get(scope=f"session:{sid}", dedup_key="cancel")
        assert receipt is not None and receipt.status.value == "pending"
        assert receipt.result is None
        assert not facade.exact_end_cutover_blocked() and transport.stop_calls == 0
        assert sid in transport.registrations
    finally:
        release.set()
        if ending is not None:
            await asyncio.gather(ending, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_committed", [False, True])
async def test_restart_clears_only_the_unattempted_fence_and_its_matching_hold(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, legacy_committed: bool,
) -> None:
    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    try:
        session = await before.start_session(session_id="predispatch-gap", cwd=str(tmp_path))
        sid = session.session_id
        record = before._require_record(sid)
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        scope, key = f"session:{sid}", "original"
        before.engine._store.acquire(
            scope=scope, dedup_key=key, kind="end-stop", payload={"launch_id": record.launch_id},
        )
        revision = persist_fence(before._registry, sid, "stopping", receipt=(scope, key))
        if legacy_committed:
            assert db.retain_worktree_for_exact_end(sid, revision=revision)
    finally:
        await before.shutdown_core_v2()
        db.close()

    after, db = reopen_facade(transport)
    try:
        assert after._require_record(sid).exact_end_phase == "stopping"
        assert db.exact_end_worktree_held(sid) == legacy_committed
        after.mark_startup_reattach_pending()
        assert await after.reattach_session_hosts(recover_cold=False) == 0
        assert after._require_record(sid).exact_end_phase == "stopping"
        assert await after.reattach_session_hosts(recover_cold=False, recover_exact_ends=True) == 1
        assert after._require_record(sid).exact_end_phase is None
        assert not db.exact_end_worktree_held(sid)
        assert db.get_worktree_ownership("retained") is not None
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_exact_hold_blocks_additional_anchor_creation_in_database(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    facade, db = reopen_facade(_FakeTransport())
    sid = "held-anchor"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert await facade._hold_end_assignment(sid, (f"session:{sid}", "key"))
        with pytest.raises(PlacementAdmissionError, match="Retained runtime or recovery custody"):
            db.create_session(
                "second-anchor", "second-anchor", None, str(tmp_path), "local", "starting",
                time.time(), placement_anchor_dir=str(tmp_path), allow_additional_anchor=True,
            )
        assert db.get_session("second-anchor") is None and db.exact_end_worktree_held(sid)
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("if_idle", [False, True])
async def test_live_unsent_owner_retries_cleanup_before_releasing_placement(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, if_idle: bool,
) -> None:
    from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport
    from test_core_v2_driver_transport import _FakeRemoteTransport

    original = _FakeTransport()
    venue = DriverRemoteVenueTransport(
        _FakeRemoteTransport(boundary="container"), venue_id="fixture", child_argv=["copilot"],
    )
    facade, db = reopen_facade(cast(Any, venue))
    sid, key = "live-unsent-forward", "key"
    opened = 0
    cleanup = AsyncMock(side_effect=[False, True])

    async def exact(reg: HostRegistration, *, before_dispatch: Any, forward_custody: Any) -> bool:
        nonlocal opened
        opened += 1
        await forward_custody(None)
        if opened == 1:
            return False
        await before_dispatch()
        return await original.stop_host(reg)

    async def launch(*, before_dispatch: Callable[[], Awaitable[None]], **kwargs: Any) -> HostRegistration:
        await before_dispatch()
        return await original.launch(**kwargs)

    monkeypatch.setattr(venue, "launch", launch)
    monkeypatch.setattr(venue, "list_registrations", original.list_registrations)
    monkeypatch.setattr(venue, "list_registrations_for_end", original.list_registrations_for_end)
    monkeypatch.setattr(venue, "open_tunnel", original.open_tunnel)
    monkeypatch.setattr(venue, "stop_exact_host", exact)
    monkeypatch.setattr(venue, "settle_unsent_exact_stop", cleanup)
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        if if_idle:
            async with _running_incumbent() as incumbent:
                cast(Any, actor.driver).acp_client = incumbent
                with pytest.raises(TransportUnavailableError, match="hosted-stop-forward-cleanup-pending"):
                    await facade.end_session_if_idle(sid, dedup_key=key)
            await actor.on_disconnect()
            assert actor.driver is None and sid in original.registrations
        else:
            with pytest.raises(TransportUnavailableError, match="hosted-stop-forward-cleanup-pending"):
                await facade.end_session(sid, force=True, dedup_key=key)
        assert db.exact_end_worktree_held(sid) and original.stop_calls == 0
        with pytest.raises(TransportUnavailableError, match="unsent-cleanup-complete"):
            if if_idle:
                await facade.end_session_if_idle(sid, dedup_key=key)
            else:
                await facade.end_session(sid, force=True, dedup_key=key)
        assert not db.exact_end_worktree_held(sid) and opened == 1 and original.stop_calls == 0
        if not if_idle:
            ended = await facade.end_session(sid, force=True, dedup_key=key)
            assert ended.status.value == "ended" and opened == 2 and original.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_same_key_end_retries_retained_ssh_cleanup_before_strict_census(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from ssh_manager import manager as ssh_manager_module
    from ssh_manager.generated_profile import GeneratedHostProfile

    from agent_bridge.core_v2 import end_observer
    from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport
    from agent_bridge.session_host.ssh_transport import MeshSshTransport
    from test_core_v2_driver_transport import _list_json, _sample_hint

    sid, key = "mesh-retry-before-census", "key"
    original = _FakeTransport()
    profile = GeneratedHostProfile(
        "fixture", "a" * 64, b"Host fixture\n HostName test.invalid\n User fixture\n StrictHostKeyChecking yes\n",
    )
    mesh = MeshSshTransport("fixture", generated=profile, generated_identity=("/fixture", "a" * 32))
    mesh._identity = ("/fixture", "a" * 32)
    venue = DriverRemoteVenueTransport(mesh, venue_id="fixture", child_argv=["copilot"])
    venue._remote_dir = "/fixture"
    venue.end_observer = end_observer.ObserverBundle("driver.pyz", 10, "b" * 64)
    config = mesh.ssh_config().config_file
    assert config is not None
    path = Path(config)
    child = SimpleNamespace(returncode=None)
    attempts = 0
    retry_censuses = 0
    can_finish = False
    real_list = venue.list_registrations
    launched: HostRegistration | None = None

    async def launch(*, before_dispatch: Callable[[], Awaitable[None]], **kwargs: Any) -> HostRegistration:
        nonlocal launched
        await before_dispatch()
        launched = await original.launch(**kwargs)
        return launched

    async def registrations(session_id: str, *, require_complete: bool = False) -> list[HostRegistration]:
        if require_complete:
            return await real_list(session_id, require_complete=True)
        return await original.list_registrations(session_id)

    async def execute(_host: str, command: str, **_kwargs: Any) -> Any:
        nonlocal retry_censuses
        assert launched is not None
        assert "--list-registrations" in command and "--require-complete" in command
        assert mesh.ssh_config().config_file == config
        if can_finish:
            assert child.returncode is not None
            retry_censuses += 1
        reg = original.registrations.get(sid)
        replies = [] if reg is None else [
            _sample_hint(
                session_id=sid, launch_id=reg.launch_id, port=reg.remote_port, host_pid=reg.host_pid,
                host_start_ticks=reg.host_start_ticks or 0, boot_id=reg.boot_id or "",
            ),
        ]
        payload = json.loads(_list_json(hints=replies, instance_boot_id=launched.boot_id))
        payload["instance"]["pidns"] = launched.pidns
        return ssh_manager_module.CommandResult(json.dumps(payload), "", 0)

    async def stop_exact(reg: HostRegistration, *, before_dispatch: Any, forward_custody: Any) -> bool:
        await before_dispatch()
        owner = await mesh._manager.ensure_connected(mesh._key, mesh._source, [])
        owner.child_processes.append(cast(Any, child))
        return await original.stop_host(reg)

    async def terminate(proc: Any, **_kwargs: Any) -> None:
        nonlocal attempts
        assert proc is child and path.is_file()
        attempts += 1
        if can_finish:
            proc.returncode = 0

    regular_list = end_observer.list_verified_bundle

    async def verify_final_bundle(reader: DriverRemoteVenueTransport, *_args: object) -> str:
        assert reader._transport is not mesh and not path.exists()
        return "MATCH"

    async def list_after_cleanup(
        reader: DriverRemoteVenueTransport, bundle: str, session_id: str, *, require_complete: bool,
    ) -> list[HostRegistration]:
        nonlocal retry_censuses
        if reader is venue:
            return await regular_list(reader, bundle, session_id, require_complete=require_complete)
        assert reader._transport is not mesh and not path.exists() and require_complete
        assert reader._transport._selected_generated == profile and child.returncode is not None
        retry_censuses += 1
        return await original.list_registrations_for_end(session_id)

    monkeypatch.setattr(DriverRemoteVenueTransport, "_verify_remote_bundle", verify_final_bundle)
    monkeypatch.setattr(end_observer, "list_verified_bundle", list_after_cleanup)
    monkeypatch.setattr(venue, "launch", launch)
    monkeypatch.setattr(venue, "open_tunnel", original.open_tunnel)
    monkeypatch.setattr(venue, "_ensure_bundle", AsyncMock(return_value="/fixture/driver.pyz"))
    monkeypatch.setattr(venue, "list_registrations", registrations)
    monkeypatch.setattr(venue, "stop_exact_host", stop_exact)
    monkeypatch.setattr(mesh._manager, "exec_command", execute)
    monkeypatch.setattr(ssh_manager_module, "_terminate_process_tree", terminate)
    facade, db = reopen_facade(cast(Any, venue))
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        with pytest.raises(TransportUnavailableError, match="ssh-profile-cleanup-unconfirmed"):
            await facade.end_session(sid, force=True, dedup_key=key)
        assert path.is_file() and attempts == 1 and db.exact_end_worktree_held(sid)
        with pytest.raises(TransportUnavailableError, match="remote exec failed"):
            await facade.end_session(sid, force=True, dedup_key=key)
        assert path.is_file() and attempts == 2 and db.exact_end_worktree_held(sid)
        can_finish = True
        assert (await facade.end_session(sid, force=True, dedup_key=key)).status.value == "ended"
        assert retry_censuses >= 2 and attempts == 3 and original.stop_calls == 1
        assert not db.exact_end_worktree_held(sid) and not path.exists()
    finally:
        child.returncode = 0
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="caller-owned private stop forward is Linux-only")
async def test_failed_forward_before_witness_keeps_exact_end_hold(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import ssh_manager
    from agent_bridge.core_v2 import driver_transport
    from test_core_v2_driver_transport import _FakeRemoteTransport

    original = _FakeTransport()
    venue = driver_transport.DriverRemoteVenueTransport(
        _FakeRemoteTransport(boundary="container"), venue_id="fixture", child_argv=["copilot"],
    )
    facade, db = reopen_facade(cast(Any, venue))
    sid, key = "unpublished-stop-forward", "key"
    scope = f"session:{sid}"
    cancel = AsyncMock(side_effect=[OSError("startup cleanup"), OSError("first settlement"), None])
    terminate = AsyncMock(side_effect=AssertionError("no stop may be sent"))

    class FailedForward:
        cleanup_pending = True

        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def establish(self, *, before_exec: Any) -> None:
            # Startup cannot finish cleanup and never reaches the custody callback.
            await cancel(None)

        async def cancel(self, endpoint: Any) -> None:
            await cancel(endpoint)

    async def launch(*, before_dispatch: Callable[[], Awaitable[None]], **kwargs: Any) -> HostRegistration:
        await before_dispatch()
        reg = await original.launch(**kwargs)
        venue._secrets[(reg.session_id, reg.launch_id)] = kwargs["secret_hex"]
        return reg

    monkeypatch.setattr(ssh_manager, "PrivateUnixForward", FailedForward)
    monkeypatch.setattr(driver_transport, "_terminate_via_protocol", terminate)
    monkeypatch.setattr(venue, "launch", launch)
    monkeypatch.setattr(venue, "list_registrations", original.list_registrations)
    monkeypatch.setattr(venue, "list_registrations_for_end", original.list_registrations_for_end)
    monkeypatch.setattr(venue, "open_tunnel", original.open_tunnel)
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        with pytest.raises(TransportUnavailableError, match="hosted-stop-forward-cleanup-pending"):
            await facade.end_session(sid, force=True, dedup_key=key)
        receipt = facade.engine._store.get(scope=scope, dedup_key=key)
        assert receipt is not None and receipt.status.value == "pending" and receipt.result is not None
        assert "preparing" in receipt.result and not ({"attempted", "forward"} & receipt.result.keys())
        assert db.exact_end_worktree_held(sid)
        assert cancel.await_count == 2
        with pytest.raises(TransportUnavailableError, match="unsent-cleanup-complete"):
            await facade.end_session(sid, force=True, dedup_key=key)
        assert cancel.await_count == 3 and not db.exact_end_worktree_held(sid)
        assert sid in original.registrations
        terminate.assert_not_awaited()
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("handoff_first", [False, True])
async def test_legacy_placement_serializes_exact_hold_and_pending_successor(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, handoff_first: bool,
) -> None:
    facade, db = reopen_facade(_FakeTransport())
    sid, successor = "predecessor", "successor"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))

        def reserve_successor() -> None:
            db.create_session(
                successor, successor, None, str(tmp_path), "local", "starting", time.time(),
                placement_explicit_dir=str(tmp_path), exclude_session_ids=(sid,),
            )

        if handoff_first:
            reserve_successor()
            with pytest.raises(SessionBusyError, match="handoff_in_progress"):
                await facade._hold_end_assignment(sid, (f"session:{sid}", "key"))
            assert db.get_session(successor) is not None
            assert not db.exact_end_worktree_held(sid)
            assert facade._require_record(sid).exact_end_phase is None
        else:
            assert await facade._hold_end_assignment(sid, (f"session:{sid}", "key"))
            with pytest.raises(PlacementAdmissionError, match="Finish the exact end"):
                reserve_successor()
            assert db.get_session(successor) is None and db.exact_end_worktree_held(sid)
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_strict_idle_refusal_uses_offline_error_and_never_opens_a_forward(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    from test_core_v2_round5 import _ControllableTransport

    transport = _ControllableTransport()
    facade, db = reopen_facade(cast(Any, transport))
    sid = "strict-idle-offline"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        await actor._close_local_connection()
        actor._state = SessionState.DISCONNECTED
        facade._sync_record(actor.snapshot())
        opened = transport.open_calls
        transport.unreachable = True
        with pytest.raises(TransportUnavailableError, match="ssh-offline"):
            await facade.end_session_if_idle(sid, dedup_key="key")
        transport.unreachable = False
        with pytest.raises(SessionBusyError, match="hosted_activity_unavailable"):
            await facade.end_session_if_idle(sid, dedup_key="key")
        assert transport.open_calls == opened and transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_malformed_pending_stop_receipt_does_not_clear_either_hold(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid, key = "malformed-stop-receipt", "key"
    scope = f"session:{sid}"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        store = before.engine._store
        store.acquire(
            scope=scope, dedup_key=key, kind="end-stop",
            payload={"launch_id": before._require_record(sid).launch_id},
        )
        assert before._retain_end_worktree(sid, receipt=(scope, key))
        store._conn.execute(
            "UPDATE v2_operations SET result_json='[]' WHERE scope=? AND dedup_key=?", (scope, key),
        )
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        assert await after.reattach_session_hosts() == 0
        assert after._require_record(sid).exact_end_phase == "stopping"
        assert db.exact_end_worktree_held(sid)
        assert after.engine.get_actor(sid) is None and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_reboot", [False, True])
async def test_restart_keeps_an_unsent_remote_hold_until_its_forward_is_absent(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after_reboot: bool,
) -> None:
    from agent_bridge.core_v2 import stop_forward_custody
    from agent_bridge.core_v2.operations import end_binding_scope

    transport = _FakeTransport("ssh:fixture")
    before, db = reopen_facade(transport)
    sid, key, owner = "remote-preparation", "key", "prior"
    scope, alternate = f"session:{sid}", f"unkeyed-end:{sid}"
    witness: dict[str, object] = {"scope": "fixture-forward"}
    boot = "01234567-abcd-efab-1234-0123456789ab"
    reboot = "11234567-abcd-efab-1234-0123456789ab"
    preparer: dict[str, object] = {"pid": 64, "ticks": 5, "boot": boot, "pidns": "pid:[1]"}
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        store = before.engine._store
        record = before._require_record(sid)
        store.bind_end_target(
            scope=end_binding_scope(scope), dedup_key=key,
            target={"launch_id": record.launch_id, "lineage": record.launch_id, "created_at": record.created_at},
        )
        store.acquire(
            scope=scope, dedup_key=key, kind="end-stop",
            payload={"launch_id": before._require_record(sid).launch_id},
        )
        assert store.reserve_end_preparation(
            scope=scope, alternate=alternate, dedup_key=key, owner=owner, birth=preparer,
        )
        assert store.retain_end_forward(scope=scope, dedup_key=key, owner=owner, forward=None)
        assert before._retain_end_worktree(sid, receipt=(scope, key))
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    gone = False
    try:
        monkeypatch.setattr(
            stop_forward_custody, "_read_local_boot_id", lambda: reboot if after_reboot and gone else boot,
        )
        assert await after.reattach_session_hosts() == 0
        assert db.exact_end_worktree_held(sid)
        store = after.engine._store
        if not after_reboot:
            assert store.retain_end_forward(scope=scope, dedup_key=key, owner=owner, forward=witness)
        monkeypatch.setattr(stop_forward_custody, "stop_preparer_absent", lambda item: item == preparer)
        monkeypatch.setattr(stop_forward_custody, "stop_forward_absent", lambda item: item == witness and gone)
        assert await after.reattach_session_hosts() == 0
        assert db.exact_end_worktree_held(sid)
        gone = True
        with pytest.raises(TransportUnavailableError, match="unsent-cleanup-complete"):
            await after.end_session(sid, force=True, dedup_key=key)
        assert transport.stop_calls == 0 and not db.exact_end_worktree_held(sid)
        assert await after.reattach_session_hosts() == 1
        assert not db.exact_end_worktree_held(sid)
        receipt = store.get(scope=scope, dedup_key=key)
        assert receipt is not None and receipt.status.value == "pending" and receipt.result is None
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_exact_stop_refuses_untrackable_preparer_before_retaining_assignment(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import stop_forward_custody

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid, key = "untrackable-preparer", "key"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        monkeypatch.setattr(stop_forward_custody, "capture_stop_preparer", lambda: None)
        with pytest.raises(TransportUnavailableError, match="preparer-identity-unavailable"):
            await facade.end_session(sid, force=True, dedup_key=key)
        receipt = facade.engine._store.get(scope=f"session:{sid}", dedup_key=key)
        assert receipt is not None and receipt.status.value == "pending" and receipt.result is None
        assert facade._require_record(sid).exact_end_phase is None and transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_same_boot_successor_reuses_forward_absence_proven_by_prior_recovery(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    from agent_bridge.core_v2.stop_forward_custody import capture_stop_preparer

    transport = _FakeTransport("ssh:fixture")
    before, db = reopen_facade(transport)
    sid, key, owner = "forward-proof-survives", "key", "prior-boot"
    scope, alternate = f"session:{sid}", f"unkeyed-end:{sid}"
    birth = capture_stop_preparer()
    assert birth is not None
    before_boot = {**birth, "boot": "4aea35ef-e38b-4416-be87-c3a28020fd10"}
    assert birth["boot"] != before_boot["boot"]
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        store = before.engine._store
        store.acquire(
            scope=scope, dedup_key=key, kind="end-stop",
            payload={"launch_id": before._require_record(sid).launch_id},
        )
        assert store.reserve_end_preparation(
            scope=scope, alternate=alternate, dedup_key=key, owner=owner, birth=before_boot,
        )
        assert store.retain_end_forward(scope=scope, dedup_key=key, owner=owner, forward=None)
        assert before._retain_end_worktree(sid, receipt=(scope, key))
    finally:
        await before.shutdown_core_v2()
        db.close()

    script = """
import asyncio
import os
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

from agent_bridge.core_v2.end_startup import _prepare
from agent_bridge.core_v2.operations import AsyncOperationCoordinator, OperationStore
from agent_bridge.core_v2.session_view import SessionRegistryStore
from agent_bridge.db import Database

root, sid = Path(sys.argv[1]), sys.argv[2]
db = Database(root / "bridge.db")
db.withdraw_exact_end_worktree_hold = lambda *_args: os._exit(0)
facade = SimpleNamespace(
    _closed=False, _end_turn_scope=lambda _sid: nullcontext(), _legacy_db=lambda: db,
    _engine=SimpleNamespace(_coordinator=AsyncOperationCoordinator(OperationStore(root / "ops.db"))),
    _registry=SessionRegistryStore(root / "registry.db"),
)
asyncio.run(_prepare(facade, sid))
raise AssertionError("startup never reached the transferred hold withdrawal")
"""
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", script, str(tmp_path), sid, stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, error = await asyncio.wait_for(child.communicate(), 5)
        assert child.returncode == 0, error.decode()
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()

    after, db = reopen_facade(transport)
    try:
        transferred = after.engine._store.get(scope=scope, dedup_key=key)
        assert transferred is not None and transferred.result is not None
        payload = transferred.result
        assert payload["preparing"] != owner and payload["preparer"]["boot"] == birth["boot"]
        assert payload["forward_pending"] and payload["forward"] is None
        assert payload["forward_settled"] is True and db.exact_end_worktree_held(sid)
        assert await after.reattach_session_hosts() == 1
        assert not db.exact_end_worktree_held(sid) and transport.stop_calls == 0
        receipt = after.engine._store.get(scope=scope, dedup_key=key)
        assert receipt is not None and receipt.result is None
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fails_at", ["withdraw", "clear"])
async def test_transferred_startup_preparation_retries_cleanup_in_the_same_process(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails_at: str,
) -> None:
    from agent_bridge.core_v2 import stop_forward_custody
    from agent_bridge.core_v2.operations import end_binding_scope

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid, key = "transferred-preparation", "key"
    scope, alternate = f"session:{sid}", f"unkeyed-end:{sid}"
    prior_birth: dict[str, object] = {"fixture": "prior-preparer"}
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        record = before._require_record(sid)
        store = before.engine._store
        store.bind_end_target(
            scope=end_binding_scope(scope), dedup_key=key,
            target={"launch_id": record.launch_id, "lineage": record.launch_id, "created_at": record.created_at},
        )
        store.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={"launch_id": record.launch_id})
        assert store.reserve_end_preparation(
            scope=scope, alternate=alternate, dedup_key=key, owner="old", birth=prior_birth,
        )
        if fails_at == "withdraw":
            assert before._retain_end_worktree(sid, receipt=(scope, key))
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        store = after.engine._store
        monkeypatch.setattr(stop_forward_custody, "stop_preparer_absent", lambda item: item == prior_birth)
        if fails_at == "withdraw":
            withdraw = db.withdraw_exact_end_worktree_hold
            monkeypatch.setattr(db, "withdraw_exact_end_worktree_hold", Mock(
                side_effect=[OSError("fixture: withdrawal unavailable"), None],
            ))
        else:
            clear = store.clear_end_preparation
            monkeypatch.setattr(store, "clear_end_preparation", Mock(return_value=False))
        assert await after.reattach_session_hosts() == 0
        pending = store.get(scope=scope, dedup_key=key)
        assert pending is not None and pending.result is not None
        assert pending.result.get("recovery") is True
        assert transport.stop_calls == 0
        if fails_at == "withdraw":
            assert db.exact_end_worktree_held(sid)
            monkeypatch.setattr(db, "withdraw_exact_end_worktree_hold", withdraw)
        else:
            assert after._require_record(sid).exact_end_phase is None
            monkeypatch.setattr(store, "clear_end_preparation", clear)
        with pytest.raises(TransportUnavailableError, match="unsent-cleanup-complete"):
            await after.end_session(sid, force=True, dedup_key=key)
        cleaned = store.get(scope=scope, dedup_key=key)
        assert cleaned is not None and cleaned.result is None
        assert not db.exact_end_worktree_held(sid) and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_same_key_retry_cannot_reclaim_an_orphan_after_writer_demotion(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    from agent_bridge.core_v2 import stop_forward_custody
    from agent_bridge.core_v2.end_startup import retry_transferred_end

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid, key = "demoted-keyed-retry", "old-end"
    scope = f"session:{sid}"
    prior_birth: dict[str, object] = {"fixture": "exited-preparer"}
    refused = False

    @contextmanager
    def writer_guard() -> Any:
        nonlocal refused
        refused = True
        raise TransportUnavailableError("writer-demoted")
        yield

    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        store = facade.engine._store
        store.acquire(scope=scope, dedup_key=key, kind="end-stop")
        assert store.reserve_end_preparation(
            scope=scope, alternate=f"unkeyed-end:{sid}", dedup_key=key, owner="old", birth=prior_birth,
        )
        assert facade._retain_end_worktree(sid, receipt=(scope, key))
        before = store.get(scope=scope, dedup_key=key)
        facade._exact_end_recovery_guard = writer_guard
        monkeypatch.setattr(stop_forward_custody, "stop_preparer_absent", lambda item: item == prior_birth)
        assert await retry_transferred_end(facade, sid, (scope, key)) == "session-end-preparation-custody-pending"
        assert refused and store.get(scope=scope, dedup_key=key) == before
        assert db.exact_end_worktree_held(sid) and transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_idle_end_refuses_when_legacy_managed_queue_read_is_unavailable(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    try:
        sid = (await facade.start_session(session_id="unreadable-idle-queue", cwd=str(tmp_path))).session_id
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        execute_read = db.execute_read

        def fail_queue(query: str, *args: Any, **kwargs: Any) -> Any:
            if "SELECT created_at FROM pending_prompts" in query:
                raise sqlite3.OperationalError("fixture: managed queue unavailable")
            return execute_read(query, *args, **kwargs)

        async with _running_incumbent() as incumbent:
            cast(Any, actor.driver).acp_client = incumbent
            with monkeypatch.context() as failing:
                failing.setattr(db, "execute_read", fail_queue)
                with pytest.raises(TransportUnavailableError, match="session-end-managed-queue-unconfirmed"):
                    await facade.end_session_if_idle(sid, dedup_key="same-end")
            assert transport.stop_calls == 0 and not db.exact_end_worktree_held(sid)
            assert (await facade.end_session_if_idle(sid, dedup_key="same-end")).status.value == "ended"
            assert transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("gap", ["before-fence", "after-withdrawal"])
async def test_restart_reclaims_fenceless_preparation_only_after_its_process_exits(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gap: str,
) -> None:
    from agent_bridge.core_v2.adopted_reconcile import inspect_adopted_hosts_due

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid, key = "fenceless-preparation", "key"
    scope, alternate = f"session:{sid}", f"unkeyed-end:{sid}"
    child: asyncio.subprocess.Process | None = None
    script = """
import os
import sys
from agent_bridge.core_v2.operations import OperationStore
from agent_bridge.core_v2.stop_forward_custody import capture_stop_preparer

db_path, scope, alternate, key, launch = sys.argv[1:]
birth = capture_stop_preparer()
assert birth is not None
with OperationStore(db_path) as store:
    store.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={"launch_id": launch})
    assert store.reserve_end_preparation(
        scope=scope, alternate=alternate, dedup_key=key, owner="old", birth=birth,
    )
print("owned", flush=True)
sys.stdin.read()
os._exit(0)
"""
    try:
        try:
            await before.start_session(session_id=sid, cwd=str(tmp_path))
            launch = before._require_record(sid).launch_id
            assert launch is not None
            child = await asyncio.create_subprocess_exec(
                sys.executable, "-c", script, str(tmp_path / "ops.db"), scope, alternate, key, launch,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            )
            assert child.stdout is not None and child.stdin is not None
            assert await asyncio.wait_for(child.stdout.readline(), 3) == b"owned\n"
            if gap == "after-withdrawal":
                revision = await before._hold_end_assignment(sid, (scope, key))
                await before._withdraw_end_assignment(sid, revision)
        finally:
            await before.shutdown_core_v2()
            db.close()
        after, db = reopen_facade(transport)
        try:
            after.mark_startup_reattach_pending()
            assert after._require_record(sid).exact_end_phase is None
            assert await after.reattach_session_hosts() == 0
            opened = AsyncMock(wraps=transport.open_tunnel)
            monkeypatch.setattr(transport, "open_tunnel", opened)
            assert await inspect_adopted_hosts_due(after, budget_seconds=.3) == []
            opened.assert_not_awaited()
            receipt = after.engine._store.get(scope=scope, dedup_key=key)
            assert receipt is not None and receipt.result is not None
            assert receipt.result["preparing"] == "old"
            child.stdin.close()
            assert await asyncio.wait_for(child.wait(), 3) == 0
            from agent_bridge import adopted_turn

            monkeypatch.setattr(adopted_turn, "backed_off", lambda _: False)
            await inspect_adopted_hosts_due(after, budget_seconds=1.0)
            opened.assert_awaited_once()
            cleared = after.engine._store.get(scope=scope, dedup_key=key)
            assert cleared is not None and cleared.result is None
            assert transport.launch_calls == 1 and transport.stop_calls == 0
        finally:
            await after.shutdown_core_v2()
            db.close()
    finally:
        if child is not None and child.returncode is None and child.stdin is not None:
            child.stdin.close()
            await asyncio.wait_for(child.wait(), 3)


@pytest.mark.asyncio
async def test_retirement_hold_does_not_consume_either_queued_input(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class LostReply(_FakeTransport):
        async def stop_exact_host(self, reg: HostRegistration, *, before_dispatch: Any) -> bool:
            await before_dispatch()
            return False

    transport = LostReply()
    facade, db = reopen_facade(transport)
    sid = "held-durable-input"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        facade._registry.enqueue_pending_prompt(sid, "v2 queued", caller_id=None)
        db.enqueue_prompt(sid, "managed queued", time.time())
        ensure = facade._ensure_actor_for_record
        async with facade._turn_lock_for(sid):
            ending = asyncio.create_task(facade.end_session(sid, force=True, dedup_key="original"))
            await asyncio.sleep(0)
            facade._schedule_pending_drain(sid)
            assert facade._drain_tasks

            async def no_drain_recovery(record: Any) -> Any:
                assert asyncio.current_task() is ending
                return await ensure(record)

            monkeypatch.setattr(facade, "_ensure_actor_for_record", no_drain_recovery)

        with pytest.raises(TransportUnavailableError, match="stop was not confirmed"):
            await ending
        assert db.exact_end_worktree_held(sid)
        await asyncio.gather(*facade._drain_tasks)
        await facade.kick_managed_messages(sid)
        assert facade._registry.count_pending_prompts(sid) == 1
        assert db.count_pending_prompts(sid) == 1
        assert facade._require_record(sid).turn_count == 0
        assert not facade._has_active_turn_task(sid)
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_failed_background_reattach_retries_only_through_readmission(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge import adopted_turn
    from agent_bridge.core_v2.adopted_reconcile import inspect_adopted_hosts_due

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid = "retry-under-admission"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        listing = transport.list_registrations
        unavailable = AsyncMock(side_effect=TransportUnavailableError("fixture Host temporarily unreachable"))
        monkeypatch.setattr(transport, "list_registrations", unavailable)
        assert await after.reattach_session_hosts() == 0
        actor = after.engine.get_actor(sid)
        assert actor is not None and actor._reconnect_task is None and sid in after._reattach_pending
        await inspect_adopted_hosts_due(after, budget_seconds=1)
        assert unavailable.await_count == 2 and actor._reconnect_task is None
        monkeypatch.setattr(adopted_turn, "backed_off", lambda _: False)
        monkeypatch.setattr(transport, "list_registrations", listing)
        await inspect_adopted_hosts_due(after, budget_seconds=1)
        assert actor.driver is not None and actor._reconnect_task is None and transport.launch_calls == 1
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_at", ["census", "lease"])
@pytest.mark.parametrize("startup", [False, True])
async def test_background_reattach_waiting_for_admission_cannot_reopen_after_detach(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait_at: str, startup: bool,
) -> None:
    from agent_bridge.core_v2 import end_startup
    from agent_bridge.core_v2.adopted_reconcile import inspect_adopted_hosts_due

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "detach-during-heartbeat-admission"
    entered, resume = asyncio.Event(), asyncio.Event()
    lease_hook = "reattach_admission" if startup else "retirement_safe_reattach"
    original_lease = getattr(end_startup, lease_hook)

    async def census(*_args: Any, **_kwargs: Any) -> set[str]:
        if wait_at == "census":
            entered.set()
            await resume.wait()
        return set()

    @asynccontextmanager
    async def lease(*args: Any, **kwargs: Any) -> AsyncIterator[bool]:
        async with original_lease(*args, **kwargs) as allowed:
            assert allowed
            entered.set()
            await resume.wait()
            yield allowed

    task: asyncio.Task[Any] | None = None
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        facade._reattach_pending.add(sid)
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        retry = AsyncMock(wraps=actor.try_reattach)
        monkeypatch.setattr(actor, "try_reattach", retry)
        monkeypatch.setattr(end_startup, "startup_end_candidates", census)
        if wait_at == "lease":
            monkeypatch.setattr(end_startup, lease_hook, lease)
        probe = facade.reattach_session_hosts(remote_recovery_timeout=2) if startup else (
            inspect_adopted_hosts_due(facade, budget_seconds=2)
        )
        task = asyncio.create_task(probe)
        await asyncio.wait_for(entered.wait(), 1)
        await facade.stop_session(sid, force=True, reap_host=False, allow_background_recovery=False)
        assert actor.driver is None and sid not in facade._reattach_pending
        assert facade._require_record(sid).launch_id == transport.registrations[sid].launch_id
        retry.reset_mock()
        resume.set()
        assert await task == (0 if startup else [])
        retry.assert_not_awaited()
        fresh = facade._require_record(sid)
        assert not fresh.background_recovery_enabled and sid not in facade._reattach_pending
        assert actor.driver is None and transport.stop_calls == 0
    finally:
        resume.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("during_adoption", [False, True])
@pytest.mark.parametrize("managed", [False, True])
async def test_gated_reattach_stream_loss_returns_to_shared_admission(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during_adoption: bool, managed: bool,
) -> None:
    from agent_bridge.core_v2 import wiring

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid = "passive-reattach-stream-lost"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
    finally:
        await before.shutdown_core_v2()
        db.close()
    db = Database(tmp_path / "bridge.db")
    drops: list[Callable[[], None]] = []
    after: CoreV2SessionFacade

    async def disconnected() -> None:
        while True:
            actor = after.engine.get_actor(sid)
            if actor is not None and actor.driver is None and not actor._passive_cleanup_active:
                return
            await asyncio.sleep(0)

    class DroppedDriver(_FakeDriver):
        def __init__(
            self, connected: Any, _config: object, *, on_transport_lost: Callable[[], None], **_kwargs: Any,
        ) -> None:
            super().__init__(connected, after._registry)
            self.drop = on_transport_lost
            drops.append(self.drop)

        async def connect(self, *, adopt: bool = False) -> str:
            assert adopt
            if during_adoption:
                self.drop()
                await asyncio.wait_for(disconnected(), 1)
                raise OSError("fixture: adopted ACP stream closed")
            return await super().connect(adopt=adopt)

    monkeypatch.setattr(wiring, "AcpSessionDriver", DroppedDriver)
    after = wiring.create_core_v2_facade(
        legacy_manager=SessionManager(db, defer_rehydrate=True),
        db_path=tmp_path / "registry.db", enabled=True, transport_factory=lambda *_: transport,
    )
    monkeypatch.setattr(after.engine._reconciler, "_attach_fn", _fake_attach)
    try:
        assert await after.reattach_session_hosts() == int(not during_adoption)
        assert len(drops) == 1
        if not during_adoption:
            drops[0]()
            await asyncio.wait_for(disconnected(), 1)
        actor = after.engine.get_actor(sid)
        assert actor is not None and actor._reconnect_task is None and sid in after._reattach_pending
        scope, alternate = f"session:{sid}", f"unkeyed-end:{sid}"
        store = after.engine._store
        store.acquire(scope=scope, dedup_key="end", kind="end-stop", payload={})
        assert store.reserve_end_preparation(scope=scope, alternate=alternate, dedup_key="end", owner="competing")
        assert not after._end_assignment_held(sid)
        # A drain may have started before the loss callback marks adoption pending.
        after._reattach_pending.discard(sid)
        if managed:
            db.enqueue_prompt(sid, "retain managed work", time.time())
            await after.kick_managed_messages(sid)
            assert db.count_pending_prompts(sid) == 1
        else:
            after._registry.enqueue_pending_prompt(sid, "retain direct work", caller_id=None)
            after._schedule_pending_drain(sid)
            drains = tuple(after._drain_tasks)
            assert drains
            await asyncio.wait_for(asyncio.gather(*drains), 1)
            assert after._registry.count_pending_prompts(sid) == 1
        with pytest.raises(TransportUnavailableError, match="awaiting-passive-reattach"):
            await actor.ensure(background_drain=True)
        assert actor.driver is None and len(drops) == 1
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_ensure", [False, True])
async def test_awaited_launch_origin_cannot_dispatch_after_detach_or_cancellation(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]], cancel_ensure: bool,
) -> None:
    entered, release = asyncio.Event(), asyncio.Event()
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "sess-origin-wait"
    record = facade._registry.upsert(
        session_id=sid, venue_id=transport.venue_id, cwd=str(db.db_path.parent), secret_hex="00",
    )
    actor = await facade._ensure_actor_for_record(record)
    persist = actor._record_launch_origin
    assert persist is not None

    async def record_origin(launch_id: str) -> bool:
        retained = await persist(launch_id)
        entered.set()
        await release.wait()
        return retained

    actor._record_launch_origin = record_origin
    ensure = asyncio.create_task(actor.ensure())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if cancel_ensure:
            ensure.cancel()
            await asyncio.sleep(0)
            assert actor._ensure_lock.locked()
        else:
            await actor.detach()
        release.set()
        with pytest.raises(asyncio.CancelledError if cancel_ensure else SessionStoppedError):
            await ensure
        assert transport.launch_calls == 0
        assert facade._registry._conn.execute(
            "SELECT launch_id FROM v2_owned_launch_origins WHERE session_id=?", (sid,),
        ).fetchone() is None
    finally:
        release.set()
        await asyncio.gather(ensure, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("route_changed", [False, True])
async def test_paused_launch_cannot_record_an_origin_after_retirement_fence(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, route_changed: bool,
) -> None:
    import os

    from zdd import routing

    entered, release = asyncio.Event(), asyncio.Event()
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "paused-before-origin"
    route = tmp_path / "route"
    route.mkdir()
    routing.publish_active(route, bind="127.0.0.1", port=41001, pid=os.getpid())
    store = facade.engine._store
    store.end_writer_route, store.end_writer_port = route, 41001
    record = facade._registry.upsert(
        session_id=sid, venue_id=transport.venue_id, cwd=str(tmp_path), secret_hex="00",
    )
    actor = await facade._ensure_actor_for_record(record)
    retain = actor._record_launch_origin
    assert retain is not None

    async def paused(launch_id: str) -> bool:
        entered.set()
        await release.wait()
        return await retain(launch_id)

    actor._record_launch_origin = paused
    launch = asyncio.create_task(actor.ensure())
    try:
        await asyncio.wait_for(entered.wait(), 1)
        if route_changed:
            routing.publish_active(route, bind="127.0.0.1", port=41002, pid=os.getpid())
        successor_registry = SessionRegistryStore(tmp_path / "registry.db")
        try:
            persist_fence(successor_registry, sid, "deleting")
        finally:
            successor_registry.close()
        release.set()
        with pytest.raises(TransportUnavailableError, match="launch-origin-unconfirmed"):
            await launch
        assert transport.launch_calls == 0
        assert facade._require_record(sid).exact_end_phase == "deleting"
        assert facade._registry._conn.execute(
            "SELECT launch_id FROM v2_owned_launch_origins WHERE session_id=?", (sid,),
        ).fetchone() is None
    finally:
        release.set()
        await asyncio.gather(launch, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
@pytest.mark.parametrize("mode", ["timeout-end", "timeout-resume", "prefork", "ambiguous-reply"])
async def test_known_unsent_launch_leaves_no_origin_after_reopen(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local: bool, mode: str,
) -> None:
    from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport
    from agent_bridge.core_v2.local_driver_transport import LocalDriverVenueTransport
    from agent_bridge.session_host import far_side_v2
    from test_core_v2_driver_transport import _FakeRemoteTransport, _prepare_json, _ready_line

    original = _FakeTransport()
    venue = (
        LocalDriverVenueTransport(venue_id="fixture", child_argv=["copilot"])
        if local else DriverRemoteVenueTransport(
            _FakeRemoteTransport(), venue_id="fixture", child_argv=["copilot"],
        )
    )
    sid = "prepare-launch-timeout"
    prepares = 0
    dispatches: list[str] = []
    current: CoreV2SessionFacade

    def origin() -> str | None:
        row = current._registry._conn.execute(
            "SELECT launch_id FROM v2_owned_launch_origins WHERE session_id=?", (sid,),
        ).fetchone()
        return str(row[0]) if row is not None else None

    async def execute(
        command: str | list[str], *, before_dispatch: Callable[[], Awaitable[None]] | None = None,
        **_kwargs: Any,
    ) -> tuple[int, str, str]:
        nonlocal prepares
        if "--prepare-launch" in command:
            prepares += 1
            if prepares == 1 and mode.startswith("timeout"):
                raise TransportUnavailableError("fixture: prepare-launch timeout")
            return 0, _prepare_json(), ""
        if before_dispatch is not None:
            await before_dispatch()
        launch_id = origin()
        assert "--launch-v2" in command and launch_id is not None
        assert f"--launch-id={launch_id}" in command
        if prepares == 1:
            error = json.dumps({
                "contract": far_side_v2.LAUNCH_ERROR, "version": far_side_v2.VERSION, "error": "instance-mismatch",
            })
            if mode == "ambiguous-reply":
                error = f"{far_side_v2.READY_PREFIX}malformed\n{error}"
            return 2, error + "\n", ""
        dispatches.append(launch_id)
        reg = await original.launch(session_id=sid, launch_id=launch_id, secret_hex="")
        return 0, _ready_line(launch_id=launch_id, port=reg.remote_port), ""

    monkeypatch.setattr(venue, "_run_bundle" if local else "_run_remote", execute)
    if not local:
        monkeypatch.setattr(venue, "_ensure_bundle", AsyncMock(return_value="/fixture/bundle.pyz"))
    monkeypatch.setattr(venue, "list_registrations", original.list_registrations)
    monkeypatch.setattr(venue, "list_registrations_for_end", original.list_registrations_for_end)
    monkeypatch.setattr(venue, "open_tunnel", original.open_tunnel)
    current, db = reopen_facade(cast(Any, venue))
    try:
        record = current._registry.upsert(
            session_id=sid, venue_id=venue.venue_id, cwd=str(tmp_path), secret_hex="00" * 32,
            state=SessionState.STOPPED,
        )
        actor = await current._ensure_actor_for_record(record)
        match = "prepare-launch timeout" if mode.startswith("timeout") else "instance-mismatch"
        with pytest.raises(RuntimeError, match=match):
            await actor.ensure()
        assert not dispatches
    finally:
        await current.shutdown_core_v2()
        db.close()
    current, db = reopen_facade(cast(Any, venue))
    try:
        if mode == "ambiguous-reply":
            assert origin() is not None
            with pytest.raises(TransportUnavailableError, match="session-end-launch-origin-unconfirmed"):
                await current.end_session(sid, force=True, dedup_key="after-launch")
            return
        assert origin() is None
        if mode != "timeout-end":
            await current.resume_session(sid)
            assert current._require_record(sid).launch_id == dispatches[0]
            assert prepares == 2 and len(dispatches) == 1
        else:
            actor = await current._ensure_actor_for_record(current._require_record(sid))
            await actor.try_reattach(passive=False, background_retry=False)
            assert actor.last_reattach_absent
            ended = await current.end_session(sid, force=True, dedup_key="after-timeout")
            assert ended.status.value == "ended" and not dispatches and prepares == 1
    finally:
        await current.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", [
    "local-detach", "ssh-detach", "ssh-retire", "local-exited", "ssh-exited", "local-exits-during-admit",
    "ssh-exits-during-admit", "local-write-ambiguous", "ssh-write-ambiguous", "ssh-cancel-after-admit",
    "ssh-detach-after-admit",
])
async def test_lost_admission_before_launcher_input_never_starts_host(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    from ssh_manager import manager as ssh_manager_module
    from ssh_manager.generated_profile import GeneratedHostProfile

    from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport
    from agent_bridge.core_v2.local_driver_transport import LocalDriverVenueTransport
    from agent_bridge.session_host.ssh_transport import MeshSshTransport
    from test_core_v2_driver_transport import _prepare_json, _ready_line

    original = _FakeTransport()
    sid = "detach-before-launch-input"
    spawning, release = asyncio.Event(), asyncio.Event()
    venue: LocalDriverVenueTransport | DriverRemoteVenueTransport
    mesh: MeshSshTransport | None = None
    if mode.startswith("local"):
        venue = LocalDriverVenueTransport(venue_id="fixture", child_argv=["copilot"])
    else:
        profile = GeneratedHostProfile(
            "fixture", "a" * 64, b"Host fixture\n HostName test.invalid\n User fixture\n StrictHostKeyChecking yes\n",
        )
        mesh = MeshSshTransport("fixture", generated=profile, generated_identity=("/fixture", "a" * 32))
        mesh._identity = ("/fixture", "a" * 32)
        venue = DriverRemoteVenueTransport(mesh, venue_id="fixture", child_argv=["copilot"])
    monkeypatch.setattr(venue, "_ensure_bundle", AsyncMock(return_value=str(tmp_path / "driver.pyz")))
    monkeypatch.setattr(venue, "list_registrations", original.list_registrations)
    monkeypatch.setattr(venue, "open_tunnel", original.open_tunnel)
    facade, db = reopen_facade(cast(Any, venue))
    running: asyncio.Task[Any] | None = None
    detached: asyncio.Task[Any] | None = None

    async def accept_input(input: bytes | None = None) -> tuple[bytes, bytes]:
        if helper.returncode is not None:
            return b"", b""
        actor = facade.engine.get_actor(sid)
        assert actor is not None and input
        pending = actor._launch_id
        assert pending is not None
        reg = await original.launch(session_id=sid, launch_id=pending, secret_hex="")
        return _ready_line(launch_id=pending, port=reg.remote_port).encode(), b""

    helper = SimpleNamespace(communicate=AsyncMock(side_effect=accept_input), returncode=None, wait=AsyncMock())
    def write_input(_data: bytes) -> None:
        if mode == "ssh-detach-after-admit":
            assert detached is not None and detached.done()
        if mode.endswith("ambiguous"):
            helper.returncode = 1
            raise BrokenPipeError
        if helper.returncode is not None:
            raise BrokenPipeError

    helper.stdin = SimpleNamespace(
        write=Mock(side_effect=write_input), close=Mock(), is_closing=lambda: helper.returncode is not None,
    )

    def kill_helper() -> None:
        helper.returncode = -9

    helper.kill = kill_helper

    async def spawn(*args: str, **_kwargs: Any) -> Any:
        if "--prepare-launch" in " ".join(args):
            return SimpleNamespace(communicate=AsyncMock(return_value=(_prepare_json().encode(), b"")), returncode=0)
        assert "--launch-v2" in " ".join(args)
        spawning.set()
        await release.wait()
        return helper

    if mesh is None:
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    else:
        async def kill_ssh_helper(proc: Any, **_kwargs: Any) -> None:
            assert proc is helper
            kill_helper()

        monkeypatch.setattr(ssh_manager_module, "create_ssh_subprocess", spawn)
        monkeypatch.setattr(ssh_manager_module, "_terminate_process_tree", kill_ssh_helper)
        if mode in {"ssh-cancel-after-admit", "ssh-detach-after-admit"}:
            execute = mesh._manager.exec_command

            async def cancel_after_admit(
                host: str, command: str, *, before_input: Any = None, **kwargs: Any,
            ) -> Any:
                running_exec = asyncio.current_task()
                assert running_exec is not None
                if before_input is None:
                    return await execute(host, command, **kwargs)

                async def admit() -> Any:
                    result = await before_input()
                    if mode == "ssh-cancel-after-admit":
                        gate = asyncio.current_task()
                        assert gate is not None
                        gate.add_done_callback(lambda _: running_exec.cancel())
                    else:
                        def schedule_detach() -> None:
                            nonlocal detached
                            detached = asyncio.create_task(actor.detach())

                        asyncio.get_running_loop().call_soon(schedule_detach)
                    return result

                kwargs["before_input"] = admit
                return await execute(host, command, **kwargs)

            monkeypatch.setattr(mesh._manager, "exec_command", cancel_after_admit)

    try:
        record = facade._registry.upsert(
            session_id=sid, venue_id=venue.venue_id, cwd=str(tmp_path), secret_hex="00" * 32,
        )
        actor = await facade._ensure_actor_for_record(record)
        if mode.endswith("exited"):
            record_attempts = AsyncMock(wraps=actor._record_launch_origin)
            monkeypatch.setattr(actor, "_record_launch_origin", record_attempts)
        if mode.endswith("during-admit"):
            record_origin = actor._record_launch_origin
            assert record_origin is not None

            async def accept_then_exit(launch_id: str) -> bool:
                retained = await record_origin(launch_id)
                assert retained
                helper.returncode = 1
                return retained

            monkeypatch.setattr(actor, "_record_launch_origin", accept_then_exit)
        running = asyncio.create_task(actor.ensure())
        await asyncio.wait_for(spawning.wait(), 2)
        if mode == "ssh-retire":
            assert mesh is not None
            with pytest.raises(TimeoutError):
                await mesh._manager.disconnect(mesh._key, require_exit=True)
        elif mode.endswith("detach"):
            await asyncio.wait_for(facade.stop_session(sid, force=True, cancel_turn=False), 2)
        elif mode.endswith("exited"):
            helper.returncode = 1
        release.set()
        error = {
            "ssh-cancel-after-admit": asyncio.CancelledError, "ssh-detach": SessionStoppedError,
            "local-detach": SessionStoppedError,
        }.get(mode, TransportUnavailableError)
        with pytest.raises(error):
            await running
        if mode == "ssh-detach-after-admit":
            assert detached is not None and detached.done()
            assert (await detached).state is SessionState.STOPPED
        if mode.endswith("exited"):
            record_attempts.assert_not_awaited()
        assert helper.returncode is not None and not original.registrations
        origin = facade._registry._conn.execute(
            "SELECT launch_id FROM v2_owned_launch_origins WHERE session_id=?", (sid,),
        ).fetchone()
        if mode.endswith("ambiguous"):
            helper.stdin.write.assert_called_once()
            helper.communicate.assert_awaited_once()
            assert origin is not None
        else:
            helper.stdin.write.assert_not_called()
            helper.communicate.assert_not_awaited()
            assert origin is None
    finally:
        release.set()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        if detached is not None:
            await asyncio.gather(detached, return_exceptions=True)
        helper.returncode = 0
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["ambiguous", "unsent", "denied", "discard-failed", "detach-before-delete", "detach-after-delete", "bad-secret"],
)
async def test_local_launch_withdraws_only_proven_unsent_origin(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    import errno
    import os

    from agent_bridge.core_v2.local_driver_transport import LocalDriverVenueTransport
    from agent_bridge.core_v2.session_lineage import last_launch
    from agent_bridge.session_host import far_side_v2
    from test_core_v2_driver_transport import _prepare_json, _ready_line

    original = _FakeTransport()
    executable = str(tmp_path / "fixture-python")
    venue = LocalDriverVenueTransport(venue_id="fixture", child_argv=["copilot"], python_executable=executable)
    sid = "local-launch-exec-refusal"
    attempts: list[str] = []
    current: CoreV2SessionFacade
    racing_detach = mode.startswith("detach-")
    release_origin = mode in {"unsent", "denied", "bad-secret"} or racing_detach
    discard_entered, release_discard = asyncio.Event(), asyncio.Event()
    launching: asyncio.Task[Any] | None = None

    def origin() -> str | None:
        row = current._registry._conn.execute(
            "SELECT launch_id FROM v2_owned_launch_origins WHERE session_id=?", (sid,),
        ).fetchone()
        return str(row[0]) if row is not None else None

    def response(text: str) -> Any:
        return SimpleNamespace(communicate=AsyncMock(return_value=(text.encode(), b"")), returncode=0)

    async def spawn(*argv: str, **_kwargs: Any) -> Any:
        if "--prepare-launch" in argv:
            return response(_prepare_json())
        assert "--launch-v2" in argv and origin() is None
        launch_id = next(arg.split("=", 1)[1] for arg in argv if arg.startswith("--launch-id="))
        attempts.append(launch_id)
        first = len(attempts) == 1
        if first and mode in {"unsent", "denied"}:
            if mode == "denied":
                raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), argv[0])
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), argv[0])

        stdin = SimpleNamespace(write=Mock(), close=Mock(), is_closing=lambda: False)

        async def communicate(input: bytes | None = None) -> tuple[bytes, bytes]:
            stdin.write.assert_called_once()
            stdin.close.assert_called_once()
            assert input is None and origin() == launch_id
            proc.returncode = (1 if mode == "ambiguous" else 2) if first else 0
            if first:
                if mode == "ambiguous":
                    return b"fixture: unknown launch outcome", b""
                error = {"contract": far_side_v2.LAUNCH_ERROR, "version": far_side_v2.VERSION, "error": "instance-mismatch"}
                if mode == "bad-secret":
                    error["error"] = mode
                return json.dumps(error).encode() + b"\n", b""
            reg = await original.launch(session_id=sid, launch_id=launch_id, secret_hex="")
            return _ready_line(launch_id=launch_id, port=reg.remote_port).encode(), b""

        proc = SimpleNamespace(stdin=stdin, communicate=communicate, returncode=None)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(venue, "_ensure_bundle", AsyncMock(return_value=tmp_path / "driver.pyz"))
    monkeypatch.setattr(venue, "list_registrations", original.list_registrations)
    monkeypatch.setattr(venue, "list_registrations_for_end", original.list_registrations_for_end)
    monkeypatch.setattr(venue, "open_tunnel", original.open_tunnel)
    current, db = reopen_facade(cast(Any, venue))
    try:
        record = current._registry.upsert(
            session_id=sid, venue_id=venue.venue_id, cwd=str(tmp_path), secret_hex="00" * 32,
        )
        actor = await current._ensure_actor_for_record(record)
        if mode == "discard-failed":
            actor._discard_launch_origin = AsyncMock(side_effect=sqlite3.OperationalError("fixture: delete failed"))
        elif racing_detach:
            discard = actor._discard_launch_origin
            assert discard is not None

            async def hold_discard(launch_id: str) -> bool:
                before = mode == "detach-before-delete"
                cleared = False if before else await discard(launch_id)
                discard_entered.set()
                await release_discard.wait()
                return await discard(launch_id) if before else cleared

            actor._discard_launch_origin = hold_discard
            launching = asyncio.create_task(actor.ensure())
            await asyncio.wait_for(discard_entered.wait(), 2)
            await asyncio.wait_for(current.stop_session(sid, force=True, cancel_turn=False), 2)
            assert current._require_record(sid).launch_id is None
            assert last_launch(current._registry, sid) is None
            release_discard.set()
        match = {
            "ambiguous": "launch unsettled", "discard-failed": "launch-origin-unconfirmed",
            "detach-before-delete": "instance-mismatch", "detach-after-delete": "instance-mismatch",
            "bad-secret": "bad-secret",
        }.get(mode, "local driver spawn failed")
        with pytest.raises(TransportUnavailableError, match=match):
            await (actor.ensure() if launching is None else launching)
        assert len(attempts) == 1
        assert actor.snapshot().launch_id == (None if release_origin else attempts[0])
    finally:
        release_discard.set()
        if launching is not None:
            await asyncio.gather(launching, return_exceptions=True)
        await current.shutdown_core_v2()
        db.close()
    current, db = reopen_facade(cast(Any, venue))
    try:
        if release_origin:
            assert origin() is None
            assert last_launch(current._registry, sid) is None
            await current.resume_session(sid)
            assert len(attempts) == 2 and attempts[0] != attempts[1]
            assert current._require_record(sid).launch_id == attempts[1]
        else:
            assert origin() == attempts[0]
            with pytest.raises(TransportUnavailableError, match="session-end-launch-origin-unconfirmed"):
                await current.end_session(sid, force=True, dedup_key="after-spawn")
            assert len(attempts) == 1
    finally:
        await current.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="generated mesh profiles use POSIX")
@pytest.mark.parametrize("observation", ["empty", "replacement", "unclosed"])
async def test_mesh_end_observes_original_venue_after_ordinary_cleanup(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, observation: str,
) -> None:
    from ssh_manager.generated_profile import GeneratedHostProfile

    from agent_bridge.core_v2 import end_observer
    from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport
    from agent_bridge.session_host.ssh_transport import MeshSshTransport

    sid, worktree = "followup-mesh-end", "held-worktree"
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    profile = GeneratedHostProfile(
        "fixture", "a" * 64, b"Host fixture\n HostName test.invalid\n User fixture\n StrictHostKeyChecking yes\n",
    )
    identity = ("/fixture", "a" * 32)
    mesh = MeshSshTransport("fixture", generated=profile, generated_identity=identity)
    remote_dir = "/fixture/host-cache"
    venue = DriverRemoteVenueTransport(mesh, venue_id="fixture", child_argv=["copilot"], remote_dir=remote_dir)
    bundle = end_observer.ObserverBundle("fixture.pyz", 10, "b" * 64)
    venue.end_observer = bundle
    drained = closed = False
    block_close = observation == "unclosed"
    drain_profile, close = mesh.close_generated_profile_for_end, MeshSshTransport.aclose
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        replacement_host = replace(transport.registrations[sid], launch_id="replacement")
        await facade.stop_session(sid, force=True, reap_host=True)
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        facade._transports[sid] = venue
        assert db.reserve_worktree_ownership(worktree, sid, now=time.time())
        assert facade._retain_end_worktree(sid, receipt=None)

        async def drain() -> None:
            nonlocal drained
            await drain_profile()
            drained = True

        async def verify(
            observer: DriverRemoteVenueTransport, directory: str, name: str, size: int, digest: str,
        ) -> str:
            assert drained and observer._transport is not mesh
            assert observer._transport._selected_generated == profile
            assert observer._transport._generated_identity == identity
            assert (directory, name, size, digest) == (remote_dir, bundle.name, bundle.size, bundle.digest)
            return "MATCH"

        async def listed(
            observer: DriverRemoteVenueTransport, path: str, session_id: str, *, require_complete: bool,
        ) -> list[HostRegistration]:
            assert drained and not closed and observer._transport is not mesh
            assert path == f"{remote_dir}/{bundle.name}" and session_id == sid and require_complete
            assert db.get_worktree_ownership(worktree) is not None
            return [replacement_host] if observation == "replacement" else []

        async def finish(reader: MeshSshTransport, timeout: float, **kwargs: Any) -> bool:
            nonlocal closed
            if reader is not mesh and block_close:
                return False
            result = await close(reader, timeout=timeout, **kwargs)
            if reader is not mesh and result:
                assert db.get_worktree_ownership(worktree) is not None
                closed = True
            return result

        monkeypatch.setattr(mesh, "close_generated_profile_for_end", drain)
        monkeypatch.setattr(DriverRemoteVenueTransport, "_verify_remote_bundle", verify)
        monkeypatch.setattr(end_observer, "list_verified_bundle", listed)
        monkeypatch.setattr(MeshSshTransport, "aclose", finish)
        if observation == "empty":
            await facade._retire_ended_session(sid, actor.snapshot())
            assert closed and facade._registry.is_ended(sid)
            assert db.get_worktree_ownership(worktree) is None
        else:
            with pytest.raises(TransportUnavailableError, match="target-unconfirmed|observer-cleanup-pending"):
                await facade._retire_ended_session(sid, actor.snapshot())
            assert not facade._registry.is_ended(sid) and db.exact_end_worktree_held(sid)
            assert db.get_worktree_ownership(worktree) is not None
            assert closed is (observation == "replacement")
        assert drained and transport.stop_calls == 1
    finally:
        block_close = False
        await venue.aclose()
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("listing", ["empty", "unavailable", "changed"])
async def test_exact_end_after_refused_first_launch_requires_current_absence(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, listing: str,
) -> None:
    from agent_bridge.core_v2.session_lineage import last_launch, unresolved_launch_origin
    from agent_bridge.core_v2.transports import LaunchNotStarted

    sid = "unstarted-first-launch"

    class RefusedLaunch(_FakeTransport):
        async def launch(self, **kwargs: Any) -> HostRegistration:
            raise LaunchNotStarted("fixture: launch refused before creating Host")

        async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
            assert session_id == sid
            if listing == "unavailable":
                raise TransportUnavailableError("fixture: incomplete listing")
            if listing == "changed":
                facade._registry.update_runtime(sid, state=SessionState.DISCONNECTED, launch_id="new", last_acked=0)
            return []

    transport = RefusedLaunch()
    facade, db = reopen_facade(transport)
    try:
        with pytest.raises(LaunchNotStarted):
            await facade.start_session(session_id=sid, cwd=str(tmp_path))
        record = facade._require_record(sid)
        assert record.state is SessionState.DISCONNECTED and record.launch_id is None
        assert last_launch(facade._registry, sid) is None and unresolved_launch_origin(facade._registry, sid) is None
        if listing == "empty":
            await facade.end_session(sid, force=True, dedup_key="after-launch-refusal")
            assert facade._registry.is_ended(sid)
        else:
            with pytest.raises(TransportUnavailableError, match="incomplete listing|session-end-launch-changed"):
                await facade.end_session(sid, force=True, dedup_key="after-launch-refusal")
            assert facade._registry.get(sid) is not None
        assert transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("proof", ["confirmed", "live", "unreadable"])
@pytest.mark.parametrize("stage", ["launch", "attach"])
async def test_stop_racing_launch_retires_only_a_proven_absent_origin(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, proof: str, stage: str,
) -> None:
    sid = "ordinary-stop-racing-unpublished-launch"
    launched, release = asyncio.Event(), asyncio.Event()

    class StopRacingLaunch(_FakeTransport):
        async def launch(self, **kwargs: Any) -> HostRegistration:
            reg = await super().launch(**kwargs)
            if self.launch_calls == 1 and stage == "launch":
                launched.set()
                await release.wait()
            return reg

        async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
            if proof == "unreadable" and self.stop_calls:
                raise TransportUnavailableError("strict census unavailable")
            return await super().list_registrations_for_end(session_id)

        async def confirm_end_absence(self, session_id: str, original: HostRegistration) -> bool:
            return proof != "live" and await super().confirm_end_absence(session_id, original)

    transport = StopRacingLaunch()
    before, db = reopen_facade(transport)
    tasks: list[asyncio.Task[Any]] = []

    async def hold_attach(*args: Any) -> Any:
        launched.set()
        await release.wait()
        return await _fake_attach(*args)

    if stage == "attach":
        monkeypatch.setattr(before.engine._reconciler, "_attach_fn", hold_attach)
    try:
        record = before._registry.upsert(
            session_id=sid, venue_id=transport.venue_id, cwd=str(tmp_path), secret_hex="00" * 32,
        )
        actor = await before._ensure_actor_for_record(record)
        tasks.append(asyncio.create_task(actor.ensure()))
        await asyncio.wait_for(launched.wait(), 2)

        async def stop_started() -> None:
            while not actor._stop_generation:
                await asyncio.sleep(0)

        tasks.append(asyncio.create_task(actor.stop()))
        await asyncio.wait_for(stop_started(), 2)
        release.set()
        with pytest.raises(SessionStoppedError):
            await tasks[0]
        assert (await tasks[1]).state is SessionState.STOPPED
        assert sid not in transport.registrations
    finally:
        release.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        origin = after._registry._conn.execute(
            "SELECT launch_id FROM v2_owned_launch_origins WHERE session_id=?", (sid,),
        ).fetchone()
        if proof == "confirmed":
            assert origin is None
            await after.resume_session(sid)
            assert transport.launch_calls == 2
        else:
            assert origin is not None
            with pytest.raises(TransportUnavailableError, match="session-end-launch-origin-unconfirmed"):
                await after.end_session(sid, force=True, dedup_key="after-stop")
            assert transport.launch_calls == 1
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm", [False, True])
@pytest.mark.parametrize("stage", ["standalone", "attach", "census"])
async def test_ordinary_stop_retires_confirmed_unpublished_origin_recovered_after_restart(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirm: bool, stage: str,
) -> None:
    sid = "stop-same-launch-after-lost-reply"
    reconciling, release = asyncio.Event(), asyncio.Event()

    class LostLaunch(_FakeTransport):
        async def launch(self, **kwargs: Any) -> HostRegistration:
            reg = await super().launch(**kwargs)
            if self.launch_calls == 1:
                raise TransportUnavailableError("fixture: lost initial launch reply")
            return reg

        async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
            if not confirm and self.stop_calls:
                raise TransportUnavailableError("fixture: strict census unavailable")
            return await super().list_registrations_for_end(session_id)

    transport = LostLaunch()
    before, db = reopen_facade(transport)
    try:
        record = before._registry.upsert(
            session_id=sid, venue_id=transport.venue_id, cwd=str(tmp_path), secret_hex="00" * 32,
        )
        actor = await before._ensure_actor_for_record(record)
        with pytest.raises(TransportUnavailableError, match="lost initial launch reply"):
            await actor.ensure()
        original = transport.registrations[sid].launch_id
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    workers: list[asyncio.Task[Any]] = []
    try:
        actor = await after._ensure_actor_for_record(after._require_record(sid))
        if stage != "standalone":
            async def block_attach(*args: Any) -> Any:
                reconciling.set()
                await release.wait()
                return await _fake_attach(*args)

            registrations = transport.list_registrations

            async def block_first_census(session_id: str | None = None) -> list[HostRegistration]:
                if not reconciling.is_set():
                    reconciling.set()
                    await release.wait()
                return await registrations(session_id)

            async def stop_started() -> None:
                while not actor._stop_generation:
                    await asyncio.sleep(0)

            if stage == "attach":
                monkeypatch.setattr(after.engine._reconciler, "_attach_fn", block_attach)
            else:
                monkeypatch.setattr(transport, "list_registrations", block_first_census)
            workers.append(asyncio.create_task(after.resume_session(sid)))
            await asyncio.wait_for(reconciling.wait(), 2)
            workers.append(asyncio.create_task(actor.stop()))
            if stage == "census":
                assert (await asyncio.wait_for(workers[1], 2)).state is SessionState.STOPPED
                assert sid not in transport.registrations
            else:
                await asyncio.wait_for(stop_started(), 2)
            release.set()
            with pytest.raises(SessionStoppedError):
                await workers[0]
            assert (await workers[1]).state is SessionState.STOPPED
        else:
            assert (await actor.stop()).state is SessionState.STOPPED
        assert sid not in transport.registrations and transport.launch_calls == 1
        row = after._registry._conn.execute(
            "SELECT launch_id FROM v2_owned_launch_origins WHERE session_id=?", (sid,),
        ).fetchone()
        if confirm:
            assert row is None
            await after.resume_session(sid)
            assert transport.launch_calls == 2 and transport.registrations[sid].launch_id != original
        else:
            assert row is not None and row["launch_id"] == original
            with pytest.raises(TransportUnavailableError, match="session-end-launch-origin-unconfirmed"):
                await after.end_session(sid, force=True, dedup_key="after-recovery-stop")
            assert transport.launch_calls == 1
    finally:
        release.set()
        await asyncio.gather(*workers, return_exceptions=True)
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("conditional", [False, True])
async def test_reap_and_conditional_park_retain_an_unresolved_launch_assignment(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, conditional: bool,
) -> None:
    class LostLaunch(_FakeTransport):
        visible = False

        async def launch(self, **kwargs: Any) -> HostRegistration:
            await super().launch(**kwargs)
            raise TransportUnavailableError("fixture: lost launch reply")

        async def list_registrations(self, session_id: str | None = None) -> list[HostRegistration]:
            if not self.visible:
                return []
            found = await super().list_registrations(session_id)
            return [*(replace(reg, launch_id="different-launch") for reg in found), *found]

        async def stop_host(self, reg: HostRegistration, *, secret_hex: str = "") -> bool:
            assert reg == self.registrations[reg.session_id]
            return await super().stop_host(reg, secret_hex=secret_hex)

    transport = LostLaunch()
    sid, key = "unresolved-park-launch", "park"
    before, db = reopen_facade(transport)
    try:
        record = before._registry.upsert(
            session_id=sid, venue_id=transport.venue_id, cwd=str(tmp_path), secret_hex="00" * 32,
        )
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        actor = await before._ensure_actor_for_record(record)
        with pytest.raises(TransportUnavailableError, match="lost launch reply"):
            await actor.ensure()
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        with pytest.raises(SessionBusyError, match="unresolved_launch_origin"):
            await after.stop_session(sid, reap_host=True, if_quiescent=conditional, dedup_key=key)
        assert db.get_worktree_ownership("retained") is not None
        receipt = after.engine._store.get(scope=f"session:{sid}", dedup_key=key)
        assert receipt is None or receipt.status.value == "pending"
        assert transport.stop_calls == 0 and sid in transport.registrations
        if not conditional:
            view = after.get_session(sid)
            assert view.status.value != "stopped" and view.liveness_state() == "disconnected"
            transport.visible = True
            stopped = await after.stop_session(sid, reap_host=True, dedup_key=key)
            assert stopped.status.value == "stopped" and sid not in transport.registrations
            assert transport.stop_calls == 1 and db.get_worktree_ownership("retained") is None
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_owned_launch_origin_is_durable_before_an_unacknowledged_dispatch(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import session_lineage

    class LostLaunchReply(_FakeTransport):
        async def launch(self, **kwargs: Any) -> HostRegistration:
            sid, launch_id = kwargs["session_id"], kwargs["launch_id"]
            row = before._registry._conn.execute(
                "SELECT launch_id FROM v2_owned_launch_origins WHERE session_id=?", (sid,),
            ).fetchone()
            assert row is not None and row["launch_id"] == launch_id
            await super().launch(**kwargs)
            raise TransportUnavailableError("fixture: launched Host reply was lost")

    transport = LostLaunchReply()
    sid = "new-owned-host-with-lost-launch-reply"
    before, db = reopen_facade(transport)
    statements: list[str] = []
    writer_threads: list[int] = []
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    open_custody_db = session_lineage._open_custody_db

    def trace(statement: str) -> None:
        statements.append(statement)
        if statement.startswith("INSERT"):
            writer_threads.append(threading.get_ident())
            loop.call_soon_threadsafe(entered.set)
            release.wait(2)

    def open_observed(uri: str) -> sqlite3.Connection:
        conn = open_custody_db(uri)
        conn.set_trace_callback(trace)
        return conn

    async def verify_pending_write(
        task: asyncio.Task[Any], registry: SessionRegistryStore, sync: int, table: str,
    ) -> None:
        try:
            await asyncio.wait_for(entered.wait(), 1)
            assert len(writer_threads) == 1 and writer_threads[0] != threading.get_ident()
            assert not task.done() and registry.get("unrelated-session") is None
            assert registry._conn.execute("PRAGMA synchronous").fetchone()[0] == sync
            write = next(i for i, stmt in enumerate(statements) if stmt.startswith("INSERT") and table in stmt)
            if table == "v2_owned_launch_origins":
                assert statements[write - 2:write] == ["PRAGMA synchronous=FULL", "BEGIN IMMEDIATE"]
            else:
                assert statements[write - 1] == "PRAGMA synchronous=FULL"
        finally:
            release.set()

    monkeypatch.setattr(session_lineage, "_open_custody_db", open_observed)

    launch: asyncio.Task[Any] | None = None
    try:
        sync = before._registry._conn.execute("PRAGMA synchronous").fetchone()[0]
        launch = asyncio.create_task(before.start_session(session_id=sid, cwd=str(tmp_path)))
        await verify_pending_write(launch, before._registry, sync, "v2_owned_launch_origins")
        assert transport.launch_calls == 0
        with pytest.raises(TransportUnavailableError, match="launched Host reply was lost"):
            await launch
        original = transport.registrations[sid]
        assert session_lineage.retained_launch_birth(
            before._registry, before._require_record(sid), original.launch_id,
        ) is None
    finally:
        if launch is not None:
            await asyncio.gather(launch, return_exceptions=True)
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    resume: asyncio.Task[Any] | None = None
    try:
        statements.clear()
        writer_threads.clear()
        entered.clear()
        release.clear()
        sync = after._registry._conn.execute("PRAGMA synchronous").fetchone()[0]
        resume = asyncio.create_task(after.resume_session(sid))
        await verify_pending_write(resume, after._registry, sync, "v2_verified_launch_births")
        actor = after.engine.get_actor(sid)
        assert actor is not None and actor.driver is None
        await resume
        record = after._require_record(sid)
        birth = session_lineage.retained_launch_birth(after._registry, record, original.launch_id)
        assert birth == replace(original, remote_port=0)
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        if resume is not None:
            await asyncio.gather(resume, return_exceptions=True)
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("child_exit", [False, True])
async def test_reconnect_does_not_publish_candidate_lost_during_birth_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child_exit: bool,
) -> None:
    from agent_bridge.core_v2 import facade as facade_module
    from agent_bridge.core_v2 import wiring
    from agent_bridge.core_v2.acp_driver import AcpSessionDriver

    candidates: list[AcpSessionDriver] = []
    waiting, release = asyncio.Event(), asyncio.Event()

    class ObservedDriver(AcpSessionDriver):
        async def connect(self, *, adopt: bool = False, suppress_replay: bool | None = None) -> str:
            candidates.append(self)
            return "fixture-acp-id"

    monkeypatch.setattr(facade_module, "supports_core_v2_target", lambda *_a, **_kw: True)
    monkeypatch.setattr(hosting_policy, "require_target_hosting", AsyncMock())
    monkeypatch.setattr(hosting_policy, "require_path_hosting", lambda *_a, **_kw: None)
    monkeypatch.setattr(wiring, "AcpSessionDriver", ObservedDriver)
    transport = _FakeTransport()
    db = Database(tmp_path / "bridge.db")
    facade = wiring.create_core_v2_facade(
        legacy_manager=SessionManager(db, defer_rehydrate=True),
        db_path=tmp_path / "registry.db", enabled=True, transport_factory=lambda *_: transport,
    )
    monkeypatch.setattr(facade.engine._reconciler, "_attach_fn", _fake_attach)
    sid = "candidate-lost-during-birth"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor._remember_launch_birth is not None
        original, = candidates
        remember = actor._remember_launch_birth
        reconnected = Mock(wraps=actor._on_reconnected)
        monkeypatch.setattr(actor, "_on_reconnected", reconnected)

        async def delayed_birth(reg: HostRegistration) -> HostRegistration | None:
            if not waiting.is_set():
                waiting.set()
                await release.wait()
            return await remember(reg)

        monkeypatch.setattr(actor, "_remember_launch_birth", delayed_birth)
        original._handle_transport_lost()
        await asyncio.wait_for(waiting.wait(), 1)
        reconnect = actor._reconnect_task
        assert reconnect is not None and actor.driver is None
        assert len(candidates) == 2
        lost = candidates[1]
        if child_exit:
            lost._handle_child_exit(17)
        else:
            lost._handle_transport_lost()
        await asyncio.sleep(0)
        reconnected.assert_not_called()
        release.set()
        await asyncio.wait_for(reconnect, 2)
        assert len(candidates) == 3 and actor.driver is candidates[-1] and lost._closed
        reconnected.assert_called_once_with(sid)
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        release.set()
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_first_owned_birth_write_failure_defers_attach_until_same_launch_retry(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import session_lineage

    open_custody_db = session_lineage._open_custody_db
    failed = False

    def authorize(action: int, table: str | None, *_args: str | None) -> int:
        nonlocal failed
        if not failed and action == sqlite3.SQLITE_INSERT and table == "v2_verified_launch_births":
            failed = True
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    def open_observed(uri: str) -> sqlite3.Connection:
        conn = open_custody_db(uri)
        conn.set_authorizer(authorize)
        return conn

    monkeypatch.setattr(session_lineage, "_open_custody_db", open_observed)
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "retry-first-birth"
    try:
        with pytest.raises(TransportUnavailableError, match="launch-birth-unconfirmed"):
            await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert failed and actor is not None and actor.driver is None
        original = transport.registrations[sid]
        record = facade._require_record(sid)
        assert session_lineage.retained_launch_birth(facade._registry, record, original.launch_id) is None
        await facade.resume_session(sid)
        assert actor.driver is not None
        assert session_lineage.retained_launch_birth(facade._registry, record, original.launch_id) == replace(
            original, remote_port=0,
        )
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_retired_birth_contention_does_not_hold_the_route_lock(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    import os
    from zdd import routing

    from agent_bridge.core_v2.session_lineage import retained_launch_birth

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "retired-birth-contended"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        original = transport.registrations[sid]
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor._remember_retired_birth is not None
        route = tmp_path / "routing"
        selected = routing.publish_active(route, bind="127.0.0.1", port=41003, pid=os.getpid())
        facade.engine._store.end_writer_route, facade.engine._store.end_writer_port = route, selected.port
        facade._registry._conn.execute("DELETE FROM v2_verified_launch_births WHERE session_id=?", (sid,))
        with closing(sqlite3.connect(facade._registry._db_path, isolation_level=None, timeout=0)) as busy:
            busy.execute("BEGIN IMMEDIATE")
            with pytest.raises(TransportUnavailableError, match="launch-birth-unconfirmed"):
                await asyncio.wait_for(actor._remember_retired_birth(original), 1)
            with routing.routing_lock(route, deadline=time.monotonic()):
                assert routing.read_active_endpoint(route, verify_listener=False) == selected
                assert retained_launch_birth(facade._registry, facade._require_record(sid), original.launch_id) is None
            busy.rollback()
        assert await actor._remember_retired_birth(original) == replace(original, remote_port=0)
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_empty_census_cannot_end_unpublished_launch_origin_after_restart(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class LostReply(_FakeTransport):
        async def launch(self, **kwargs: Any) -> HostRegistration:
            await super().launch(**kwargs)
            raise TransportUnavailableError("fixture: Host started but launch reply was lost")

    transport = LostReply()
    before, db = reopen_facade(transport)
    sid, key = "unpublished-origin-at-restart", "end-unpublished"
    try:
        with pytest.raises(TransportUnavailableError, match="launch reply was lost"):
            await before.start_session(session_id=sid, cwd=str(tmp_path))
        assert before._require_record(sid).launch_id is None and sid in transport.registrations
        if db.get_session(sid) is None:
            db.create_session(sid, sid, None, str(tmp_path), "local", "stopped", time.time())
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        original = transport.registrations[sid]
        await after.stop_session(sid, force=True, reap_host=False, cancel_turn=False, allow_background_recovery=False)
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        with monkeypatch.context() as patch:
            patch.setattr(transport, "list_registrations_for_end", AsyncMock(return_value=[]))
            patch.setattr(transport, "list_registrations", AsyncMock(return_value=[]))
            with pytest.raises(TransportUnavailableError, match="launch-origin-unconfirmed"):
                await after.end_session(sid, force=True, dedup_key=key)
            with pytest.raises(TransportUnavailableError, match="launch-origin-unconfirmed"):
                await after.resume_session(sid)
        origin = after._registry._conn.execute(
            "SELECT launch_id FROM v2_owned_launch_origins WHERE session_id=?", (sid,),
        ).fetchone()
        assert origin is not None and origin["launch_id"] == original.launch_id
        assert transport.launch_calls == 1
        assert after._require_record(sid).launch_id is None and transport.stop_calls == 0
        assert db.get_worktree_ownership("retained") is not None
        await after.resume_session(sid)
        assert after._require_record(sid).launch_id == original.launch_id
        assert (await after.end_session(sid, force=True, dedup_key=key)).status.value == "ended"
        assert transport.launch_calls == transport.stop_calls == 1
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("owned_origin", [False, True])
async def test_first_successful_reattach_retains_birth_only_for_an_owned_new_launch(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owned_origin: bool,
) -> None:
    from agent_bridge.core_v2.session_lineage import retained_launch_birth
    from agent_bridge.session_host import far_side_v2

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid = "first-authentication-on-reattach"
    try:
        monkeypatch.setattr(before.engine._reconciler, "_attach_fn", AsyncMock(
            side_effect=far_side_v2.FarSideError("identity-refused"),
        ))
        with pytest.raises(TransportUnavailableError, match="could not be attached"):
            await before.start_session(session_id=sid, cwd=str(tmp_path))
        actor = before.engine.get_actor(sid)
        assert actor is not None
        launch = transport.registrations[sid].launch_id
        before._sync_record(actor.snapshot(), background_recovery_enabled=True)
        assert retained_launch_birth(before._registry, before._require_record(sid), launch) is None
        if not owned_origin:
            before._registry._conn.execute("DELETE FROM v2_owned_launch_origins WHERE session_id=?", (sid,))
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        assert await after.reattach_session_hosts() == 1
        birth = retained_launch_birth(after._registry, after._require_record(sid), launch)
        if owned_origin:
            original = transport.registrations[sid]
            assert birth is not None and birth.remote_port == 0 and birth.host_pid == original.host_pid
            assert birth.host_start_ticks == original.host_start_ticks and birth.pidns == original.pidns
            actor = after.engine.get_actor(sid)
            assert actor is not None and actor._remember_launch_birth is not None
            assert await actor._remember_launch_birth(replace(original, host_pid=original.host_pid + 1)) == birth
            assert actor._verified_launch_birth == birth
        else:
            assert birth is None
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["heartbeat", "startup", "passive-startup"])
async def test_reattach_cannot_attach_when_preparation_wins_after_census(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str,
) -> None:
    from agent_bridge.core_v2.adopted_reconcile import inspect_adopted_hosts_due
    from agent_bridge.core_v2.stop_forward_custody import capture_stop_preparer

    transport = _FakeTransport("ssh:fixture")
    before, db = reopen_facade(transport)
    sid, key = "racing-reattach-preparation", "key"
    scope, alternate = f"session:{sid}", f"unkeyed-end:{sid}"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        launch = before._require_record(sid).launch_id
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        after.mark_startup_reattach_pending()
        store = after.engine._store
        store.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={"launch_id": launch})
        reserve = store.reserve_reattach_admission
        opened = AsyncMock(wraps=transport.open_tunnel)
        monkeypatch.setattr(transport, "open_tunnel", opened)

        def reserve_after_other_writer(**kwargs: Any) -> bool:
            assert store.reserve_end_preparation(
                scope=scope, alternate=alternate, dedup_key=key, owner="competing",
                birth=capture_stop_preparer(),
            )
            return reserve(**kwargs)

        monkeypatch.setattr(store, "reserve_reattach_admission", reserve_after_other_writer)
        if entry == "heartbeat":
            assert await inspect_adopted_hosts_due(after, budget_seconds=1) == []
        else:
            assert await after.reattach_session_hosts(claim_hosts=entry == "startup") == 0
        winner = store.get(scope=scope, dedup_key=key)
        assert winner is not None and winner.result is not None and winner.result["preparing"] == "competing"
        assert after._require_record(sid).exact_end_phase is None
        assert after.engine.get_actor(sid) is None and transport.stop_calls == 0
        opened.assert_not_awaited()
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize("first_read_unavailable", [False, True])
async def test_uncertain_local_teardown_write_reconciles_only_its_exact_owned_receipt(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: bool, first_read_unavailable: bool,
) -> None:
    class AbsentHost(_FakeTransport):
        async def stop_exact_host(self, reg: HostRegistration, *, before_dispatch: Any) -> bool:
            self.registrations.pop(reg.session_id, None)
            return True

        async def confirm_end_absence(self, sid: str, original: HostRegistration) -> bool:
            return original.session_id == sid and sid not in self.registrations

    transport = AbsentHost()
    facade, db = reopen_facade(transport)
    sid, key = "uncertain-local-witness", "end-key"
    scope = f"session:{sid}"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained-witness", sid, now=time.time())
        facade._registry.enqueue_pending_prompt(sid, "do not consume without a witness", caller_id=None)
        store = facade.engine._store
        write, read = store.mark_end_local_teardown, store.get
        fail_write, fail_read = True, False

        def uncertain_write(**kwargs: Any) -> bool:
            nonlocal fail_write, fail_read
            if not fail_write:
                return write(**kwargs)
            fail_write = False
            if committed:
                assert write(**kwargs)
            fail_read = first_read_unavailable
            raise OSError("fixture: write acknowledgement unavailable")

        def uncertain_read(**kwargs: Any) -> Any:
            nonlocal fail_read
            if fail_read and (kwargs["scope"], kwargs["dedup_key"]) == (scope, key):
                fail_read = False
                raise OSError("fixture: original receipt temporarily unreadable")
            return read(**kwargs)

        monkeypatch.setattr(store, "mark_end_local_teardown", uncertain_write)
        monkeypatch.setattr(store, "get", uncertain_read)
        with pytest.raises(TransportUnavailableError, match=r"(teardown|preparation)-unconfirmed"):
            await facade.end_session(sid, force=True, dedup_key=key)
        assert facade._registry.count_pending_prompts(sid) == 1
        observed = read(scope=scope, dedup_key=key)
        assert observed is not None
        assert ("local_teardown" in (observed.result or {})) is committed
        assert db.exact_end_worktree_held(sid) is (committed or first_read_unavailable)
        if first_read_unavailable and not committed:
            with pytest.raises(TransportUnavailableError, match="unsent-cleanup-complete"):
                await facade.end_session(sid, force=True, dedup_key=key)
            assert facade._registry.count_pending_prompts(sid) == 1
        ended = await facade.end_session(sid, force=True, dedup_key=key)
        assert ended.status.value == "ended" and transport.stop_calls == 0
        assert db.get_worktree_ownership("retained-witness") is None
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("cached_registration", [False, True])
@pytest.mark.parametrize("retry_mode", ["normal", "idle", "native"])
async def test_local_teardown_crash_retains_custody_and_retries_without_a_stop(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cached_registration: bool, retry_mode: str,
) -> None:
    class AbsentHost(_FakeTransport):
        async def stop_exact_host(self, reg: HostRegistration, *, before_dispatch: Any) -> bool:
            self.registrations.pop(reg.session_id)
            return True

        async def confirm_end_absence(self, sid: str, original: HostRegistration) -> bool:
            return original.session_id == sid and sid not in self.registrations

    transport = AbsentHost()
    before, db = reopen_facade(transport)
    sid, key = "local-teardown-interrupted", "stop-key"
    scope = f"session:{sid}"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        if not cached_registration:
            await before.stop_session(sid, force=True, reap_host=True, allow_background_recovery=False)
        if retry_mode == "native":
            scope, key = f"unkeyed-end:{sid}", await before._internal_end_key(sid)
        stops_before = transport.stop_calls
        assert db.reserve_worktree_ownership("retained-local", sid, now=time.time())
        before._registry.enqueue_pending_prompt(sid, "remove only after the witness", caller_id=None)
        store = before.engine._store

        def interrupted_commit(**_kwargs: Any) -> bool:
            saved = store.get(scope=scope, dedup_key=key)
            assert saved is not None and saved.result is not None and "local_teardown" in saved.result
            assert before._registry.count_pending_prompts(sid) == 0
            raise asyncio.CancelledError

        monkeypatch.setattr(store, "complete_end_stop", interrupted_commit)
        async with AsyncExitStack() as observers:
            if retry_mode == "native" and cached_registration:
                await _bind_running_incumbent(before, sid, observers)
            with pytest.raises(asyncio.CancelledError):
                if retry_mode == "native":
                    await before.end_session_exact_v2(sid, f"acp-{sid}")
                else:
                    await before.end_session(sid, force=True, dedup_key=key)
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        after.mark_startup_reattach_pending()
        assert await after.reattach_session_hosts() == 0
        assert db.exact_end_worktree_held(sid)
        assert db.get_worktree_ownership("retained-local") is not None
        if retry_mode == "native":
            native = await after.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True)
            assert native.session_id == sid and after._registry.is_ended(sid)
        else:
            end = after.end_session_if_idle if retry_mode == "idle" else after.end_session
            ended = await end(sid, dedup_key=key)
            assert ended.status.value == "ended"
        assert transport.stop_calls == stops_before
        assert db.get_worktree_ownership("retained-local") is None
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("if_idle", [False, True])
async def test_absence_only_end_does_not_hold_assignment_if_reattach_already_won(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]], tmp_path: Path, if_idle: bool,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid, key = "absent-with-reattach-admitted", "exact-end"
    scope = f"session:{sid}"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        await facade.stop_session(sid, force=True, reap_host=True, allow_background_recovery=False)
        assert db.reserve_worktree_ownership("reattach-owned", sid, now=time.time())
        if not if_idle:
            facade._registry.enqueue_pending_prompt(sid, "retain until end wins admission", caller_id=None)
        end = facade.end_session_if_idle if if_idle else facade.end_session
        store = facade.engine._store
        assert store.reserve_reattach_admission(
            scope=scope, alternate=f"unkeyed-end:{sid}", owner="reader",
            birth={"pid": 1, "ticks": 1, "boot": "unqualified", "pidns": "synthetic"},
        )
        with pytest.raises(TransportUnavailableError, match="another-attempt-pending"):
            await end(sid, dedup_key=key, force=not if_idle)
        assert not db.exact_end_worktree_held(sid)
        assert facade._require_record(sid).exact_end_phase is None
        assert facade._registry.count_pending_prompts(sid) == int(not if_idle)
        pending = store.get(scope=scope, dedup_key=key)
        assert pending is not None and pending.result is None
        assert store.finish_reattach_admission(scope=scope, owner="reader")
        ended = await end(sid, dedup_key=key, force=not if_idle)
        assert ended.status.value == "ended" and transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_exited", [False, True])
async def test_absence_only_preparation_without_an_assignment_is_reclaimable(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner_exited: bool,
) -> None:
    from agent_bridge.core_v2 import stop_forward_custody

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid, key = "absence-before-assignment", "old"
    scope = f"session:{sid}"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        await before.stop_session(sid, force=True, reap_host=True, allow_background_recovery=False)
        assert db.reserve_worktree_ownership("retained-before-hold", sid, now=time.time())
        before._registry.enqueue_pending_prompt(sid, "unchanged before the assignment", caller_id=None)
        store = before.engine._store

        def fail_before_hold(*_args: Any, **_kwargs: Any) -> int:
            reserved = store.get(scope=scope, dedup_key=key)
            assert reserved is not None and reserved.result is not None
            assert reserved.result["absence_only"] is True and "local_teardown" not in reserved.result
            assert before._require_record(sid).exact_end_phase is None
            raise OSError("fixture: assignment write did not happen")

        monkeypatch.setattr(before, "_retain_end_worktree", fail_before_hold)
        if owner_exited:
            actor = before.engine.get_actor(sid)
            assert actor is not None
            monkeypatch.setattr(actor, "_clear_unsent_preparation", AsyncMock(return_value="cleanup-not-run"))
        with pytest.raises(TransportUnavailableError, match=r"assignment-unconfirmed|cleanup-not-run"):
            await before.end_session(sid, force=True, dedup_key=key)
        assert not db.exact_end_worktree_held(sid)
        assert before._registry.count_pending_prompts(sid) == 1
        operation = store.get(scope=scope, dedup_key=key)
        assert operation is not None
        if owner_exited:
            assert operation.result is not None
            old_birth = operation.result["preparer"]
            monkeypatch.setattr(stop_forward_custody, "reattach_owner_absent", lambda item: item == old_birth)
        else:
            assert operation.result is None
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        assert await after.reattach_session_hosts() == 0
        old = after.engine._store.get(scope=scope, dedup_key=key)
        assert old is not None and old.result is None
        assert not db.exact_end_worktree_held(sid)
        assert after._registry.count_pending_prompts(sid) == 1
        ended = await after.end_session(sid, force=True, dedup_key="replacement-key")
        assert ended.status.value == "ended" and transport.stop_calls == 1
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("fenced", [True, False])
@pytest.mark.parametrize("source_has_predecessor", [True, False])
async def test_cold_owner_heartbeat_retries_dormant_unsent_end_with_backoff(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fenced: bool, source_has_predecessor: bool,
) -> None:
    from fastapi import FastAPI
    from zdd import diagnostics, process_exit, routing
    from agent_bridge import app_supersession, cold_outages
    from agent_bridge.core_v2 import stop_forward_custody

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid, key = "dormant-unsent-end", "key"
    scope = f"session:{sid}"
    prior_birth: dict[str, object] = {"fixture": "prior-preparer"}
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        before._registry.update_runtime(
            sid, state=SessionState.STOPPED, launch_id=None, last_acked=0, background_recovery_enabled=False,
        )
        store = before.engine._store
        store.acquire(scope=scope, dedup_key=key, kind="end-stop")
        assert store.reserve_end_preparation(
            scope=scope, alternate=f"unkeyed-end:{sid}", dedup_key=key, owner="old", birth=prior_birth,
        )
        if fenced:
            assert before._retain_end_worktree(sid, receipt=(scope, key))
    finally:
        await before.shutdown_core_v2()
        db.close()

    after, db = reopen_facade(transport)
    try:
        monkeypatch.setattr(stop_forward_custody, "stop_preparer_absent", lambda item: item == prior_birth)
        monkeypatch.setattr(stop_forward_custody, "capture_stop_preparer", lambda: {"fixture": "current"})
        withdraw = db.withdraw_exact_end_worktree_hold
        attempts = 0

        def sometimes_busy(*args: Any, **kwargs: Any) -> None:
            nonlocal attempts
            attempts += 1
            if attempts <= 2:
                raise sqlite3.OperationalError("fixture: withdrawal temporarily deferred")
            withdraw(*args, **kwargs)

        monkeypatch.setattr(db, "withdraw_exact_end_worktree_hold", sometimes_busy)
        store = after.engine._store
        with monkeypatch.context() as transient:
            if not fenced:
                transient.setattr(store, "pending_end_preparation_scopes", Mock(
                    side_effect=sqlite3.OperationalError("fixture: startup census unavailable"),
                ))
            assert await after.reattach_session_hosts() == 0
        assert db.exact_end_worktree_held(sid) is fenced
        before_heartbeat = store.get(scope=scope, dedup_key=key)
        assert before_heartbeat is not None and before_heartbeat.result is not None
        monkeypatch.setattr(after._registry, "list_all", Mock(side_effect=AssertionError("heartbeat scanned retained rows")))
        route = tmp_path / "routing"
        route.mkdir()
        monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(route))
        monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
        previous = (
            routing.publish_active(route, bind="127.0.0.1", port=30999, pid=299, process_start_time="299")
            if source_has_predecessor else None
        )
        owner, _ = routing.publish_active_with_previous(
            route, bind="127.0.0.1", port=31000, pid=300, process_start_time="300", demote_existing=True,
        )
        monkeypatch.setattr(cold_outages, "recover", AsyncMock(return_value=0))
        app = FastAPI()
        app.state.ready = app.state.cold_recovery_ready = True
        app.state.session_manager = after
        if previous is not None:
            app.state.cold_predecessor = previous
            app.state.independent_runtime_start = True
            proof = Mock(return_value=False)
            monkeypatch.setattr(process_exit, "observe_original_exit", proof)
            await app_supersession.recover_owned_cold(app, owner)
            proof.assert_called_once_with(299, "299")
            assert store.get(scope=scope, dedup_key=key) == before_heartbeat
            proof.return_value = True

        if fenced:
            with monkeypatch.context() as transient:
                transient.setattr(after._registry, "get", Mock(side_effect=sqlite3.OperationalError("fixture: registry busy")))
                await app_supersession.recover_owned_cold(app, owner)
            assert attempts == 1 and db.exact_end_worktree_held(sid)
            _, delay = after.__dict__["_dormant_startup_end_backoff"]
            after.__dict__["_dormant_startup_end_backoff"] = (0, delay)
            await app_supersession.recover_owned_cold(app, owner)
            assert attempts == 2 and db.exact_end_worktree_held(sid)
            await app_supersession.recover_owned_cold(app, owner)
            assert attempts == 2 and db.exact_end_worktree_held(sid)
            due, delay = after.__dict__["_dormant_startup_end_backoff"]
            assert due > 0 and delay > 0
            after.__dict__["_dormant_startup_end_backoff"] = (0, delay)
        await app_supersession.recover_owned_cold(app, owner)
        assert attempts == (3 if fenced else 0) and not db.exact_end_worktree_held(sid)
        receipt = store.get(scope=scope, dedup_key=key)
        assert receipt is not None and receipt.result is None
        assert after._require_record(sid).state is SessionState.STOPPED
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_retirement_retries_after_abrupt_exit_between_durable_stores(
    reopen_facade: Callable[..., tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    import os
    import subprocess
    import textwrap
    from contextlib import closing

    from agent_procutil import no_window_kwargs
    from zdd import process_exit, routing
    from agent_bridge.core_v2.end_retirement import commit_end_retirement

    sid, worktree = "split-durable-transition", "split-assignment"
    before, db = reopen_facade(transport := _FakeTransport(), shared_core=True)
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        await before.stop_session(sid, force=True, reap_host=True)
        assert db.reserve_worktree_ownership(worktree, sid, now=time.time())
        assert before._retain_end_worktree(sid, receipt=None)
        db.create_session("unrelated", "unrelated", None, str(tmp_path), "local", "stopped", time.time())
    finally:
        await before.shutdown_core_v2()
        db.close()

    route = tmp_path / "route"
    script = textwrap.dedent("""
        import os, sys
        from pathlib import Path
        from types import SimpleNamespace
        from zdd import routing
        from agent_bridge.core_v2.end_retirement import commit_end_retirement
        from agent_bridge.core_v2.operations import OperationStore
        from agent_bridge.core_v2.session_view import SessionRegistryStore
        from agent_bridge.db import Database
        from agent_bridge.retirement_store import storage_boundary

        root, sid = Path(sys.argv[1]), sys.argv[2]
        route = root / 'route'
        owner, _ = routing.publish_active_with_previous_guarded(
            route, bind='127.0.0.1', port=41001, pid=os.getpid(),
            attest_storage=lambda _: storage_boundary(route, root / 'bridge.db'),
        )
        db = Database(root / 'bridge.db')
        registry = SessionRegistryStore(root / 'core_v2.db')
        operations = OperationStore(root / 'core_v2.db')
        operations.end_writer_route, operations.end_writer_port = route, owner.port
        facade = SimpleNamespace(
            _legacy_db=lambda: db, _registry=registry, _engine=SimpleNamespace(_store=operations),
            _flush_meta_patches_sync=lambda: None,
        )
        delete = db.delete_session
        def crash_after_commit(*args, **kwargs):
            delete(*args, **kwargs)
            os._exit(73)
        db.delete_session = crash_after_commit
        commit_end_retirement(facade, registry.get(sid))
    """)
    result = await asyncio.to_thread(lambda: subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), sid], capture_output=True, timeout=8,
        encoding="utf-8", errors="replace", **no_window_kwargs(),
    ))
    assert result.returncode == 73, result.stderr
    predecessor = routing.read_active_endpoint(route, verify_listener=False)
    assert predecessor is not None and predecessor.pid is not None and predecessor.process_start_time is not None
    assert process_exit.observe_original_exit(predecessor.pid, predecessor.process_start_time)
    from agent_bridge.retirement_store import bind_retirement_store, same_retirement_store
    from agent_bridge.routing_state import RetirementPublicationRouting

    path = tmp_path / "bridge.db"
    assert not same_retirement_store(path, predecessor, original_exited=True)
    after, db = reopen_facade(transport, shared_core=True)
    try:
        bind_retirement_store(db, 41002, operations=after.engine._store.owner_store_identity)
        successor, _ = RetirementPublicationRouting(routing, route, path).publish_active_with_previous_guarded(
            route, bind="127.0.0.1", port=41002, pid=os.getpid(), expected_active=predecessor,
            demote_existing=True,
        )
        after.engine._store.end_writer_route, after.engine._store.end_writer_port = route, predecessor.port
        record = after._require_record(sid)
        assert db.get_session(sid) is None and record.exact_end_phase == "deleting"
        with pytest.raises(TransportUnavailableError, match="session-end-writer-demoted"):
            commit_end_retirement(after, record)
        assert after._require_record(sid).exact_end_phase == "deleting"
        after.engine._store.end_writer_port = successor.port
        with closing(sqlite3.connect(tmp_path / "core_v2.db", isolation_level=None)) as unrelated:
            unrelated.execute("BEGIN IMMEDIATE")
            started = time.monotonic()
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                commit_end_retirement(after, record)
            assert time.monotonic() - started < 2
            with routing.routing_lock(route, deadline=time.monotonic()):
                assert routing.read_active_endpoint(route, verify_listener=False) == successor
            unrelated.rollback()
        commit_end_retirement(after, record)
        commit_end_retirement(after, record)
        assert after._registry.is_ended(sid)
        assert db.get_session("unrelated") is not None and db.get_worktree_ownership(worktree) is None
        assert transport.launch_calls == 1 and transport.stop_calls == 1
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("defer_first", [False, True])
@pytest.mark.parametrize("has_predecessor", [False, True])
@pytest.mark.parametrize("independent_source", [False, True])
async def test_ordinary_active_owner_revisits_split_deletion_without_attaching(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defer_first: bool, has_predecessor: bool,
    independent_source: bool,
) -> None:
    import sqlite3

    from fastapi import FastAPI
    from zdd import diagnostics, process_exit, routing
    from agent_bridge import app_supersession, cold_outages

    transport = _FakeTransport()
    sid = "legacy-delete-committed"
    uncommitted = "legacy-delete-not-committed"
    before, db = reopen_facade(transport)
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        transport.registrations.pop(sid)
        persist_fence(before._registry, sid, "deleting")
        db.delete_session(sid, release_ownership=True)
        if independent_source:
            other_cwd = tmp_path / uncommitted
            other_cwd.mkdir()
            await before.start_session(session_id=uncommitted, cwd=str(other_cwd))
            persist_fence(before._registry, uncommitted, "deleting")
            assert db.get_session(uncommitted) is not None
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        assert await after.reattach_session_hosts(recover_cold=False) == 0
        assert after._require_record(sid).exact_end_phase == "deleting"
        remove = after._complete_end_retirement
        deferred = defer_first

        def remove_after_retry(target: str) -> None:
            nonlocal deferred
            if deferred:
                deferred = False
                raise sqlite3.OperationalError("fixture: transient retirement database failure")
            return remove(target)

        monkeypatch.setattr(after, "_complete_end_retirement", remove_after_retry)
        route = tmp_path / "routing"
        route.mkdir()
        monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(route))
        monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
        previous = (
            routing.publish_active(route, bind="127.0.0.1", port=31000, pid=300, process_start_time="300")
            if has_predecessor else None
        )
        successor, _ = routing.publish_active_with_previous(
            route, bind="127.0.0.1", port=31001, pid=301, process_start_time="301", demote_existing=True,
        )
        exited = False

        def proof(pid: int, birth: str) -> bool:
            assert has_predecessor
            assert (pid, birth) == (300, "300")
            return exited

        monkeypatch.setattr(process_exit, "observe_original_exit", proof)
        monkeypatch.setattr(cold_outages, "recover", AsyncMock(return_value=0))
        app = FastAPI()
        app.state.ready = True
        app.state.independent_runtime_start = independent_source
        app.state.session_manager = after
        app.state.cold_predecessor = previous
        app.state.cold_recovery_ready = not has_predecessor
        if has_predecessor:
            await app_supersession.recover_owned_cold(app, successor)
            assert after._require_record(sid).exact_end_phase == "deleting"
        if independent_source or not has_predecessor:
            monkeypatch.setattr(
                after._registry, "list_all", Mock(side_effect=AssertionError("split cleanup scanned all records")),
            )
        exited = True
        await app_supersession.recover_owned_cold(app, successor)
        if defer_first:
            assert after._require_record(sid).exact_end_phase == "deleting"
            await app_supersession.recover_owned_cold(app, successor)
        assert after._registry.is_ended(sid)
        if independent_source:
            assert after._require_record(uncommitted).exact_end_phase == "deleting"
            assert db.get_session(uncommitted) is not None and uncommitted in transport.registrations
        assert transport.launch_calls == 1 + independent_source and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("during", ["exit-observation", "cleanup"])
async def test_demoted_daemon_does_not_run_cold_recovery_after_route_changes(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, during: str,
) -> None:
    from fastapi import FastAPI
    from zdd import diagnostics, process_exit, routing
    from agent_bridge import app_supersession, cold_outages
    from agent_bridge.core_v2 import end_startup

    facade, db = reopen_facade(_FakeTransport())
    route = tmp_path / "routing"
    route.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(route))
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    first = routing.publish_active(route, bind="127.0.0.1", port=31000, pid=300, process_start_time="300")
    owner, _ = routing.publish_active_with_previous(
        route, bind="127.0.0.1", port=31001, pid=301, process_start_time="301", demote_existing=True,
    )
    changed = False

    def demote() -> None:
        nonlocal changed
        routing.publish_active(route, bind="127.0.0.1", port=31002, pid=302, process_start_time="302")
        changed = True

    def observe(pid: int, birth: str) -> bool:
        assert (pid, birth) == (300, "300")
        if during == "exit-observation":
            demote()
        return True

    async def cleanup(_facade: CoreV2SessionFacade, **_kwargs: Any) -> bool:
        assert during == "cleanup"
        demote()
        return True

    monkeypatch.setattr(process_exit, "observe_original_exit", observe)
    monkeypatch.setattr(end_startup, "recover_startup_end_fences", cleanup)
    recover = AsyncMock(return_value=1)
    monkeypatch.setattr(cold_outages, "recover", recover)
    app = FastAPI()
    app.state.ready = True
    app.state.session_manager = facade
    app.state.cold_predecessor = first
    try:
        assert await app_supersession.recover_owned_cold(app, owner, predecessor_exited=True) == 0
        assert changed
        recover.assert_not_awaited()
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["stopping", "deleting"])
async def test_post_exit_recovery_refuses_shared_writes_after_waiting_through_demotion(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    from fastapi import FastAPI
    from zdd import diagnostics, process_exit, routing
    from agent_bridge import app_supersession, cold_outages

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid, key = "retirement-waiting-for-demotion", "owned-before-demotion"
    scope = f"session:{sid}"
    route = tmp_path / "routing"
    route.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(route))
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    first = routing.publish_active(route, bind="127.0.0.1", port=31000, pid=300, process_start_time="300")
    owner, _ = routing.publish_active_with_previous(
        route, bind="127.0.0.1", port=31001, pid=301, process_start_time="301", demote_existing=True,
    )
    monkeypatch.setattr(process_exit, "observe_original_exit", Mock(return_value=True))
    recover = AsyncMock(return_value=0)
    monkeypatch.setattr(cold_outages, "recover", recover)
    app = FastAPI()
    app.state.ready = True
    app.state.session_manager = facade
    app.state.cold_predecessor = first
    running: asyncio.Task[int] | None = None
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        if phase == "deleting":
            persist_fence(facade._registry, sid, phase)
            db.delete_session(sid, release_ownership=True)
        else:
            facade.engine._store.acquire(scope=scope, dedup_key=key, kind="end-stop")
            facade._retain_end_worktree(sid, receipt=(scope, key))
        lock = facade._turn_lock_for(sid)
        async with lock:
            entered = asyncio.Event()
            acquire = lock.acquire

            async def waiting() -> bool:
                entered.set()
                return await acquire()

            monkeypatch.setattr(lock, "acquire", waiting)
            running = asyncio.create_task(app_supersession.recover_owned_cold(app, owner, predecessor_exited=True))
            await asyncio.wait_for(entered.wait(), 2)
            routing.publish_active(route, bind="127.0.0.1", port=31002, pid=302, process_start_time="302")
        assert await running == 0
        assert facade._require_record(sid).exact_end_phase == phase
        assert db.exact_end_worktree_held(sid) == (phase == "stopping")
        recover.assert_not_awaited()
    finally:
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("demoted", [False, True])
async def test_source_start_rechecks_owner_after_waiting_for_retirement(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, demoted: bool,
) -> None:
    from fastapi import FastAPI
    from zdd import diagnostics, routing
    from agent_bridge import app as bridge_app, lifecycle_hooks, runtime_version, source_start
    from agent_bridge import relay_recovery

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "source-reattach-retirement"
    route = tmp_path / "routing"
    route.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(route))
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    first = routing.publish_active(route, bind="127.0.0.1", port=31000, pid=300, process_start_time="300")
    owner, _ = routing.publish_active_with_previous(
        route, bind="127.0.0.1", port=31001, pid=301, process_start_time="301", demote_existing=True,
    )
    monkeypatch.setattr(source_start, "_check_selection", Mock())
    monkeypatch.setattr(source_start, "_publish_selected_route", Mock(return_value=(owner, first)))
    monkeypatch.setattr(lifecycle_hooks, "record_start", Mock())
    monkeypatch.setattr(runtime_version, "record_startup_version", Mock())
    monkeypatch.setattr(relay_recovery, "adopt_relay_after_exit", AsyncMock())

    async def verified_exit(app: Any, *_args: Any, **_kwargs: Any) -> None:
        app.state.cold_recovery_ready = True

    monkeypatch.setattr(bridge_app, "_retire_previous_daemon", verified_exit)
    app = FastAPI()
    app.state.ready = True
    app.state.shutting_down = False
    app.state.session_manager = facade
    app.state.bound_port = owner.port
    app.state.config = SimpleNamespace(bind="127.0.0.1", db_path=str(tmp_path / "bridge.db"))
    app.state.uvicorn_server = SimpleNamespace(started=True, should_exit=False)
    running: asyncio.Task[None] | None = None
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        persist_fence(facade._registry, sid, "deleting")
        db.delete_session(sid, release_ownership=True)
        assert db.get_session(sid) is None
        lock = facade._turn_lock_for(sid)
        async with lock:
            entered = asyncio.Event()
            acquire = lock.acquire

            async def waiting() -> bool:
                entered.set()
                return await acquire()

            monkeypatch.setattr(lock, "acquire", waiting)
            running = asyncio.create_task(source_start.complete_source_start(app, asyncio.Event(), None))
            await asyncio.wait_for(entered.wait(), 2)
            if demoted:
                routing.publish_active(route, bind="127.0.0.1", port=31002, pid=302, process_start_time="302")
        await running
        assert facade._registry.is_ended(sid) is not demoted
        if demoted:
            assert facade._require_record(sid).exact_end_phase == "deleting"
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_cold_recovery_cannot_begin_second_resume_after_demotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import FastAPI
    from zdd import diagnostics, routing
    from agent_bridge import app_supersession, cold_outages

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
    owner = routing.publish_active(tmp_path, bind="127.0.0.1", port=31000, pid=300, process_start_time="300")
    queue = [{"session_id": sid, "state": "interrupted"} for sid in ("first", "second")]
    calls: list[str] = []

    async def resume(sid: str, **_kwargs: Any) -> None:
        calls.append(sid)
        if sid == "first":
            await asyncio.sleep(0)
            routing.publish_active(tmp_path, bind="127.0.0.1", port=31001, pid=301, process_start_time="301")

    manager = SimpleNamespace(
        db=SimpleNamespace(execute_read=lambda _sql: queue),
        is_draining=False, _generation_id="original", resume_session=resume,
        get_session=lambda sid: SimpleNamespace(session_id=sid),
    )
    monkeypatch.setattr(cold_outages, "available", lambda _db: True)
    monkeypatch.setattr(cold_outages, "_confirmed", lambda _row: False)
    monkeypatch.setattr(cold_outages, "_stop_token", lambda *_args: None)
    monkeypatch.setattr(cold_outages, "latest", lambda *_args: {"owner_generation": "before"})
    app = FastAPI()
    app.state.ready = True
    app.state.session_manager = manager
    assert await app_supersession.recover_owned_cold(app, owner, predecessor_exited=True) == 1
    assert calls == ["first"] and not manager.is_draining


@pytest.mark.asyncio
async def test_withdrawing_a_retirement_hold_reschedules_both_drains_after_stopping(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    try:
        sid = "wake-held-durable-queues"
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        facade._registry.enqueue_pending_prompt(sid, "v2 queued", caller_id=None)
        db.enqueue_prompt(sid, "managed queued", time.time())
        direct, managed = Mock(), Mock()
        monkeypatch.setattr(facade, "_schedule_pending_drain", direct)
        monkeypatch.setattr(facade, "_schedule_managed_message_drain", managed)
        async with facade._end_turn_scope(sid):
            with facade._stopping_scope(sid):
                revision = await facade._hold_end_assignment(sid, (f"session:{sid}", "key"))
                assert await facade._withdraw_end_assignment(sid, revision)
                direct.assert_not_called()
                managed.assert_not_called()
            direct.assert_not_called()
            managed.assert_not_called()
        direct.assert_called_once_with(sid)
        managed.assert_called_once_with(sid)
        assert facade._registry.count_pending_prompts(sid) == 1
        assert db.count_pending_prompts(sid) == 1 and transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_post_exit_recovery_can_retry_after_census_exhausts_its_budget(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import end_startup

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid, key = "stopped-preparation-after-exit", "key"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        await facade.stop_session(sid, force=True, reap_host=True, allow_background_recovery=False)
        scope = f"session:{sid}"
        facade.engine._store.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={"launch_id": None})
        assert await facade._hold_end_assignment(sid, (scope, key))
        assert facade._require_record(sid).state is SessionState.STOPPED

        async def late_census(*_args: Any, **_kwargs: Any) -> set[str]:
            await asyncio.sleep(.03)
            return {sid}

        with monkeypatch.context() as patch:
            patch.setattr(end_startup, "startup_end_candidates", late_census)
            assert not await end_startup.recover_startup_end_fences(facade, timeout=.01)
        assert db.exact_end_worktree_held(sid)
        assert await end_startup.recover_startup_end_fences(facade)
        assert not db.exact_end_worktree_held(sid)
        assert facade._require_record(sid).exact_end_phase is None and transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("dormant", [False, True])
async def test_startup_reconciles_pending_receipts_without_attaching_or_waking_a_host(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dormant: bool,
) -> None:
    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid = "uncommitted-receipt-without-host"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        if dormant:
            await before.stop_session(sid, force=True, reap_host=True, allow_background_recovery=False)
        else:
            transport.registrations.pop(sid)
        before._registry.allocate_turn_index(sid, prompt="lost", dedup_key="lost", initial_status="pending_receipt")
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        scheduled = Mock()
        monkeypatch.setattr(after, "_schedule_pending_drain", scheduled)
        monkeypatch.setattr(after, "_schedule_managed_message_drain", scheduled)
        assert after._registry.list_pending_receipt_turns(sid)
        assert await after.reattach_session_hosts() == 0
        assert after._registry.list_pending_receipt_turns(sid) == []
        assert after._registry.peek_next_admitted_turn(sid) is None
        assert transport.launch_calls == 1
        scheduled.assert_not_called()
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True])
async def test_receipt_wait_does_not_change_turns_after_explicit_detach(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, managed: bool,
) -> None:
    from contextvars import ContextVar

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "detach-before-startup-receipt-lock"
    entered, resume = asyncio.Event(), asyncio.Event()
    receipt_scope: ContextVar[bool] = ContextVar("fixture-receipt-scope", default=False)
    task: asyncio.Task[int | None] | None = None

    async def marked_reconciliation() -> int | None:
        token = receipt_scope.set(True)
        try:
            if managed:
                await facade.kick_managed_messages(sid)
                return None
            return await facade.reattach_session_hosts(remote_recovery_timeout=2)
        finally:
            receipt_scope.reset(token)

    try:
        monkeypatch.setattr(facade, "_schedule_pending_drain", Mock())
        monkeypatch.setattr(facade, "_schedule_managed_message_drain", Mock())
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        store = facade._registry
        store.allocate_turn_index(sid, prompt="pending", dedup_key="pending", initial_status="pending_receipt")
        store.allocate_turn_index(sid, prompt="sent", dedup_key="sent", initial_status="dispatched")
        lock = facade._turn_lock_for(sid)
        acquire = lock.acquire

        async def paused_acquire() -> bool:
            if receipt_scope.get():
                entered.set()
                await resume.wait()
            return await acquire()

        monkeypatch.setattr(lock, "acquire", paused_acquire)
        task = asyncio.create_task(marked_reconciliation())
        await asyncio.wait_for(entered.wait(), 1)
        await facade.stop_session(sid, force=True, reap_host=False, allow_background_recovery=False)
        pending = store.list_pending_receipt_turns(sid)
        dispatched = store.list_turns_by_status(sid, "dispatched")
        assert pending and dispatched
        resume.set()
        assert await task == (None if managed else 0)
        assert store.list_pending_receipt_turns(sid) == pending
        assert store.list_turns_by_status(sid, "dispatched") == dispatched
        assert not store.list_turns_by_status(sid, "unknown_interrupted")
        assert sid not in facade._reattach_pending and transport.stop_calls == 0
    finally:
        resume.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_heartbeat_reconciles_startup_turns_before_retrying_blocked_attach(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2.adopted_reconcile import inspect_adopted_hosts_due

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid = "startup-recovery-before-heartbeat-attach"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        before._registry.allocate_turn_index(sid, prompt="sent", dedup_key="old", initial_status="dispatched")
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    attach = AsyncMock(side_effect=_fake_attach)
    monkeypatch.setattr(after.engine._reconciler, "_attach_fn", attach)
    try:
        after.mark_startup_reattach_pending()
        async with after._turn_lock_for(sid):
            assert await after.reattach_session_hosts() == 0
            assert after._registry.list_turns_by_status(sid, "dispatched")
            attach.assert_not_awaited()
        await inspect_adopted_hosts_due(after, budget_seconds=2)
        attach.assert_awaited_once()
        assert not after._registry.list_turns_by_status(sid, "dispatched")
        assert after._registry.list_turns_by_status(sid, "unknown_interrupted")
        assert transport.launch_calls == 1
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_absent_startup_reattach_rolls_back_unbound_local_placement(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    sid, worktree = "unbound-local-startup", "reattach-placement"

    class AbsentHost(_FakeTransport):
        scans = 0

        async def list_registrations(self, session_id: str | None = None) -> list[HostRegistration]:
            assert session_id == sid and db.get_worktree_ownership(worktree) is not None
            self.scans += 1
            return []

    transport = AbsentHost()
    facade, db = reopen_facade(transport)
    try:
        facade._registry.upsert(
            session_id=sid, venue_id=transport.venue_id, cwd=str(tmp_path), secret_hex="00" * 32,
            state=SessionState.STOPPED,
            metadata={"target": {"type": "local", "cwd": str(tmp_path), "worktree_id": worktree}},
        )
        assert await facade.reattach_session_hosts() == 0
        assert transport.scans == 1 and transport.launch_calls == 0
        assert db.get_worktree_ownership(worktree) is None
        row = db.get_session(sid)
        assert row is not None and row["status"] == "stopped"
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_status_legacy_fallback_checks_each_core_index_only_once(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2.facade_ops import session_for_status

    facade, db = reopen_facade(_FakeTransport())
    sid, legacy = "legacy-status", object()
    by_id = Mock(wraps=facade._registry.get)
    by_acp = Mock(wraps=facade._registry.get_by_acp_session_id)
    fallback = Mock(return_value=legacy)
    try:
        monkeypatch.setattr(facade._registry, "get", by_id)
        monkeypatch.setattr(facade._registry, "get_by_acp_session_id", by_acp)
        monkeypatch.setattr(facade.legacy_manager, "get_session", fallback)
        assert session_for_status(facade, sid) is legacy
        by_id.assert_called_once_with(sid)
        by_acp.assert_called_once_with(sid)
        fallback.assert_called_once_with(sid)
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("public_read_first", [False, True])
async def test_dormant_progress_recovers_on_public_read_or_direct_resume(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, public_read_first: bool,
) -> None:
    from fastapi import HTTPException

    from agent_bridge.core_v2 import dormant_progress
    from agent_bridge.routes.sessions import get_session_status

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid = "dormant-progress-after-restart"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        before._registry.update_runtime(
            sid, state=SessionState.STOPPED, launch_id=None, last_acked=0, background_recovery_enabled=False,
        )
        before._registry.merge_metadata(sid, {"progress": {"build": "stale"}})
        before._event_log_for(sid).append("agent_message", {"text": "PROGRESS: build=done"})
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    loop = asyncio.get_running_loop()
    entered, timer = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    read_page = dormant_progress._progress_page

    def held_page(*args: Any, **kwargs: Any) -> Any:
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(3):
            raise TimeoutError("fixture failed to release the progress page")
        return read_page(*args, **kwargs)

    try:
        assert await after.reattach_session_hosts() == 0
        await after.refresh_host_reapable()
        assert sid not in after._progress
        request = cast(Any, SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(session_manager=after))))
        if public_read_first:
            monkeypatch.setattr(dormant_progress, "_progress_page", held_page)
            assert (await get_session_status(sid, request))["progress"] == {"build": "stale"}
            await asyncio.wait_for(entered.wait(), 1)
            tick = loop.call_later(.01, timer.set)
            try:
                with pytest.raises(HTTPException) as absent:
                    await asyncio.wait_for(get_session_status("unrelated-absent-session", request), 1)
                assert absent.value.status_code == 404
                await asyncio.wait_for(timer.wait(), 1)
                assert sid in after.__dict__["_dormant_progress_pending"]
            finally:
                tick.cancel()
                release.set()
            await asyncio.wait_for(asyncio.gather(*after._drain_tasks), 1)
            assert (await get_session_status(sid, request))["progress"] == {"build": "done"}
        assert transport.launch_calls == 1 and transport.stop_calls == 0
        await after.resume_session(sid)
        after._reduce_acp_event(sid, "agent_message", {"text": "PROGRESS: tests=ok"})
        if pending := after.__dict__.get("_startup_history_tasks", {}).get(sid):
            await asyncio.wait_for(asyncio.shield(pending[1]), 1)
        assert (await get_session_status(sid, request))["progress"] == {"build": "done", "tests": "ok"}
        after._reduce_acp_event(sid, "agent_message", {"text": "PROGRESS: build=verified"})
        expected = {"build": "verified", "tests": "ok"}
        assert (await get_session_status(sid, request))["progress"] == expected
        after._flush_meta_patches_sync()
        assert after._require_record(sid).metadata["progress"] == expected
    finally:
        release.set()
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("defer_at", ["none", "turn-lock", "census"])
async def test_startup_marks_dispatched_turn_unknown_without_resuming_dormant_session(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, defer_at: str,
) -> None:
    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid = "dormant-interrupted-startup"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        record = before._require_record(sid)
        before._registry.allocate_turn_index(sid, prompt="sent", dedup_key="old", initial_status="dispatched")
        before._registry.update_runtime(
            sid, state=SessionState.STOPPED, launch_id=record.launch_id, last_acked=0,
            background_recovery_enabled=False,
        )
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        attach = AsyncMock()
        monkeypatch.setattr(after.engine._reconciler, "_attach_fn", attach)
        if defer_at == "turn-lock":
            async with after._turn_lock_for(sid):
                assert await after.reattach_session_hosts() == 0
                assert after._registry.list_turns_by_status(sid, "dispatched")
                assert after.heartbeat_work_pending()
            await after.refresh_host_reapable()
        elif defer_at == "census":
            coordinator = after.engine._coordinator
            run_store = coordinator._run_store

            async def census_busy(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
                if fn.__qualname__ == "startup_receipt_sessions.<locals>.pending":
                    raise sqlite3.OperationalError("fixture: dormant census busy")
                return await run_store(fn, *args, **kwargs)

            with monkeypatch.context() as census:
                census.setattr(coordinator, "_run_store", census_busy)
                assert await after.reattach_session_hosts() == 0
            assert after._registry.list_turns_by_status(sid, "dispatched")
            assert after.heartbeat_work_pending()
            await after.refresh_host_reapable()
        else:
            assert await after.reattach_session_hosts() == 0
        assert not after._registry.list_turns_by_status(sid, "dispatched")
        interrupted, = after._registry.list_turns_by_status(sid, "unknown_interrupted")
        assert interrupted["dedup_key"] == "old"
        assert after._require_record(sid).state is SessionState.STOPPED
        attach.assert_not_awaited()
        assert sid not in after._progress
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("resume_first", [False, True])
async def test_dormant_admitted_turn_recovers_saved_terminal_receipt_without_dispatch(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, resume_first: bool,
) -> None:
    from agent_bridge.core_v2.turn_outcomes import TurnOutcome, bind_turn, retain_turn_outcome

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid = "dormant-admitted-terminal-receipt"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        before._registry.update_runtime(
            sid, state=SessionState.STOPPED, launch_id=None, last_acked=0, background_recovery_enabled=False,
        )
        index, _ = before._registry.allocate_turn_index(sid, prompt="never replay", initial_status="admitted")
        binding = bind_turn(before._registry, sid, index)
        assert binding is not None
        retain_turn_outcome(db, sid, index, binding, TurnOutcome("interrupted", "saved outcome", "", "cancelled"))
    finally:
        await before.shutdown_core_v2()
        db.close()

    after, db = reopen_facade(transport)
    sent = AsyncMock(side_effect=AssertionError("terminal turn dispatched again"))
    monkeypatch.setattr(_FakeDriver, "run_turn", sent)
    try:
        if resume_first:
            async with after._turn_lock_for(sid):
                assert await after.reattach_session_hosts() == 0
                assert after._registry.list_turns_by_status(sid, "admitted")
            await after.resume_session(sid)
            await asyncio.sleep(0)
        else:
            assert await after.reattach_session_hosts() == 0
            assert after._require_record(sid).state is SessionState.STOPPED
            assert transport.launch_calls == 1
        finished, = after._registry.list_turns_by_status(sid, "interrupted")
        assert finished["turn_index"] == index
        assert not after._registry.list_turns_by_status(sid, "admitted")
        assert (db.get_turn(sid, index) or {})["response_text"] == "saved outcome"
        sent.assert_not_awaited()
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_startup_receipt_writer_is_nonblocking_and_keeps_custody_after_cancellation(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import startup_receipt_io
    from agent_bridge.core_v2.end_startup import mark_startup_receipt_debt, reattach_admission, reconcile_startup_receipts
    from agent_bridge.core_v2.turn_outcomes import TurnOutcome, bind_turn, retain_turn_outcome

    facade, db = reopen_facade(_FakeTransport())
    sid, other = "startup-recovery-writer", "unrelated-reader"
    loop = asyncio.get_running_loop()
    entered, timer = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    commit = startup_receipt_io._commit_receipt_batch

    def hold_write(
        owner: CoreV2SessionFacade, db: Database | None, writer: sqlite3.Connection, admit: Callable[[], bool],
    ) -> bool:
        def held() -> bool:
            if not admit():
                return False
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(3):
                raise TimeoutError("fixture failed to release the admitted recovery writer")
            return True

        return commit(owner, db, writer, held)

    worker: asyncio.Task[bool] | None = None
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        other_dir = tmp_path / "other"
        other_dir.mkdir()
        await facade.start_session(session_id=other, cwd=str(other_dir))
        index, _ = facade._registry.allocate_turn_index(sid, prompt="already final", initial_status="admitted")
        binding = bind_turn(facade._registry, sid, index)
        assert binding is not None
        retain_turn_outcome(db, sid, index, binding, TurnOutcome("completed", "saved", "", "end_turn"))
        record = facade._require_record(sid)
        mark_startup_receipt_debt(facade, [record])

        async def reconcile() -> bool:
            async with reattach_admission(facade, record, timeout=1) as allowed:
                assert allowed
                return await reconcile_startup_receipts(
                    facade, record, restore_progress=False, timeout=.5, is_current=lambda: True,
                )

        with closing(sqlite3.connect(facade._registry._db_path, isolation_level=None, timeout=0)) as busy:
            busy.execute("BEGIN IMMEDIATE")
            assert not await asyncio.wait_for(reconcile(), 1)
            assert facade._registry.list_turns_by_status(sid, "admitted")
            busy.rollback()

        monkeypatch.setattr(startup_receipt_io, "_commit_receipt_batch", hold_write)
        worker = asyncio.create_task(reconcile())
        await asyncio.wait_for(entered.wait(), 1)
        loop.call_later(.01, timer.set)
        await asyncio.wait_for(timer.wait(), .25)
        assert facade.get_session(other) is not None
        worker.cancel()
        await asyncio.sleep(0)
        assert not worker.done() and facade._turn_lock_for(sid).locked()
        assert facade.engine._store.read_reattach_admission(f"session:{sid}") is not None
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, 2)
        assert not facade._turn_lock_for(sid).locked()
        assert facade.engine._store.read_reattach_admission(f"session:{sid}") is None
        completed, = facade._registry.list_turns_by_status(sid, "completed")
        assert completed["turn_index"] == index
    finally:
        release.set()
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_startup_receipt_staging_does_not_hold_the_routing_lock_or_commit_after_cutover(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from zdd import diagnostics, routing

    from agent_bridge.core_v2.end_startup import mark_startup_receipt_debt, reconcile_startup_receipts
    from agent_bridge.core_v2.turn_outcomes import TurnOutcome, bind_turn, retain_turn_outcome

    facade, db = reopen_facade(_FakeTransport())
    sid = "staged-before-route-cutover"
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    write = facade._registry._write_turn_status

    def stage(conn: sqlite3.Connection, session_id: str, index: int, status: str) -> bool:
        updated = write(conn, session_id, index, status)
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(3):
            raise TimeoutError("fixture failed to release the staged recovery writer")
        return updated

    recovery: asyncio.Task[bool] | None = None
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        index, _ = facade._registry.allocate_turn_index(sid, prompt="turn already completed", initial_status="admitted")
        binding = bind_turn(facade._registry, sid, index)
        assert binding is not None
        retain_turn_outcome(db, sid, index, binding, TurnOutcome("completed", "saved", "", "end_turn"))
        record = facade._require_record(sid)
        mark_startup_receipt_debt(facade, [record])
        monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
        route = tmp_path / "synthetic-route"
        previous = routing.publish_active(route, bind="127.0.0.1", port=9281, pid=os.getpid())
        facade.engine._store.end_writer_route = route
        facade.engine._store.end_writer_port = previous.port
        monkeypatch.setattr(facade._registry, "_write_turn_status", stage)
        recovery = asyncio.create_task(reconcile_startup_receipts(
            facade, record, restore_progress=False, timeout=1.5, is_current=lambda: True,
        ))
        await asyncio.wait_for(entered.wait(), 1)
        successor, _ = await asyncio.wait_for(asyncio.to_thread(
            routing.publish_active_with_previous_guarded, route, bind="127.0.0.1", port=9282, pid=os.getpid(),
            expected_active=previous, lock_deadline=time.monotonic() + .25,
        ), 1)
        assert not recovery.done() and successor.generation > previous.generation
        release.set()
        assert not await asyncio.wait_for(recovery, 1)
        prior, = facade._registry.list_turns_by_status(sid, "admitted")
        assert prior["turn_index"] == index
        assert sid in facade.__dict__["_startup_receipt_debt"]
        assert (db.get_turn(sid, index) or {})["response_text"] == "saved"
    finally:
        release.set()
        if recovery is not None:
            await asyncio.gather(recovery, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_unknown_receipt_reporting_never_holds_route_admission_or_writes_history(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    from zdd import diagnostics, routing

    from agent_bridge.core_v2 import startup_history
    from agent_bridge.core_v2.end_startup import mark_startup_receipt_debt, reconcile_startup_receipts

    facade, db = reopen_facade(_FakeTransport())
    sid = "unknown-diagnostics-after-settlement"
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    messages: list[tuple[int, str]] = []

    def report(_message: str, count: int, session_id: str) -> None:
        messages.append((count, session_id))
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(3):
            raise TimeoutError("fixture failed to release the diagnostic logger")

    worker: asyncio.Task[None] | None = None
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        for prompt in ("first delivered", "second delivered"):
            facade._registry.allocate_turn_index(sid, prompt=prompt, initial_status="dispatched")
        record = facade._require_record(sid)
        mark_startup_receipt_debt(facade, [record])
        journal = facade._event_log_for(sid)
        append = Mock(side_effect=AssertionError("recovery diagnostics must not write the journal"))
        monkeypatch.setattr(journal, "append", append)
        monkeypatch.setattr(startup_history, "log", SimpleNamespace(info=report))
        monkeypatch.setattr(startup_history, "_PAGE_TIMEOUT", 2)
        monkeypatch.setattr(diagnostics, "process_start_time", lambda pid: str(pid))
        route = tmp_path / "synthetic-route"
        previous = routing.publish_active(route, bind="127.0.0.1", port=9281, pid=os.getpid())
        facade.engine._store.end_writer_route = route
        facade.engine._store.end_writer_port = previous.port
        assert await reconcile_startup_receipts(
            facade, record, restore_progress=False, timeout=1, is_current=lambda: True,
        )
        worker = facade.__dict__["_startup_history_tasks"][sid][1]
        await asyncio.wait_for(entered.wait(), 1)
        assert len(facade._registry.list_turns_by_status(sid, "unknown_interrupted")) == 2
        assert sid not in facade.__dict__["_startup_receipt_debt"] and not facade._turn_lock_for(sid).locked()
        successor, _ = await asyncio.wait_for(asyncio.to_thread(
            routing.publish_active_with_previous_guarded, route, bind="127.0.0.1", port=9282, pid=os.getpid(),
            expected_active=previous, lock_deadline=time.monotonic() + .25,
        ), 1)
        assert not worker.done() and successor.generation > previous.generation
        release.set()
        await asyncio.wait_for(worker, 1)
        assert messages == [(2, sid)]
        append.assert_not_called()
    finally:
        release.set()
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("initial", ["dispatched", "admitted"])
@pytest.mark.parametrize("other_pending", [False, True])
async def test_startup_receipt_recovery_does_not_override_an_outcome_written_after_census(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: str, other_pending: bool,
) -> None:
    from agent_bridge.core_v2 import startup_receipt_io
    from agent_bridge.core_v2.end_startup import mark_startup_receipt_debt, reconcile_startup_receipts
    from agent_bridge.core_v2.turn_outcomes import TurnOutcome, bind_turn, retain_turn_outcome

    facade, db = reopen_facade(_FakeTransport())
    sid = "late-terminal-receipt"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        index, _ = facade._registry.allocate_turn_index(sid, prompt="sent", initial_status=initial)
        if other_pending:
            facade._registry.allocate_turn_index(sid, prompt="no committed receipt", initial_status="pending_receipt")
        binding = bind_turn(facade._registry, sid, index)
        assert binding is not None
        record = facade._require_record(sid)
        mark_startup_receipt_debt(facade, [record])
        apply = startup_receipt_io._apply_receipts

        def late_receipt(*args: Any, **kwargs: Any) -> bool:
            retain_turn_outcome(db, sid, index, binding, TurnOutcome("completed", "late proof", "", "end_turn"))
            return apply(*args, **kwargs)

        async def reconcile() -> bool:
            return await reconcile_startup_receipts(
                facade, record, restore_progress=False, timeout=1, is_current=lambda: True,
            )

        with monkeypatch.context() as patch:
            patch.setattr(startup_receipt_io, "_apply_receipts", late_receipt)
            assert not await reconcile()
        prior, = facade._registry.list_turns_by_status(sid, initial)
        assert prior["turn_index"] == index
        assert bool(facade._registry.list_pending_receipt_turns(sid)) == other_pending
        assert await reconcile()
        finished, = facade._registry.list_turns_by_status(sid, "completed")
        assert finished["turn_index"] == index
        assert not facade._registry.list_turns_by_status(sid, "unknown_interrupted")
        assert not facade._registry.list_pending_receipt_turns(sid)
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["publish", "stale", "timeout"])
@pytest.mark.parametrize("cached", [False, True])
async def test_retained_progress_pages_cannot_delay_authoritative_receipt_settlement(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, cached: bool,
) -> None:
    from agent_bridge.core_v2 import dormant_progress, startup_history
    from agent_bridge.core_v2.end_startup import mark_startup_receipt_debt, reconcile_startup_receipts
    from agent_bridge.core_v2.turn_outcomes import TurnOutcome, bind_turn, retain_turn_outcome

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid = "paged-startup-progress"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        index, _ = before._registry.allocate_turn_index(sid, prompt="already complete", initial_status="admitted")
        binding = bind_turn(before._registry, sid, index)
        assert binding is not None
        retain_turn_outcome(db, sid, index, binding, TurnOutcome("completed", "saved", "", "end_turn"))
        for event_id in range(1000, 1130):
            db.append_event(sid, event_id, "agent_message", {"text": "PROGRESS: build=working"}, time.time())
        db.append_event(sid, 1130, "agent_message", {"text": "PROGRESS: build=done"}, time.time())
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    loop = asyncio.get_running_loop()
    entered, timer = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    page = dormant_progress._progress_page
    cursors: list[int] = []

    def wait_on_first_page(cursor: int) -> None:
        cursors.append(cursor)
        if len(cursors) == 1:
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(3):
                raise TimeoutError("fixture failed to release retained history")

    def delayed_page(db: Database, sid: str, cursor: int, head: int) -> tuple[int, dict[str, str]]:
        wait_on_first_page(cursor)
        return page(db, sid, cursor, head)

    projection: asyncio.Task[None] | None = None
    try:
        if mode == "timeout":
            monkeypatch.setattr(startup_history, "_PAGE_TIMEOUT", .1)
        if cached:
            log = after._event_log_for(sid)
            snapshot = log.snapshot_window_with_floor

            def delayed_window(*, after: int, limit: int, durable: bool = False) -> Any:
                if limit > 0:
                    assert limit <= 128
                    wait_on_first_page(after)
                return snapshot(after=after, limit=limit, durable=durable)

            monkeypatch.setattr(log, "snapshot_window_with_floor", delayed_window)
            monkeypatch.setattr(log, "get_events", lambda *_a: pytest.fail("unbounded cached history copy"))
        else:
            monkeypatch.setattr(startup_history, "_progress_page", delayed_page)
        record = after._require_record(sid)
        mark_startup_receipt_debt(after, [record])
        assert await asyncio.wait_for(reconcile_startup_receipts(
            after, record, restore_progress=True, timeout=.5, is_current=lambda: True,
        ), 1)
        projection = after.__dict__["_startup_history_tasks"][sid][1]
        await asyncio.wait_for(entered.wait(), 1)
        loop.call_later(.01, timer.set)
        await asyncio.wait_for(timer.wait(), .25)
        completed, = after._registry.list_turns_by_status(sid, "completed")
        assert completed["turn_index"] == index and not after._turn_lock_for(sid).locked()
        assert sid not in after.__dict__["_startup_receipt_debt"] and sid not in after._progress
        if mode == "stale":
            after._stop_seqs()[sid] = after._stop_seqs().get(sid, 0) + 1
        if mode == "publish":
            after._progress[sid] = {"new": "live"}
        if mode != "timeout":
            release.set()
        await asyncio.wait_for(asyncio.shield(projection), 1)
        if mode == "publish":
            assert len(cursors) >= 2
            assert after._progress[sid] == {"build": "done", "new": "live"}
        else:
            assert sid not in after._progress
    finally:
        release.set()
        if projection is not None:
            await asyncio.gather(projection, return_exceptions=True)
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("local_turn_busy", [False, True])
async def test_startup_reconciles_pending_receipts_only_before_retirement_can_take_admission(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local_turn_busy: bool,
) -> None:
    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    sid, key = "receipt-release-boundary", "end-key"
    scope, alternate = f"session:{sid}", f"unkeyed-end:{sid}"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        before._registry.allocate_turn_index(sid, prompt="uncommitted", dedup_key="lost", initial_status="pending_receipt")
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        store = after.engine._store
        store.acquire(scope=scope, dedup_key=key, kind="end-stop", payload={})
        pending = after._registry.list_pending_receipt_turns(sid)
        assert pending
        observed_at_retirement = []
        finish = store.finish_reattach_admission

        def finish_then_retire(**kwargs: Any) -> bool:
            released = finish(**kwargs)
            if released:
                assert store.reserve_end_preparation(
                    scope=scope, alternate=alternate, dedup_key=key, owner="retirement",
                )
                persist_fence(after._registry, sid, "stopping", receipt=(scope, key))
                observed_at_retirement.append(after._registry.list_pending_receipt_turns(sid))
            return released

        monkeypatch.setattr(store, "finish_reattach_admission", finish_then_retire)
        async with AsyncExitStack() as stack:
            if local_turn_busy:
                await stack.enter_async_context(after._turn_lock_for(sid))
            assert await after.reattach_session_hosts() == int(not local_turn_busy)
        expected = pending if local_turn_busy else []
        assert observed_at_retirement == [expected]
        assert after._registry.list_pending_receipt_turns(sid) == expected
        assert after._end_assignment_held(sid)
        assert transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("platform", "venue", "custody"), [
    ("win32", "ssh:fixture", None),
    ("darwin", "container:fixture", None),
    ("win32", "ssh:fixture", "hold"),
    ("darwin", "ssh:fixture", "preparation"),
])
async def test_retained_remote_heartbeat_without_linux_stop_preparer(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str, venue: str, custody: str | None,
) -> None:
    from agent_bridge import adopted_turn
    from agent_bridge.core_v2 import stop_forward_custody
    from agent_bridge.core_v2.adopted_reconcile import inspect_adopted_hosts_due

    transport = _FakeTransport(venue)
    before, db = reopen_facade(transport)
    sid = "retained-remote"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        launch = before._require_record(sid).launch_id
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        monkeypatch.setattr(stop_forward_custody, "sys", SimpleNamespace(platform=platform))
        monkeypatch.setattr(
            stop_forward_custody, "_portable_machine_id", lambda: "d195ad32-5bcf-4999-97f9-3d3f0b970812",
        )
        monkeypatch.setattr(stop_forward_custody, "capture_stop_preparer", lambda: None)
        monkeypatch.setattr(adopted_turn, "backed_off", lambda _: False)
        opened = AsyncMock(side_effect=OSError("temporarily offline"), wraps=transport.open_tunnel)
        monkeypatch.setattr(transport, "open_tunnel", opened)
        assert await after.reattach_session_hosts() == 0
        opened.assert_awaited_once()
        assert sid in after._reattach_pending
        opened.reset_mock(side_effect=True)
        store = after.engine._store
        if custody == "hold":
            assert persist_fence(after._registry, sid, "stopping") > 0
        if custody == "preparation":
            scope = f"session:{sid}"
            store.acquire(scope=scope, dedup_key="key", kind="end-stop", payload={"launch_id": launch})
            assert store.reserve_end_preparation(
                scope=scope, alternate=f"unkeyed-end:{sid}", dedup_key="key", owner="unknown",
            )
        await inspect_adopted_hosts_due(after, budget_seconds=1)
        if custody is None:
            opened.assert_awaited_once()
            actor = after.engine.get_actor(sid)
            assert actor is not None and actor.driver is not None
        else:
            opened.assert_not_awaited()
            assert sid in after._reattach_pending
        assert store.read_reattach_admission(f"session:{sid}") is None
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


def test_linux_preparer_can_prove_custody_as_container_init(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_bridge.core_v2 import stop_forward_custody as custody
    from agent_bridge.core_v2.local_driver_transport import _ProcTicksState

    monkeypatch.setattr(custody, "os", SimpleNamespace(getpid=lambda: 1))
    monkeypatch.setattr(custody, "_namespace", lambda: "pid:[40]")
    monkeypatch.setattr(custody, "_read_local_boot_id", lambda: "d195ad32-5bcf-4999-97f9-3d3f0b970812")
    probe = Mock(return_value=(_ProcTicksState.PRESENT, 50))
    monkeypatch.setattr(custody, "_probe_proc_start_ticks", probe)
    birth = custody.capture_stop_preparer()
    assert birth is not None and birth["pid"] == 1
    assert not custody.stop_preparer_absent(birth)
    probe.return_value = (_ProcTicksState.PRESENT, 51)
    assert custody.stop_preparer_absent(birth)
    monkeypatch.setattr(custody, "_namespace", lambda: "pid:[41]")
    assert not custody.stop_preparer_absent(birth)


@pytest.mark.parametrize("same_machine", [True, False])
def test_portable_reattach_owner_survives_rename_without_authorizing_foreign_liveness(
    monkeypatch: pytest.MonkeyPatch, same_machine: bool,
) -> None:
    import socket

    import psutil

    from agent_bridge.core_v2 import stop_forward_custody as custody

    machine = "d195ad32-5bcf-4999-97f9-3d3f0b970812"
    monkeypatch.setattr(custody, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(custody, "_portable_machine_id", lambda: machine)
    monkeypatch.setattr(socket, "gethostname", lambda: "old-name")
    birth = custody.capture_reattach_owner("ssh:fixture")
    assert birth is not None
    monkeypatch.setattr(socket, "gethostname", lambda: "new-name")
    if not same_machine:
        monkeypatch.setattr(custody, "_portable_machine_id", lambda: "83fd4f6c-b37f-4ab4-91d1-1b272ea3883e")
    process = Mock(side_effect=psutil.NoSuchProcess(cast(int, birth["pid"])))
    monkeypatch.setattr(psutil, "Process", process)
    assert custody.reattach_owner_absent(birth) is same_machine
    assert process.call_count == int(same_machine)


@pytest.mark.asyncio
async def test_heartbeat_batches_retirement_lookup_without_withholding_unrelated_attach(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2.adopted_reconcile import inspect_adopted_hosts_due

    transport = _FakeTransport("ssh:fixture")
    held, healthy = "held-heartbeat", "healthy-heartbeat"
    before, db = reopen_facade(transport)
    try:
        for sid in (held, healthy):
            workspace = tmp_path / sid
            workspace.mkdir()
            await before.start_session(session_id=sid, cwd=str(workspace))
        store = before.engine._store
        store.acquire(scope=f"session:{held}", dedup_key="key", kind="end-stop", payload={})
        assert store.reserve_end_preparation(
            scope=f"session:{held}", alternate=f"unkeyed-end:{held}", dedup_key="key", owner="unknown",
        )
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        after.mark_startup_reattach_pending()
        store = after.engine._store
        census = Mock(wraps=store.pending_end_preparation_scopes)
        monkeypatch.setattr(store, "pending_end_preparation_scopes", census)
        opened = AsyncMock(wraps=transport.open_tunnel)
        monkeypatch.setattr(transport, "open_tunnel", opened)
        await inspect_adopted_hosts_due(after, budget_seconds=1)
        census.assert_called_once()
        assert set(census.call_args.args[0]) == {
            f"{scope}:{sid}" for sid in (held, healthy) for scope in ("session", "unkeyed-end")
        }
        opened.assert_awaited_once_with(transport.registrations[healthy])
        assert after.engine.get_actor(held) is None and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_startup_skips_inert_rows_and_releases_a_failed_admission_worker(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.committed_cleanup import run_held
    from agent_bridge.core_v2 import end_startup

    inert, broken, healthy = "inert-startup", "broken-admission", "healthy-reattach"
    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    try:
        for sid in (inert, broken, healthy):
            workspace = tmp_path / sid
            workspace.mkdir()
            await before.start_session(session_id=sid, cwd=str(workspace))
        await before.stop_session(inert, force=True, reap_host=True, allow_background_recovery=False)
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        store = after.engine._store
        admit = store.reserve_reattach_admission
        queried: list[str] = []

        def reserve(**kwargs: Any) -> bool:
            scope = str(kwargs["scope"])
            queried.append(scope)
            won = admit(**kwargs)
            if scope == f"session:{broken}":
                assert won
                raise OSError("fixture: admission wrapper failed after writing")
            return won

        async def reservation_boundary(step: Any, label: str) -> tuple[Any, bool]:
            if label == "exact-reattach-admission":
                return await step(), False
            return await run_held(step, label)

        monkeypatch.setattr(store, "reserve_reattach_admission", reserve)
        monkeypatch.setattr(end_startup, "run_held", reservation_boundary)
        opened = AsyncMock(wraps=transport.open_tunnel)
        monkeypatch.setattr(transport, "open_tunnel", opened)
        assert await asyncio.wait_for(after.reattach_session_hosts(remote_recovery_timeout=3), 1.5) == 1
        assert set(queried) == {f"session:{broken}", f"session:{healthy}"}
        assert store.read_reattach_admission(f"session:{broken}") is None
        opened.assert_awaited_once_with(transport.registrations[healthy])
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stall_at", ["hold", "census"])
async def test_native_deadline_outlives_the_shielded_caller_without_dispatching(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stall_at: str,
) -> None:
    from agent_bridge import managed_exact_end

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()
    retain = facade._retain_end_worktree
    normal_timeout = managed_exact_end._END_TIMEOUT_SECONDS
    ending = None
    observers = AsyncExitStack()

    def retain_after_timeout(sid: str, *, receipt: tuple[str, str] | None = None) -> int:
        loop.call_soon_threadsafe(entered.set)
        if not release.wait(3):
            raise TimeoutError("fixture failed to release retained work")
        return retain(sid, receipt=receipt)

    async def settled() -> None:
        while facade.engine._coordinator.has_pending_end_stop():
            await asyncio.sleep(.01)

    try:
        session = await facade.start_session(session_id="expired-native-end", cwd=str(tmp_path))
        sid = session.session_id
        await _bind_running_incumbent(facade, sid, observers)
        monkeypatch.setattr(managed_exact_end, "_END_TIMEOUT_SECONDS", .4)
        if stall_at == "hold":
            monkeypatch.setattr(facade, "_retain_end_worktree", retain_after_timeout)
        else:
            normal_list = transport.list_registrations_for_end

            async def list_after_timeout(session_id: str) -> list[HostRegistration]:
                entered.set()
                await asyncio.to_thread(release.wait, 3)
                return await normal_list(session_id)

            monkeypatch.setattr(transport, "list_registrations_for_end", list_after_timeout)
        ending = asyncio.create_task(facade.end_session_exact_v2(sid, f"acp-{sid}"))
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(RuntimeError, match="native_end_unconfirmed"):
            await ending
        assert facade.exact_end_cutover_blocked()
        release.set()
        await asyncio.wait_for(settled(), 2)
        assert transport.stop_calls == 0 and sid in transport.registrations
        assert not facade.exact_end_cutover_blocked()
        monkeypatch.setattr(managed_exact_end, "_END_TIMEOUT_SECONDS", normal_timeout)
        resumed = await facade.end_session_exact_v2(sid, f"acp-{sid}")
        assert resumed.session_id == sid and transport.stop_calls == 1
    finally:
        release.set()
        if ending is not None:
            await asyncio.gather(ending, return_exceptions=True)
        await facade.shutdown_core_v2()
        await observers.aclose()
        db.close()


@pytest.mark.asyncio
async def test_caller_cannot_inject_internal_end_fence_metadata(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    facade, db = reopen_facade(transport := _FakeTransport())
    try:
        view = await facade.start_session(
            session_id="metadata-collision", cwd=str(tmp_path),
            metadata={"exact_end_transport_fence": {"phase": "deleting"}},
        )
        record = facade._require_record(view.session_id)
        assert record.exact_end_phase is None and not facade.exact_end_cutover_blocked()
        assert "exact_end_transport_fence" not in record.metadata and transport.launch_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_stalled_retirement_does_not_prevent_healthy_startup_reattachment(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    held, healthy = "stalled-retirement", "healthy-candidate"
    try:
        for sid in (held, healthy):
            cwd = tmp_path / sid
            cwd.mkdir()
            await before.start_session(session_id=sid, cwd=str(cwd))
        persist_fence(before._registry, held, "stopping")
    finally:
        await before.shutdown_core_v2()
        db.close()

    after, db = reopen_facade(transport)
    try:
        lock = after._turn_lock_for(held)
        async with lock:
            reattached = await asyncio.wait_for(after.reattach_session_hosts(remote_recovery_timeout=.3), 1)
            assert reattached == 1
        assert after._require_record(held).exact_end_phase == "stopping"
        assert after.engine.get_actor(held) is None and after.engine.get_actor(healthy) is not None
        assert transport.launch_calls == 2 and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_exact_end_key_can_retry_after_passive_attach_settles(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    try:
        session = await facade.start_session(session_id="paused-ensure", cwd=str(tmp_path))
        sid = session.session_id
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        async with actor._ensure_lock:
            with pytest.raises(SessionBusyError, match="lifecycle_in_progress"):
                await facade.end_session(sid, force=True, dedup_key="same-key")
        prior = facade.engine._store.get(scope=f"session:{sid}", dedup_key="same-key")
        assert prior is not None and prior.status.value == "pending" and prior.result is None
        assert transport.stop_calls == 0
        ended = await facade.end_session(sid, force=True, dedup_key="same-key")
        assert ended.status.value == "ended" and transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_exact_end_settles_the_owned_forward_before_probing_its_saved_witness(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import stop_forward_custody

    forward_live = True
    cleanup_count = 0

    class FailedClose(_FakeTransport):
        async def stop_exact_host(
            self, reg: HostRegistration, *, before_dispatch: Callable[[], Awaitable[None]],
        ) -> bool:
            await before_dispatch()
            await self.stop_host(reg)
            return False

        def stop_forward_witness(self, sid: str) -> dict[str, object]:
            return {"fixture": sid}

        async def confirm_end_absence(self, sid: str, original: HostRegistration) -> bool:
            nonlocal forward_live, cleanup_count
            assert sid == original.session_id and forward_live
            forward_live = False
            cleanup_count += 1
            return True

    transport = FailedClose()
    facade, db = reopen_facade(transport)
    try:
        session = await facade.start_session(session_id="retained-control-forward", cwd=str(tmp_path))
        sid = session.session_id
        monkeypatch.setattr(stop_forward_custody, "stop_forward_absent", lambda _: not forward_live)
        async with AsyncExitStack() as observers:
            await _bind_running_incumbent(facade, sid, observers)
            with pytest.raises(TransportUnavailableError, match="stop was not confirmed"):
                await facade.end_session(sid)
        assert db.exact_end_worktree_held(sid)
        ended = await facade.end_session(sid)
        assert ended.status.value == "ended" and transport.stop_calls == cleanup_count == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.parametrize("kind", ["windows_job", "windows_single_job"])
def test_root_exit_cannot_settle_an_unqualified_job(
    monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    from zdd import process_exit

    from agent_bridge.core_v2 import stop_forward_custody

    root_pid, proxy_pid, birth = 4321, 4322, "133802969600000000"
    absent = Mock(side_effect=lambda pid, _: pid == root_pid)
    monkeypatch.setattr(process_exit, "observe_original_exit", absent)
    assert absent(root_pid, birth) and not absent(proxy_pid, birth)
    absent.reset_mock()
    assert not stop_forward_custody.stop_forward_absent({kind: [root_pid, birth]})
    absent.assert_not_called()


@pytest.mark.asyncio
async def test_real_zero_turn_sweep_keeps_original_idle_timestamp_through_admission(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    try:
        session = await facade.start_session(session_id="aged-orphan", cwd=str(tmp_path))
        sid = session.session_id
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        facade.legacy_manager._idle_reap_ttl_seconds = 10
        now = time.time()
        facade._registry._conn.execute(
            "UPDATE v2_sessions SET updated_at=? WHERE session_id=?", (now - 100, sid),
        )
        async with _running_incumbent() as incumbent:
            cast(Any, actor.driver).acp_client = incumbent
            assert await facade.sweep_idle_sessions(now=now) == 1
        assert facade._registry.is_ended(sid) and transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_internal_stop_receipt_can_retry_after_extra_registration_drains(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    class Ambiguous(_FakeTransport):
        extra: HostRegistration | None = None

        async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
            registrations = await super().list_registrations_for_end(session_id)
            return registrations + ([self.extra] if self.extra is not None else [])

    transport = Ambiguous()
    facade, db = reopen_facade(transport)
    try:
        session = await facade.start_session(session_id="ambiguous-original", cwd=str(tmp_path))
        sid = session.session_id
        transport.extra = HostRegistration(sid, "draining-extra", 42099, 50099)
        with pytest.raises(TransportUnavailableError, match="registration-ambiguous"):
            await facade.end_session(sid)
        assert transport.stop_calls == 0
        transport.extra = None
        async with AsyncExitStack() as observers:
            await _bind_running_incumbent(facade, sid, observers)
            result = await facade.end_session(sid)
        assert result.status.value == "ended" and transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_committed", [False, True])
async def test_failed_legacy_hold_clears_only_the_provably_uncommitted_new_fence(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, legacy_committed: bool,
) -> None:
    facade, db = reopen_facade(transport := _FakeTransport())
    try:
        session = await facade.start_session(session_id="failed-legacy-hold", cwd=str(tmp_path))
        sid = session.session_id
        original_retain = db.retain_worktree_for_exact_end

        def fail_around_commit(session_id: str, *, revision: int | None = None) -> int:
            if legacy_committed:
                original_retain(session_id, revision=revision)
            raise OSError("fixture: legacy hold returned an error")

        monkeypatch.setattr(db, "retain_worktree_for_exact_end", fail_around_commit)
        async with AsyncExitStack() as observers:
            await _bind_running_incumbent(facade, sid, observers)
            with pytest.raises(TransportUnavailableError, match="assignment-unconfirmed"):
                await facade.end_session(sid)
        assert db.exact_end_worktree_held(sid) == legacy_committed
        assert (facade._require_record(sid).exact_end_phase == "stopping") == legacy_committed
        assert transport.stop_calls == 0 and sid in transport.registrations
        if not legacy_committed:
            assert (await facade.resume_session(sid, drain=False)).status.value == "idle"
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_startup_skips_the_failed_retirement_record_but_reattaches_an_unrelated_session(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2 import end_retirement

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    try:
        for sid in ("uncertain-retirement", "ordinary-startup"):
            cwd = tmp_path / sid
            cwd.mkdir()
            await before.start_session(session_id=sid, cwd=str(cwd))
        persist_fence(before._registry, "uncertain-retirement", "stopping")
    finally:
        await before.shutdown_core_v2()
        db.close()

    after, db = reopen_facade(transport)
    try:
        monkeypatch.setattr(end_retirement, "read_fence", Mock(side_effect=OSError("fixture: read failed")))
        after.mark_startup_reattach_pending()
        assert await after.reattach_session_hosts() == 1
        assert after._require_record("uncertain-retirement").exact_end_phase == "stopping"
        assert after.engine.get_actor("uncertain-retirement") is None
        assert after.engine.get_actor("ordinary-startup") is not None
        assert transport.launch_calls == 2 and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["invalid-json", "missing-revision"])
async def test_unqualified_fence_keeps_custody_without_blocking_healthy_startup(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, damage: str,
) -> None:
    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    held, healthy = "unreadable-retirement", "healthy-startup"
    try:
        for sid in (held, healthy):
            cwd = tmp_path / sid
            cwd.mkdir()
            await before.start_session(session_id=sid, cwd=str(cwd))
        assert db.reserve_worktree_ownership("retained", held, now=time.time())
        before._retain_end_worktree(held, receipt=(f"session:{held}", "original"))
        raw = before._registry._conn.execute(
            "SELECT metadata_json FROM v2_sessions WHERE session_id=?", (held,),
        ).fetchone()[0]
        damaged = raw[:-1]
        if damage == "missing-revision":
            payload = json.loads(raw)
            del payload["exact_end_transport_fence"]["revision"]
            damaged = json.dumps(payload)
        before._registry._conn.execute(
            "UPDATE v2_sessions SET metadata_json=? WHERE session_id=?", (damaged, held),
        )
    finally:
        await before.shutdown_core_v2()
        db.close()

    after, db = reopen_facade(transport)
    try:
        after.mark_startup_reattach_pending()
        assert await after.reattach_session_hosts() == 1
        assert after._require_record(held).exact_end_phase == "unqualified"
        assert after.engine.get_actor(held) is None and after.engine.get_actor(healthy) is not None
        assert db.exact_end_worktree_held(held) and after.exact_end_cutover_blocked()
        with pytest.raises(PlacementAdmissionError, match="Finish the exact end"):
            await after.resume_session(held)
        with pytest.raises(ValueError, match="unqualified retirement metadata"):
            after._registry.merge_metadata(held, {"name": "do not replace damaged evidence"})
        retained = after._registry._conn.execute(
            "SELECT metadata_json FROM v2_sessions WHERE session_id=?", (held,),
        ).fetchone()[0]
        assert retained == damaged and transport.launch_calls == 2 and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_guarded_recovery_timeout_keeps_one_worker_and_its_turn_lock(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
) -> None:
    from contextlib import contextmanager

    from agent_bridge.core_v2.end_startup import drain_startup_end_workers, wait_startup_end_record

    facade, db = reopen_facade(_FakeTransport())
    sid, key = "guarded-worker-timeout", "pending"
    scope = f"session:{sid}"
    entered, release = threading.Event(), threading.Event()
    calls = 0

    @contextmanager
    def guard() -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            assert release.wait(3), "guarded database write never settled"
        yield

    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        facade.engine._store.acquire(scope=scope, dedup_key=key, kind="end-stop")
        facade._retain_end_worktree(sid, receipt=(scope, key))
        record = facade._require_record(sid)
        facade._exact_end_recovery_guard = guard
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(wait_startup_end_record(facade, record, timeout=.1), 1)
        assert entered.is_set() and facade._turn_lock_for(sid).locked() and calls == 1
        with pytest.raises(TimeoutError):
            await wait_startup_end_record(facade, record, timeout=.05)
        assert calls == 1
        release.set()
        await asyncio.wait_for(drain_startup_end_workers(facade), 1)
        assert not facade._turn_lock_for(sid).locked()
        assert not db.exact_end_worktree_held(sid) and facade._require_record(sid).exact_end_phase is None
    finally:
        release.set()
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["hold", "reserve"])
async def test_startup_releases_late_reattach_admission_without_attaching(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    from agent_bridge.core_v2.end_startup import drain_startup_end_workers

    transport = _FakeTransport()
    before, db = reopen_facade(transport)
    try:
        session = await before.start_session(session_id="lookup-takes-budget", cwd=str(tmp_path))
        sid = session.session_id
    finally:
        await before.shutdown_core_v2()
        db.close()

    after, db = reopen_facade(transport)
    entered, release = threading.Event(), threading.Event()
    try:
        store = after.engine._store

        def delayed(fn: Callable[..., bool]) -> Callable[..., bool]:
            def wait(*args: Any, **kwargs: Any) -> bool:
                entered.set()
                assert release.wait(3), "late admission was never released"
                return fn(*args, **kwargs)

            return wait

        if stage == "hold":
            monkeypatch.setattr(after, "_end_assignment_held", delayed(after._end_assignment_held))
        else:
            monkeypatch.setattr(store, "reserve_reattach_admission", delayed(store.reserve_reattach_admission))
        monkeypatch.setattr(transport, "open_tunnel", AsyncMock(side_effect=AssertionError("too late")))
        assert await asyncio.wait_for(after.reattach_session_hosts(remote_recovery_timeout=.15), 1) == 0
        assert entered.is_set() and not release.is_set()
        release.set()
        await asyncio.wait_for(drain_startup_end_workers(after), 1)
        assert store.read_reattach_admission(f"session:{sid}") is None
        assert after.engine.get_actor(sid) is None
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        release.set()
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("late_subscriber", [False, True])
async def test_transport_confirmed_absence_rechecks_idle_before_local_teardown(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path,
    late_subscriber: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class AbsentAtTransport(_FakeTransport):
        on_absence: Callable[[], None] | None = None

        async def stop_exact_host(
            self, reg: HostRegistration, *, before_dispatch: Callable[[], Awaitable[None]],
        ) -> bool:
            self.registrations.pop(reg.session_id)
            if self.on_absence is not None:
                self.on_absence()
            return True

    transport = AbsentAtTransport()
    facade, db = reopen_facade(transport)
    try:
        session = await facade.start_session(session_id="absent-at-transport", cwd=str(tmp_path))
        sid = session.session_id
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        closing = actor._close_local_connection

        async def close_with_hold() -> None:
            assert db.exact_end_worktree_held(sid)
            await closing()

        async with _running_incumbent() as incumbent:
            cast(Any, actor.driver).acp_client = incumbent
            if late_subscriber:
                transport.on_absence = lambda: facade.add_subscriber(sid)
                with pytest.raises(ValueError, match="native_end_not_idle"):
                    await facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True)
                assert actor.snapshot().state is SessionState.IDLE and actor.driver is not None
            else:
                monkeypatch.setattr(actor, "_close_local_connection", close_with_hold)
                result = await facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True)
                assert result.session_id == sid
        assert not db.exact_end_worktree_held(sid) and transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["confirmed", "absence-unavailable", "cold-absence-unavailable", "identity-unavailable"])
async def test_preupgrade_launch_can_be_ended_only_after_an_exact_ordinary_reap(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, evidence: str,
) -> None:
    from agent_bridge.core_v2.session_lineage import retained_launch_birth

    confirmed = not evidence.endswith("absence-unavailable")

    class BirthEvidence(_FakeTransport):
        async def confirm_end_absence(self, sid: str, reg: HostRegistration) -> bool:
            assert (reg.launch_id, reg.host_pid, reg.boot_id, reg.pidns) == (
                original.launch_id, original.host_pid, original.boot_id, original.pidns,
            )
            return confirmed and await super().confirm_end_absence(sid, reg)

    sid = "preupgrade-ordinary-reap"
    transport = BirthEvidence()
    facade, db = reopen_facade(transport)
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        original = transport.registrations[sid]
        facade._registry._conn.execute("DELETE FROM v2_verified_launch_births WHERE session_id=?", (sid,))
    finally:
        await facade.shutdown_core_v2()
        db.close()

    facade, db = reopen_facade(transport)
    try:
        record = facade._require_record(sid)
        if evidence.startswith("cold-"):
            cold = await facade._ensure_actor_for_record(record)
            assert cold._registration is None and cold.snapshot().launch_id == original.launch_id
        else:
            assert await facade.reattach_session_hosts() == 1
        assert retained_launch_birth(facade._registry, record, original.launch_id) is None
        assert db.reserve_worktree_ownership("preupgrade-held", sid, now=time.time())
        if evidence == "identity-unavailable":
            actor = facade.engine.get_actor(sid)
            assert actor is not None
            original = replace(original, host_start_ticks=None, pidns=None)
            actor._registration = transport.registrations[sid] = original
            with pytest.raises(SessionBusyError, match="retirement_proof_unconfirmed"):
                await facade.stop_session(sid, reap_host=True, dedup_key="ordinary-reap")
            assert transport.stop_calls == 0 and facade._require_record(sid).launch_id == original.launch_id
            assert db.get_worktree_ownership("preupgrade-held") is not None
            return
        if not confirmed:
            with pytest.raises(SessionBusyError, match="retirement_proof_unconfirmed"):
                await facade.stop_session(sid, reap_host=True, dedup_key="ordinary-reap")
            assert facade._require_record(sid).launch_id == original.launch_id
            assert retained_launch_birth(facade._registry, record, original.launch_id) is None
            assert db.get_worktree_ownership("preupgrade-held") is not None
            confirmed = True
        assert (await facade.stop_session(sid, reap_host=True, dedup_key="ordinary-reap")).status.value == "stopped"
        assert retained_launch_birth(facade._registry, record, original.launch_id) == replace(original, remote_port=0)
        assert transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()

    facade, db = reopen_facade(transport)
    try:
        assert (await facade.end_session(sid, force=True, dedup_key="delete")).status.value == "ended"
        assert transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
@pytest.mark.parametrize("idle", [False, True])
async def test_idle_end_uses_cached_registration_for_read_only_absence(
    reopen_facade: Callable[[_FakeTransport], tuple[CoreV2SessionFacade, Database]],
    tmp_path: Path, confirmed: bool, idle: bool,
) -> None:
    class CachedIdentity(_FakeTransport):
        probes: list[HostRegistration]

        def __init__(self) -> None:
            super().__init__()
            self.probes = []

        async def confirm_end_absence(self, sid: str, original: HostRegistration) -> bool:
            self.probes.append(original)
            return confirmed

    transport = CachedIdentity()
    facade, db = reopen_facade(transport)
    try:
        session = await facade.start_session(session_id="retired-host-identity", cwd=str(tmp_path))
        sid = session.session_id
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        original = transport.registrations.pop(sid)
        await actor.on_child_exit(0)
        facade._sync_record(actor.snapshot(), background_recovery_enabled=False)
        end = facade.end_session_if_idle if idle else facade.end_session
        if confirmed:
            assert (await end(sid, dedup_key="cached-birth")).status.value == "ended"
        else:
            with pytest.raises(TransportUnavailableError, match="stop-unconfirmed"):
                await end(sid, dedup_key="cached-birth")
            assert facade._registry.get(sid) is not None
        assert transport.probes == [original] and transport.stop_calls == 0
    finally:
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
