"""Exact retirement keeps its admission and custody boundaries across races."""

from __future__ import annotations

import asyncio
import os
import hashlib
import json
import shlex
import sys
import threading
import time
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from test_core_v2_driver_transport import _FakeRemoteTransport, _list_json
from test_core_v2_end_retirement import reopen_facade as _reopen_facade
from test_core_v2_routes import _bind_running_incumbent, _FakeDriver, _FakeTransport, _FakeTunnel, _running_incumbent

from agent_bridge.core_v2.actor import SessionActor, SessionState
from agent_bridge.core_v2.end_retirement import persist_fence
from agent_bridge.core_v2.reconciler import ConnectedHost, ReconcileOutcome, ReconcileResult
from agent_bridge.core_v2.session_view import canonical_payload_hash
from agent_bridge.core_v2.transports import HostRegistration, TransportUnavailableError
from agent_bridge.native_send_admission import NativeSendBusy, NativeSendPrompt
from agent_bridge.session_host import far_side_client, far_side_v2
from agent_bridge.session_manager import SessionBusyError
from agent_bridge.session_prompts import SessionStoppingError

reopen_facade = _reopen_facade


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
async def test_null_launch_binding_survives_failed_listing_and_cannot_follow_resume(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, restart: bool,
) -> None:
    from agent_bridge.core_v2.operations import end_binding_scope

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid, key = "retained-null-launch", "bound-before-listing"
    scope = f"session:{sid}"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        original = transport.registrations[sid].launch_id
        await facade.stop_session(sid, force=True, reap_host=True, allow_background_recovery=False)
        listing = transport.list_registrations_for_end
        monkeypatch.setattr(transport, "list_registrations_for_end", AsyncMock(
            side_effect=TransportUnavailableError("fixture: strict listing unavailable"),
        ))
        with pytest.raises(TransportUnavailableError, match="strict listing unavailable"):
            await facade.end_session(sid, dedup_key=key)
        binding = facade.engine._store.get(scope=end_binding_scope(scope), dedup_key=key)
        assert binding is not None and binding.result is not None
        assert binding.result["launch_id"] is None and binding.result["lineage"] == original
        monkeypatch.setattr(transport, "list_registrations_for_end", listing)
        if restart:
            await facade.shutdown_core_v2()
            db.close()
            facade, db = reopen_facade(transport)
            assert facade.engine.get_actor(sid) is None
            ended = await facade.end_session(sid, dedup_key=key)
            assert ended.status.value == "ended"
        else:
            await facade.resume_session(sid)
            assert transport.registrations[sid].launch_id != original
            with pytest.raises(TransportUnavailableError, match="target-unconfirmed|launch-changed"):
                await facade.end_session(sid, dedup_key=key)
            assert not facade._registry.is_ended(sid)
        assert transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("retained_birth", [False, True])
