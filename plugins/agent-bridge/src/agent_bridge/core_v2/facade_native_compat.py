"""Exact-end and native-bound send/settlement compatibility bridges for ``CoreV2SessionFacade``."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from .actor import SessionSnapshot, SessionState
from .session_view import STATE_TO_STATUS

if TYPE_CHECKING:
    from .actor import SessionActor
    from .facade import CoreV2SessionFacade
    from .session_view import CoreV2SessionRecord

_WINDOWS_EPOCH_OFFSET_S = 11644473600.0
# Node's `Date.now()/1000 - process.uptime()` can drift slightly from OS `/proc`
# birth time due to wall-clock ticks and extension load jitter; 5s comfortably
# covers same-process skew while still rejecting a recycled-PID replacement.
_CHILD_BIRTH_MATCH_WINDOW_S = 5.0
_CHILD_IDENTITY_META_KEY = "_local_child_identity"


def _local_process_started_at(pid: int) -> float | None:
    """Return Unix epoch start time (seconds) for a live local *pid*, or ``None``."""
    if pid <= 0:
        return None
    try:
        from zdd.diagnostics import process_start_time

        token = process_start_time(pid)
    except Exception:
        return None
    if not isinstance(token, str) or not token:
        return None
    try:
        if sys.platform == "linux":
            if not token.isdigit():
                return None
            btime: int | None = None
            for line in Path("/proc/stat").read_text(encoding="ascii", errors="ignore").splitlines():
                if line.startswith("btime "):
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        btime = int(parts[1])
                    break
            if btime is None:
                return None
            clk_tck = os.sysconf("SC_CLK_TCK")
            if clk_tck <= 0:
                return None
            started = float(btime) + int(token) / float(clk_tck)
        elif sys.platform == "darwin":
            sec_s, sep, usec_s = token.partition(":")
            if not sep or not sec_s.isdigit() or not usec_s.isdigit():
                return None
            started = float(int(sec_s)) + int(usec_s) / 1_000_000.0
        elif sys.platform == "win32":
            if not token.isdigit():
                return None
            started = (int(token) / 10_000_000.0) - _WINDOWS_EPOCH_OFFSET_S
        else:
            return None
    except (OSError, ValueError, AttributeError):
        return None
    return started if math.isfinite(started) and started > 0 else None


class _FacadeNativeCompatMixin:
    """Exact-end and native-bound send/settlement routes adapted onto ``core_v2``."""

    def _persisted_child_identity(
        self,
        record: CoreV2SessionRecord | None,
    ) -> tuple[int, float, float | None] | None:
        if record is None or not record.venue_id.startswith("local"):
            return None
        raw = record.metadata.get(_CHILD_IDENTITY_META_KEY)
        if not isinstance(raw, dict):
            return None
        saved_launch = raw.get("launch_id")
        if (
            record.launch_id is not None
            and isinstance(saved_launch, str)
            and saved_launch
            and saved_launch != record.launch_id
        ):
            return None
        pid = raw.get("pid")
        os_started = raw.get("os_started_at")
        reg_started = raw.get("registered_started_at")
        if (
            not isinstance(pid, int)
            or pid <= 0
            or not isinstance(os_started, (int, float))
            or not math.isfinite(float(os_started))
            or float(os_started) <= 0
        ):
            return None
        reg_val = (
            float(reg_started)
            if isinstance(reg_started, (int, float))
            and math.isfinite(float(reg_started))
            and float(reg_started) > 0
            else None
        )
        return (pid, float(os_started), reg_val)

    def _lookup_registered_started_at(
        self,
        acp_session_id: str | None,
        pid: int,
        os_started_at: float,
    ) -> float | None:
        if not acp_session_id:
            return None
        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is None or not callable(getattr(db, "get_live_session", None)):
            return None
        with contextlib.suppress(Exception):
            row = db.get_live_session(acp_session_id)
            if not isinstance(row, dict) or row.get("pid") != pid:
                return None
            reg = row.get("process_started_at")
            if (
                isinstance(reg, (int, float))
                and math.isfinite(float(reg))
                and abs(float(reg) - os_started_at) <= _CHILD_BIRTH_MATCH_WINDOW_S
            ):
                return float(reg)
        return None

    def _capture_local_child_identity(
        self,
        sid: str,
        record: CoreV2SessionRecord | None,
        actor: SessionActor | None,
    ) -> tuple[int, float, float | None] | None:
        """Capture and persist ``(child_pid, os_started_at, registered_started_at)``."""
        facade = cast("CoreV2SessionFacade", self)
        identities: dict[str, tuple[int, float, float | None]] = facade.__dict__.setdefault(
            "_local_child_identities", {}
        )
        if record is None or not record.venue_id.startswith("local"):
            return None
        driver = actor.driver if actor is not None else None
        raw_pid: Any = None
        if driver is not None:
            connected = getattr(driver, "_connected", None)
            hello = getattr(getattr(connected, "attachment", None), "hello", None)
            raw_pid = getattr(hello, "child_pid", None)
        if isinstance(raw_pid, int) and raw_pid > 0:
            cached = identities.get(sid)
            if cached is not None and cached[0] == raw_pid:
                os_started = cached[1]
                reg_started = cached[2]
            else:
                os_started_opt = _local_process_started_at(raw_pid)
                if os_started_opt is None:
                    return None
                os_started = os_started_opt
                reg_started = None
            if reg_started is None:
                reg_started = self._lookup_registered_started_at(
                    record.acp_session_id, raw_pid, os_started
                )
            ident = (raw_pid, os_started, reg_started)
            identities[sid] = ident
            live_launch_id = (
                actor.snapshot().launch_id
                if actor is not None and actor.snapshot().launch_id is not None
                else record.launch_id
            )
            with contextlib.suppress(Exception):
                facade._registry.merge_metadata(
                    sid,
                    {
                        _CHILD_IDENTITY_META_KEY: {
                            "launch_id": live_launch_id,
                            "pid": raw_pid,
                            "os_started_at": os_started,
                            "registered_started_at": reg_started,
                        }
                    },
                )
            return ident
        cached = identities.get(sid)
        if cached is not None:
            return cached
        persisted = self._persisted_child_identity(record)
        if persisted is not None:
            identities[sid] = persisted
        return persisted

    def _pop_local_child_identity(
        self,
        sid: str,
        *,
        clear_persisted: bool = False,
    ) -> tuple[int, float, float | None] | None:
        facade = cast("CoreV2SessionFacade", self)
        identities = facade.__dict__.get("_local_child_identities")
        popped: tuple[int, float, float | None] | None = None
        if isinstance(identities, dict):
            val = identities.pop(sid, None)
            if isinstance(val, tuple) and len(val) == 3:
                popped = cast("tuple[int, float, float | None]", val)
        if clear_persisted:
            with contextlib.suppress(Exception):
                if facade._registry.get(sid) is not None:
                    facade._registry.merge_metadata(sid, {_CHILD_IDENTITY_META_KEY: None})
        return popped

    def _deregister_acp_live_session(
        self,
        acp_session_id: str | None,
        *,
        snap: SessionSnapshot,
        child_identity: tuple[int, float, float | None] | None,
    ) -> None:
        """Deregister a stopped local ACP child's ``live_sessions`` row by exact PID and birth time."""
        if (
            not acp_session_id
            or snap.state is not SessionState.STOPPED
            or snap.launch_id is not None
            or child_identity is None
        ):
            return
        pid, os_started_at, reg_started_at = child_identity
        if pid <= 0 or not math.isfinite(os_started_at) or os_started_at <= 0:
            return
        facade = cast("CoreV2SessionFacade", self)
        db = facade._legacy_db()
        if db is None or not callable(getattr(db, "deregister_live_session", None)):
            return
        target_started = reg_started_at
        if target_started is None:
            target_started = self._lookup_registered_started_at(
                acp_session_id, pid, os_started_at
            )
        if target_started is None:
            target_started = os_started_at
        with contextlib.suppress(Exception):
            db.deregister_live_session(
                acp_session_id,
                pid=pid,
                process_started_at=target_started,
            )

    def _finish_reaped_stop(
        self,
        sid: str,
        record: CoreV2SessionRecord,
        snap: SessionSnapshot,
        child_identity: tuple[int, float, float | None] | None,
    ) -> Any:
        facade = cast("CoreV2SessionFacade", self)
        if snap.state is SessionState.STOPPED and snap.launch_id is None:
            facade._adopted_hosts.discard(sid)
            facade._pop_local_child_identity(sid, clear_persisted=True)
            facade._sync_record(snap, background_recovery_enabled=False)
            updated = facade._require_record(sid)
            facade._deregister_acp_live_session(
                updated.acp_session_id or record.acp_session_id,
                snap=snap,
                child_identity=child_identity,
            )
            return facade._view_from_record(updated, snapshot=snap)
        facade._sync_record(snap)
        return facade._view_from_record(facade._require_record(sid), snapshot=snap)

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
            bg_tasks = facade._active_background_tasks(actor)
            if bg_tasks:
                raise SessionBusyError(sid, bg_tasks)

            child_identity: tuple[int, float, float | None] | None = None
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
                    or await facade._is_adopted_turn_live(sid, actor)
                ):
                    raise ValueError("native_end_not_idle")
                child_identity = facade._capture_local_child_identity(sid, fresh, actor)
                try:
                    snap = await asyncio.wait_for(
                        actor.stop_if_idle(
                            extra_busy_check=lambda: (
                                facade._has_active_turn_task(sid)
                                or facade._registry.count_pending_prompts(sid) > 0
                                or facade._registry.peek_next_admitted_turn(sid) is not None
                                or bool(facade._registry.list_pending_receipt_turns(sid))
                                or bool(facade._active_background_tasks(actor))
                                or sid in facade._adopted_hosts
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
            facade._retire_ended_session(sid, snap, child_identity=child_identity)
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
