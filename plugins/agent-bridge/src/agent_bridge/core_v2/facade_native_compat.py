"""Exact-end and native-bound send/settlement compatibility bridges for ``CoreV2SessionFacade``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from typing import TYPE_CHECKING, Any, cast

from .actor import SessionState
from .session_view import STATE_TO_STATUS

if TYPE_CHECKING:
    from .facade import CoreV2SessionFacade


class _FacadeNativeCompatMixin:
    """Exact-end and native-bound send/settlement routes adapted onto ``core_v2``."""

    async def end_session_exact_v2(
        self,
        session_id: str,
        native_session_id: str,
        *,
        if_idle: bool = False,
    ) -> Any:
        """End a local ``core_v2`` session bound strictly to ``native_session_id`` under shared deadline."""
        from agent_bridge.managed_exact_end import ExactEndResult, _END_TIMEOUT_SECONDS
        from agent_bridge.session_manager import SessionBusyError
        from .actor import SessionSnapshot
        from .session_view import deserialize_spawn_target

        facade = cast("CoreV2SessionFacade", self)
        record = facade._registry.get(session_id)
        if record is None:
            raise KeyError(session_id)
        sid = record.session_id

        deadline = asyncio.get_running_loop().time() + _END_TIMEOUT_SECONDS

        def _remaining(err_cls: type[Exception], code: str) -> float:
            rem = deadline - asyncio.get_running_loop().time()
            if rem <= 0.0:
                raise err_cls(code)
            return rem

        fence_counts: dict[str, int] = facade.__dict__.setdefault("_exact_end_fence_counts", {})
        fence_counts[sid] = fence_counts.get(sid, 0) + 1
        lock = facade._turn_lock_for(sid)
        acquired = False
        try:
            try:
                await asyncio.wait_for(
                    lock.acquire(),
                    timeout=_remaining(ValueError, "native_end_lifecycle_busy"),
                )
                acquired = True
            except (TimeoutError, asyncio.TimeoutError) as exc:
                raise ValueError("native_end_lifecycle_busy") from exc

            facade._reconcile_pending_receipt_turns(sid)
            fresh = facade._registry.get(sid)
            if fresh is None:
                raise KeyError(sid)
            if not native_session_id or fresh.acp_session_id != native_session_id:
                raise ValueError("expected_native_mismatch")
            target = deserialize_spawn_target(fresh.metadata.get("target"), fresh.cwd)
            if target.type != "local":
                raise ValueError("native_end_owner_unsupported")

            actor = await facade._ensure_actor_for_record(fresh)
            busy_items = facade._active_async_busy_items(sid, actor, include_in_flight=if_idle)
            if busy_items:
                raise SessionBusyError(sid, busy_items)

            if if_idle:
                if actor.driver is None and (
                    fresh.state is not SessionState.STOPPED or fresh.background_recovery_enabled
                ):
                    try:
                        reattached = await asyncio.wait_for(
                            actor.try_reattach(passive=True),
                            timeout=_remaining(RuntimeError, "native_end_unconfirmed"),
                        )
                    except (TimeoutError, asyncio.TimeoutError) as exc:
                        raise RuntimeError("native_end_unconfirmed") from exc
                    if reattached is not None:
                        facade._adopted_hosts.add(sid)
                        try:
                            adopted_ok = await asyncio.wait_for(
                                facade._adopt_if_reattached(
                                    sid,
                                    actor,
                                    acp_session_id=fresh.acp_session_id,
                                    timeout=_remaining(RuntimeError, "native_end_unconfirmed"),
                                ),
                                timeout=_remaining(RuntimeError, "native_end_unconfirmed"),
                            )
                        except (TimeoutError, asyncio.TimeoutError) as exc:
                            raise RuntimeError("native_end_unconfirmed") from exc
                        if not adopted_ok:
                            raise RuntimeError("native_end_unconfirmed")
                    elif actor.snapshot().state is not SessionState.STOPPED:
                        raise ValueError("native_end_not_idle")
                facade._reconcile_pending_receipt_turns(sid)
                fresh = facade._registry.get(sid)
                if fresh is None or fresh.acp_session_id != native_session_id:
                    raise ValueError("expected_native_mismatch")
                db = facade._legacy_db()
                legacy_pending = 0
                if db is not None and callable(getattr(db, "count_pending_prompts", None)):
                    with contextlib.suppress(Exception):
                        legacy_pending = int(db.count_pending_prompts(sid))
                if (
                    facade._registry.count_pending_prompts(sid) > 0
                    or legacy_pending > 0
                    or facade._registry.peek_next_admitted_turn(sid) is not None
                    or bool(facade._registry.list_pending_receipt_turns(sid))
                    or facade._has_active_turn_task(sid)
                    or fresh.state is SessionState.RUNNING
                    or sid in facade._reattach_pending
                    or await facade._is_adopted_turn_live(sid, actor)
                ):
                    raise ValueError("native_end_not_idle")
                try:
                    snap = await asyncio.wait_for(
                        actor.stop_if_idle(
                            extra_busy_check=lambda: (
                                facade._has_active_turn_task(sid)
                                or facade._registry.count_pending_prompts(sid) > 0
                                or facade._registry.peek_next_admitted_turn(sid) is not None
                                or bool(facade._registry.list_pending_receipt_turns(sid))
                                or bool(facade._active_async_busy_items(sid, actor, include_in_flight=True))
                                or sid in facade._adopted_hosts
                                or sid in facade._reattach_pending
                            ),
                        ),
                        timeout=_remaining(RuntimeError, "native_end_unconfirmed"),
                    )
                except SessionBusyError as exc:
                    raise ValueError("native_end_not_idle") from exc
                except (TimeoutError, asyncio.TimeoutError) as exc:
                    raise RuntimeError("native_end_unconfirmed") from exc
            else:
                cleared = (
                    facade._registry.clear_pending_prompts(sid)
                    + facade._clear_legacy_managed_queue(sid)
                )
                if cleared > 0:
                    facade._event_log_for(sid).append("queue_cleared", {"cleared": cleared})
                try:
                    await asyncio.wait_for(
                        facade.stop_session(
                            sid,
                            force=False,
                            reap_host=True,
                            cancel_turn=True,
                            allow_background_recovery=False,
                        ),
                        timeout=_remaining(RuntimeError, "native_end_unconfirmed"),
                    )
                except (TimeoutError, asyncio.TimeoutError) as exc:
                    raise RuntimeError("native_end_unconfirmed") from exc
                actor_after = facade._engine.get_actor(sid)
                snap = (
                    actor_after.snapshot()
                    if actor_after is not None
                    else SessionSnapshot(
                        sid, fresh.venue_id, SessionState.STOPPED, None, 0, 0, None
                    )
                )

            # Confirm legacy DB deletion BEFORE retiring V2 ownership so a failed cleanup
            # preserves retryable V2 ownership and surfaces native_end_unconfirmed.
            db = facade._legacy_db()
            if db is not None and callable(getattr(db, "delete_session", None)):
                try:
                    db.delete_session(sid)
                except Exception as exc:
                    raise RuntimeError("native_end_unconfirmed") from exc
            await facade._retire_ended_session(sid, snap)
        finally:
            if acquired:
                lock.release()
            rem_count = fence_counts.get(sid, 1) - 1
            if rem_count <= 0:
                fence_counts.pop(sid, None)
            else:
                fence_counts[sid] = rem_count
        return ExactEndResult(session_id=sid, native_session_id=native_session_id)

    def read_native_bound_receipt_v2(
        self,
        session_id: str,
        request: Any,
    ) -> dict[str, Any] | None:
        """Read an existing native-bound turn receipt for a ``core_v2`` session."""
        from agent_bridge.native_keyed_admission import stored_receipt

        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            raise KeyError("native_session_unavailable")
        if record.acp_session_id != request.expected_native_session_id:
            raise ValueError("expected_native_mismatch")
        db = facade._legacy_db()
        if db is None:
            return None
        return stored_receipt(db, record.session_id, request)

    async def settle_native_send_v2(
        self,
        session_id: str,
        request: Any,
    ) -> dict[str, Any]:
        """Settle a native-bound send on a ``core_v2`` session under its turn lock."""
        from agent_bridge.native_send_settlement import settle_record
        from agent_bridge.session_manager import DaemonDrainingError

        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            raise KeyError("native_session_unavailable")
        sid = record.session_id
        db = facade._legacy_db()
        if db is None:
            raise ValueError("native_send_history_unproven")
        async with facade._turn_lock_for(sid):
            fresh = facade._registry.get(sid)
            if fresh is None or fresh.acp_session_id != request.expected_native_session_id:
                raise ValueError("expected_native_mismatch")
            if facade._is_draining():
                raise DaemonDrainingError("native-send-settlement")
            facade._ensure_db_session_row(db, fresh, sid)
            return settle_record(db, sid, request)

    async def submit_native_bound_prompt_v2(
        self,
        session_id: str,
        request: Any,
    ) -> dict[str, Any]:
        """Admit a native-bound prompt on a ``core_v2`` session with atomic receipt-first commit."""
        from agent_bridge.native_keyed_admission import admission_receipt, stored_receipt
        from agent_bridge.native_send_admission import NativeSendBusy
        from agent_bridge.native_send_settlement import require_unsettled
        from agent_bridge.session_manager import DaemonDrainingError
        from agent_bridge.session_prompts import SessionNotRunningError
        from .session_view import canonical_payload_hash

        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            raise KeyError("native_session_unavailable")
        sid = record.session_id
        db = facade._legacy_db()
        if db is None:
            raise ValueError("native_admission_history_unproven")

        no_resume = bool(getattr(request, "no_resume", False))
        facade._active_v2_admissions += 1
        try:
            gen_before = facade._turn_generations.get(sid, 0)
            if sid in facade._handoffs_in_progress:
                raise ValueError(f"Session {sid} handoff is in progress")
            # Perform any permitted cold resume OUTSIDE _turn_lock_for(sid) so concurrent
            # interrupts can bump _turn_generations before final admission.
            if not no_resume and record.state is SessionState.STOPPED:
                if record.acp_session_id != request.expected_native_session_id:
                    raise ValueError("expected_native_mismatch")
                saved_pre = stored_receipt(db, sid, request)
                if saved_pre is not None:
                    return saved_pre
                require_unsettled(db, request)
                if facade._closed or facade._is_draining():
                    raise DaemonDrainingError("turn")
                await facade.resume_session(sid, drain=False, allow_recreate=False)
                if facade._turn_generations.get(sid, 0) != gen_before:
                    raise ValueError("turn_interrupted_during_recovery")

            # Also perform any permitted disconnected host recovery OUTSIDE _turn_lock_for(sid).
            if not no_resume:
                pre_rec = facade._registry.get(sid)
                if pre_rec is not None and pre_rec.state is not SessionState.STOPPED:
                    pre_actor = await facade._ensure_actor_for_record(pre_rec)
                    if pre_actor.driver is None or pre_actor.snapshot().state is SessionState.DISCONNECTED:
                        if pre_rec.acp_session_id != request.expected_native_session_id:
                            raise ValueError("expected_native_mismatch")
                        saved_pre2 = stored_receipt(db, sid, request)
                        if saved_pre2 is not None:
                            return saved_pre2
                        require_unsettled(db, request)
                        if facade._closed or facade._is_draining():
                            raise DaemonDrainingError("turn")
                        snap = await pre_actor.ensure()
                        facade._sync_record(snap)
                        await facade._adopt_if_reattached(
                            sid, pre_actor, acp_session_id=pre_rec.acp_session_id
                        )
                        if facade._turn_generations.get(sid, 0) != gen_before:
                            raise ValueError("turn_interrupted_during_recovery")

            async with facade._turn_lock_for(sid):
                facade._reconcile_pending_receipt_turns(sid)
                if facade._turn_generations.get(sid, 0) != gen_before:
                    raise ValueError("turn_interrupted_during_recovery")
                if sid in facade._handoffs_in_progress:
                    raise ValueError(f"Session {sid} handoff is in progress")
                fresh = facade._registry.get(sid)
                if fresh is None or fresh.acp_session_id != request.expected_native_session_id:
                    raise ValueError("expected_native_mismatch")
                saved = stored_receipt(db, sid, request)
                if saved is not None:
                    return saved
                require_unsettled(db, request)
                if facade._closed or facade._is_draining():
                    raise DaemonDrainingError("turn")
                if no_resume and fresh.state is SessionState.STOPPED:
                    raise ValueError("native_session_stopped")

                actor = await facade._ensure_actor_for_record(fresh)
                if no_resume:
                    if (
                        fresh.state is not SessionState.IDLE
                        or facade._has_active_turn_task(sid)
                        or await facade._is_adopted_turn_live(sid, actor)
                    ):
                        status_str = STATE_TO_STATUS[fresh.state].value
                        raise NativeSendBusy(f"Session {sid} is {status_str}, not idle")
                    if actor.driver is None:
                        raise SessionNotRunningError(f"Session {sid} is not connected")
                else:
                    if actor.driver is None or actor.snapshot().state is SessionState.DISCONNECTED:
                        raise SessionNotRunningError(f"Session {sid} is not connected")
                    if (
                        fresh.state is SessionState.RUNNING
                        or facade._has_active_turn_task(sid)
                        or await facade._is_adopted_turn_live(sid, actor)
                    ):
                        raise ValueError(f"Session {sid} is running, not idle")

                # Recheck closed/draining/handoff/interrupt gates immediately before durable commit.
                if facade._closed or facade._is_draining():
                    raise DaemonDrainingError("turn")
                if sid in facade._handoffs_in_progress:
                    raise ValueError(f"Session {sid} handoff is in progress")
                if facade._turn_generations.get(sid, 0) != gen_before:
                    raise ValueError("turn_interrupted_during_recovery")

                # Reserve a non-executable pending_receipt turn -> commit durable receipt ->
                # promote to admitted only after receipt commit succeeds.
                from agent_bridge.acp_turn_continuity import flush_superseded_out_of_turn

                flush_superseded_out_of_turn(actor)
                delivery_id = request.delivery_id()
                turn_index, is_new = facade._registry.allocate_turn_index(
                    sid,
                    prompt=request.prompt,
                    dedup_key=delivery_id,
                    payload_hash=canonical_payload_hash({"prompt": request.prompt}),
                    initial_status="pending_receipt",
                )
                receipt = admission_receipt(sid, turn_index, request)
                payload_json = json.dumps(
                    {"facts": request.facts(), "receipt": receipt},
                    sort_keys=True,
                    separators=(",", ":"),
                )
                now = time.time()
                facade._ensure_db_session_row(db, fresh, sid)
                try:
                    with db._runtime_transaction(write=True, full_sync=True) as conn:
                        existing_settlement = conn.execute(
                            "SELECT 1 FROM native_send_settlements WHERE delivery_id = ?",
                            (delivery_id,),
                        ).fetchone()
                        if existing_settlement is not None:
                            raise ValueError("native_send_settled")
                        conn.execute(
                            "INSERT OR IGNORE INTO turns "
                            "(session_id, turn_index, prompt, started_at, acquisition_delivery_id, native_admission_json) "
                            "VALUES (?, ?, ?, ?, ?, ?)",
                            (sid, turn_index, request.prompt, now, delivery_id, payload_json),
                        )
                        verified = stored_receipt(db, sid, request, connection=conn)
                        if verified is None:
                            raise ValueError("native_admission_history_unproven")
                except Exception:
                    if is_new:
                        facade._registry.release_uncommitted_turn(sid, turn_index, delivery_id)
                    raise

                facade._registry.update_turn_status(sid, turn_index, "admitted")
                if is_new:
                    facade._start_turn_task(
                        sid,
                        actor,
                        request.prompt,
                        turn_index=turn_index,
                        dedup_key=delivery_id,
                    )
                return verified
        finally:
            facade._active_v2_admissions -= 1
