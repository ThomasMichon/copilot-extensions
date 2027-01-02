"""Prompt admission and durable pending-queue mixin for ``CoreV2SessionFacade``."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from agent_bridge.session_status import SessionStatus

from .actor import SessionActor, SessionState
from .session_view import STATE_TO_STATUS, canonical_payload_hash
from .turn_outcomes import TurnOutcome

if TYPE_CHECKING:
    from .facade import CoreV2SessionFacade

log = logging.getLogger("agent-bridge.core-v2.facade")
# Disjoint public ID namespace for v2_pending_prompts so IDs never collide with
# legacy sessions.db.pending_prompts rows (1, 2, ...) returned by POST /messages.
_V2_QUEUE_ID_OFFSET = 1_000_000_000


@dataclass
class _TurnHandle:
    """Mutable fence tracking whether an admitted facade turn has reached ``actor.submit()``."""

    turn_index: int
    generation: int
    dispatched: bool = False
    interrupted: bool = False


class _FacadePromptsMixin:
    """Turn admission, background execution, and durable pending-prompt draining."""

    def _require_turn_writer_available(self) -> None:
        if cast("CoreV2SessionFacade", self)._registry.turn_retirement_gate.locked():
            raise ValueError("registry_write_pending: retry the prompt")

    async def _settle_turn(
        self, session_id: str, turn_index: int, terminal: TurnOutcome, finish: Callable[[], None], *,
        record_legacy: bool = True,
    ) -> None:
        from agent_bridge.committed_cleanup import run_held
        from agent_bridge.session_host.index_writer import held_wait
        from .end_retirement import commit_turn_status
        from .store_identity import store_writer_busy
        from .transports import TransportUnavailableError
        from .turn_outcomes import bind_turn, retain_turn_outcome

        facade = cast("CoreV2SessionFacade", self)
        registry = facade._registry
        binding = bind_turn(registry, session_id, turn_index)
        finalized = retained = False

        async def retain() -> bool:
            nonlocal retained
            db = facade._legacy_db()
            if not retained and db is not None and binding is not None:
                work, interrupted = await held_wait(
                    lambda: retain_turn_outcome(db, session_id, turn_index, binding, terminal),
                )
                try:
                    work.result()
                    retained = True
                except Exception as exc:
                    if not store_writer_busy(exc):
                        raise
                if interrupted:
                    raise asyncio.CancelledError
            return retained

        async def persist() -> bool:
            nonlocal finalized
            delay = .01
            while not finalized:
                if facade._closed:
                    if not await retain():
                        raise TransportUnavailableError("session-turn-outcome-custody-unconfirmed")
                    return True
                async with registry.turn_retirement_gate:
                    if facade._closed:
                        continue
                    outcome, interrupted = await held_wait(
                        lambda: commit_turn_status(registry, session_id, turn_index, terminal.status),
                    )
                    try:
                        updated = outcome.result()
                    except Exception as exc:
                        if not store_writer_busy(exc):
                            raise
                        if interrupted:
                            raise asyncio.CancelledError from exc
                    else:
                        if updated:
                            if record_legacy and not retained:
                                facade._record_v2_turn_complete(
                                    session_id, turn_index, response_text=terminal.response_text,
                                    thought_text=terminal.thought_text, stop_reason=terminal.stop_reason,
                                    tool_calls=terminal.tool_calls,
                                )
                            finish()
                        finalized = True
                        if interrupted:
                            raise asyncio.CancelledError
                        return True
                await retain()
                await asyncio.sleep(delay)
                delay = min(.25, delay * 2)
            return True

        persisted, interrupted = await run_held(persist, "turn-settlement")
        if interrupted:
            raise asyncio.CancelledError
        if persisted is not True:
            raise TransportUnavailableError("session-turn-settlement-unconfirmed")

    async def _run_turn_background(
        self,
        session_id: str,
        actor: SessionActor,
        prompt: str,
        *,
        turn_index: int,
        dedup_key: str | None,
        handle: _TurnHandle,
    ) -> dict[str, Any]:
        facade = cast("CoreV2SessionFacade", self)
        event_log = facade._event_log_for(session_id)

        def _is_interrupted() -> bool:
            return (
                handle.interrupted
                or facade._turn_generations.get(session_id, 0) != handle.generation
            )

        if _is_interrupted():
            def finish_interrupted() -> None:
                event_log.append("turn_complete", {"turn_index": turn_index, "stop_reason": "interrupted"})

            await self._settle_turn(
                session_id, turn_index, TurnOutcome("interrupted", "", "", "interrupted"),
                finish_interrupted, record_legacy=False,
            )
            return {"stop_reason": "interrupted", "turn_index": turn_index}
        start_evt = event_log.append("user_message", {"content": prompt, "turn_index": turn_index})
        facade._record_v2_turn_start(session_id, turn_index, prompt)
        event_log.append(
            "session_state_changed",
            {"status": SessionStatus.RUNNING.value, "turn_index": turn_index},
        )

        dispatch_cursor = start_evt.id

        def _on_dispatch() -> None:
            from .end_retirement import registry_nowait

            nonlocal dispatch_cursor
            with registry_nowait(facade._registry):
                facade._registry.update_turn_status(session_id, turn_index, "dispatched")
            handle.dispatched = True
            dispatch_cursor = event_log.latest_id

        try:
            result = await actor.submit(
                prompt,
                dedup_key=dedup_key,
                cancelled_check=_is_interrupted,
                on_dispatch=_on_dispatch,
                dispatch_gate=facade._registry.turn_retirement_gate,
            )
        except Exception as exc:
            error = str(exc)
            emitted = event_log.get_events(dispatch_cursor) if handle.dispatched else []
            terminal = TurnOutcome(
                "failed",
                "".join(str(evt.data.get("text", "")) for evt in emitted if evt.event == "agent_message"),
                "".join(str(evt.data.get("text", "")) for evt in emitted if evt.event == "agent_thought"),
                f"error: {error}",
            )

            def finish_error() -> None:
                facade._sync_record(actor.snapshot())
                event_log.append("turn_error", {"turn_index": turn_index, "error": error})
                if not any(evt.event in ("error", "turn_complete") for evt in emitted):
                    event_log.append("error", {"message": error, "turn_index": turn_index})
                event_log.append(
                    "session_state_changed",
                    {"status": STATE_TO_STATUS[actor.snapshot().state].value, "turn_index": turn_index},
                )

            await self._settle_turn(session_id, turn_index, terminal, finish_error)
            raise
        interrupted_turn = isinstance(result, dict) and (
            result.get("stop_reason") == "interrupted"
            or (result.get("stop_reason") == "cancelled" and _is_interrupted())
        )
        emitted_during_turn = (
            [] if (interrupted_turn and not handle.dispatched)
            else event_log.get_events(dispatch_cursor)
        )
        stop_reason = (
            str(result.get("stop_reason"))
            if isinstance(result, dict) and result.get("stop_reason")
            else "end_turn"
        )
        resp_text = "".join(
            str(evt.data.get("text", "")) for evt in emitted_during_turn if evt.event == "agent_message"
        )
        if not resp_text and isinstance(result, dict) and isinstance(result.get("text"), str):
            resp_text = str(result["text"])
        thought_text = "".join(
            str(evt.data.get("text", "")) for evt in emitted_during_turn if evt.event == "agent_thought"
        )
        raw_tool_calls = result.get("tool_calls") if isinstance(result, dict) else None
        tool_calls = (
            [dict(tc) for tc in raw_tool_calls if isinstance(tc, dict)]
            if isinstance(raw_tool_calls, list)
            else None
        )
        terminal = TurnOutcome(
            "interrupted" if interrupted_turn else "completed", resp_text, thought_text, stop_reason, tool_calls,
        )

        def finish_result() -> None:
            acp_sid = result.get("acp_session_id") if isinstance(result, dict) else None
            facade._sync_record(
                actor.snapshot(),
                acp_session_id=acp_sid if isinstance(acp_sid, str) and acp_sid else None,
            )
            # The real ACP client emits turn_complete; synthesize it only for drivers that did not.
            if not any(
                evt.event == "turn_complete" and not evt.data.get("untracked")
                for evt in emitted_during_turn
            ):
                event_log.append("turn_complete", {"turn_index": turn_index, "stop_reason": stop_reason})
            event_log.append(
                "session_state_changed",
                {"status": STATE_TO_STATUS[actor.snapshot().state].value, "turn_index": turn_index},
            )

        await self._settle_turn(session_id, turn_index, terminal, finish_result)
        return result

    def _wake_queued_sessions(self) -> None:
        facade = cast("CoreV2SessionFacade", self)
        if facade._closed or facade._is_draining():
            return
        for rec in facade._registry.list_all():
            if rec.state is not SessionState.STOPPED:
                facade._schedule_pending_drain(rec.session_id)
                facade._schedule_managed_message_drain(rec.session_id)

    def _schedule_pending_drain(self, session_id: str, *, delay: float = 0.0) -> None:
        facade = cast("CoreV2SessionFacade", self)
        if facade._closed or facade._is_draining():
            return
        if (
            facade._is_stopping(session_id) or facade._is_starting(session_id)
            or facade._end_assignment_held(session_id)
        ):
            return
        has_work = (
            facade._registry.peek_next_admitted_turn(session_id) is not None
            or facade._registry.count_pending_prompts(session_id) > 0
        )
        if not has_work:
            return
        if facade._has_active_turn_task(session_id) or session_id in facade._reattach_pending:
            return

        async def _drain_next() -> None:
            if delay > 0.0:
                await asyncio.sleep(delay)
            facade._active_v2_admissions += 1
            try:
                async with facade._turn_lock_for(session_id):
                    while True:
                        if (
                            facade._closed or facade._is_draining() or facade._end_assignment_held(session_id)
                            or session_id in facade._reattach_pending
                        ):
                            return
                        if facade._is_stopping(session_id) or facade._is_starting(session_id):
                            return
                        if session_id in facade._handoffs_in_progress:
                            return
                        if facade._has_active_turn_task(session_id):
                            return
                        if facade._registry.turn_retirement_gate.locked():
                            facade._schedule_pending_drain(session_id, delay=.25)
                            return
                        record = facade._registry.get(session_id)
                        if record is None or record.state is SessionState.STOPPED:
                            return
                        # Recover never-dispatched admitted turns before draining newly queued prompts.
                        admitted = facade._registry.peek_next_admitted_turn(session_id)
                        nxt = (
                            None
                            if admitted is not None
                            else facade._registry.peek_next_pending_prompt(session_id)
                        )
                        if admitted is None and nxt is None:
                            return
                        # Honor global FIFO across both stores: if an older managed message is waiting,
                        # delegate to the managed-message drain rather than jumping ahead of it.
                        if admitted is None and nxt is not None:
                            oldest_legacy = facade._oldest_legacy_managed_created_at(session_id)
                            if oldest_legacy is not None and oldest_legacy <= float(nxt["created_at"]):
                                facade._schedule_managed_message_drain(session_id)
                                return
                        actor = await facade._ensure_actor_for_record(record)
                        if actor.awaiting_passive_retry:
                            return
                        snap = actor.snapshot()
                        if snap.state is SessionState.RUNNING:
                            return
                        # Ensure live connection BEFORE removing a durable queued prompt,
                        # so a recovery failure never discards the prompt.
                        if snap.state is SessionState.DISCONNECTED or actor.driver is None:
                            try:
                                snap = await actor.ensure(background_drain=True)
                                facade._sync_record(snap)
                                await facade._adopt_if_reattached(
                                    session_id,
                                    actor,
                                    acp_session_id=record.acp_session_id,
                                )
                            except Exception as exc:
                                log.debug("Pending drain deferred for %s: %s", session_id, exc)
                                next_delay = min(max(delay * 2.0, 0.25), 5.0)
                                reconn = getattr(actor, "_reconnect_task", None)
                                if reconn is None or reconn.done():
                                    facade._schedule_pending_drain(session_id, delay=next_delay)
                                return
                        if await facade._is_adopted_turn_live(session_id, actor):
                            next_delay = min(max(delay * 2.0, 0.25), 5.0)
                            facade._schedule_pending_drain(session_id, delay=next_delay)
                            return
                        if (
                            facade._closed or facade._is_draining() or facade._end_assignment_held(session_id)
                            or session_id in facade._reattach_pending or actor.awaiting_passive_retry
                        ):
                            return
                        if facade._registry.turn_retirement_gate.locked():
                            facade._schedule_pending_drain(session_id, delay=.25)
                            return
                        if admitted is not None:
                            facade._start_turn_task(
                                session_id,
                                actor,
                                str(admitted["prompt"]),
                                turn_index=int(admitted["turn_index"]),
                                dedup_key=admitted.get("dedup_key"),
                            )
                            return
                        assert nxt is not None
                        prompt_text = str(nxt["prompt"])
                        q_key = nxt.get("dedup_key")
                        from agent_bridge.acp_turn_continuity import flush_superseded_out_of_turn

                        flush_superseded_out_of_turn(actor)
                        committed = facade._registry.commit_pending_prompt_as_turn(
                            session_id,
                            int(nxt["id"]),
                            prompt=prompt_text,
                            dedup_key=q_key,
                            payload_hash=canonical_payload_hash({"prompt": prompt_text}),
                        )
                        if committed is None:
                            continue
                        turn_index, is_new = committed
                        if not is_new:
                            # Already-admitted dedup_key: skip and continue draining next distinct prompt.
                            continue
                        facade._event_log_for(session_id).append(
                            "prompt_dequeued",
                            {"queue_id": int(nxt["id"]) + _V2_QUEUE_ID_OFFSET, "caller_id": nxt["caller_id"]},
                        )
                        facade._start_turn_task(
                            session_id,
                            actor,
                            prompt_text,
                            turn_index=turn_index,
                            dedup_key=q_key,
                        )
                        return
            finally:
                facade._active_v2_admissions -= 1

        with contextlib.suppress(RuntimeError):
            drain_task: asyncio.Task[None] = asyncio.get_running_loop().create_task(_drain_next())
            facade._drain_tasks.add(drain_task)
            drain_task.add_done_callback(facade._drain_tasks.discard)

    def _start_turn_task(
        self,
        session_id: str,
        actor: SessionActor,
        prompt: str,
        *,
        turn_index: int,
        dedup_key: str | None,
    ) -> None:
        facade = cast("CoreV2SessionFacade", self)
        handle = _TurnHandle(
            turn_index=turn_index,
            generation=facade._turn_generations.get(session_id, 0),
        )
        facade._turn_handles[session_id] = handle
        task = asyncio.create_task(
            facade._run_turn_background(
                session_id,
                actor,
                prompt,
                turn_index=turn_index,
                dedup_key=dedup_key,
                handle=handle,
            )
        )
        facade._turn_tasks[session_id] = task

        def _on_done(done_task: asyncio.Task[dict[str, Any]]) -> None:
            if facade._turn_tasks.get(session_id) is done_task:
                facade._turn_tasks.pop(session_id, None)
            if facade._turn_handles.get(session_id) is handle:
                facade._turn_handles.pop(session_id, None)
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc is not None:
                    log.debug(
                        "core_v2 background turn %s/%d failed: %s", session_id, turn_index, exc
                    )
            facade._schedule_pending_drain(session_id)
            facade._schedule_managed_message_drain(session_id)

        task.add_done_callback(_on_done)

    async def _admit_turn_locked(
        self,
        session_id: str,
        actor: SessionActor,
        prompt: str,
        *,
        dedup_key: str | None = None,
    ) -> int:
        facade = cast("CoreV2SessionFacade", self)
        if facade._is_draining():
            from agent_bridge.session_manager import DaemonDrainingError

            raise DaemonDrainingError("turn")
        from agent_bridge.acp_turn_continuity import flush_superseded_out_of_turn

        p_hash = canonical_payload_hash({"prompt": prompt})
        if dedup_key is not None:
            replay = facade._peek_existing_turn_key(session_id, dedup_key, p_hash)
            if replay is not None:
                return replay
        self._require_turn_writer_available()
        flush_superseded_out_of_turn(actor)
        turn_index, is_new = facade._registry.allocate_turn_index(
            session_id,
            prompt=prompt,
            dedup_key=dedup_key,
            payload_hash=p_hash,
        )
        if not is_new:
            return turn_index
        facade._start_turn_task(
            session_id,
            actor,
            prompt,
            turn_index=turn_index,
            dedup_key=dedup_key,
        )
        return turn_index

    async def wait_turn(self, session_id: str) -> dict[str, Any] | None:
        """Await the currently running background turn task for ``session_id``, if any."""
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        sid = record.session_id if record is not None else session_id
        task = facade._turn_tasks.get(sid)
        if task is None:
            return None
        return await asyncio.shield(task)

    def _peek_existing_turn_key(
        self,
        session_id: str,
        dedup_key: str,
        payload_hash: str,
    ) -> int | None:
        from .operations import OperationConflictError

        facade = cast("CoreV2SessionFacade", self)
        with facade._registry._lock:
            row = facade._registry._conn.execute(
                "SELECT payload_hash, turn_index FROM v2_turn_keys "
                "WHERE session_id = ? AND dedup_key = ?",
                (session_id, dedup_key),
            ).fetchone()
            if row is None:
                return None
            if str(row["payload_hash"]) != payload_hash:
                raise OperationConflictError(
                    scope=f"session:{session_id}",
                    dedup_key=dedup_key,
                    existing_kind="submit",
                    requested_kind="submit",
                )
            return int(row["turn_index"])

    async def submit_prompt(
        self,
        session_id: str,
        prompt: str,
        *,
        no_resume: bool = False,
        expected_native_session_id: str | None = None,
        dedup_key: str | None = None,
        **kwargs: Any,
    ) -> int:
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            from .legacy_inflight import phase_a_input_reject_reason

            if (reject := phase_a_input_reject_reason(facade, session_id)) is not None:
                raise ValueError(f"{reject}: Session {session_id} cannot accept prompts yet")
            return int(
                await facade._legacy.submit_prompt(
                    session_id,
                    prompt,
                    no_resume=no_resume,
                    expected_native_session_id=expected_native_session_id,
                    **kwargs,
                )
            )
        sid = record.session_id
        if facade._is_draining():
            from agent_bridge.session_manager import DaemonDrainingError

            raise DaemonDrainingError("turn")

        import agent_bridge.session_manager  # noqa: F401 -- initialize before session_prompts
        from agent_bridge.session_prompts import (
            SessionNotRunningError,
            SessionStoppedError,
            SessionStoppingError,
        )

        def require_not_retiring() -> None:
            if facade._end_assignment_held(sid):
                raise SessionStoppingError(
                    f"{SessionStoppingError.code}: Session {sid} has an unresolved retirement"
                )

        if facade._end_assignment_held(sid):
            if dedup_key is not None and (
                expected_native_session_id is None
                or (expected_native_session_id and expected_native_session_id == record.acp_session_id)
            ):
                existing = facade._peek_existing_turn_key(
                    sid, dedup_key, canonical_payload_hash({"prompt": prompt}),
                )
                if existing is not None:
                    return existing
            require_not_retiring()
        if facade._is_stopping(sid):
            raise SessionStoppingError(
                f"{SessionStoppingError.code}: Session {sid} is stopping; resume it first"
            )
        if facade._is_starting(sid):
            raise ValueError(f"Session {sid} is starting, not idle")
        if facade._registry.turn_retirement_gate.locked():
            if expected_native_session_id is not None and (
                not expected_native_session_id or record.acp_session_id != expected_native_session_id
            ):
                raise ValueError("expected_native_mismatch: retained native conversation changed")
            if dedup_key is not None:
                replay = facade._peek_existing_turn_key(sid, dedup_key, canonical_payload_hash({"prompt": prompt}))
                if replay is not None:
                    return replay
            self._require_turn_writer_available()

        facade._active_v2_admissions += 1
        try:
            # Recover/adopt/inspect a driver-less DISCONNECTED actor OUTSIDE _turn_lock_for
            # so interrupt_turn() is never blocked by slow SSH recovery, while fencing
            # admission against concurrent interrupts and busy/unknown surviving Hosts.
            admitted_gen = facade._turn_generations.get(sid, 0)
            if not no_resume and expected_native_session_id is None:
                pre_rec = facade._require_record(sid)
                pre_actor = await facade._ensure_actor_for_record(pre_rec)
                if facade._is_stopping(sid, actor=pre_actor):
                    raise SessionStoppingError(
                        f"{SessionStoppingError.code}: Session {sid} is stopping; resume it first"
                    )
                if (
                    pre_actor.driver is None
                    and pre_actor.snapshot().state is SessionState.DISCONNECTED
                ):
                    busy_after = await facade._is_adopted_turn_live(
                        sid, pre_actor, recover_disconnected=True
                    )
                    require_not_retiring()
                    if facade._turn_generations.get(sid, 0) != admitted_gen:
                        self._require_turn_writer_available()
                        turn_idx, _ = facade._registry.allocate_turn_index(
                            sid,
                            prompt=prompt,
                            dedup_key=dedup_key,
                            payload_hash=canonical_payload_hash({"prompt": prompt}),
                        )
                        facade._registry.update_turn_status(sid, turn_idx, "interrupted")
                        facade._event_log_for(sid).append(
                            "turn_complete",
                            {"turn_index": turn_idx, "stop_reason": "interrupted"},
                        )
                        return turn_idx
                    if busy_after:
                        from agent_bridge.adopted_turn import AdoptedTurnBusyError

                        raise AdoptedTurnBusyError(f"Session {sid} is running, not idle")

            async with facade._turn_lock_for(sid):
                if facade._is_draining():
                    from agent_bridge.session_manager import DaemonDrainingError

                    raise DaemonDrainingError("turn")
                if facade._turn_generations.get(sid, 0) != admitted_gen:
                    require_not_retiring()
                    self._require_turn_writer_available()
                    turn_idx, _ = facade._registry.allocate_turn_index(
                        sid,
                        prompt=prompt,
                        dedup_key=dedup_key,
                        payload_hash=canonical_payload_hash({"prompt": prompt}),
                    )
                    facade._registry.update_turn_status(sid, turn_idx, "interrupted")
                    facade._event_log_for(sid).append(
                        "turn_complete",
                        {"turn_index": turn_idx, "stop_reason": "interrupted"},
                    )
                    return turn_idx
                fresh = facade._require_record(sid)
                if expected_native_session_id is not None:
                    if (
                        not expected_native_session_id
                        or fresh.acp_session_id != expected_native_session_id
                    ):
                        raise ValueError(
                            "expected_native_mismatch: retained native conversation changed"
                        )
                    no_resume = True

                if dedup_key is not None:
                    existing_turn = facade._peek_existing_turn_key(
                        sid,
                        dedup_key,
                        canonical_payload_hash({"prompt": prompt}),
                    )
                    if existing_turn is not None:
                        return existing_turn

                require_not_retiring()
                actor = await facade._ensure_actor_for_record(fresh)
                snap = actor.snapshot()
                if facade._is_stopping(sid, actor=actor):
                    raise SessionStoppingError(
                        f"{SessionStoppingError.code}: Session {sid} is stopping; resume it first"
                    )
                if facade._is_starting(sid, actor=actor):
                    raise ValueError(f"Session {sid} is starting, not idle")
                if snap.state is SessionState.STOPPED:
                    raise SessionStoppedError(
                        f"{SessionStoppedError.code}: Session {sid} is stopped; resume it first"
                    )
                if sid in facade._handoffs_in_progress:
                    raise ValueError(f"Session {sid} handoff is in progress")
                if snap.state is SessionState.RUNNING or facade._has_active_turn_task(sid):
                    raise ValueError(f"Session {sid} is running, not idle")
                if await facade._is_adopted_turn_live(sid, actor):
                    from agent_bridge.adopted_turn import AdoptedTurnBusyError

                    raise AdoptedTurnBusyError(f"Session {sid} is running, not idle")
                require_not_retiring()
                snap = actor.snapshot()
                if facade._is_stopping(sid, actor=actor):
                    raise SessionStoppingError(
                        f"{SessionStoppingError.code}: Session {sid} is stopping; resume it first"
                    )
                if facade._is_starting(sid, actor=actor):
                    raise ValueError(f"Session {sid} is starting, not idle")
                if snap.state is SessionState.STOPPED:
                    raise SessionStoppedError(
                        f"{SessionStoppedError.code}: Session {sid} is stopped; resume it first"
                    )
                if facade._registry.count_pending_prompts(sid) > 0:
                    raise ValueError(f"Session {sid} has queued prompts, not idle")
                if no_resume and (snap.state is SessionState.DISCONNECTED or actor.driver is None):
                    raise SessionNotRunningError(
                        f"{SessionNotRunningError.code}: Session {sid} has no running client"
                    )

                return await facade._admit_turn_locked(
                    sid,
                    actor,
                    prompt,
                    dedup_key=dedup_key,
                )
        finally:
            facade._active_v2_admissions -= 1

    async def submit_or_queue_prompt(
        self,
        session_id: str,
        prompt: str,
        *,
        caller_id: str | None = None,
        no_resume: bool = False,
        dedup_key: str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            from .legacy_inflight import phase_a_input_reject_reason

            if (reject := phase_a_input_reject_reason(facade, session_id)) is not None:
                raise ValueError(f"{reject}: Session {session_id} cannot accept prompts yet")
            return dict(
                await facade._legacy.submit_or_queue_prompt(
                    session_id,
                    prompt,
                    caller_id=caller_id,
                    no_resume=no_resume,
                    **kwargs,
                )
            )
        sid = record.session_id

        import agent_bridge.session_manager  # noqa: F401 -- initialize before session_prompts
        from agent_bridge.session_prompts import (
            SessionNotRunningError,
            SessionStoppedError,
            SessionStoppingError,
        )

        facade._active_v2_admissions += 1
        try:
            async with facade._turn_lock_for(sid):
                fresh = facade._require_record(sid)
                if dedup_key is not None:
                    existing_turn = facade._peek_existing_turn_key(
                        sid,
                        dedup_key,
                        canonical_payload_hash({"prompt": prompt}),
                    )
                    if existing_turn is not None:
                        existing_actor = facade._engine.get_actor(sid)
                        state = existing_actor.snapshot().state if existing_actor is not None else fresh.state
                        return {
                            "queued": False,
                            "turn_index": existing_turn,
                            "status": STATE_TO_STATUS[state].value,
                            "session_id": sid,
                        }
                if facade._end_assignment_held(sid):
                    raise SessionStoppingError(
                        f"{SessionStoppingError.code}: Session {sid} has an unresolved retirement"
                    )
                self._require_turn_writer_available()
                actor = await facade._ensure_actor_for_record(fresh)
                snap = actor.snapshot()
                if facade._is_stopping(sid, actor=actor) or facade._end_assignment_held(sid):
                    raise SessionStoppingError(
                        f"{SessionStoppingError.code}: Session {sid} is stopping; resume it first"
                    )
                is_starting = facade._is_starting(sid, actor=actor)
                if not is_starting and snap.state is SessionState.STOPPED:
                    raise SessionStoppedError(
                        f"{SessionStoppedError.code}: Session {sid} is stopped; resume it first"
                    )
                adopted_busy = False if is_starting else await facade._is_adopted_turn_live(sid, actor)
                snap = actor.snapshot()
                if facade._is_stopping(sid, actor=actor) or facade._end_assignment_held(sid):
                    raise SessionStoppingError(
                        f"{SessionStoppingError.code}: Session {sid} is stopping; resume it first"
                    )
                self._require_turn_writer_available()
                is_starting = facade._is_starting(sid, actor=actor)
                if not is_starting and snap.state is SessionState.STOPPED:
                    raise SessionStoppedError(
                        f"{SessionStoppedError.code}: Session {sid} is stopped; resume it first"
                    )
                disconnected_unverified = (
                    not is_starting
                    and not no_resume
                    and actor.driver is None
                    and snap.state is SessionState.DISCONNECTED
                )
                has_managed_backlog = facade._oldest_legacy_managed_created_at(sid) is not None
                must_queue = (
                    is_starting
                    or snap.state is SessionState.RUNNING
                    or facade._has_active_turn_task(sid)
                    or adopted_busy
                    or disconnected_unverified
                    or sid in facade._handoffs_in_progress
                    or facade._registry.count_pending_prompts(sid) > 0
                    or has_managed_backlog
                    or facade._is_draining()
                )
                if must_queue:
                    qid, pos = facade._registry.enqueue_pending_prompt(
                        sid,
                        prompt,
                        caller_id=caller_id,
                        dedup_key=dedup_key,
                    )
                    if is_starting:
                        queued_status = SessionStatus.STARTING.value
                    else:
                        if disconnected_unverified:
                            facade._schedule_pending_drain(sid)
                        elif has_managed_backlog and snap.state is SessionState.IDLE:
                            facade._schedule_managed_message_drain(sid)
                        queued_status = STATE_TO_STATUS[snap.state].value
                    return {
                        "queued": True,
                        "queue_id": qid + _V2_QUEUE_ID_OFFSET,
                        "position": pos,
                        "status": queued_status,
                        "session_id": sid,
                    }
                if no_resume and (snap.state is SessionState.DISCONNECTED or actor.driver is None):
                    raise SessionNotRunningError(
                        f"{SessionNotRunningError.code}: Session {sid} has no running client"
                    )
                # Recheck drain gate right before allocation after any await above.
                if facade._is_draining():
                    qid, pos = facade._registry.enqueue_pending_prompt(
                        sid,
                        prompt,
                        caller_id=caller_id,
                        dedup_key=dedup_key,
                    )
                    return {
                        "queued": True,
                        "queue_id": qid + _V2_QUEUE_ID_OFFSET,
                        "position": pos,
                        "status": STATE_TO_STATUS[actor.snapshot().state].value,
                        "session_id": sid,
                    }
                turn_index = await facade._admit_turn_locked(
                    sid,
                    actor,
                    prompt,
                    dedup_key=dedup_key,
                )
                return {
                    "queued": False,
                    "turn_index": turn_index,
                    "status": SessionStatus.RUNNING.value,
                    "session_id": sid,
                }
        finally:
            facade._active_v2_admissions -= 1

    def list_pending_queue(self, session_id: str) -> list[dict[str, Any]]:
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is not None:
            v2_items = [
                {**item, "id": int(item["id"]) + _V2_QUEUE_ID_OFFSET}
                for item in facade._registry.list_pending_prompts(record.session_id)
            ]
            legacy_items = facade._list_legacy_managed_queue(record.session_id)
            combined = [*v2_items, *legacy_items]
            combined.sort(key=lambda item: (float(item.get("created_at", 0.0)), int(item["id"])))
            return combined
        return list(facade._legacy.list_pending_queue(session_id))

    def remove_pending_prompt(self, session_id: str, queue_id: int) -> bool:
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is not None:
            if queue_id > _V2_QUEUE_ID_OFFSET:
                return facade._registry.remove_pending_prompt(
                    record.session_id, queue_id - _V2_QUEUE_ID_OFFSET
                )
            in_v2 = any(
                int(item["id"]) == queue_id
                for item in facade._registry.list_pending_prompts(record.session_id)
            )
            in_legacy = any(
                int(item["id"]) == queue_id
                for item in facade._list_legacy_managed_queue(record.session_id)
            )
            # Refuse ambiguous pre-upgrade raw IDs present in both queues so neither is
            # deleted by mistake; callers delete v2 prompts via their offset public ID.
            if in_v2 and in_legacy:
                return False
            if in_legacy:
                return facade._remove_legacy_managed_prompt(record.session_id, queue_id)
            if in_v2 and not facade._has_managed_receipt(record.session_id, queue_id):
                return facade._registry.remove_pending_prompt(record.session_id, queue_id)
            return False
        return bool(facade._legacy.remove_pending_prompt(session_id, queue_id))

    def clear_pending_queue(self, session_id: str) -> None:
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is not None:
            cleared = (
                facade._registry.clear_pending_prompts(record.session_id)
                + facade._clear_legacy_managed_queue(record.session_id)
            )
            if cleared > 0:
                facade._event_log_for(record.session_id).append("queue_cleared", {"cleared": cleared})
            return
        facade._legacy.clear_pending_queue(session_id)
