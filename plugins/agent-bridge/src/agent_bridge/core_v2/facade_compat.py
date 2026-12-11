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
        fenced: set[str] = getattr(facade, "_exact_end_fenced_v2", set())
        receipt = accept(
            db,
            sid,
            req,
            reject_new=(lambda: sid in fenced),
        )
        if not receipt.get("duplicate"):
            if background_tasks is not None and hasattr(background_tasks, "add_task"):
                background_tasks.add_task(facade.kick_managed_messages, sid)
            else:
                facade._schedule_managed_message_drain(sid)
        return receipt

    def _schedule_managed_message_drain(self, session_id: str) -> None:
        facade = cast("CoreV2SessionFacade", self)
        if facade._closed or facade._is_draining():
            return
        with contextlib.suppress(RuntimeError):
            task = asyncio.get_running_loop().create_task(
                facade.kick_managed_messages(session_id)
            )
            facade._drain_tasks.add(task)
            task.add_done_callback(facade._drain_tasks.discard)

    async def kick_managed_messages(self, session_id: str) -> None:
        """Drain queued ``sessions.db.pending_prompts`` rows into ``core_v2`` for ``session_id``."""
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
        try:
            rows = db.execute_read(
                "SELECT id, caller_id, prompt FROM pending_prompts "
                "WHERE session_id = ? ORDER BY id ASC",
                (sid,),
            )
        except Exception:
            log.debug("Failed reading managed pending_prompts for %s", sid, exc_info=True)
            return
        if not rows:
            return
        from agent_bridge.managed_messages import consume

        for row in rows:
            queue_id = int(row["id"])
            prompt = str(row["prompt"])
            caller_id = row["caller_id"]
            fresh = facade._registry.get(sid)
            if fresh is None or fresh.state is SessionState.STOPPED:
                return
            try:
                result = await facade.submit_or_queue_prompt(
                    sid,
                    prompt,
                    caller_id=caller_id,
                    dedup_key=f"managed-msg:{queue_id}",
                )
            except Exception:
                log.debug("Deferred managed message %d for %s", queue_id, sid, exc_info=True)
                return
            turn_index = int(result.get("turn_index") or 0)
            with contextlib.suppress(Exception):
                with db._runtime_transaction(write=True) as conn:
                    consume(conn, sid, queue_id, turn_index, fresh.acp_session_id)
                    conn.execute("DELETE FROM pending_prompts WHERE id = ?", (queue_id,))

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
            )
        except (ValueError, OperationConflictError) as exc:
            raise AcquisitionRefused("creation_conflict", str(exc)) from exc

        sid = session.session_id
        turn_index: int | None = None
        if creation_prompt and creation_prompt.strip():
            res = await facade.submit_or_queue_prompt(
                sid,
                creation_prompt,
                caller_id=caller_id or creation_key,
                dedup_key=f"creation-prompt:{creation_key}",
            )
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

    async def stop_session_exact_v2(
        self,
        session_id: str,
        expected_native_session_id: str,
    ) -> Any:
        """Stop a local ``core_v2`` session bound strictly to ``expected_native_session_id``."""
        from .session_view import deserialize_spawn_target

        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            raise KeyError(session_id)
        if not expected_native_session_id or record.acp_session_id != expected_native_session_id:
            raise ValueError("expected_native_mismatch")
        target = deserialize_spawn_target(record.metadata.get("target"), record.cwd)
        if target.type != "local":
            raise ValueError("native_stop_owner_unsupported")
        return await facade.stop_session(
            record.session_id,
            reap_host=True,
            cancel_turn=True,
            allow_background_recovery=False,
        )

    async def end_session_exact_v2(
        self,
        session_id: str,
        native_session_id: str,
        *,
        if_idle: bool = False,
    ) -> Any:
        """End a local ``core_v2`` session bound strictly to ``native_session_id``."""
        from agent_bridge.managed_exact_end import ExactEndResult
        from agent_bridge.session_manager import SessionBusyError
        from .session_view import deserialize_spawn_target

        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            raise KeyError(session_id)
        sid = record.session_id
        if not native_session_id or record.acp_session_id != native_session_id:
            raise ValueError("expected_native_mismatch")
        target = deserialize_spawn_target(record.metadata.get("target"), record.cwd)
        if target.type != "local":
            raise ValueError("native_end_owner_unsupported")

        fenced: set[str] = facade.__dict__.setdefault("_exact_end_fenced_v2", set())
        fenced.add(sid)
        try:
            if if_idle:
                db = facade._legacy_db()
                legacy_pending = 0
                if db is not None and callable(getattr(db, "count_pending_prompts", None)):
                    with contextlib.suppress(Exception):
                        legacy_pending = int(db.count_pending_prompts(sid))
                if (
                    facade._registry.count_pending_prompts(sid) > 0
                    or legacy_pending > 0
                    or facade._has_active_turn_task(sid)
                    or record.state is SessionState.RUNNING
                ):
                    raise ValueError("native_end_not_idle")
                try:
                    await facade.end_session_if_idle(sid)
                except SessionBusyError as exc:
                    raise ValueError("native_end_not_idle") from exc
            else:
                await facade.end_session(sid)
        finally:
            fenced.discard(sid)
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

    async def submit_native_bound_prompt_v2(
        self,
        session_id: str,
        request: Any,
    ) -> dict[str, Any]:
        """Admit a native-bound prompt on a ``core_v2`` session with durable receipt parity."""
        from agent_bridge.native_keyed_admission import admission_receipt, stored_receipt
        from agent_bridge.native_send_admission import NativeSendBusy
        from agent_bridge.session_manager import DaemonDrainingError

        facade = cast("CoreV2SessionFacade", self)
        record = facade._resolve_v2_record(session_id)
        if record is None:
            raise KeyError("native_session_unavailable")
        sid = record.session_id
        db = facade._legacy_db()
        if db is None:
            raise ValueError("native_admission_history_unproven")

        async with facade._turn_lock_for(sid):
            fresh = facade._registry.get(sid)
            if fresh is None or fresh.acp_session_id != request.expected_native_session_id:
                raise ValueError("expected_native_mismatch")
            saved = stored_receipt(db, sid, request)
            if saved is not None:
                return saved
            if facade._is_draining():
                raise DaemonDrainingError("turn")
            no_resume = bool(getattr(request, "no_resume", False))
            if no_resume and fresh.state is SessionState.STOPPED:
                raise ValueError("native_session_stopped")
            if no_resume and (
                fresh.state is not SessionState.IDLE or facade._has_active_turn_task(sid)
            ):
                status_str = STATE_TO_STATUS[fresh.state].value
                raise NativeSendBusy(f"Session {sid} is {status_str}, not idle")
            if not no_resume and fresh.state is SessionState.STOPPED:
                await facade.resume_session(sid, drain=False, allow_recreate=False)

        turn_index = await facade.submit_prompt(
            sid,
            request.prompt,
            caller_id=getattr(request, "caller_id", None),
            dedup_key=request.delivery_id(),
        )
        receipt = admission_receipt(sid, turn_index, request)
        payload_json = json.dumps(
            {"facts": request.facts(), "receipt": receipt},
            sort_keys=True,
            separators=(",", ":"),
        )
        now = time.time()
        facade._ensure_db_session_row(db, facade._registry.get(sid), sid)
        with contextlib.suppress(Exception):
            db.execute_write(
                "INSERT OR IGNORE INTO turns "
                "(session_id, turn_index, prompt, started_at, acquisition_delivery_id, native_admission_json) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (sid, turn_index, request.prompt, now, request.delivery_id(), payload_json),
            )
        verified = stored_receipt(db, sid, request)
        if verified is None:
            raise ValueError("native_admission_history_unproven")
        return verified
