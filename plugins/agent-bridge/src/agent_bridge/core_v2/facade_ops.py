"""ACP event projection, adopted-turn checks, and interactive/resync/handoff ops for ``core_v2``."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import time
from typing import TYPE_CHECKING, Any, cast

from .actor import SessionActor, SessionState
from .legacy_inflight import in_flight_legacy_session_ids, refresh_legacy_drain_result
from .session_view import deserialize_spawn_target

if TYPE_CHECKING:
    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord

log = logging.getLogger("agent-bridge.core-v2.facade")
_monotonic = time.monotonic


class _FacadeOpsMixin:
    """ACP event reduction, background/adopted busy checks, and interactive/resync/handoff ops."""

    def _detach_meta_patches(self) -> dict[str, dict[str, Any]]:
        """Atomically detach a deep copy of pending metadata patches on the owner loop."""
        facade = cast("CoreV2SessionFacade", self)
        batch = {
            sid: dict(patch)
            for sid, patch in facade._pending_meta_patches.items()
            if patch
        }
        facade._pending_meta_patches.clear()
        return batch

    def _write_meta_batch_sync(self, batch: dict[str, dict[str, Any]]) -> None:
        """Persist a detached metadata batch to SQLite (safe for worker threads)."""
        facade = cast("CoreV2SessionFacade", self)
        for sid, patch in batch.items():
            if patch and facade._registry.get(sid) is not None:
                with contextlib.suppress(Exception):
                    facade._registry.merge_metadata(sid, patch)

    def _schedule_meta_flush(self) -> None:
        """Schedule a single coalesced background flush of hot metadata projections."""
        facade = cast("CoreV2SessionFacade", self)
        if facade._closed:
            return
        task = facade._meta_flush_task
        if task is not None and not task.done():
            return

        async def _flush_later() -> None:
            current = asyncio.current_task()
            try:
                await asyncio.sleep(0.1)
                batch = facade._detach_meta_patches()
                if batch:
                    await asyncio.to_thread(facade._write_meta_batch_sync, batch)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("Coalesced metadata flush failed", exc_info=True)
            finally:
                if facade._meta_flush_task is current:
                    facade._meta_flush_task = None
                if facade._pending_meta_patches and not facade._closed:
                    facade._schedule_meta_flush()

        with contextlib.suppress(RuntimeError):
            facade._meta_flush_task = asyncio.get_running_loop().create_task(_flush_later())

    def _flush_meta_patches_sync(self) -> None:
        """Persist any queued in-memory projection patches to SQLite on the owner loop."""
        facade = cast("CoreV2SessionFacade", self)
        facade._write_meta_batch_sync(facade._detach_meta_patches())

    def _reduce_acp_event(self, session_id: str, event_type: str, data: dict[str, Any]) -> None:
        """Journal an ACP event and update progress, usage, and context-threshold state."""
        facade = cast("CoreV2SessionFacade", self)
        capture = facade._replay_capture.get(session_id)
        if capture is not None:
            capture.append((event_type, dict(data)))
            return
        event_log = facade._event_log_for(session_id)
        event_log.append(event_type, data)

        if data.get("history_replay") is True:
            return

        now = time.time()
        facade._last_output_at[session_id] = now
        meta_patch = facade._pending_meta_patches.setdefault(session_id, {})
        meta_patch["last_output_at"] = now

        if event_type == "agent_message":
            from agent_bridge.session_manager import _parse_progress_markers

            markers = _parse_progress_markers(str(data.get("text", "")))
            if markers:
                prog = facade._progress.setdefault(session_id, {})
                prog.update(markers)
                meta_patch["progress"] = dict(prog)

        if event_type == "usage_update":
            cached = facade._usage_cache.get(session_id)
            if cached is None:
                rec = facade._registry.get(session_id)
                prev_meta = rec.metadata if rec is not None else {}
                cached = {
                    "context_size": prev_meta.get("context_size"),
                    "context_used": prev_meta.get("context_used"),
                    "usage_model": prev_meta.get("usage_model"),
                    "last_usage_at": prev_meta.get("last_usage_at"),
                }
                facade._usage_cache[session_id] = cached
            if "context_size" in data:
                cached["context_size"] = data.get("context_size")
            if "context_used" in data:
                cached["context_used"] = data.get("context_used")
            incoming_model = data.get("model")
            if isinstance(incoming_model, str) and incoming_model:
                cached["usage_model"] = incoming_model
            cached["last_usage_at"] = now

            ctx_size = cached["context_size"]
            ctx_used = cached["context_used"]
            usage_model = cached["usage_model"]
            meta_patch["context_size"] = ctx_size
            meta_patch["context_used"] = ctx_used
            if usage_model:
                meta_patch["usage_model"] = usage_model
            meta_patch["last_usage_at"] = now

            db = facade._legacy_db()
            if db is not None and callable(getattr(db, "update_session_usage", None)):
                with contextlib.suppress(Exception):
                    db.update_session_usage(
                        session_id,
                        context_size=ctx_size,
                        context_used=ctx_used,
                        usage_model=usage_model,
                        now=now,
                    )

            if (
                isinstance(ctx_size, int)
                and ctx_size > 0
                and isinstance(ctx_used, int)
                and ctx_used >= 0
            ):
                pct = (ctx_used / ctx_size) * 100.0
                thresholds = getattr(facade._legacy, "_thresholds", None)
                crit = getattr(thresholds, "critical", None)
                warn = getattr(thresholds, "warning", None)
                crossed = facade._crossed_thresholds.setdefault(session_id, set())
                if isinstance(crit, (int, float)) and pct >= float(crit) and "critical" not in crossed:
                    crossed.add("critical")
                    event_log.append(
                        "context_critical",
                        {
                            "context_size": ctx_size,
                            "context_used": ctx_used,
                            "context_pct": round(pct, 1),
                            "threshold": crit,
                            "message": "Context window usage critical -- consider handoff",
                        },
                    )
                elif isinstance(warn, (int, float)) and pct >= float(warn) and "warning" not in crossed:
                    crossed.add("warning")
                    event_log.append(
                        "context_warning",
                        {
                            "context_size": ctx_size,
                            "context_used": ctx_used,
                            "context_pct": round(pct, 1),
                            "threshold": warn,
                            "message": "Context window usage elevated -- prepare for handoff",
                        },
                    )

        facade._schedule_meta_flush()

    def _restore_progress_from_events(self, session_id: str) -> None:
        """Rebuild in-memory progress projection from durable metadata and EventLog."""
        facade = cast("CoreV2SessionFacade", self)
        prog = facade._progress.setdefault(session_id, {})
        rec = facade._registry.get(session_id)
        if rec is not None and isinstance(rec.metadata.get("progress"), dict):
            prog.update(rec.metadata["progress"])
        for ev in facade._event_log_for(session_id).get_events(0):
            if ev.event == "agent_message" and ev.data.get("history_replay") is not True:
                from agent_bridge.session_manager import _parse_progress_markers

                markers = _parse_progress_markers(str(ev.data.get("text", "")))
                if markers:
                    prog.update(markers)

    @staticmethod
    def _active_background_tasks(actor: SessionActor | None) -> list[str]:
        if actor is None or actor.driver is None:
            return []
        client = getattr(actor.driver, "acp_client", None)
        if client is None:
            return []
        tasks = getattr(client, "active_background_tasks", None)
        if isinstance(tasks, list) and tasks:
            return list(tasks)
        shells = getattr(client, "active_background_shells", None)
        scheds = getattr(client, "active_schedules", None)
        if getattr(client, "has_active_background_tasks", False) and not (shells or scheds):
            return ["background"]
        return []

    def _active_async_busy_items(
        self, session_id: str, actor: SessionActor | None,
        *, include_in_flight: bool = False, allow_unadopted: bool = False,
    ) -> list[str]:
        from .adopted_reconcile import active_async_busy_items
        return active_async_busy_items(
            cast("CoreV2SessionFacade", self), session_id, actor,
            include_in_flight=include_in_flight, allow_unadopted=allow_unadopted,
        )

    async def _adopt_if_reattached(
        self, session_id: str, actor: SessionActor,
        *, acp_session_id: str | None, allow_stopping: bool = False, timeout: float | None = None,
    ) -> bool:
        """Adopt a surviving reattached Host without issuing ``session/load``."""
        from .adopted_reconcile import complete_reattached_host_adoption
        if not actor.reattached_host:
            return False
        _acp_sid, adopted_ok = await complete_reattached_host_adoption(
            cast("CoreV2SessionFacade", self), session_id, actor, acp_session_id,
            timeout=timeout, allow_stopping=allow_stopping,
        )
        return adopted_ok

    async def _is_adopted_turn_live(
        self,
        session_id: str,
        actor: SessionActor,
        *,
        recover_disconnected: bool = False,
    ) -> bool:
        """Bounded Host inspection for a reattached Host that may still run an adopted turn.

        Follows ``adopted_turn.py`` fail-closed semantics: only a Host explicitly
        reporting ``turn_in_flight=False`` with ``turn_tracking_reliable=True``
        clears the adopted mark. Any unknown/unreachable/uninspectable Host counts
        as live so conditional teardown or admission never clobbers an in-flight turn.
        """
        facade = cast("CoreV2SessionFacade", self)
        driver = actor.driver
        if recover_disconnected and driver is None and actor.snapshot().state is SessionState.DISCONNECTED:
            reattached = await actor.try_reattach(passive=True)
            if reattached is not None:
                facade._adopted_hosts.add(session_id)
                rec = facade._registry.get(session_id)
                await facade._adopt_if_reattached(
                    session_id,
                    actor,
                    acp_session_id=rec.acp_session_id if rec is not None else None,
                )
                driver = actor.driver
            elif actor.snapshot().state is SessionState.STOPPED:
                return False
            else:
                return True
        from .adopted_reconcile import (
            clear_adopted_turn_mark,
            has_unsettled_adopted_turn,
            probe_adopted_turn_state,
        )

        if session_id in facade._reattach_pending:
            return True
        if actor.snapshot().state is SessionState.STOPPED:
            clear_adopted_turn_mark(facade, session_id)
            return False
        stop_seq = facade._stop_seqs().get(session_id, 0)
        client = getattr(driver, "acp_client", None) if driver is not None else None
        if not has_unsettled_adopted_turn(facade, session_id, client=client):
            return False

        state = await probe_adopted_turn_state(facade, session_id, actor)
        cur_actor = facade._engine.get_actor(session_id)
        cur_driver = getattr(cur_actor, "driver", None) if cur_actor is not None else None
        cur_client = getattr(cur_driver, "acp_client", None) if cur_driver is not None else None
        if (
            cur_actor is not actor
            or cur_driver is not driver
            or cur_client is not client
            or facade._stop_seqs().get(session_id, 0) != stop_seq
        ):
            return True
        if state is False:
            clear_adopted_turn_mark(facade, session_id, client=client)
            facade._sync_record(actor.snapshot())
            return False
        return True

    async def answer_ask_user(
        self,
        session_id: str,
        tool_call_id: str,
        content: dict[str, Any] | None,
        *,
        action: str = "accept",
        request_id: str | None = None,
    ) -> bool:
        """Resolve a parked ``ask_user`` elicitation on a v2 or legacy live session."""
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            return bool(
                await facade._legacy.answer_ask_user(
                    session_id,
                    tool_call_id,
                    content,
                    action=action,
                    request_id=request_id,
                )
            )
        sid = record.session_id
        actor = facade._engine.get_actor(sid)
        client = getattr(actor.driver, "acp_client", None) if actor and actor.driver else None
        if client is None:
            raise ValueError(f"Session {sid} has no live ACP client")
        kwargs: dict[str, Any] = {"action": action}
        if request_id is not None:
            kwargs["request_id"] = request_id
        return bool(client.resolve_elicitation(tool_call_id, content, **kwargs))

    async def answer_permission(
        self,
        session_id: str,
        request_id: str,
        option_id: str,
    ) -> bool:
        """Resolve a correlated permission request on a v2 or legacy live session."""
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            return bool(await facade._legacy.answer_permission(session_id, request_id, option_id))
        sid = record.session_id
        actor = facade._engine.get_actor(sid)
        client = getattr(actor.driver, "acp_client", None) if actor and actor.driver else None
        if client is None:
            raise ValueError(f"Session {sid} has no live ACP client")
        return bool(client.resolve_permission(request_id, option_id))

    async def resync_session(self, session_id: str) -> int:
        """Rebuild a v2 session's event log from authoritative ACP replay, or delegate legacy."""
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            return int(await facade._legacy.resync_session(session_id))
        if facade._is_draining():
            from agent_bridge.session_manager import DaemonDrainingError

            raise DaemonDrainingError("session")
        sid = record.session_id
        async with facade._turn_lock_for(sid):
            fresh = facade._require_record(sid)
            if not fresh.acp_session_id:
                raise ValueError(f"Session {sid} has no ACP conversation ID to resync")
            actor = await facade._ensure_actor_for_record(fresh)
            if (
                actor.snapshot().state is SessionState.RUNNING
                or facade._has_active_turn_task(sid)
                or await facade._is_adopted_turn_live(sid, actor, recover_disconnected=True)
            ):
                raise ValueError(f"Session {sid} is running; cannot resync mid-turn")

            # Capture authoritative replay separately, then atomically rebuild the existing
            # DB-backed EventLog ONLY after load succeeds so DB binding & SSE subscribers survive.
            from agent_bridge.placement_resume import v2_resume_placement_guard

            existing_log = facade._event_log_for(sid)
            captured: list[tuple[str, dict[str, Any]]] = []
            facade._replay_capture[sid] = captured
            try:
                with v2_resume_placement_guard(facade, fresh, actor=actor):
                    await actor.detach(cancel_turn=False)
                    await actor.ensure()
                    driver = actor.driver
                    connect_fn = getattr(driver, "connect", None) if driver is not None else None
                    if callable(connect_fn):
                        params = inspect.signature(connect_fn).parameters
                        kw: dict[str, Any] = {}
                        if "adopt" in params:
                            kw["adopt"] = False
                        if "suppress_replay" in params:
                            kw["suppress_replay"] = False
                        await connect_fn(**kw)
                    facade._sync_record(actor.snapshot(), background_recovery_enabled=True)
            finally:
                facade._replay_capture.pop(sid, None)
            rebuilt_count = existing_log.rebuild(captured)
            return rebuilt_count

    def _synthesize_handoff_brief(self, session_id: str, reason: str | None) -> str:
        """Synthesize a concise warm-start continuation brief from predecessor state."""
        facade = cast("CoreV2SessionFacade", self)
        rec = facade._registry.get(session_id)
        cwd = rec.cwd if rec is not None else "."
        prog = facade._progress.get(session_id, {})
        tail_lines: list[str] = []
        for ev in facade._event_log_for(session_id).get_events(0)[-8:]:
            if ev.event == "user_message":
                txt = str(ev.data.get("content", "")).strip()
                if txt:
                    tail_lines.append(f"User: {txt[:300]}")
            elif ev.event == "agent_message":
                txt = str(ev.data.get("text", "")).strip()
                if txt:
                    tail_lines.append(f"Assistant: {txt[:300]}")
        parts = [
            f"Continuing handoff from session {session_id} (cwd: {cwd}; reason: {reason or 'manual'})."
        ]
        if prog:
            parts.append(f"Recorded progress: {prog}.")
        if tail_lines:
            parts.append("Recent context:\n" + "\n".join(tail_lines[-4:]))
        parts.append("Review workspace state and continue the task from where the predecessor left off.")
        return "\n\n".join(parts)

    async def handoff_session(
        self,
        session_id: str,
        *,
        reason: str | None = None,
        seed: bool = True,
        seed_text: str | None = None,
        handoff_token: str | None = None,
    ) -> Any:
        """Hand off a v2 session to a fresh successor (spawn-then-retire), or delegate legacy."""
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            return await facade._legacy.handoff_session(
                session_id,
                reason=reason,
                seed=seed,
                seed_text=seed_text,
                handoff_token=handoff_token,
            )
        if facade._is_draining():
            from agent_bridge.session_manager import DaemonDrainingError

            raise DaemonDrainingError("session")
        sid = record.session_id
        if sid in facade._handoffs_in_progress:
            raise ValueError(f"Session {sid} handoff is already in progress")
        facade._handoffs_in_progress.add(sid)
        try:
            async with facade._turn_lock_for(sid):
                fresh = facade._require_handoff_predecessor(sid)
                meta = dict(fresh.metadata)
                target = deserialize_spawn_target(meta.get("target"), fresh.cwd)
                from agent_bridge.session_manager import _workspace_key

                raw_agent = meta.get("agent_name")
                rec_agent = str(raw_agent) if isinstance(raw_agent, str) and raw_agent else None
                raw_caller = meta.get("caller_id")
                rec_caller = str(raw_caller) if isinstance(raw_caller, str) and raw_caller else None
                if _workspace_key(rec_agent, target, rec_caller):
                    raise ValueError(
                        f"Session {sid} is a single-checkout (command) agent; "
                        "in-place handoff for those is not yet supported"
                    )
                actor = await facade._ensure_actor_for_record(fresh)
                if (
                    actor.snapshot().state is SessionState.RUNNING
                    or facade._has_active_turn_task(sid)
                    or await facade._is_adopted_turn_live(sid, actor, recover_disconnected=True)
                ):
                    raise ValueError(f"Session {sid} is running; cannot hand off mid-turn")
                if busy_items := facade._active_async_busy_items(sid, actor):
                    from agent_bridge.session_manager import SessionBusyError

                    raise SessionBusyError(sid, busy_items)

            succ_meta: dict[str, Any] = {"predecessor_session_id": sid}
            if meta.get("requires_manual_permission"):
                succ_meta["requires_manual_permission"] = True
            from agent_bridge.placement_locality import start_v2_handoff_successor_guarded

            successor = await start_v2_handoff_successor_guarded(
                facade,
                target,
                predecessor_id=sid,
                agent_name=meta.get("agent_name"),
                caller_id=meta.get("caller_id"),
                caller_session_id=meta.get("caller_session_id"),
                permission_callback=facade._permission_callbacks.get(sid),
                mcp_servers=meta.get("mcp_servers"),
                copilot_args=meta.get("copilot_args"),
                env_overrides=meta.get("env_overrides"),
                caller_owner_ref=meta.get("caller_owner_ref"),
                model=meta.get("model"),
                effort=meta.get("effort"),
                cwd=fresh.cwd,
                metadata=succ_meta,
            )
            succ_id = str(successor.session_id)
            facade._registry.merge_metadata(sid, {"successor_session_id": succ_id})
            facade._link_retirement_safe_succession(sid, succ_id)
            handoff_data = {
                "predecessor_session_id": sid,
                "predecessor_id": sid,
                "successor_session_id": succ_id,
                "successor_id": succ_id,
                "rolled_to": succ_id,
                "reason": reason or "manual",
                "handoff_token": handoff_token,
            }
            facade._event_log_for(sid).append("session_handoff", handoff_data)
            facade._event_log_for(succ_id).append("session_handoff", handoff_data)
            if seed:
                opening = (
                    seed_text
                    if isinstance(seed_text, str) and seed_text.strip()
                    else facade._synthesize_handoff_brief(sid, reason)
                )
                await facade.submit_prompt(succ_id, opening)
            await facade.stop_session(
                sid,
                reap_host=False,
                cancel_turn=False,
                allow_background_recovery=False,
            )
            return successor
        finally:
            facade._handoffs_in_progress.discard(sid)

    async def reattach_session_hosts(
        self,
        *,
        remote_recovery_timeout: float = 60.0,
        claim_hosts: bool = True,
        recover_cold: bool = True,
        recover_exact_ends: bool = False,
    ) -> int:
        """Passively rediscover/reattach persisted ``core_v2`` sessions plus legacy hosts."""
        facade = cast("CoreV2SessionFacade", self)
        if recover_cold and claim_hosts:
            from agent_bridge.placement_locality import reconcile_interrupted_v2_reservations

            reconcile_interrupted_v2_reservations(facade)
        budget = max(0.0, float(remote_recovery_timeout))
        deadline = _monotonic() + budget
        records = facade._registry.list_all()
        from .end_startup import (
            reattach_admission, reconcile_reattached_receipts, startup_end_candidates, wait_startup_end_record,
        )
        preparations = await startup_end_candidates(facade, records, timeout=deadline - _monotonic())
        eligible_states: dict[str, SessionState] = {}

        async def _reattach_admitted(record: CoreV2SessionRecord) -> bool:
            from agent_bridge.placement_resume import v2_resume_placement_guard

            sid = record.session_id
            facade._restore_progress_from_events(sid)
            for turn in facade._registry.list_turns_by_status(sid, "dispatched"):
                facade._registry.update_turn_status(sid, int(turn["turn_index"]), "unknown_interrupted")
                facade._event_log_for(sid).append("turn_recovery_unknown", {
                    "turn_index": int(turn["turn_index"]), "dedup_key": turn.get("dedup_key"),
                })
            if record.state is SessionState.STOPPED and not record.background_recovery_enabled:
                return False
            actor = await asyncio.wait_for(
                facade._ensure_actor_for_record(record), max(0.0, deadline - _monotonic()),
            )
            stop_seq = facade._stop_seqs().get(sid, 0)
            guard = v2_resume_placement_guard(facade, record, actor=actor) if claim_hosts else contextlib.nullcontext()
            with guard:
                snap = await asyncio.wait_for(actor.try_reattach(passive=True), max(0.0, deadline - _monotonic()))
                if snap is None:
                    if (
                        actor.last_reattach_absent
                        and actor.snapshot().state is SessionState.STOPPED
                        and facade._engine.get_actor(sid) is actor
                        and facade._stop_seqs().get(sid, 0) == stop_seq
                        and not facade._is_stopping(sid, actor=actor)
                    ):
                        facade._event_log_for(sid).append("host_child_retired", {"reason": "host_absent"})
                        facade._reattach_pending.discard(sid)
                        facade._adopted_hosts.discard(sid)
                    return False
                from .adopted_reconcile import complete_reattached_host_adoption

                reattached_driver = actor.driver
                acp_sid, _adopted_ok = await complete_reattached_host_adoption(
                    facade, sid, actor, record.acp_session_id,
                    timeout=deadline - _monotonic(),
                    expected_stop_seq=stop_seq,
                )
                if (
                    facade._engine.get_actor(sid) is not actor
                    or actor.driver is not reattached_driver
                    or facade._stop_seqs().get(sid, 0) != stop_seq
                    or facade._is_stopping(sid, actor=actor)
                ):
                    return False
                facade._sync_record(actor.snapshot(), acp_session_id=acp_sid)
            return True

        async def _reattach_one(record: CoreV2SessionRecord) -> bool:
            sid = record.session_id
            try:
                if preparations is None:
                    return False
                if record.exact_end_phase is not None or sid in preparations:
                    if not claim_hosts or not (recover_cold or recover_exact_ends):
                        return False
                    recovered = await wait_startup_end_record(
                        facade, record, timeout=min(1.0, deadline - _monotonic()),
                    )
                    if recovered is None:
                        return False
                    record = recovered
                if record.state is not SessionState.STOPPED or record.background_recovery_enabled:
                    eligible_states[sid] = record.state
                    facade._reattach_pending.add(sid)
                async with reattach_admission(facade, record, timeout=deadline - _monotonic()) as allowed:
                    if not allowed or not await _reattach_admitted(record):
                        return False
                    await reconcile_reattached_receipts(facade, sid, timeout=deadline - _monotonic())
                facade._schedule_pending_drain(sid)
                facade._schedule_managed_message_drain(sid)
                return True
            except Exception as exc:
                log.debug("v2 reattach failed for %s: %s", sid, exc)
                return False

        reattached = 0
        if records:
            outcomes = await asyncio.gather(
                *(_reattach_one(rec) for rec in records),
                return_exceptions=True,
            )
            from .adopted_reconcile import record_v2_reattach_outcomes

            record_v2_reattach_outcomes(
                facade,
                eligible_states,
                [(rec.session_id, item is True) for rec, item in zip(records, outcomes, strict=True)],
            )
            reattached += sum(1 for item in outcomes if item is True)
            if reattached > 0:
                remaining_budget = max(0.0, deadline - _monotonic())
                if remaining_budget > 0.0:
                    from .adopted_reconcile import inspect_adopted_hosts_due

                    for settled_sid in await inspect_adopted_hosts_due(
                        facade, budget_seconds=remaining_budget,
                    ):
                        facade._schedule_pending_drain(settled_sid)
                        facade._schedule_managed_message_drain(settled_sid)

        legacy_reattach = getattr(facade._legacy, "reattach_session_hosts", None)
        if callable(legacy_reattach):
            params = inspect.signature(legacy_reattach).parameters
            fwd: dict[str, Any] = {}
            if "remote_recovery_timeout" in params:
                fwd["remote_recovery_timeout"] = max(0.0, deadline - _monotonic())
            if "claim_hosts" in params:
                fwd["claim_hosts"] = claim_hosts
            if "recover_cold" in params:
                fwd["recover_cold"] = recover_cold
            reattached += int(await legacy_reattach(**fwd))
        return reattached

    def unreattached_restart_sessions(self) -> list[str]:
        """Return previously active/idle legacy and V2 sessions still stopped after restart."""
        from .adopted_reconcile import unreattached_v2_restart_sessions

        return unreattached_v2_restart_sessions(cast("CoreV2SessionFacade", self))

    def set_draining(
        self,
        value: bool,
        *,
        reason: str | None = None,
        source: str | None = None,
    ) -> None:
        facade = cast("CoreV2SessionFacade", self)
        facade._legacy.set_draining(value, reason=reason, source=source)
        if not value:
            facade._wake_queued_sessions()

    def set_private_draining(self, value: bool) -> None:
        facade = cast("CoreV2SessionFacade", self)
        facade._legacy.set_private_draining(value)
        if not value:
            facade._wake_queued_sessions()

    def _v2_running_session_ids(self, *, exclude_session_id: str | None = None) -> list[str]:
        facade = cast("CoreV2SessionFacade", self)
        running: list[str] = []
        for record in facade._registry.list_all():
            if record.session_id == exclude_session_id:
                continue
            actor = facade._engine.get_actor(record.session_id)
            if (
                (actor is not None and actor.snapshot().state is SessionState.RUNNING)
                or (actor is None and record.state is SessionState.RUNNING)
                or facade._has_active_turn_task(record.session_id)
                or record.session_id in facade._adopted_hosts
            ):
                running.append(record.session_id)
        return running

    async def _v2_running_session_ids_async(
        self,
        *,
        exclude_session_id: str | None = None,
    ) -> list[str]:
        facade = cast("CoreV2SessionFacade", self)
        running: list[str] = []
        for record in facade._registry.list_all():
            sid = record.session_id
            if sid == exclude_session_id:
                continue
            actor = facade._engine.get_actor(sid)
            if (
                (actor is not None and actor.snapshot().state is SessionState.RUNNING)
                or (actor is None and record.state is SessionState.RUNNING)
                or facade._has_active_turn_task(sid)
                or (actor is not None and await facade._is_adopted_turn_live(sid, actor))
            ):
                running.append(sid)
        return running

    async def drain(
        self,
        *,
        timeout: float = 300.0,
        poll: float = 1.0,
        force: bool = False,
        reason: str | None = None,
        source: str = "drain-endpoint",
        exclude_session_id: str | None = None,
    ) -> dict[str, Any]:
        """Open the reversible drain gate across v2 and legacy without closing stores."""
        facade = cast("CoreV2SessionFacade", self)
        if refusal := facade._graceful_retirement_refusal():
            return refusal
        v2_error: BaseException | None = None
        legacy_result: dict[str, Any] = {"drained": True}
        legacy_error: BaseException | None = None
        cancel_mode = bool(getattr(facade._legacy, "_cancel_turns_on_redeploy", False))
        deadline = time.monotonic() + max(0.0, float(timeout))

        set_draining = getattr(facade._legacy, "set_draining", None)
        if callable(set_draining):
            with contextlib.suppress(Exception):
                set_draining(True, reason=reason, source=source)

        v2_preserved: list[str] = []
        if cancel_mode:
            for sid in await facade._v2_running_session_ids_async(
                exclude_session_id=exclude_session_id
            ):
                actor = facade._engine.get_actor(sid)
                if actor is not None:
                    driver = actor.driver
                    client = getattr(driver, "acp_client", None) if driver is not None else None
                    force_adopted = (
                        sid in facade._adopted_hosts
                        or bool(getattr(client, "adopted_hosted_turn", False))
                        or actor.reattached_host
                    )
                    try:
                        await actor.interrupt(force=force_adopted)
                    except Exception as exc:
                        if v2_error is None:
                            v2_error = exc
        else:
            v2_preserved = await facade._v2_running_session_ids_async(
                exclude_session_id=exclude_session_id
            )

        legacy_drain = getattr(facade._legacy, "drain", None)
        if callable(legacy_drain):
            legacy_result, legacy_error = await refresh_legacy_drain_result(
                legacy_drain, legacy_result, remaining_timeout=timeout,
                poll=poll, force=force, reason=reason, source=source, exclude_session_id=exclude_session_id,
            )

        sleep_step = max(0.01, min(float(poll), 0.25))
        waited_legacy = bool(in_flight_legacy_session_ids(facade))
        while time.monotonic() < deadline:
            v2_busy_now = await facade._v2_running_session_ids_async(exclude_session_id=exclude_session_id) if cancel_mode else []
            if not v2_busy_now and facade._active_v2_starts <= 0 and facade._active_v2_admissions <= 0 and not in_flight_legacy_session_ids(facade):
                break
            await asyncio.sleep(sleep_step)

        legacy_in_flight = in_flight_legacy_session_ids(facade)
        if waited_legacy and not legacy_in_flight and callable(legacy_drain):
            legacy_result, refresh_err = await refresh_legacy_drain_result(
                legacy_drain, legacy_result, remaining_timeout=deadline - time.monotonic(),
                poll=poll, force=force, reason=reason, source=source, exclude_session_id=exclude_session_id,
            )
            legacy_error = refresh_err if refresh_err is not None else legacy_error
        v2_still_busy = await facade._v2_running_session_ids_async(exclude_session_id=exclude_session_id) if cancel_mode else []
        if v2_still_busy or facade._active_v2_starts > 0 or facade._active_v2_admissions > 0 or legacy_in_flight:
            legacy_result["drained"] = bool(force)
            if "clean" in legacy_result:
                legacy_result["clean"] = False
            legacy_result["v2_busy"] = v2_still_busy
            if legacy_in_flight:
                legacy_result["in_flight_legacy_starts"] = legacy_in_flight
        if v2_preserved:
            legacy_result["v2_preserved"] = v2_preserved

        if v2_error is not None and legacy_error is not None:
            raise RuntimeError(
                f"drain failed in both core_v2 ({v2_error}) and legacy ({legacy_error})"
            ) from v2_error
        if legacy_error is not None:
            raise legacy_error
        if v2_error is not None:
            raise v2_error
        return facade._graceful_retirement_refusal() or legacy_result

    def has_v2_sessions(self) -> bool:
        """True when any ``core_v2``-owned session exists or is mid-start/mid-admission."""
        facade = cast("CoreV2SessionFacade", self)
        return (
            bool(facade._registry.list_all())
            or facade._active_v2_starts > 0
            or facade._active_v2_admissions > 0
        )

    def busy_sessions(self) -> list[str]:
        """Union of legacy and ``core_v2`` busy session IDs."""
        facade = cast("CoreV2SessionFacade", self)
        legacy_fn = getattr(facade._legacy, "busy_sessions", None)
        busy: set[str] = set(legacy_fn() if callable(legacy_fn) else ()) | set(in_flight_legacy_session_ids(facade))
        for record in facade._registry.list_all():
            sid = record.session_id
            actor = facade._engine.get_actor(sid)
            if (
                (actor is not None and actor.snapshot().state is SessionState.RUNNING)
                or (actor is None and record.state is SessionState.RUNNING)
                or facade._has_active_turn_task(sid)
                or sid in facade._adopted_hosts
                or sid in facade._reattach_pending
                or bool(facade._active_async_busy_items(sid, actor, include_in_flight=True))
                or (
                    record.venue_id != "local"
                    and (
                        actor is not None
                        and actor.driver is not None
                        and actor.snapshot().state is not SessionState.IDLE
                    )
                )
            ):
                busy.add(sid)
        return sorted(busy)

    @property
    def live_host_count(self) -> int:
        """Count of live legacy plus ``core_v2`` Session Hosts."""
        facade = cast("CoreV2SessionFacade", self)
        legacy_count = int(getattr(facade._legacy, "live_host_count", 0))
        v2_count = 0
        for record in facade._registry.list_all():
            actor = facade._engine.get_actor(record.session_id)
            if (
                (actor is not None and actor.driver is not None)
                or record.state in (SessionState.IDLE, SessionState.RUNNING, SessionState.DISCONNECTED)
                or (record.state is SessionState.STOPPED and record.background_recovery_enabled)
            ):
                v2_count += 1
        return legacy_count + v2_count

    async def _check_hosting_policy(
        self,
        target_or_record: Any,
        *,
        operation: str,
    ) -> None:
        """Enforce installation-qualified ``hosting_policy`` for v2 launches and resumes."""
        from agent_bridge.hosting_policy import require_target_hosting
        from agent_bridge.transport import SpawnTarget

        if isinstance(target_or_record, SpawnTarget):
            target = target_or_record
        else:
            target = deserialize_spawn_target(
                target_or_record.metadata.get("target"),
                target_or_record.cwd,
            )
        await require_target_hosting(target, operation=operation)

    def _find_active_ws_conflict(
        self,
        ws_key: tuple[str, ...],
        *,
        include_legacy: bool = True,
    ) -> tuple[str, Any, str | None, bool] | None:
        """Find any active v2 (reserved or registered) or legacy occupant of ``ws_key``."""
        from agent_bridge.session_manager import _ACTIVE_STATES, _workspace_key

        from .session_view import STATE_TO_STATUS

        facade = cast("CoreV2SessionFacade", self)
        reserved_sid = facade._reserved_ws_keys.get(ws_key)
        if reserved_sid is not None:
            return (reserved_sid, None, None, True)
        for rec in facade._registry.list_all():
            meta = rec.metadata
            raw_agent = meta.get("agent_name")
            rec_agent = str(raw_agent) if isinstance(raw_agent, str) and raw_agent else None
            raw_caller = meta.get("caller_id")
            rec_caller = str(raw_caller) if isinstance(raw_caller, str) and raw_caller else None
            rec_target = deserialize_spawn_target(meta.get("target"), rec.cwd)
            if _workspace_key(rec_agent, rec_target, rec_caller) == ws_key:
                return (rec.session_id, STATE_TO_STATUS[rec.state], rec.acp_session_id, False)
        if include_legacy:
            for sess in facade._legacy.list_sessions():
                if getattr(sess, "status", None) not in _ACTIVE_STATES:
                    continue
                s_target = getattr(sess, "target", None)
                if s_target is None:
                    continue
                if (
                    _workspace_key(
                        getattr(sess, "agent_name", None),
                        s_target,
                        getattr(sess, "caller_id", None),
                    )
                    == ws_key
                ):
                    return (
                        str(sess.session_id),
                        sess.status,
                        getattr(sess, "acp_session_id", None),
                        False,
                    )
        return None

    async def shutdown_core_v2(self) -> None:
        """Final non-destructive teardown of the ``core_v2`` engine, transports, and registry."""
        facade = cast("CoreV2SessionFacade", self)
        facade._closed = True
        errors: list[BaseException] = []
        from agent_bridge.queued_resume import cancel_all_queued_resumes
        from .end_startup import drain_startup_end_workers

        await cancel_all_queued_resumes(facade._legacy)
        for drain_task in list(facade._drain_tasks):
            if not drain_task.done():
                drain_task.cancel()
        if facade._drain_tasks:
            await asyncio.gather(*facade._drain_tasks, return_exceptions=True)
            facade._drain_tasks.clear()
        for task in list(facade._turn_tasks.values()):
            if not task.done():
                task.cancel()
        if facade._turn_tasks:
            await asyncio.gather(*facade._turn_tasks.values(), return_exceptions=True)
            facade._turn_tasks.clear()
        await drain_startup_end_workers(facade)
        flush_task = facade._meta_flush_task
        if flush_task is not None and not flush_task.done():
            flush_task.cancel()
            await asyncio.gather(flush_task, return_exceptions=True)
        facade._meta_flush_task = None
        facade._flush_meta_patches_sync()
        try:
            await facade._engine.shutdown()
        except Exception as exc:
            errors.append(exc)
        finally:
            try:
                for transport in list(facade._transports.values()):
                    aclose = getattr(transport, "aclose", None)
                    if callable(aclose):
                        try:
                            await aclose()
                        except Exception as exc:
                            errors.append(exc)
            finally:
                with contextlib.suppress(Exception):
                    facade._registry.close()
        if len(errors) == 1:
            raise errors[0]
        if len(errors) > 1:
            summary = "; ".join(str(err) for err in errors)
            raise RuntimeError(
                f"core_v2 shutdown encountered {len(errors)} errors: {summary}"
            ) from errors[0]
