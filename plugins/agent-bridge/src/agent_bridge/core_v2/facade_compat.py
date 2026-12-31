"""Compatibility bridges adapting legacy HTTP/CLI routes onto ``CoreV2SessionFacade``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

from agent_bridge.transport import SpawnTarget

from .actor import SessionState
from .actor_types import SessionSubscriberState
from .facade_native_compat import _FacadeNativeCompatMixin

if TYPE_CHECKING:
    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord

log = logging.getLogger("agent-bridge.core-v2.compat")


def resolve_keyed_create_id(
    registry: Any, creation_key: str, create_payload: Mapping[str, Any], candidate_id: str,
    *, must_exist: bool = False,
) -> str:
    """Resolve one create key by its raw payload hash. Unless the drift KillSwitch is tripped,
    the normalized hash retained beside it also replays automatic plugin argument drift."""
    from agent_bridge.spawn_target import creation_plugin_drift_killed, normalized_creation_target_facts
    from .session_view import canonical_payload_hash

    normalized = None if creation_plugin_drift_killed() else canonical_payload_hash(
        {**create_payload, "target": normalized_creation_target_facts(dict(create_payload["target"]))},
    )
    resolved: str = registry.resolve_create_key(
        creation_key, canonical_payload_hash(create_payload), candidate_id, normalized_payload_hash=normalized,
        **({"must_exist": True} if must_exist else {}),
    )
    return resolved


class _FacadeCompatMixin(_FacadeNativeCompatMixin):
    """Bridges managed-message, keyed-creation, exact stop/end, and native-send routes to ``core_v2``."""

    @property
    def _db(self) -> Any:
        facade = cast("CoreV2SessionFacade", self)
        return getattr(facade._legacy, "_db", None)

    @_db.setter
    def _db(self, value: Any) -> None:
        facade = cast("CoreV2SessionFacade", self)
        facade._legacy._db = value

    @property
    def _cold_drain_entered(self) -> bool:
        facade = cast("CoreV2SessionFacade", self)
        return bool(getattr(facade._legacy, "_cold_drain_entered", False))

    @_cold_drain_entered.setter
    def _cold_drain_entered(self, value: bool) -> None:
        facade = cast("CoreV2SessionFacade", self)
        facade._legacy._cold_drain_entered = bool(value)

    @property
    def _active_acquisitions(self) -> int:
        facade = cast("CoreV2SessionFacade", self)
        return int(getattr(facade._legacy, "_active_acquisitions", 0))

    @_active_acquisitions.setter
    def _active_acquisitions(self, value: int) -> None:
        facade = cast("CoreV2SessionFacade", self)
        facade._legacy._active_acquisitions = int(value)

    def owns_core_v2_session(self, session_id: str) -> bool:
        """Return whether canonical Bridge ``session_id`` is managed by ``core_v2`` (no native aliases)."""
        facade = cast("CoreV2SessionFacade", self)
        return facade._registry.get(session_id) is not None

    def resolves_core_v2_session(self, session_id: str) -> bool:
        """Return whether ``session_id`` (canonical ID or native ACP alias) resolves to a ``core_v2`` session."""
        facade = cast("CoreV2SessionFacade", self)
        return facade._resolve_v2_record(session_id) is not None

    def has_core_v2_create_key(self, creation_key: str) -> bool:
        """Return whether ``creation_key`` is already persisted in ``core_v2``."""
        facade = cast("CoreV2SessionFacade", self)
        return facade._registry.lookup_create_key(creation_key) is not None

    def _has_managed_receipt(self, session_id: str, queue_id: int) -> bool:
        """Return whether ``queue_id`` was ever issued as a managed-message receipt for ``session_id``."""
        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is None:
            return False
        try:
            rows = db.execute_read(
                "SELECT 1 FROM managed_message_receipts WHERE session_id = ? AND queue_id = ? LIMIT 1",
                (session_id, int(queue_id)),
            )
            return bool(rows)
        except Exception:
            return False

    def _sync_legacy_db_status(
        self,
        session_id: str,
        status: str,
        *,
        acp_session_id: str | None = None,
        preserve_ownership: bool = False,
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
        if status == "stopped" and not preserve_ownership and callable(getattr(db, "release_worktree_ownership", None)):
            with contextlib.suppress(Exception):
                db.release_worktree_ownership(session_id=session_id)
        eff_native = acp_session_id or (record.acp_session_id if record is not None else None)
        if eff_native:
            with contextlib.suppress(Exception):
                db.execute_write(
                    "UPDATE sessions SET acp_session_id = ?, updated_at = ? WHERE id = ?",
                    (eff_native, now, session_id),
                )

    def _record_v2_turn_start(self, session_id: str, turn_index: int, prompt: str) -> None:
        """Ensure a shared ``sessions.db.turns`` row exists for a running ``core_v2`` turn."""
        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is None:
            return
        record = facade._registry.get(session_id)
        if record is not None:
            facade._ensure_db_session_row(db, record, session_id)
        with contextlib.suppress(Exception):
            db.execute_write(
                "INSERT OR IGNORE INTO turns (session_id, turn_index, prompt, started_at) "
                "VALUES (?, ?, ?, ?)",
                (session_id, int(turn_index), prompt, time.time()),
            )

    def _record_v2_turn_complete(
        self,
        session_id: str,
        turn_index: int,
        *,
        response_text: str,
        thought_text: str,
        stop_reason: str,
        tool_calls: list[dict[str, Any]] | None = None,
    ) -> None:
        """Persist completed turn output, tool calls, and ``completed_at`` in ``sessions.db.turns``."""
        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is None:
            return
        update_turn = getattr(db, "update_turn", None)
        if callable(update_turn):
            tc_json = json.dumps(tool_calls) if tool_calls else None
            with contextlib.suppress(Exception):
                update_turn(
                    session_id,
                    int(turn_index),
                    response_text=response_text,
                    thought_text=thought_text or None,
                    stop_reason=stop_reason,
                    tool_calls_json=tc_json,
                    completed_at=time.time(),
                )

    def _sync_transport_permission_posture(self, sid: str) -> None:
        """Keep a cached local transport's launch-only permission posture synced with current state."""
        facade = cast("CoreV2SessionFacade", self)
        transport = facade._transports.get(sid)
        set_manual = getattr(transport, "set_manual_permissions", None)
        if callable(set_manual):
            rec = facade._registry.get(sid)
            manual = bool(
                sid in facade._permission_callbacks
                or (rec is not None and rec.metadata.get("requires_manual_permission"))
            )
            set_manual(manual)

    async def _register_prepared_session(
        self,
        sid: str,
        meta: dict[str, Any],
        effective_cwd: str,
    ) -> CoreV2SessionRecord:
        """Prepare a transport before locking, then recheck registration under ``_register_lock``."""
        from agent_bridge.session_host import far_side_v2
        from .legacy_inflight import has_in_flight_legacy_session

        facade = cast("CoreV2SessionFacade", self)
        existing = facade._registry.get(sid)
        if existing is not None:
            return existing
        if facade._registry.is_ended(sid):
            raise ValueError(f"Session {sid!r} has already ended")
        if facade._legacy.get_session(sid) is not None or has_in_flight_legacy_session(facade, sid):
            raise ValueError(f"session_id {sid!r} is already owned by legacy manager")
        from .mesh_profile import prepare_mesh_profile
        from .transport_builder import build_venue_transport

        if facade._transport_factory is build_venue_transport:
            await prepare_mesh_profile(meta)
        transport = facade._transport_factory(sid, meta)
        prepare_fn = getattr(transport, "prepare_launch", None)
        if callable(prepare_fn):
            await prepare_fn()
        async with facade._register_lock:
            again = facade._registry.get(sid)
            if again is not None:
                return again
            if facade._registry.is_ended(sid):
                raise ValueError(f"Session {sid!r} has already ended")
            if facade._legacy.get_session(sid) is not None or has_in_flight_legacy_session(facade, sid):
                raise ValueError(f"session_id {sid!r} is already owned by legacy manager")
            facade._transports[sid] = transport
            return facade._registry.upsert(
                session_id=sid,
                venue_id=transport.venue_id,
                secret_hex=far_side_v2.new_launch_secret(),
                cwd=effective_cwd,
                state=SessionState.DISCONNECTED,
                metadata=meta,
                background_recovery_enabled=True,
            )

    def _subscriber_state_for(self, session_id: str) -> SessionSubscriberState:
        facade = cast("CoreV2SessionFacade", self)
        states: dict[str, SessionSubscriberState] = facade.__dict__.setdefault(
            "_subscriber_states", {}
        )
        state = states.get(session_id)
        if state is None:
            state = SessionSubscriberState()
            states[session_id] = state
        return state

    def _peek_subscriber_state(self, session_id: str) -> SessionSubscriberState | None:
        facade = cast("CoreV2SessionFacade", self)
        states = facade.__dict__.get("_subscriber_states")
        return states.get(session_id) if isinstance(states, dict) else None

    def _pop_subscriber_state(self, session_id: str) -> None:
        facade = cast("CoreV2SessionFacade", self)
        states = facade.__dict__.get("_subscriber_states")
        if isinstance(states, dict):
            states.pop(session_id, None)

    def add_subscriber(self, session_id: str) -> None:
        """Register an active subscriber on either a ``core_v2`` or legacy session."""
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is not None:
            facade._subscriber_state_for(record.session_id).subscriber_count += 1
            return
        add_fn = getattr(facade._legacy, "add_subscriber", None)
        if callable(add_fn):
            add_fn(session_id)

    def remove_subscriber(self, session_id: str) -> None:
        """Deregister a subscriber and refresh last-disconnect activity when zero remain."""
        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is not None:
            state = facade._subscriber_state_for(record.session_id)
            state.subscriber_count = max(0, state.subscriber_count - 1)
            if state.subscriber_count == 0:
                state.touch()
            return
        rem_fn = getattr(facade._legacy, "remove_subscriber", None)
        if callable(rem_fn):
            rem_fn(session_id)

    async def sweep_idle_sessions(self, now: float | None = None) -> int:
        """Idle-reap unwatched, resumable local ``core_v2`` sessions alongside legacy sessions."""
        from agent_bridge.session_manager import SessionBusyError
        from agent_bridge.session_monitoring import session_host_reaping_tripped

        facade = cast("CoreV2SessionFacade", self)
        legacy_sweep = getattr(facade._legacy, "sweep_idle_sessions", None)
        reaped = int(await legacy_sweep(now=now)) if callable(legacy_sweep) else 0
        ttl = float(getattr(facade._legacy, "_idle_reap_ttl_seconds", 0.0) or 0.0)
        if ttl <= 0.0 or facade._closed or facade._is_draining():
            return reaped
        eff_now = time.time() if now is None else float(now)

        def _can_reap_v2(sid: str, *, zero_turn: bool, rec: Any = None, after_stop: bool = False) -> bool:
            """Whether ``sid`` is still an idle, unwatched local session past the TTL."""
            if zero_turn and session_host_reaping_tripped():
                return False  # the KillSwitch restores the prior 0-turn skip
            rec = rec if rec is not None else facade._registry.get(sid)
            if rec is None or facade._closed or facade._is_draining():
                return False
            sub = facade._peek_subscriber_state(sid)
            updated = max(rec.updated_at, sub.last_activity_at if sub else 0.0)
            actor = facade._engine.get_actor(sid)
            return not (
                (not after_stop and rec.state is not SessionState.IDLE)
                or not rec.venue_id.startswith("local")
                or (rec.turn_count <= 0 or not rec.acp_session_id) != zero_turn
                or (not after_stop and eff_now - updated < ttl)
                or (after_stop and sub is not None and eff_now - sub.last_activity_at < ttl)
                or (sub is not None and sub.subscriber_count > 0)
                or facade._has_active_turn_task(sid)
                or facade._registry.count_pending_prompts(sid) > 0
                or facade._oldest_legacy_managed_created_at(sid) is not None
                or facade._registry.peek_next_admitted_turn(sid) is not None
                or bool(facade._registry.list_pending_receipt_turns(sid))
                or sid in facade._adopted_hosts
                or sid in facade._reattach_pending
                or bool(facade._active_async_busy_items(sid, actor, include_in_flight=True))
            )

        for rec in facade._registry.list_all():
            sid = rec.session_id
            zero_turn = rec.turn_count <= 0 or not rec.acp_session_id
            recovering = zero_turn and rec.state is SessionState.STOPPED and rec.launch_id is None and not rec.background_recovery_enabled
            if not _can_reap_v2(sid, zero_turn=zero_turn, rec=rec, after_stop=recovering):
                continue
            if zero_turn:
                # Nothing a fresh child could load_session: end the orphan rather
                # than strand an unresumable stopped row. A held turn lock is
                # skipped; end_session_if_idle re-checks eligibility after each await.
                if facade._turn_lock_for(sid).locked():
                    continue
                try:
                    key = await facade._idle_retirement_key(rec, recovering=recovering)
                    if key is None:
                        continue

                    def cannot_admit_reap() -> bool:
                        current = facade._registry.get(sid)
                        return (
                            current is None or current.created_at != rec.created_at or current.launch_id != rec.launch_id
                            or not _can_reap_v2(sid, zero_turn=True, rec=current, after_stop=recovering)
                        )

                    await facade.end_session_if_idle(
                        sid, dedup_key=key,
                        extra_busy_check=cannot_admit_reap,
                        _after_stop_busy_check=lambda: not _can_reap_v2(sid, zero_turn=True, after_stop=True),
                    )
                except (SessionBusyError, ValueError):
                    continue
                except Exception:
                    log.warning("Idle end of 0-turn v2 session %s failed", sid, exc_info=True)
                    continue
                reaped += 1
                continue
            try:
                async with facade._turn_lock_for(sid):
                    if not _can_reap_v2(sid, zero_turn=False):
                        continue
                    await facade.stop_session(sid, reap_host=True, _automatic_reap=True)
            except SessionBusyError:
                continue
            except Exception:
                log.warning("Idle reap of v2 session %s failed", sid, exc_info=True)
                continue
            reaped += 1
        return reaped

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
        """Report whether legacy OR active/due ``core_v2`` sessions require heartbeat ticks."""
        from .adopted_reconcile import has_any_adopted_hosts

        facade = cast("CoreV2SessionFacade", self)
        legacy_fn = getattr(facade._legacy, "heartbeat_work_pending", None)
        if callable(legacy_fn) and bool(legacy_fn()):
            return True
        if has_any_adopted_hosts(facade):
            return True
        # Cheap query excluding dormant stopped sessions with background recovery disabled.
        with facade._registry._lock:
            active_v2 = facade._registry._conn.execute(
                "SELECT 1 FROM v2_sessions WHERE state != 'stopped' OR background_recovery_enabled = 1 LIMIT 1"
            ).fetchone()
        if active_v2 is None:
            return False
        db = facade._legacy_db()
        if db is not None:
            with contextlib.suppress(Exception):
                rows = db.execute_read(
                    "SELECT DISTINCT session_id FROM managed_message_receipts WHERE state = 'queued'"
                )
                for r in rows:
                    rec = facade._registry.get(str(r["session_id"]))
                    if rec is not None and rec.state is not SessionState.STOPPED:
                        return True
        return False

    async def refresh_host_reapable(self) -> None:
        """Run legacy reapable refresh plus ``core_v2`` adopted-turn & managed-message backstops."""
        from .adopted_reconcile import inspect_adopted_hosts_due

        facade = cast("CoreV2SessionFacade", self)
        legacy_fn = getattr(facade._legacy, "refresh_host_reapable", None)
        if callable(legacy_fn):
            await legacy_fn()
        if facade._closed or facade._is_draining():
            return
        for sid in await inspect_adopted_hosts_due(facade):
            facade._schedule_pending_drain(sid)
            facade._schedule_managed_message_drain(sid)
        db = facade._legacy_db()
        if db is None:
            return
        rows = db.execute_read(
            "SELECT DISTINCT session_id FROM managed_message_receipts WHERE state = 'queued'"
        )
        for row in rows:
            sid = str(row["session_id"])
            rec = facade._registry.get(sid)
            if rec is not None and rec.state is not SessionState.STOPPED:
                facade._schedule_managed_message_drain(sid)

    def accept_managed_message(
        self,
        session_id: str,
        req: Any,
        background_tasks: Any,
    ) -> dict[str, Any]:
        """Accept ``POST /api/v1/sessions/{sid}/messages`` durably for a canonical ``core_v2`` ID."""
        from agent_bridge.managed_messages import accept

        facade = cast("CoreV2SessionFacade", self)
        record = facade._registry.get(session_id)
        if record is None:
            raise KeyError(session_id)
        sid = record.session_id
        db = facade._legacy_db()
        if db is None:
            raise RuntimeError("legacy database unavailable for managed message persistence")
        facade._ensure_db_session_row(db, record, sid)
        receipt = accept(
            db,
            sid,
            req,
            reject_reason=lambda: facade._managed_message_reject_reason(sid),
            allow_starting=facade._is_starting(sid),
        )
        if not receipt.get("duplicate") and not facade._is_starting(sid):
            if background_tasks is not None and hasattr(background_tasks, "add_task"):
                background_tasks.add_task(facade._wake_managed_message_drain, sid)
            else:
                facade._schedule_managed_message_drain(sid)
        return receipt

    async def _wake_managed_message_drain(self, session_id: str) -> None:
        """Async FastAPI background-task entry point coalescing managed-message drain on the loop."""
        facade = cast("CoreV2SessionFacade", self)
        facade._schedule_managed_message_drain(session_id)

    def _schedule_managed_message_drain(self, session_id: str, *, delay: float = 0.0) -> None:
        """Coalesce active and scheduled managed-message drains per session."""
        facade = cast("CoreV2SessionFacade", self)
        if facade._closed or facade._is_draining():
            return
        active_drains: dict[str, asyncio.Task[None]] = facade.__dict__.setdefault(
            "_managed_drain_tasks", {}
        )
        existing = active_drains.get(session_id)
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None
        if existing is not None and not existing.done() and existing is not current_task:
            return

        async def _run() -> None:
            current = asyncio.current_task()
            try:
                if delay > 0.0:
                    await asyncio.sleep(delay)
                await facade.kick_managed_messages(session_id, _retry_delay=delay)
            finally:
                if active_drains.get(session_id) is current:
                    active_drains.pop(session_id, None)

        with contextlib.suppress(RuntimeError):
            task = asyncio.get_running_loop().create_task(_run())
            active_drains[session_id] = task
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
        if facade._is_stopping(sid) or facade._is_starting(sid):
            return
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
                        # Wake v2 pending queue in case we just cleared stale managed messages blocking FIFO.
                        facade._schedule_pending_drain(sid)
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

                    from agent_bridge.acp_turn_continuity import flush_superseded_out_of_turn
                    flush_superseded_out_of_turn(actor)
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
        placement_anchor_dir: str | None = None,
        allow_additional_anchor: bool = False,
    ) -> tuple[Any, dict[str, Any]]:
        """Idempotently create/reuse a ``core_v2`` session for ``/sessions/workspace-creations``."""
        from agent_bridge.acquisition_contract import AcquisitionRefused
        from agent_remote_driver.session_preferences import SOURCE_ENV
        from .operations import OperationConflictError
        from .session_view import canonical_payload_hash, serialize_spawn_target

        facade = cast("CoreV2SessionFacade", self)
        prompt_present = bool(creation_prompt and creation_prompt.strip())
        prompt_meta = {
            "creation_prompt_present": prompt_present,
            "creation_prompt": creation_prompt if prompt_present else "",
        }
        effective_caller = caller_id or creation_key
        eff_mcp = (
            [dict(item) for item in mcp_servers]
            if mcp_servers is not None
            else ([dict(item) for item in target.mcp_servers] if target.mcp_servers else None)
        )
        create_payload = {
            "target": serialize_spawn_target(target),
            "agent_name": agent_name,
            "caller_id": effective_caller,
            "caller_session_id": caller_session_id,
            "caller_owner_ref": caller_owner_ref,
            "model": model,
            "effort": effort,
            "mcp_servers": eff_mcp,
            "copilot_args": list(copilot_args) if copilot_args is not None else None,
            "env_overrides": dict(env_overrides) if env_overrides is not None else None,
            **prompt_meta,
        }
        existing_id = facade._registry.lookup_create_key(creation_key)
        replayed = existing_id is not None
        observe_only = target.type == "local" and target.env.get(SOURCE_ENV) == "target-settings"

        def unconfirmed() -> AcquisitionRefused:
            return AcquisitionRefused(
                "creation_outcome_unconfirmed", "Original keyed target-settings outcome is unconfirmed",
            )
        if observe_only and existing_id is None:
            raise unconfirmed()

        if existing_id is not None:
            # Verify payload matches stored creation key (409 on any mismatch).
            try:
                existing_id = resolve_keyed_create_id(
                    facade._registry, creation_key, create_payload, existing_id, must_exist=observe_only,
                )
            except KeyError as exc:
                raise unconfirmed() from exc
            except (ValueError, OperationConflictError) as exc:
                raise AcquisitionRefused("creation_conflict", str(exc)) from exc
            existing_rec = facade._registry.get(existing_id)
            if observe_only and (existing_rec is None or not existing_rec.acp_session_id):
                raise unconfirmed()
            if existing_rec is not None and (
                existing_rec.launch_id is not None
                or existing_rec.acp_session_id is not None
                or existing_rec.state is SessionState.STOPPED
            ):
                # Completed creation replay: never reattach a stopped session or overwrite adoption.
                sid = existing_rec.session_id
                turn_index: int | None = None
                creation_status = "complete"
                prompt_queued = False
                if prompt_present and creation_prompt is not None:
                    p_key = f"creation-prompt:{creation_key}"
                    try:
                        existing_turn = facade._peek_existing_turn_key(
                            sid, p_key, canonical_payload_hash({"prompt": creation_prompt})
                        )
                    except OperationConflictError as exc:
                        raise AcquisitionRefused("creation_conflict", str(exc)) from exc
                    if observe_only and (
                        existing_turn is None or not facade._registry.has_admitted_turn(sid, existing_turn)
                    ):
                        raise unconfirmed()
                    if existing_turn is not None:
                        turn_index = existing_turn
                    elif existing_rec.state is not SessionState.STOPPED:
                        try:
                            res = await facade.submit_or_queue_prompt(
                                sid,
                                creation_prompt,
                                caller_id=effective_caller,
                                dedup_key=p_key,
                            )
                        except (ValueError, OperationConflictError) as exc:
                            raise AcquisitionRefused("creation_conflict", str(exc)) from exc
                        raw_idx = res.get("turn_index")
                        prompt_queued = bool(res.get("queued"))
                        turn_index = int(raw_idx) if isinstance(raw_idx, int) else None
                        if prompt_queued or turn_index is None:
                            creation_status = "pending"
                    else:
                        # Session stopped before its creation prompt was ever admitted.
                        creation_status = "pending"
                refreshed = facade.get_session(sid) or facade._view_from_record(existing_rec)
                return refreshed, {
                    "version": 1,
                    "status": creation_status,
                    "key": creation_key,
                    "replayed": True,
                    "queued": prompt_queued,
                    "session_id": sid,
                    "native_session_id": refreshed.acp_session_id,
                    "turn_index": turn_index,
                }
            # Prior creation attempt failed before launching a Host: retry reconciliation under the original key.
            if existing_rec is not None:
                from agent_bridge.placement_resume import v2_resume_placement_guard

                actor = await facade._ensure_actor_for_record(existing_rec)
                with v2_resume_placement_guard(facade, existing_rec, actor=actor):
                    snap = await actor.ensure(dedup_key=creation_key, retry_failed=True)
                    acp_sid = await facade._connect_driver_if_supported(
                        actor, adopt=bool(actor.reattached_host)
                    )
                    if actor.reattached_host:
                        facade._adopted_hosts.add(existing_rec.session_id)
                    facade._sync_record(snap, acp_session_id=acp_sid, background_recovery_enabled=True)
                session = facade._view_from_record(facade._require_record(existing_rec.session_id), snapshot=snap)
            else:
                from agent_bridge.placement_resume import start_v2_session_guarded

                session = await start_v2_session_guarded(
                    facade, target, creation_key=creation_key, effective_caller=effective_caller,
                    agent_name=agent_name, caller_session_id=caller_session_id,
                    mcp_servers=mcp_servers, copilot_args=copilot_args, env_overrides=env_overrides,
                    caller_owner_ref=caller_owner_ref, model=model, effort=effort,
                    prompt_meta=prompt_meta, placement_anchor_dir=placement_anchor_dir,
                    allow_additional_anchor=allow_additional_anchor, existing_session_id=existing_id,
                )
        else:
            from agent_bridge.placement_resume import start_v2_session_guarded

            session = await start_v2_session_guarded(
                facade, target, creation_key=creation_key, effective_caller=effective_caller,
                agent_name=agent_name, caller_session_id=caller_session_id,
                mcp_servers=mcp_servers, copilot_args=copilot_args, env_overrides=env_overrides,
                caller_owner_ref=caller_owner_ref, model=model, effort=effort,
                prompt_meta=prompt_meta, placement_anchor_dir=placement_anchor_dir,
                allow_additional_anchor=allow_additional_anchor,
            )

        sid = session.session_id
        turn_index = None
        creation_status = "complete"
        prompt_queued = False
        if prompt_present and creation_prompt is not None:
            try:
                res = await facade.submit_or_queue_prompt(
                    sid,
                    creation_prompt,
                    caller_id=effective_caller,
                    dedup_key=f"creation-prompt:{creation_key}",
                )
            except (ValueError, OperationConflictError) as exc:
                raise AcquisitionRefused("creation_conflict", str(exc)) from exc
            raw_idx = res.get("turn_index")
            prompt_queued = bool(res.get("queued"))
            turn_index = int(raw_idx) if isinstance(raw_idx, int) else None
            if prompt_queued or turn_index is None:
                creation_status = "pending"

        refreshed = facade.get_session(sid) or session
        receipt: dict[str, Any] = {
            "version": 1,
            "status": creation_status,
            "key": creation_key,
            "replayed": replayed,
            "queued": prompt_queued,
            "session_id": sid,
            "native_session_id": refreshed.acp_session_id,
            "turn_index": turn_index,
        }
        return refreshed, receipt