async def test_empty_listing_does_not_replace_retained_process_absence_proof(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, retained_birth: bool,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "stopped-with-history"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        launch = transport.registrations[sid].launch_id
        await facade.stop_session(sid, force=True, reap_host=True, allow_background_recovery=False)
        if not retained_birth:
            facade._registry._conn.execute("DELETE FROM v2_verified_launch_births WHERE session_id=?", (sid,))
        confirm = AsyncMock(return_value=False)
        monkeypatch.setattr(transport, "confirm_end_absence", confirm)
        with pytest.raises(TransportUnavailableError, match="retained-process-unconfirmed"):
            await facade.end_session(sid, force=True, dedup_key="prove-the-original")
        if retained_birth:
            confirm.assert_awaited_once()
            assert confirm.await_args is not None and confirm.await_args.args[1].launch_id == launch
        else:
            confirm.assert_not_awaited()
        assert transport.stop_calls == 1 and not facade._registry.is_ended(sid)
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_exact_admission_never_enables_ordinary_reap_for_inflight_ensure(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    entered, finish_ensure, checking, finish_check = (asyncio.Event() for _ in range(4))
    tasks: list[asyncio.Task[Any]] = []
    try:
        sid = "ensure-during-exact"
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        await actor._close_local_connection()
        actor._state = SessionState.DISCONNECTED
        reconcile = actor._reconciler.reconcile_once
        run_store = actor._coordinator._run_store
        store = actor._coordinator._store

        async def hold_ensure(*args: Any, **kwargs: Any) -> Any:
            entered.set()
            await finish_ensure.wait()
            return await reconcile(*args, **kwargs)

        async def refuse_exact(fn: Any, *args: Any, **kwargs: Any) -> Any:
            if fn == store.competing_end_witnesses:
                checking.set()
                await finish_check.wait()
                raise TransportUnavailableError("fixture refused admission")
            return await run_store(fn, *args, **kwargs)

        monkeypatch.setattr(actor._reconciler, "reconcile_once", hold_ensure)
        monkeypatch.setattr(actor._coordinator, "_run_store", refuse_exact)
        tasks.append(ensuring := asyncio.create_task(actor.ensure()))
        await asyncio.wait_for(entered.wait(), 2)
        tasks.append(ending := asyncio.create_task(actor._stop_for_end(
            dedup_key=None, launch_id=actor.snapshot().launch_id, admit=lambda: None,
        )))
        await asyncio.wait_for(checking.wait(), 2)
        assert actor.is_stopping
        finish_ensure.set()
        assert (await asyncio.wait_for(ensuring, 2)).state is SessionState.IDLE
        finish_check.set()
        with pytest.raises(TransportUnavailableError, match="refused admission"):
            await ending
        assert transport.stop_calls == 0 and sid in transport.registrations
    finally:
        finish_ensure.set()
        finish_check.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_key_cannot_follow_resume_during_stop_receipt_lookup(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    try:
        sid = "replace-during-exact"
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        original = transport.registrations[sid]
        attempt = facade._has_end_stop_witness

        async def replace_after_replay(*args: Any, **kwargs: Any) -> bool:
            result = await attempt(*args, **kwargs)
            if not facade._is_stopping(sid):
                replacement = replace(original, launch_id="replacement")
                transport.registrations[sid] = replacement
                actor._registration, actor._launch_id = replacement, replacement.launch_id
                facade._sync_record(actor.snapshot())
            return cast(bool, result)

        monkeypatch.setattr(facade, "_has_end_stop_witness", replace_after_replay)
        with pytest.raises(TransportUnavailableError, match="launch-changed"):
            await facade.end_session(sid, force=True, dedup_key="old-end")
        assert facade.engine._store.get(scope=f"session:{sid}", dedup_key="old-end") is None
        assert transport.stop_calls == 0 and sid in transport.registrations
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("change_at", ["after_busy", "binding_lookup"])
async def test_busy_disconnected_idle_end_reserves_the_original_launch(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change_at: str,
) -> None:
    from agent_bridge.core_v2.operations import end_binding_scope

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid, key = "busy-disconnected-end", "original"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        await actor._close_local_connection()
        actor._state = SessionState.DISCONNECTED
        facade._sync_record(actor.snapshot())
        original = transport.registrations[sid]
        replacement = replace(original, launch_id="replacement")
        coordinator = facade.engine._coordinator
        store = coordinator._store

        def resume_replacement() -> None:
            transport.registrations[sid] = replacement
            actor._registration, actor._launch_id = replacement, replacement.launch_id
            facade._sync_record(actor.snapshot())

        if change_at == "after_busy":
            with pytest.raises(SessionBusyError, match="hosted_activity_unavailable"):
                await facade.end_session_if_idle(sid, dedup_key=key)
            resume_replacement()
        else:
            run_store = coordinator._run_store

            async def replace_during_lookup(fn: Any, *args: Any, **kwargs: Any) -> Any:
                result = await run_store(fn, *args, **kwargs)
                if fn == store.get and kwargs.get("scope") == f"session:{sid}":
                    resume_replacement()
                return result

            monkeypatch.setattr(coordinator, "_run_store", replace_during_lookup)
            with pytest.raises(TransportUnavailableError, match="target-unconfirmed"):
                await facade.end_session_if_idle(sid, dedup_key=key)
        binding = store.get(scope=end_binding_scope(f"session:{sid}"), dedup_key=key)
        assert binding is not None and binding.result is not None
        assert binding.result["launch_id"] == original.launch_id
        with pytest.raises(TransportUnavailableError, match="target-unconfirmed"):
            await facade.end_session_if_idle(sid, dedup_key=key)
        assert transport.stop_calls == 0 and transport.registrations[sid] == replacement
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_read_only_venue_can_end_an_absent_host_but_cannot_stop_a_live_host(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Census(_FakeTransport):
        async def confirm_end_absence(self, sid: str, original: HostRegistration) -> bool:
            return original.session_id == sid and sid not in self.registrations

    transport = Census()
    monkeypatch.setattr(transport, "stop_exact_host", None)
    facade, db = reopen_facade(transport)
    sid, key = "read-only-venue", "original"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        retain = Mock(wraps=facade._retain_end_worktree)
        monkeypatch.setattr(facade, "_retain_end_worktree", retain)
        with pytest.raises(TransportUnavailableError, match="exact-stop-unavailable"):
            await facade.end_session(sid, force=True, dedup_key=key)
        retain.assert_not_called()
        assert not db.exact_end_worktree_held(sid)
        assert transport.stop_calls == 0 and sid in transport.registrations
        transport.registrations.pop(sid)
        await actor.on_child_exit(0)
        facade._sync_record(actor.snapshot(), background_recovery_enabled=False)
        ended = await facade.end_session_if_idle(sid, dedup_key=key)
        assert ended.status.value == "ended" and transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_passive_reconnect_resumes_when_undispatched_hold_withdraws(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    entered, cancelled, finish_cancel, parked = (asyncio.Event() for _ in range(4))
    sid = "held-passive-reconnect"
    holding: asyncio.Task[int] | None = None
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = cast(SessionActor | None, facade.engine.get_actor(sid))
        assert actor is not None
        launch = actor.snapshot().launch_id
        listing = transport.list_registrations
        wait_for_release = actor._end_retirement_released.wait
        opened = AsyncMock(wraps=transport.open_tunnel)
        attached = AsyncMock(wraps=actor._reconciler._attach_fn)
        reads = 0

        async def delayed_retry(session_id: str | None = None) -> list[HostRegistration]:
            nonlocal reads
            reads += 1
            if reads == 1:
                raise TransportUnavailableError("fixture: temporary disconnect")
            if reads == 2:
                entered.set()
                try:
                    await finish_cancel.wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    await finish_cancel.wait()
                    raise
            return await listing(session_id)

        async def waiting() -> bool:
            parked.set()
            return await wait_for_release()

        async def retry_now(_seconds: float) -> None:
            await asyncio.sleep(0)

        monkeypatch.setattr(transport, "list_registrations", delayed_retry)
        monkeypatch.setattr(transport, "open_tunnel", opened)
        monkeypatch.setattr(actor._reconciler, "_attach_fn", attached)
        monkeypatch.setattr(actor, "_sleep_fn", retry_now)
        monkeypatch.setattr(actor._end_retirement_released, "wait", waiting)
        await actor.on_disconnect()
        await asyncio.wait_for(entered.wait(), 2)
        worker = actor._reconnect_task
        assert worker is not None
        holding = asyncio.create_task(
            facade._hold_end_assignment(sid, (f"session:{sid}", "original")),
        )
        await asyncio.wait_for(cancelled.wait(), 2)
        assert not holding.done() and facade._require_record(sid).exact_end_phase is None
        finish_cancel.set()
        revision = await asyncio.wait_for(holding, 2)
        await asyncio.wait_for(parked.wait(), 2)
        assert actor.driver is None and not worker.done() and reads == 2
        opened.assert_not_awaited()
        attached.assert_not_awaited()
        await facade._withdraw_end_assignment(sid, revision)
        await asyncio.wait_for(worker, 2)
        assert actor.snapshot().launch_id == launch and actor.driver is not None
        opened.assert_awaited_once()
        attached.assert_awaited_once()
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        finish_cancel.set()
        if holding is not None:
            await asyncio.gather(holding, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("close_failure", [False, True])
async def test_reconnect_cancellation_closes_a_probe_result_not_yet_adopted(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, close_failure: bool,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "lost-probe-handoff"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        original = transport.registrations[sid]
        tunnel = _FakeTunnel(original.remote_port)
        close_tunnel = AsyncMock(
            side_effect=[OSError("close refused"), None] if close_failure else None,
        )
        close_client = AsyncMock()
        monkeypatch.setattr(tunnel, "close", close_tunnel)
        connected = ConnectedHost(original, tunnel, SimpleNamespace(aclose=close_client))

        async def lose_handoff(*_args: Any, **_kwargs: Any) -> ReconcileResult:
            worker = actor._reconnect_task
            assert worker is not None
            asyncio.get_running_loop().call_soon(worker.cancel)
            return ReconcileResult(ReconcileOutcome.RECONNECTED, connected, original)

        monkeypatch.setattr(actor._reconciler, "wait_and_reconnect", lose_handoff)
        await actor.on_disconnect()
        worker = actor._reconnect_task
        assert worker is not None
        with pytest.raises(asyncio.CancelledError):
            await worker
        assert actor.driver is None
        close_client.assert_awaited_once()
        close_tunnel.assert_awaited_once()
        if close_failure:
            assert actor._unclosed_reconnects == {id(connected): (connected, None)}
            await actor._close_local_connection()
            assert close_tunnel.await_count == 2 and close_client.await_count == 1
        assert not actor._unclosed_reconnects
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("close_failure", [False, True])
async def test_stop_joins_reconnect_adoption_and_settles_its_forward(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, close_failure: bool,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    adopting, close_started, finish_close = (asyncio.Event() for _ in range(3))
    sid = "held-adoption"
    ending: asyncio.Task[Any] | None = None
    close_calls = 0
    candidates: list[ConnectedHost] = []

    class HeldDriver(_FakeDriver):
        async def connect(self, *, adopt: bool = False) -> str:
            assert adopt
            adopting.set()
            await asyncio.Event().wait()
            raise AssertionError("an uncommitted adoption escaped")

        async def close(self) -> None:
            nonlocal close_calls
            close_calls += 1
            if close_calls == 1:
                close_started.set()
                await finish_close.wait()
                if close_failure:
                    raise OSError("fixture: adoption close refused")
            await super().close()

    def driver_factory(connected: ConnectedHost) -> HeldDriver:
        candidates.append(connected)
        return HeldDriver(connected, facade._registry)

    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        monkeypatch.setattr(actor, "_driver_factory", driver_factory)
        await actor.on_disconnect()
        await asyncio.wait_for(adopting.wait(), 2)
        assert len(candidates) == 1 and actor.driver is None
        ending = asyncio.create_task(actor.stop())
        await asyncio.wait_for(close_started.wait(), 2)
        assert not ending.done() and transport.stop_calls == 0
        finish_close.set()
        assert (await asyncio.wait_for(ending, 2)).state is SessionState.STOPPED
        assert close_calls == (2 if close_failure else 1)
        assert candidates[0]._client_closed and candidates[0]._tunnel_closed
        assert transport.stop_calls == 1 and not actor._unclosed_reconnects
    finally:
        finish_close.set()
        if ending is not None:
            await asyncio.gather(ending, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_failed_adoption_settles_the_same_candidate_before_opening_another_forward(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "retry-adoption-close"
    backing_off, retry = asyncio.Event(), asyncio.Event()
    candidates: list[ConnectedHost] = []
    closes = 0

    class RetryDriver(_FakeDriver):
        async def connect(self, *, adopt: bool = False) -> str:
            assert adopt
            if self.connected is candidates[0]:
                raise OSError("first adoption refused")
            return await super().connect(adopt=adopt)

        async def close(self) -> None:
            nonlocal closes
            if self.connected is candidates[0]:
                closes += 1
                if closes == 1:
                    raise OSError("first candidate close refused")
            await super().close()

    def driver_factory(connected: ConnectedHost) -> RetryDriver:
        if candidates:
            assert candidates[0]._client_closed and candidates[0]._tunnel_closed
        candidates.append(connected)
        return RetryDriver(connected, facade._registry)

    async def backoff(_delay: float) -> None:
        backing_off.set()
        await retry.wait()

    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        monkeypatch.setattr(actor, "_driver_factory", driver_factory)
        monkeypatch.setattr(actor, "_sleep_fn", backoff)
        await actor.on_disconnect()
        await asyncio.wait_for(backing_off.wait(), 2)
        assert len(candidates) == 1 and closes == 1 and actor.driver is None
        assert actor._unclosed_reconnects
        retry.set()
        worker = actor._reconnect_task
        assert worker is not None
        await asyncio.wait_for(worker, 2)
        assert len(candidates) == 2 and closes == 2 and actor.driver is not None
        assert not actor._unclosed_reconnects and transport.stop_calls == 0
    finally:
        retry.set()
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("passive", [False, True])
async def test_stale_attachment_retains_failed_close_before_any_new_discovery(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, passive: bool,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "stale-birth-forward"
    entered, finish = asyncio.Event(), asyncio.Event()
    attaching: asyncio.Task[Any] | None = None
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        await actor.detach()
        original = transport.registrations[sid]
        tunnel = _FakeTunnel(original.remote_port)
        close = AsyncMock(side_effect=[OSError("close refused"), OSError("close still pending"), None])
        monkeypatch.setattr(tunnel, "close", close)
        candidate = ConnectedHost(original, tunnel, SimpleNamespace(aclose=AsyncMock()))

        async def hold_birth(reg: HostRegistration) -> HostRegistration:
            entered.set()
            await finish.wait()
            return reg

        discover = AsyncMock(side_effect=[
            ReconcileResult(ReconcileOutcome.RECONNECTED, candidate, original),
            ReconcileResult(ReconcileOutcome.ATTACH_REFUSED),
        ])
        monkeypatch.setattr(actor, "_remember_launch_birth", hold_birth)
        monkeypatch.setattr(actor._reconciler, "reconcile_once", discover)
        attach = actor.try_reattach if passive else actor.ensure
        attaching = asyncio.create_task(attach())
        await asyncio.wait_for(entered.wait(), 2)
        await actor.detach()
        finish.set()
        with pytest.raises(OSError, match="close refused"):
            await attaching
        assert actor._unclosed_reconnects == {id(candidate): (candidate, None)}
        with pytest.raises(OSError, match="close still pending"):
            await attach()
        discover.assert_awaited_once()
        if passive:
            assert await attach() is None
        else:
            with pytest.raises(RuntimeError, match="attach refused"):
                await attach()
        assert close.await_count == 3 and discover.await_count == 2 and not actor._unclosed_reconnects
        assert transport.launch_calls == 1 and transport.stop_calls == 0
    finally:
        finish.set()
        if attaching is not None:
            await asyncio.gather(attaching, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_empty_restart_listing_cannot_prove_a_known_launch_absent(
    reopen_facade: Any, tmp_path: Path,
) -> None:
    class LegacyCensus(_FakeTransport):
        async def launch(self, **kwargs: Any) -> HostRegistration:
            original = await super().launch(**kwargs)
            legacy = replace(original, host_start_ticks=None, boot_id=None, pidns=None)
            self.registrations[legacy.session_id] = legacy
            return legacy

    transport = LegacyCensus()
    before, db = reopen_facade(transport)
    sid = "unverified-original-host"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        transport.registrations.pop(sid)
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        with pytest.raises(TransportUnavailableError, match="original-registration-unconfirmed"):
            await after.end_session(sid, force=True, dedup_key="original")
        assert db.get_worktree_ownership("retained") is not None and transport.stop_calls == 0
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_exact_end_after_restart_can_prove_the_original_launch_birth_absent(
    reopen_facade: Any, tmp_path: Path,
) -> None:
    class BirthCensus(_FakeTransport):
        async def launch(self, **kwargs: Any) -> HostRegistration:
            original = await super().launch(**kwargs)
            verified = replace(
                original, host_start_ticks=200, boot_id="12345678-4321-1234-3421-123456789abc",
                pidns="pid:[1234]",
            )
            self.registrations[verified.session_id] = verified
            return verified

        async def confirm_end_absence(self, sid: str, original: HostRegistration) -> bool:
            return original == replace(birth, remote_port=0) and sid not in self.registrations

    transport = BirthCensus()
    before, db = reopen_facade(transport)
    sid = "verified-launch-birth"
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        birth = transport.registrations.pop(sid)
        actor = before.engine.get_actor(sid)
        assert actor is not None
        await actor.on_child_exit(0)
        before._sync_record(actor.snapshot(), background_recovery_enabled=False)
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        ended = await after.end_session(sid, force=True, dedup_key="original")
        assert ended.status.value == "ended" and transport.stop_calls == 0
        assert db.get_worktree_ownership("retained") is None
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_exact_end_hold_parks_queued_actor_work_until_withdrawal(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "queue-hold"
    entered, finish = asyncio.Event(), asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        driver = actor.driver
        run = driver.run_turn
        dispatched: list[str] = []

        async def held_turn(prompt: str, **kwargs: Any) -> Any:
            dispatched.append(prompt)
            if prompt == "first":
                entered.set()
                await finish.wait()
            return await run(prompt, **kwargs)

        async def queued() -> None:
            while not actor._queue:
                await asyncio.sleep(0)

        monkeypatch.setattr(driver, "run_turn", held_turn)
        tasks.append(first := asyncio.create_task(actor.submit("first")))
        await asyncio.wait_for(entered.wait(), 2)
        tasks.append(second := asyncio.create_task(actor.submit("second")))
        await asyncio.wait_for(queued(), 2)
        revision = await facade._hold_end_assignment(sid, (f"session:{sid}", "key"))
        finish.set()
        await asyncio.wait_for(first, 2)
        assert not second.done() and dispatched == ["first"]
        await facade._withdraw_end_assignment(sid, revision)
        await asyncio.wait_for(second, 2)
        assert dispatched == ["first", "second"]
    finally:
        finish.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
async def test_idle_end_does_not_change_an_unsettled_turn_receipt(
    reopen_facade: Any, tmp_path: Path, native: bool,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "unsettled-turn-receipt"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        facade._registry.allocate_turn_index(
            sid, prompt="synthetic", dedup_key="unsettled", initial_status="pending_receipt",
        )
        pending = facade._registry.list_pending_receipt_turns(sid)
        if native:
            with pytest.raises(ValueError, match="native_end_not_idle"):
                await facade.end_session_exact_v2(sid, f"acp-{sid}", if_idle=True)
        else:
            with pytest.raises(SessionBusyError):
                await facade.end_session_if_idle(sid, dedup_key="request")
        assert pending and facade._registry.list_pending_receipt_turns(sid) == pending
        assert transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("valid_native", [False, True])
async def test_refused_non_idle_native_end_does_not_change_pending_receipts(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, valid_native: bool,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "non-idle-pending-receipts"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        facade._registry.allocate_turn_index(
            sid, prompt="synthetic", dedup_key="pending", initial_status="pending_receipt",
        )
        pending = facade._registry.list_pending_receipt_turns(sid)
        if valid_native:
            monkeypatch.setattr(transport, "list_registrations_for_end", AsyncMock(
                side_effect=TransportUnavailableError("unreadable original venue"),
            ))
            with pytest.raises(RuntimeError, match="native_end_unconfirmed"):
                await facade.end_session_exact_v2(sid, f"acp-{sid}")
        else:
            with pytest.raises(ValueError, match="expected_native_mismatch"):
                await facade.end_session_exact_v2(sid, "different-native")
        assert pending and facade._registry.list_pending_receipt_turns(sid) == pending
        assert transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt_fence", [False, True])
async def test_restart_with_retirement_hold_replays_receipt_but_refuses_new_prompts(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt_fence: bool,
) -> None:
    class LostStopReply(_FakeTransport):
        async def stop_exact_host(
            self, reg: HostRegistration, *, before_dispatch: Callable[..., Awaitable[Any]],
        ) -> bool:
            await before_dispatch()
            return False

    transport = LostStopReply()
    before, db = reopen_facade(transport)
    sid, prompt, key = "held-admission-restart", "synthetic receipt", "existing"
    native_request = NativeSendPrompt(
        invocation_key="native-receipt", expected_native_session_id=f"acp-{sid}", prompt=prompt,
    )
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        native_receipt = await before.submit_native_bound_prompt_v2(sid, native_request)
        await before.wait_turn(sid)
        original_turn, _ = before._registry.allocate_turn_index(
            sid, prompt=prompt, dedup_key=key,
            payload_hash=canonical_payload_hash({"prompt": prompt}),
        )
        with pytest.raises(TransportUnavailableError, match="stop was not confirmed"):
            await before.end_session(sid, force=True, dedup_key="retire")
        assert db.exact_end_worktree_held(sid)
        if corrupt_fence:
            row = before._registry._conn.execute(
                "SELECT metadata_json FROM v2_sessions WHERE session_id=?", (sid,),
            ).fetchone()
            payload = json.loads(row["metadata_json"])
            del payload["exact_end_transport_fence"]["revision"]
            before._registry._conn.execute(
                "UPDATE v2_sessions SET metadata_json=? WHERE session_id=?",
                (json.dumps(payload), sid),
            )
    finally:
        await before.shutdown_core_v2()
        db.close()
    after, db = reopen_facade(transport)
    try:
        actor_construction = AsyncMock(side_effect=AssertionError("must not construct the actor"))
        monkeypatch.setattr(after, "_ensure_actor_for_record", actor_construction)
        turn_count = after._require_record(sid).turn_count
        replay = await after.submit_or_queue_prompt(sid, prompt, dedup_key=key)
        assert replay["turn_index"] == original_turn and not replay["queued"]
        assert await after.submit_prompt(sid, prompt, dedup_key=key) == original_turn
        assert await after.submit_native_bound_prompt_v2(sid, native_request) == native_receipt
        with pytest.raises(SessionStoppingError, match="session_stopping"):
            await after.submit_or_queue_prompt(sid, "new work", dedup_key="new")
        with pytest.raises(SessionStoppingError, match="session_stopping"):
            await after.submit_prompt(sid, "new work", dedup_key="new")
        with pytest.raises(NativeSendBusy, match="native_session_retiring"):
            await after.submit_native_bound_prompt_v2(
                sid, native_request.model_copy(update={"invocation_key": "new-native"}),
            )
        actor_construction.assert_not_awaited()
        assert after._registry.count_pending_prompts(sid) == 0
        assert after._require_record(sid).turn_count == turn_count
    finally:
        await after.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_regular_end_replays_with_an_admitted_turn_but_idle_end_still_refuses(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "queued-replay-end"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        settle = AsyncMock(side_effect=[False, True])
        monkeypatch.setattr(facade.engine._reconciler, "settle_retained_tunnels", settle)
        async with AsyncExitStack() as observers:
            await _bind_running_incumbent(facade, sid, observers)
            facade._registry.allocate_turn_index(sid, prompt="queued but not dispatched")
            with pytest.raises(TransportUnavailableError, match="hosted-forward-cleanup-pending"):
                await facade.end_session(sid)
        assert db.exact_end_worktree_held(sid)
        assert facade._registry.peek_next_admitted_turn(sid) is not None
        with pytest.raises(SessionBusyError):
            await facade.end_session_if_idle(sid)
        ended = await facade.end_session(sid)
        assert ended.status.value == "ended" and transport.stop_calls == 1
        assert db.get_worktree_ownership("retained") is None
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_venue_and_assignment_remain_until_relay_cleanup_succeeds(
    reopen_facade: Any, tmp_path: Path,
) -> None:
    from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    sid = "relay-cleanup-end"
    venue = DriverRemoteVenueTransport(
        _FakeRemoteTransport(boundary="container"), venue_id="fixture", child_argv=["copilot"],
    )
    close_relay = AsyncMock(side_effect=[OSError("relay close refused"), None])
    relay = Mock(stop=close_relay)
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        facade._transports[sid] = venue
        venue._relays["fixture"] = relay
        async with AsyncExitStack() as observers:
            await _bind_running_incumbent(facade, sid, observers)
            with pytest.raises(TransportUnavailableError, match="relay-cleanup-unconfirmed"):
                await facade.end_session(sid)
        assert facade._transports[sid] is venue and db.exact_end_worktree_held(sid)
        assert relay in venue._unclosed_relays
        ended = await facade.end_session(sid)
        assert ended.status.value == "ended" and transport.stop_calls == 1
        assert close_relay.await_count == 2 and not venue._unclosed_relays
        assert sid not in facade._transports and db.get_worktree_ownership("retained") is None
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_read", ["listing", "absence"])
async def test_cached_absence_error_allows_same_end_key_to_retry(
    reopen_facade: Any, tmp_path: Path, failing_read: str,
) -> None:
    class FlakyCensus(_FakeTransport):
        reads = 0
        failing = False

        async def list_registrations_for_end(self, session_id: str) -> list[HostRegistration]:
            self.reads += 1
            if self.failing and failing_read == "listing" and self.reads == 2:
                raise OSError("fixture: unreadable census")
            return await super().list_registrations_for_end(session_id)

        async def confirm_end_absence(self, _sid: str, original: HostRegistration) -> bool:
            if self.failing and failing_read == "absence":
                raise TransportUnavailableError("fixture: unreadable absence")
            return original.session_id not in self.registrations

    transport = FlakyCensus()
    facade, db = reopen_facade(transport)
    try:
        sid = "cached-census"
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        transport.registrations.pop(sid)
        await actor.on_child_exit(0)
        facade._sync_record(actor.snapshot(), background_recovery_enabled=False)
        transport.failing = True
        with pytest.raises(TransportUnavailableError, match="unreadable"):
            await facade.end_session_if_idle(sid, dedup_key="retry-me")
        receipt = facade.engine._store.get(scope=f"session:{sid}", dedup_key="retry-me")
        assert receipt is not None and receipt.status.value == "pending" and receipt.result is None
        transport.failing = False
        ended = await facade.end_session_if_idle(sid, dedup_key="retry-me")
        assert ended.status.value == "ended"
        assert transport.stop_calls == 0
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stall_at", ["witness", "before_prove", "demoted", "demoted-after-reply"])
async def test_expired_authenticated_handshake_keeps_queue_and_withdraws_unsent_attempt(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stall_at: str,
) -> None:
    from agent_remote_driver.session_host import host_auth
    from agent_remote_driver.session_host.host import SessionHost
    from test_far_side_client import _LOOPBACK, _auth, _expected
    from test_session_host import _as_child, _FakeChild
    from test_session_host_v2_shutdown import _subreaper
    from zdd import routing

    _subreaper(monkeypatch, set())
    child = _FakeChild()
    server = SessionHost(_as_child(child), v2_auth=_auth())
    port = await server.serve(port=0)
    deadline: float | None = None
    stalled = True

    async def cross_cutoff() -> None:
        assert deadline is not None
        await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()) + .02)

    class AuthenticatedStop(_FakeTransport):
        async def stop_exact_host(
            self, reg: HostRegistration, *, before_dispatch: far_side_client.StopDispatch,
        ) -> bool:
            assert db.exact_end_worktree_held(reg.session_id)

            async def dispatch(when: float | None = None) -> far_side_client.StopFrameDispatch | None:
                nonlocal deadline
                deadline = when
                begin = await before_dispatch(when)
                if stalled and stall_at == "before_prove":
                    await cross_cutoff()
                if stall_at == "demoted":
                    routing.publish_active(tmp_path, bind="127.0.0.1", port=41002, pid=os.getpid())
                return begin

            try:
                result = await far_side_client.terminate(
                    _LOOPBACK, port, _auth(), _expected(port), exact_dispatch=dispatch,
                )
            except far_side_v2.FarSideError:
                return False
            assert result == ("complete", 0)
            stopped = await self.stop_host(reg)
            if stall_at == "demoted-after-reply":
                facade._registry.enqueue_pending_prompt(reg.session_id, "retain Core work")
                db.enqueue_prompt(reg.session_id, "retain legacy work", time.time())
                assert facade._registry.count_pending_prompts(reg.session_id) == db.count_pending_prompts(reg.session_id) == 1
                routing.publish_active(tmp_path, bind="127.0.0.1", port=41002, pid=os.getpid())
            return stopped

    transport = AuthenticatedStop()
    facade, db = reopen_facade(transport)
    coordinator = facade.engine._coordinator
    run_store = coordinator._run_store
    mark = coordinator._store.set_end_stop_attempted

    async def write_late(fn: Any, *args: Any, **kwargs: Any) -> Any:
        result = await run_store(fn, *args, **kwargs)
        if stalled and stall_at == "witness" and fn == mark and kwargs["registration"] is not None:
            await cross_cutoff()
        return result

    try:
        sid = "terminate-deadline"
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        if stall_at.startswith("demoted"):
            routing.publish_active(tmp_path, bind="127.0.0.1", port=41001, pid=os.getpid())
            coordinator._store.end_writer_route = tmp_path
            coordinator._store.end_writer_port = 41001
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        actor = facade.engine.get_actor(sid)
        assert actor is not None and actor.driver is not None
        admit_stop_turn = facade._admit_stop_turn

        def finish_queue(*args: Any, **kwargs: Any) -> None:
            assert transport.stop_calls == 1
            admit_stop_turn(*args, **kwargs)

        admit = Mock(side_effect=finish_queue)
        monkeypatch.setattr(facade, "_admit_stop_turn", admit)
        monkeypatch.setattr(coordinator, "_run_store", write_late)
        monkeypatch.setattr(host_auth, "PREAUTH_DEADLINE_S", .35)
        async with _running_incumbent() as incumbent:
            cast(Any, actor.driver).acp_client = incumbent
            error = {
                "demoted": "session-end-witness-unconfirmed",
                "demoted-after-reply": "session-end-writer-demoted",
            }.get(stall_at, "stop was not confirmed")
            with pytest.raises(TransportUnavailableError, match=error):
                await facade.end_session(sid, dedup_key="same-key", force=stall_at == "demoted-after-reply")
            admit.assert_not_called()
            receipt = coordinator._store.get(scope=f"session:{sid}", dedup_key="same-key")
            assert receipt is not None and receipt.status.value == "pending"
            if stall_at == "demoted":
                assert receipt.result is not None and "attempted" in receipt.result
                assert db.exact_end_worktree_held(sid)
                assert not child.killed and transport.stop_calls == 0 and sid in transport.registrations
                return
            if stall_at == "demoted-after-reply":
                assert receipt.result is not None and "attempted" in receipt.result
                assert db.exact_end_worktree_held(sid)
                assert facade._registry.count_pending_prompts(sid) == db.count_pending_prompts(sid) == 1
                assert transport.stop_calls == 1
                return
            assert receipt.result is None
            assert not db.exact_end_worktree_held(sid)
            assert not child.killed and transport.stop_calls == 0
            assert sid in transport.registrations
            stalled = False
            monkeypatch.setattr(host_auth, "PREAUTH_DEADLINE_S", 5)
            assert (await facade.end_session(sid, dedup_key="same-key")).status.value == "ended"
            admit.assert_called_once()
            assert transport.stop_calls == 1
    finally:
        await facade.shutdown_core_v2()
        db.close()
        await server.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_at", ["queue", "close"])
async def test_confirmed_stop_retries_incomplete_local_cleanup_without_redispatch(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure_at: str,
) -> None:
    class Census(_FakeTransport):
        async def confirm_end_absence(self, sid: str, original: HostRegistration) -> bool:
            return original.session_id == sid and sid not in self.registrations

    transport = Census()
    facade, db = reopen_facade(transport)
    sid, key = "queue-cleanup", "retry-cleanup"
    try:
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        actor = facade.engine.get_actor(sid)
        assert actor is not None
        close = actor._close_local_connection
        admit = facade._admit_stop_turn
        initial_generation = facade._turn_generations.get(sid, 0)
        generations: list[int] = []
        pending_failure = True

        def finish_queue(*args: Any, **kwargs: Any) -> None:
            nonlocal pending_failure
            assert transport.stop_calls == 1
            if pending_failure and failure_at == "queue":
                pending_failure = False
                raise OSError("fixture: queue unavailable")
            admit(*args, **kwargs)
            generations.append(facade._turn_generations[sid])

        async def close_connection() -> None:
            nonlocal pending_failure
            if pending_failure and failure_at == "close":
                pending_failure = False
                raise OSError("fixture: close unavailable")
            await close()

        monkeypatch.setattr(facade, "_admit_stop_turn", finish_queue)
        monkeypatch.setattr(actor, "_close_local_connection", close_connection)
        error = "teardown-unconfirmed" if failure_at == "queue" else "close unavailable"
        with pytest.raises(TransportUnavailableError, match=error):
            await facade.end_session(sid, force=True, dedup_key=key)
        assert generations == ([] if failure_at == "queue" else [initial_generation + 1])
        receipt = facade.engine._store.get(scope=f"session:{sid}", dedup_key=key)
        assert receipt is not None and receipt.status.value == "pending" and receipt.result
        assert db.exact_end_worktree_held(sid)
        ended = await facade.end_session(sid, force=True, dedup_key=key)
        assert ended.status.value == "ended" and transport.stop_calls == 1
        assert generations == [initial_generation + 1]
        assert not db.exact_end_worktree_held(sid)
    finally:
        await facade.shutdown_core_v2()
        db.close()


@pytest.mark.asyncio
async def test_startup_timeout_keeps_cleanup_locked_against_retry_and_shutdown(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2.end_startup import wait_startup_end_record

    transport = _FakeTransport()
    facade, db = reopen_facade(transport)
    entered, unblock = asyncio.Event(), threading.Event()
    loop = asyncio.get_running_loop()
    withdraw = db.withdraw_exact_end_worktree_hold
    teardown = None

    def blocked_withdraw(sid: str, revision: int) -> Any:
        loop.call_soon_threadsafe(entered.set)
        if not unblock.wait(3):
            raise TimeoutError("fixture worker not released")
        return withdraw(sid, revision)

    try:
        sid = "retirement-worker"
        await facade.start_session(session_id=sid, cwd=str(tmp_path))
        record = facade._require_record(sid)
        assert db.reserve_worktree_ownership("retained", sid, now=time.time())
        scope, key = f"session:{sid}", "retirement"
        facade.engine._store.acquire(
            scope=scope, dedup_key=key, kind="end-stop", payload={"launch_id": record.launch_id},
        )
        revision = persist_fence(facade._registry, sid, "stopping", receipt=(scope, key))
        assert db.retain_worktree_for_exact_end(sid, revision=revision)
        monkeypatch.setattr(db, "withdraw_exact_end_worktree_hold", blocked_withdraw)
        with pytest.raises(TimeoutError):
            await wait_startup_end_record(facade, facade._require_record(sid), timeout=.15)
        assert entered.is_set() and facade._turn_lock_for(sid).locked()
        assert facade.__dict__["_exact_end_fence_counts"][sid] == 1
        shutdown = Mock(wraps=facade.engine.shutdown)
        monkeypatch.setattr(facade.engine, "shutdown", shutdown)
        teardown = asyncio.create_task(facade.shutdown_core_v2())
        await asyncio.sleep(.01)
        shutdown.assert_not_called()
        assert db.exact_end_worktree_held(sid)
        unblock.set()
        await asyncio.wait_for(teardown, 2)
        assert not db.exact_end_worktree_held(sid) and transport.stop_calls == 0
        assert not facade._turn_lock_for(sid).locked()
    finally:
        unblock.set()
        if teardown is None:
            await facade.shutdown_core_v2()
        else:
            await asyncio.gather(teardown, return_exceptions=True)
        db.close()


@pytest.mark.asyncio
async def test_restart_reuses_verified_observer_without_installing_after_bundle_upgrade(
    reopen_facade: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agent_bridge.core_v2.driver_transport import DriverRemoteVenueTransport
    from agent_bridge.core_v2.end_observer import ObserverBundle

    cache = tmp_path / "cache"
    cache.mkdir(mode=0o700)
    old = cache / "session-host-old.pyz"
    old_bytes = b"fixture observer"
    old.write_bytes(old_bytes)
    old.chmod(0o600)
    next_bundle = tmp_path / "session-host-new.pyz"
    next_bundle.write_bytes(b"upgraded fixture observer")
    observer = ObserverBundle(old.name, len(old_bytes), hashlib.sha256(old_bytes).hexdigest())
    sid, venue_id = "previous-observer", "fixture"
    before, db = reopen_facade(_FakeTransport(venue_id))
    try:
        await before.start_session(session_id=sid, cwd=str(tmp_path))
        persist_fence(
            before._registry, sid, "stopping",
            receipt=(f"session:{sid}", "key"), observer=observer,
        )
        persist_fence(before._registry, sid, "deleting")
    finally:
        await before.shutdown_core_v2()
        db.close()
    remote = _FakeRemoteTransport(boundary="container")
    venue = DriverRemoteVenueTransport(
        remote, venue_id=venue_id, child_argv=["copilot"],
        bundle_builder=lambda: (next_bundle, "unused"),
    )
    listed: list[str] = []

    async def run(command: str, *, timeout: float) -> tuple[int, str, str]:
        args = shlex.split(command)
        if "--list-registrations" in args:
            assert "--require-complete" in args
            listed.append(args[args.index("--list-registrations") - 1])
            return 0, _list_json(hints=[]), ""
        proc = await asyncio.create_subprocess_exec(
            sys.executable, *args[1:],
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
        assert proc.returncode is not None
        return proc.returncode, out.decode(), err.decode()

    async def cache_dir() -> str:
        return str(cache)

    install = Mock(side_effect=AssertionError("strict discovery cannot stage an observer"))
    monkeypatch.setattr(venue, "_install_remote_bundle", install)
    monkeypatch.setattr(venue, "_run_remote", run)
    monkeypatch.setattr(venue, "_resolve_remote_dir", cache_dir)
    facade, db = reopen_facade(venue)
    try:
        await facade._ensure_actor_for_record(facade._require_record(sid))
        assert await venue.list_registrations_for_end(sid) == []
        assert listed == [str(old)]
        old.write_bytes(b"different bytes")
        with pytest.raises(
            TransportUnavailableError, match="preprovisioned-remote-observer-unavailable",
        ):
            await venue.list_registrations_for_end(sid)
        assert listed == [str(old)]
        install.assert_not_called()
    finally:
        await facade.shutdown_core_v2()
        db.close()
