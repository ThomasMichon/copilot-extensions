"""Compatibility bridges adapting legacy HTTP/CLI routes onto ``CoreV2SessionFacade``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from typing import TYPE_CHECKING, Any, cast

from agent_bridge.transport import SpawnTarget

from .actor import SessionState
from .session_view import STATE_TO_STATUS

if TYPE_CHECKING:
    from .facade import CoreV2SessionFacade

log = logging.getLogger("agent-bridge.core-v2.compat")


class _FacadeCompatMixin:
    """Bridges managed-message, keyed-creation, exact stop/end, and native-send routes to ``core_v2``."""

    def owns_core_v2_session(self, session_id: str) -> bool:
        """Return whether ``session_id`` resolves to a session managed by ``core_v2``."""
        facade = cast("CoreV2SessionFacade", self)
        return facade._resolve_v2_record(session_id) is not None

    def has_core_v2_create_key(self, creation_key: str) -> bool:
        """Return whether ``creation_key`` is already persisted in ``core_v2``."""
        facade = cast("CoreV2SessionFacade", self)
        return facade._registry.lookup_create_key(creation_key) is not None

    def _sync_legacy_db_status(
        self,
        session_id: str,
        status: str,
        *,
        acp_session_id: str | None = None,
    ) -> None:
        """Keep the history-parent row in legacy ``sessions.db`` aligned with ``core_v2`` state."""
        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is None:
            return
        now = time.time()
        record = facade._registry.get(session_id)
        if record is not None:
            facade._ensure_db_session_row(db, record, session_id)
        update_status = getattr(db, "update_session_status", None)
        if callable(update_status):
            with contextlib.suppress(Exception):
                update_status(session_id, status, now)
        eff_native = acp_session_id or (record.acp_session_id if record is not None else None)
        if eff_native:
            with contextlib.suppress(Exception):
                db.execute_write(
                    "UPDATE sessions SET acp_session_id = ?, updated_at = ? WHERE id = ?",
                    (eff_native, now, session_id),
                )

    def _oldest_legacy_managed_created_at(self, session_id: str) -> float | None:
        """Return the ``created_at`` of the oldest queued managed message for ``session_id``."""
        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is None:
            return None
        try:
            rows = db.execute_read(
                "SELECT created_at FROM pending_prompts WHERE session_id = ? "
                "ORDER BY id ASC LIMIT 1",
                (session_id,),
            )
            return float(rows[0]["created_at"]) if rows else None
        except Exception:
            return None

    def _list_legacy_managed_queue(self, session_id: str) -> list[dict[str, Any]]:
        """List queued managed-message rows in ``sessions.db`` for a ``core_v2`` session."""
        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is None:
            return []
        try:
            rows = db.execute_read(
                "SELECT id, caller_id, prompt, created_at FROM pending_prompts "
                "WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            )
        except Exception:
            return []
        return [
            {
                "id": int(r["id"]),
                "session_id": session_id,
                "caller_id": r["caller_id"],
                "prompt": str(r["prompt"]),
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]

    def _remove_legacy_managed_prompt(self, session_id: str, queue_id: int) -> bool:
        """Delete one queued managed-message row and record its receipt as ``removed``."""
        from agent_bridge.managed_messages import removed

        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is None:
            return False
        with db._runtime_transaction(write=True, full_sync=True) as conn:
            removed(conn, session_id, int(queue_id))
            cur = conn.execute(
                "DELETE FROM pending_prompts WHERE session_id = ? AND id = ?",
                (session_id, int(queue_id)),
            )
            return bool(cur.rowcount > 0)

    def _clear_legacy_managed_queue(self, session_id: str) -> int:
        """Clear all queued managed-message rows for ``session_id`` and mark receipts ``removed``."""
        from agent_bridge.managed_messages import removed

        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is None:
            return 0
        with db._runtime_transaction(write=True, full_sync=True) as conn:
            removed(conn, session_id)
            cur = conn.execute(
                "DELETE FROM pending_prompts WHERE session_id = ?",
                (session_id,),
            )
            return int(cur.rowcount or 0)

    def _reconcile_pending_receipt_turns(self, session_id: str) -> None:
        """Promote ``pending_receipt`` reservations whose receipt committed; release uncommitted ones."""
        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is None:
            return
        pending = facade._registry.list_pending_receipt_turns(session_id)
        promoted = False
        for item in pending:
            turn_index = int(item["turn_index"])
            dedup_key = item.get("dedup_key")
            committed = False
            if isinstance(dedup_key, str) and dedup_key.startswith("managed-msg:"):
                raw_qid = dedup_key.partition(":")[2]
                if raw_qid.isdigit():
                    rows = db.execute_read(
                        "SELECT state FROM managed_message_receipts "
                        "WHERE session_id = ? AND queue_id = ?",
                        (session_id, int(raw_qid)),
                    )
                    committed = bool(rows and rows[0]["state"] == "handoff_committed")
            elif isinstance(dedup_key, str) and dedup_key:
                rows = db.execute_read(
                    "SELECT 1 FROM turns WHERE session_id = ? AND acquisition_delivery_id = ?",
                    (session_id, dedup_key),
                )
                committed = bool(rows)
            if committed:
                facade._registry.update_turn_status(session_id, turn_index, "admitted")
                promoted = True
            else:
                facade._registry.release_uncommitted_turn(
                    session_id, turn_index, dedup_key if isinstance(dedup_key, str) else None
                )
        if promoted:
            facade._schedule_pending_drain(session_id)

    def heartbeat_work_pending(self) -> bool:
        """Report whether legacy OR ``core_v2`` sessions have work requiring heartbeat ticks."""
        facade = cast("CoreV2SessionFacade", self)
        legacy_fn = getattr(facade._legacy, "heartbeat_work_pending", None)
        if callable(legacy_fn) and bool(legacy_fn()):
            return True
        if facade._registry.list_all():
            return True
        db = facade._legacy_db()
        if db is not None:
            with contextlib.suppress(Exception):
                rows = db.execute_read(
                    "SELECT 1 FROM managed_message_receipts WHERE state = 'queued' LIMIT 1"
                )
                if rows:
                    return True
        return False

    async def refresh_host_reapable(self) -> None:
        """Run legacy reapable refresh plus the ``core_v2`` managed-message heartbeat backstop."""
        from agent_bridge import managed_messages

        facade = cast("CoreV2SessionFacade", self)
        legacy_fn = getattr(facade._legacy, "refresh_host_reapable", None)
        if callable(legacy_fn):
            await legacy_fn()
        await managed_messages.drain_ready(cast(Any, facade))

    def accept_managed_message(
        self,
        session_id: str,
        req: Any,
        background_tasks: Any,
    ) -> dict[str, Any]:
        """Accept ``POST /api/v1/sessions/{sid}/messages`` durably and schedule ``core_v2`` drain."""
        from agent_bridge.managed_messages import accept

        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            raise KeyError(session_id)
        sid = record.session_id
        db = facade._legacy_db()
        if db is None:
            raise RuntimeError("legacy database unavailable for managed message persistence")
        facade._ensure_db_session_row(db, record, sid)
        fence_counts: dict[str, int] = facade.__dict__.setdefault("_exact_end_fence_counts", {})
        receipt = accept(
            db,
            sid,
            req,
            reject_new=(lambda: fence_counts.get(sid, 0) > 0),
        )
        if not receipt.get("duplicate"):
            if background_tasks is not None and hasattr(background_tasks, "add_task"):
                background_tasks.add_task(facade.kick_managed_messages, sid)
            else:
                facade._schedule_managed_message_drain(sid)
        return receipt

    def _schedule_managed_message_drain(self, session_id: str, *, delay: float = 0.0) -> None:
        facade = cast("CoreV2SessionFacade", self)
        if facade._closed or facade._is_draining():
            return

        async def _run() -> None:
            if delay > 0.0:
                await asyncio.sleep(delay)
            await facade.kick_managed_messages(session_id, _retry_delay=delay)

        with contextlib.suppress(RuntimeError):
            task = asyncio.get_running_loop().create_task(_run())
            facade._drain_tasks.add(task)
            task.add_done_callback(facade._drain_tasks.discard)

    async def kick_managed_messages(self, session_id: str, *, _retry_delay: float = 0.0) -> None:
        """Drain queued ``sessions.db.pending_prompts`` rows into ``core_v2`` for ``session_id``.

        Preserves managed-message native-session binding before admission, keeps
        receipts ``queued`` while a turn is running so turn indices are never
        fabricated, and schedules bounded retries on transient recovery errors.
        """
        from agent_bridge.managed_messages import consume
        from .session_view import canonical_payload_hash

        facade = cast("CoreV2SessionFacade", self)
        if facade._closed or facade._is_draining():
            return
        record = facade._resolve_v2_record(session_id)
        if record is None or record.state is SessionState.STOPPED:
            return
        sid = record.session_id
        db = facade._legacy_db()
        if db is None:
            return

        facade._active_v2_admissions += 1
        try:
            while True:
                if facade._closed or facade._is_draining():
                    return
                if sid in facade._handoffs_in_progress:
                    next_delay = min(max(_retry_delay * 2.0, 0.25), 5.0)
                    facade._schedule_managed_message_drain(sid, delay=next_delay)
                    return

                gen_before = facade._turn_generations.get(sid, 0)
                need_recovery = False
                async with facade._turn_lock_for(sid):
                    facade._reconcile_pending_receipt_turns(sid)
                    if facade._closed or facade._is_draining():
                        return
                    if sid in facade._handoffs_in_progress:
                        next_delay = min(max(_retry_delay * 2.0, 0.25), 5.0)
                        facade._schedule_managed_message_drain(sid, delay=next_delay)
                        return
                    fresh = facade._registry.get(sid)
                    if fresh is None or fresh.state is SessionState.STOPPED:
                        return
                    try:
                        rows = db.execute_read(
                            "SELECT p.id, p.caller_id, p.prompt, p.created_at, r.native_session_id "
                            "FROM pending_prompts p "
                            "LEFT JOIN managed_message_receipts r ON r.queue_id = p.id "
                            "WHERE p.session_id = ? ORDER BY p.id ASC LIMIT 1",
                            (sid,),
                        )
                    except Exception:
                        log.debug("Failed reading managed pending_prompts for %s", sid, exc_info=True)
                        return
                    if not rows:
                        return
                    row = rows[0]
                    queue_id = int(row["id"])
                    prompt = str(row["prompt"])
                    msg_created = float(row["created_at"])
                    expected_native = row["native_session_id"]

                    if expected_native is not None and expected_native != fresh.acp_session_id:
                        with db._runtime_transaction(write=True, full_sync=True) as conn:
                            consume(conn, sid, queue_id, 0, fresh.acp_session_id)
                            conn.execute("DELETE FROM pending_prompts WHERE id = ?", (queue_id,))
                        continue

                    if (
                        facade._has_active_turn_task(sid)
                        or fresh.state is SessionState.RUNNING
                        or facade._registry.peek_next_admitted_turn(sid) is not None
                    ):
                        return

                    # Respect global FIFO order across v2_pending_prompts and managed pending_prompts.
                    v2_nxt = facade._registry.peek_next_pending_prompt(sid)
                    if v2_nxt is not None and float(v2_nxt["created_at"]) < msg_created:
                        facade._schedule_pending_drain(sid)
                        return

                    actor = await facade._ensure_actor_for_record(fresh)
                    snap = actor.snapshot()
                    if snap.state is SessionState.RUNNING:
                        return
                    if snap.state is SessionState.DISCONNECTED or actor.driver is None:
                        need_recovery = True
                        rec_acp_sid = fresh.acp_session_id

                # Perform slow host recovery OUTSIDE _turn_lock_for(sid) so concurrent interrupts
                # can bump _turn_generations immediately, then recheck generation before admission.
                if need_recovery:
                    try:
                        snap = await actor.ensure()
                        facade._sync_record(snap)
                        await facade._adopt_if_reattached(
                            sid, actor, acp_session_id=rec_acp_sid
                        )
                    except Exception as exc:
                        log.debug("Deferred managed message %d for %s: %s", queue_id, sid, exc)
                        next_delay = min(max(_retry_delay * 2.0, 0.25), 5.0)
                        facade._schedule_managed_message_drain(sid, delay=next_delay)
                        return
                    if facade._turn_generations.get(sid, 0) != gen_before:
                        return

                async with facade._turn_lock_for(sid):
                    if facade._turn_generations.get(sid, 0) != gen_before:
                        return
                    if facade._closed or facade._is_draining():
                        return
                    if sid in facade._handoffs_in_progress:
                        next_delay = min(max(_retry_delay * 2.0, 0.25), 5.0)
                        facade._schedule_managed_message_drain(sid, delay=next_delay)
                        return
                    fresh = facade._registry.get(sid)
                    if fresh is None or fresh.state is SessionState.STOPPED:
                        return
                    if expected_native is not None and expected_native != fresh.acp_session_id:
                        with db._runtime_transaction(write=True, full_sync=True) as conn:
                            consume(conn, sid, queue_id, 0, fresh.acp_session_id)
                            conn.execute("DELETE FROM pending_prompts WHERE id = ?", (queue_id,))
                        continue
                    if (
                        facade._has_active_turn_task(sid)
                        or fresh.state is SessionState.RUNNING
                        or facade._registry.peek_next_admitted_turn(sid) is not None
                    ):
                        return
                    actor = await facade._ensure_actor_for_record(fresh)
                    if actor.driver is None or actor.snapshot().state is SessionState.DISCONNECTED:
                        continue
                    if await facade._is_adopted_turn_live(sid, actor):
                        next_delay = min(max(_retry_delay * 2.0, 0.25), 5.0)
                        facade._schedule_managed_message_drain(sid, delay=next_delay)
                        return
                    if facade._closed or facade._is_draining() or facade._turn_generations.get(sid, 0) != gen_before:
                        return
                    if sid in facade._handoffs_in_progress:
                        next_delay = min(max(_retry_delay * 2.0, 0.25), 5.0)
                        facade._schedule_managed_message_drain(sid, delay=next_delay)
                        return
                    still_queued = db.execute_read(
                        "SELECT 1 FROM pending_prompts WHERE id = ? AND session_id = ?",
                        (queue_id, sid),
                    )
                    if not still_queued:
                        continue

                    dedup_key = f"managed-msg:{queue_id}"
                    turn_index, is_new = facade._registry.allocate_turn_index(
                        sid,
                        prompt=prompt,
                        dedup_key=dedup_key,
                        payload_hash=canonical_payload_hash({"prompt": prompt}),
                        initial_status="pending_receipt",
                    )
                    try:
                        with db._runtime_transaction(write=True, full_sync=True) as conn:
                            admitted = consume(conn, sid, queue_id, turn_index, fresh.acp_session_id)
                            conn.execute("DELETE FROM pending_prompts WHERE id = ?", (queue_id,))
                    except Exception:
                        if is_new:
                            facade._registry.release_uncommitted_turn(sid, turn_index, dedup_key)
                        next_delay = min(max(_retry_delay * 2.0, 0.25), 5.0)
                        facade._schedule_managed_message_drain(sid, delay=next_delay)
                        return
                    if not admitted:
                        if is_new:
                            facade._registry.release_uncommitted_turn(sid, turn_index, dedup_key)
                        continue
                    facade._registry.update_turn_status(sid, turn_index, "admitted")
                    if is_new:
                        facade._start_turn_task(
                            sid,
                            actor,
                            prompt,
                            turn_index=turn_index,
                            dedup_key=dedup_key,
                        )
                    return
        finally:
            facade._active_v2_admissions -= 1

    async def start_keyed_v2_session(
        self,
        target: SpawnTarget,
        *,
        creation_key: str,
        creation_prompt: str | None = None,
        agent_name: str | None = None,
        caller_id: str | None = None,
        caller_session_id: str | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        copilot_args: list[str] | None = None,
        env_overrides: dict[str, str] | None = None,
        caller_owner_ref: str | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> tuple[Any, dict[str, Any]]:
        """Idempotently create/reuse a ``core_v2`` session for ``/sessions/workspace-creations``."""
        from agent_bridge.acquisition_contract import AcquisitionRefused
        from .operations import OperationConflictError

        facade = cast("CoreV2SessionFacade", self)
        existing_id = facade._registry.lookup_create_key(creation_key)
        replayed = existing_id is not None
        prompt_present = bool(creation_prompt and creation_prompt.strip())
        try:
            session = await facade.start_session(
                target,
                agent_name=agent_name,
                caller_id=caller_id or creation_key,
                caller_session_id=caller_session_id,
                mcp_servers=mcp_servers,
                copilot_args=copilot_args,
                env_overrides=env_overrides,
                caller_owner_ref=caller_owner_ref,
                model=model,
                effort=effort,
                creation_key=creation_key,
                use_core_v2=True,
                metadata={
                    "creation_prompt_present": prompt_present,
                    "creation_prompt": creation_prompt if prompt_present else "",
                },
            )
        except (ValueError, OperationConflictError) as exc:
            raise AcquisitionRefused("creation_conflict", str(exc)) from exc

        sid = session.session_id
        turn_index: int | None = None
        if prompt_present and creation_prompt is not None:
            try:
                res = await facade.submit_or_queue_prompt(
                    sid,
                    creation_prompt,
                    caller_id=caller_id or creation_key,
                    dedup_key=f"creation-prompt:{creation_key}",
                )
            except (ValueError, OperationConflictError) as exc:
                raise AcquisitionRefused("creation_conflict", str(exc)) from exc
            raw_idx = res.get("turn_index")
            turn_index = int(raw_idx) if isinstance(raw_idx, int) else 0

        refreshed = facade.get_session(sid) or session
        receipt: dict[str, Any] = {
            "version": 1,
            "status": "complete",
            "key": creation_key,
            "replayed": replayed,
            "session_id": sid,
            "native_session_id": refreshed.acp_session_id,
            "turn_index": turn_index,
        }
        return refreshed, receipt

    async def end_session_exact_v2(
        self,
        session_id: str,
        native_session_id: str,
        *,
        if_idle: bool = False,
    ) -> Any:
        """End a local ``core_v2`` session bound strictly to ``native_session_id`` under the turn lock."""
        from agent_bridge.managed_exact_end import ExactEndResult
        from agent_bridge.session_manager import SessionBusyError
        from .actor import SessionSnapshot
        from .session_view import deserialize_spawn_target

        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            raise KeyError(session_id)
        sid = record.session_id

        fence_counts: dict[str, int] = facade.__dict__.setdefault("_exact_end_fence_counts", {})
        fence_counts[sid] = fence_counts.get(sid, 0) + 1
        try:
            async with facade._turn_lock_for(sid):
                # Re-validate native identity AFTER acquiring the turn lock so concurrent
                # resume/recovery cannot replace the conversation beneath teardown.
                fresh = facade._registry.get(sid)
                if fresh is None:
                    raise KeyError(sid)
                if not native_session_id or fresh.acp_session_id != native_session_id:
                    raise ValueError("expected_native_mismatch")
                target = deserialize_spawn_target(fresh.metadata.get("target"), fresh.cwd)
                if target.type != "local":
                    raise ValueError("native_end_owner_unsupported")

                actor = await facade._ensure_actor_for_record(fresh)
                bg_tasks = facade._active_background_tasks(actor)
                if bg_tasks:
                    raise SessionBusyError(sid, bg_tasks)

                if if_idle:
                    if actor.driver is None and (
                        fresh.state is not SessionState.STOPPED or fresh.background_recovery_enabled
                    ):
                        reattached = await actor.try_reattach(passive=True)
                        if reattached is not None:
                            facade._adopted_hosts.add(sid)
                        elif actor.snapshot().state is not SessionState.STOPPED:
                            raise ValueError("native_end_not_idle")
                    # Re-check native ID after any passive reattach before mutating.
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
                        or facade._has_active_turn_task(sid)
                        or fresh.state is SessionState.RUNNING
                        or await facade._is_adopted_turn_live(sid, actor)
                    ):
                        raise ValueError("native_end_not_idle")
                    try:
                        snap = await actor.stop_if_idle(
                            extra_busy_check=lambda: (
                                facade._has_active_turn_task(sid)
                                or facade._registry.count_pending_prompts(sid) > 0
                                or bool(facade._active_background_tasks(actor))
                                or sid in facade._adopted_hosts
                            ),
                        )
                    except SessionBusyError as exc:
                        raise ValueError("native_end_not_idle") from exc
                    facade._retire_ended_session(sid, snap)
                else:
                    cleared = (
                        facade._registry.clear_pending_prompts(sid)
                        + facade._clear_legacy_managed_queue(sid)
                    )
                    if cleared > 0:
                        facade._event_log_for(sid).append("queue_cleared", {"cleared": cleared})
                    await facade.stop_session(
                        sid,
                        force=False,
                        reap_host=True,
                        cancel_turn=True,
                        allow_background_recovery=False,
                    )
                    actor_after = facade._engine.get_actor(sid)
                    snap = (
                        actor_after.snapshot()
                        if actor_after is not None
                        else SessionSnapshot(
                            sid, fresh.venue_id, SessionState.STOPPED, None, 0, 0, None
                        )
                    )
                    facade._retire_ended_session(sid, snap)
        finally:
            rem = fence_counts.get(sid, 1) - 1
            if rem <= 0:
                fence_counts.pop(sid, None)
            else:
                fence_counts[sid] = rem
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
