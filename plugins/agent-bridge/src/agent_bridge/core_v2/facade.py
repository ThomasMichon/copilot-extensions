"""``SessionManager`` seam facade routing new sessions onto ``core_v2``.

``CoreV2SessionFacade`` sits behind the existing ~22-method ``SessionManager``
interface without introducing new app names, slots, CLI commands, or HTTP
routes. It preserves full compatibility with existing v1 and process-owned
sessions across both default-on flips and rollbacks:

* When ``enabled=True``, new sessions created via ``start_session()`` run on
  ``core_v2`` (``SessionEngine`` + ``SessionActor`` + Copilot Driver
  SessionHost/ACP), while existing legacy sessions continue to be served by
  ``legacy_manager``.
* When ``enabled=False`` (rollback), new sessions route to ``legacy_manager``,
  while any already-persisted ``core_v2`` sessions remain readable, promptable,
  interruptible, stoppable, and reattachable through ``SessionEngine``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from agent_bridge.events import EventLog
from agent_bridge.session_host import far_side_v2
from agent_bridge.session_status import SessionStatus
from agent_bridge.transport import SpawnTarget

from .acp_driver import AcpDriverConfig, AcpSessionDriver
from .actor import SessionActor, SessionEngine, SessionSnapshot, SessionState
from .reconciler import ConnectedHost
from .session_view import (
    STATE_TO_STATUS,
    CoreV2SessionRecord,
    CoreV2SessionView,
    SessionRegistryStore,
    build_session_view,
    canonical_payload_hash,
    serialize_spawn_target,
)
from .transport_builder import build_venue_transport
from .transports import VenueTransport

log = logging.getLogger("agent-bridge.core-v2.facade")

CORE_V2_ENV = "AGENT_BRIDGE_CORE_V2"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

TransportFactory = Callable[[str, Mapping[str, Any]], VenueTransport]


def core_v2_enabled_from_env(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether ``AGENT_BRIDGE_CORE_V2`` opts into ``core_v2`` for new launches."""
    env = os.environ if environ is None else environ
    raw = env.get(CORE_V2_ENV, "")
    return isinstance(raw, str) and raw.strip().lower() in _TRUTHY


class CoreV2SessionFacade:
    """Adapter exposing the ``SessionManager`` seam over ``SessionEngine`` + legacy fallback."""

    def __init__(
        self,
        *,
        legacy_manager: Any,
        engine: SessionEngine,
        registry: SessionRegistryStore,
        transport_factory: TransportFactory,
        enabled: bool = False,
    ) -> None:
        self._legacy = legacy_manager
        self._engine = engine
        self._registry = registry
        self._transport_factory = transport_factory
        self._enabled = bool(enabled)
        self._transports: dict[str, VenueTransport] = {}
        self._event_logs: dict[str, EventLog] = {}
        self._permission_callbacks: dict[str, Any] = {}
        self._turn_locks: dict[str, asyncio.Lock] = {}
        self._turn_tasks: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._drain_tasks: set[asyncio.Task[None]] = set()
        self._register_lock = asyncio.Lock()
        self._closed = False

    @property
    def core_v2_enabled(self) -> bool:
        return self._enabled

    @property
    def engine(self) -> SessionEngine:
        return self._engine

    @property
    def legacy_manager(self) -> Any:
        return self._legacy

    def _is_draining(self) -> bool:
        return bool(getattr(self._legacy, "is_draining", False))

    def _is_core_v2_session(self, session_id: str) -> bool:
        if self._engine.get_actor(session_id) is not None:
            return True
        return self._registry.get(session_id) is not None

    def _event_log_for(self, session_id: str) -> EventLog:
        existing = self._event_logs.get(session_id)
        if existing is None:
            existing = EventLog()
            self._event_logs[session_id] = existing
        return existing

    def _turn_lock_for(self, session_id: str) -> asyncio.Lock:
        lock = self._turn_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._turn_locks[session_id] = lock
        return lock

    def _has_active_turn_task(self, session_id: str) -> bool:
        task = self._turn_tasks.get(session_id)
        return task is not None and not task.done()

    def _acp_driver_config_for(self, session_id: str) -> AcpDriverConfig:
        record = self._registry.get(session_id)
        cwd = record.cwd if record is not None else os.getcwd()
        acp_sid = record.acp_session_id if record is not None else None
        last_acked = record.last_acked if record is not None else 0
        raw_mcp = record.metadata.get("mcp_servers") if record is not None else None
        mcp_servers = (
            tuple(dict(item) for item in raw_mcp if isinstance(item, Mapping))
            if isinstance(raw_mcp, list)
            else None
        )
        event_log = self._event_log_for(session_id)

        def _on_acp_event(event_type: str, data: dict[str, Any]) -> None:
            event_log.append(event_type, data)

        def _on_acp_session_id(created_id: str) -> None:
            self._registry.update_acp_session_id(session_id, created_id)

        return AcpDriverConfig(
            cwd=cwd,
            acp_session_id=acp_sid,
            mcp_servers=mcp_servers,
            on_acp_event=_on_acp_event,
            on_acp_session_id=_on_acp_session_id,
            permission_callback=self._permission_callbacks.get(session_id),
            initial_last_acked=last_acked,
        )

    def _view_from_record(
        self,
        record: CoreV2SessionRecord,
        *,
        snapshot: SessionSnapshot | None = None,
    ) -> CoreV2SessionView:
        actor = self._engine.get_actor(record.session_id)
        snap = snapshot if snapshot is not None else (actor.snapshot() if actor is not None else None)
        driver = actor.driver if actor is not None else None
        client = getattr(driver, "acp_client", None) if driver is not None else None
        pid: int | None = None
        if driver is not None:
            connected = getattr(driver, "_connected", None)
            hello = getattr(getattr(connected, "attachment", None), "hello", None)
            raw_pid = getattr(hello, "child_pid", None)
            if isinstance(raw_pid, int) and raw_pid > 0:
                pid = raw_pid
        return build_session_view(
            record,
            snapshot=snap,
            event_log=self._event_log_for(record.session_id),
            client=client,
            pid=pid,
            pending_queue_count=self._registry.count_pending_prompts(record.session_id),
        )

    async def _ensure_actor_for_record(self, record: CoreV2SessionRecord) -> SessionActor:
        async with self._register_lock:
            existing = self._engine.get_actor(record.session_id)
            if existing is not None:
                return existing
            transport = self._transports.get(record.session_id)
            if transport is None:
                transport = self._transport_factory(record.session_id, dict(record.metadata))
                register_secret = getattr(transport, "register_secret", None)
                if callable(register_secret) and record.launch_id is not None:
                    register_secret(record.session_id, record.launch_id, record.secret_hex)
                self._transports[record.session_id] = transport
            initial_state = (
                SessionState.DISCONNECTED
                if record.state in (SessionState.IDLE, SessionState.RUNNING, SessionState.DISCONNECTED)
                else SessionState.STOPPED
            )
            return self._engine.register_session(
                session_id=record.session_id,
                transport=transport,
                secret_hex=record.secret_hex,
                launch_id=record.launch_id,
                last_acked=record.last_acked,
                initial_state=initial_state,
            )

    def _require_record(self, session_id: str) -> CoreV2SessionRecord:
        record = self._registry.get(session_id)
        if record is None:
            raise KeyError(f"Session {session_id} not found")
        return record

    def _sync_record(
        self,
        snap: SessionSnapshot,
        *,
        acp_session_id: str | None = None,
        background_recovery_enabled: bool | None = None,
    ) -> None:
        self._registry.update_runtime(
            snap.session_id,
            state=snap.state,
            launch_id=snap.launch_id,
            last_acked=snap.last_acked,
            acp_session_id=acp_session_id,
            background_recovery_enabled=background_recovery_enabled,
        )

    async def start_session(
        self,
        target: SpawnTarget | None = None,
        agent_name: str | None = None,
        caller_id: str | None = None,
        caller_session_id: str | None = None,
        permission_callback: Any | None = None,
        mcp_servers: list[dict[str, Any]] | None = None,
        copilot_args: list[str] | None = None,
        env_overrides: dict[str, str] | None = None,
        caller_owner_ref: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        *,
        session_id: str | None = None,
        cwd: str | None = None,
        dedup_key: str | None = None,
        creation_key: str | None = None,
        use_core_v2: bool | None = None,
        metadata: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Start a new session via ``core_v2`` when enabled, or delegate to legacy."""
        route_v2 = self._enabled if use_core_v2 is None else bool(use_core_v2)
        if not route_v2:
            legacy_kwargs: dict[str, Any] = dict(kwargs)
            if agent_name is not None:
                legacy_kwargs["agent_name"] = agent_name
            if caller_id is not None:
                legacy_kwargs["caller_id"] = caller_id
            if caller_session_id is not None:
                legacy_kwargs["caller_session_id"] = caller_session_id
            if permission_callback is not None:
                legacy_kwargs["permission_callback"] = permission_callback
            if mcp_servers is not None:
                legacy_kwargs["mcp_servers"] = mcp_servers
            if copilot_args is not None:
                legacy_kwargs["copilot_args"] = copilot_args
            if env_overrides is not None:
                legacy_kwargs["env_overrides"] = env_overrides
            if caller_owner_ref is not None:
                legacy_kwargs["caller_owner_ref"] = caller_owner_ref
            if model is not None:
                legacy_kwargs["model"] = model
            if effort is not None:
                legacy_kwargs["effort"] = effort
            if session_id is not None:
                legacy_kwargs["session_id"] = session_id
            if cwd is not None:
                legacy_kwargs["cwd"] = cwd
            if target is not None:
                return await self._legacy.start_session(target, **legacy_kwargs)
            return await self._legacy.start_session(**legacy_kwargs)

        if self._is_draining():
            from agent_bridge.session_manager import DaemonDrainingError

            raise DaemonDrainingError("session")

        effective_key = dedup_key if dedup_key is not None else creation_key
        effective_cwd = (
            target.cwd if target is not None and target.cwd else (cwd or os.getcwd())
        )
        effective_target = (
            target if target is not None else SpawnTarget(type="local", cwd=effective_cwd)
        )
        serialized_target = serialize_spawn_target(effective_target)

        meta: dict[str, Any] = dict(metadata or {})
        meta["target"] = serialized_target
        meta["cwd"] = effective_cwd
        if agent_name is not None:
            meta["agent_name"] = agent_name
        if caller_id is not None:
            meta["caller_id"] = caller_id
        if caller_session_id is not None:
            meta["caller_session_id"] = caller_session_id
        if caller_owner_ref is not None:
            meta["caller_owner_ref"] = caller_owner_ref
        if model is not None:
            meta["model"] = model
        if effort is not None:
            meta["effort"] = effort
        if mcp_servers is not None:
            meta["mcp_servers"] = [dict(item) for item in mcp_servers]
        if copilot_args is not None:
            meta["copilot_args"] = list(copilot_args)
        if env_overrides is not None:
            meta["env_overrides"] = dict(env_overrides)
        for key, value in kwargs.items():
            if isinstance(value, (str, int, float, bool)) or value is None:
                meta.setdefault(key, value)

        if session_id is not None:
            sid = session_id
        elif effective_key is not None:
            create_payload = {
                "target": serialized_target,
                "agent_name": agent_name,
                "caller_id": caller_id,
                "caller_session_id": caller_session_id,
                "caller_owner_ref": caller_owner_ref,
                "model": model,
                "effort": effort,
                "mcp_servers": meta.get("mcp_servers"),
                "copilot_args": meta.get("copilot_args"),
                "env_overrides": meta.get("env_overrides"),
            }
            sid = self._registry.resolve_create_key(
                effective_key,
                canonical_payload_hash(create_payload),
                f"v2-{uuid.uuid4().hex[:12]}",
            )
        else:
            sid = f"v2-{uuid.uuid4().hex[:12]}"

        meta.setdefault("name", sid)
        if permission_callback is not None:
            self._permission_callbacks[sid] = permission_callback

        record = self._registry.get(sid)
        if record is None:
            if self._legacy.get_session(sid) is not None:
                raise ValueError(f"session_id {sid!r} is already owned by legacy manager")
            transport = self._transport_factory(sid, meta)
            self._transports[sid] = transport
            record = self._registry.upsert(
                session_id=sid,
                venue_id=transport.venue_id,
                secret_hex=far_side_v2.new_launch_secret(),
                cwd=effective_cwd,
                state=SessionState.DISCONNECTED,
                metadata=meta,
                background_recovery_enabled=True,
            )

        actor = await self._ensure_actor_for_record(record)
        snap = await actor.ensure(dedup_key=effective_key)
        self._sync_record(snap, background_recovery_enabled=True)
        return self._view_from_record(self._require_record(sid), snapshot=snap)

    def get_session(self, session_id: str) -> Any:
        record = self._registry.get(session_id)
        if record is not None:
            return self._view_from_record(record)
        return self._legacy.get_session(session_id)

    def list_sessions(self) -> list[Any]:
        v2_records = self._registry.list_all()
        v2_views = [self._view_from_record(rec) for rec in v2_records]
        v2_ids = {view.session_id for view in v2_views}
        legacy_sessions = [
            sess
            for sess in self._legacy.list_sessions()
            if getattr(sess, "session_id", None) not in v2_ids
        ]
        return [*v2_views, *legacy_sessions]

    async def _run_turn_background(
        self,
        session_id: str,
        actor: SessionActor,
        prompt: str,
        *,
        turn_index: int,
        dedup_key: str | None,
    ) -> dict[str, Any]:
        event_log = self._event_log_for(session_id)
        event_log.append("turn_start", {"turn_index": turn_index, "prompt": prompt})
        try:
            result = await actor.submit(prompt, dedup_key=dedup_key)
        except Exception as exc:
            self._sync_record(actor.snapshot())
            event_log.append("turn_error", {"turn_index": turn_index, "error": str(exc)})
            raise
        acp_sid = result.get("acp_session_id") if isinstance(result, dict) else None
        self._sync_record(
            actor.snapshot(),
            acp_session_id=acp_sid if isinstance(acp_sid, str) and acp_sid else None,
        )
        event_log.append("turn_complete", {"turn_index": turn_index, "result": result})
        return result

    def _schedule_pending_drain(self, session_id: str) -> None:
        if self._closed or self._is_draining():
            return
        if self._registry.count_pending_prompts(session_id) <= 0:
            return
        if self._has_active_turn_task(session_id):
            return

        async def _drain_next() -> None:
            async with self._turn_lock_for(session_id):
                if self._closed or self._is_draining():
                    return
                if self._has_active_turn_task(session_id):
                    return
                record = self._registry.get(session_id)
                if record is None or record.state is SessionState.STOPPED:
                    return
                actor = await self._ensure_actor_for_record(record)
                if actor.snapshot().state is SessionState.RUNNING:
                    return
                nxt = self._registry.pop_next_pending_prompt(session_id)
                if nxt is None:
                    return
                self._event_log_for(session_id).append(
                    "prompt_dequeued",
                    {"queue_id": nxt["id"], "caller_id": nxt["caller_id"]},
                )
                await self._admit_turn_locked(
                    session_id,
                    actor,
                    str(nxt["prompt"]),
                    dedup_key=nxt.get("dedup_key"),
                )

        drain_task: asyncio.Task[None] = asyncio.create_task(_drain_next())
        self._drain_tasks.add(drain_task)
        drain_task.add_done_callback(self._drain_tasks.discard)

    async def _admit_turn_locked(
        self,
        session_id: str,
        actor: SessionActor,
        prompt: str,
        *,
        dedup_key: str | None = None,
    ) -> int:
        p_hash = canonical_payload_hash({"prompt": prompt})
        turn_index, is_new = self._registry.allocate_turn_index(
            session_id,
            dedup_key=dedup_key,
            payload_hash=p_hash,
        )
        if not is_new:
            return turn_index

        task = asyncio.create_task(
            self._run_turn_background(
                session_id,
                actor,
                prompt,
                turn_index=turn_index,
                dedup_key=dedup_key,
            )
        )
        self._turn_tasks[session_id] = task

        def _on_done(done_task: asyncio.Task[dict[str, Any]]) -> None:
            if self._turn_tasks.get(session_id) is done_task:
                self._turn_tasks.pop(session_id, None)
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc is not None:
                    log.debug("core_v2 background turn %s/%d failed: %s", session_id, turn_index, exc)
            self._schedule_pending_drain(session_id)

        task.add_done_callback(_on_done)
        return turn_index

    async def wait_turn(self, session_id: str) -> dict[str, Any] | None:
        """Await the currently running background turn task for ``session_id``, if any."""
        task = self._turn_tasks.get(session_id)
        if task is None:
            return None
        return await asyncio.shield(task)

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
        record = self._registry.get(session_id)
        if record is None:
            return int(
                await self._legacy.submit_prompt(
                    session_id,
                    prompt,
                    no_resume=no_resume,
                    expected_native_session_id=expected_native_session_id,
                    **kwargs,
                )
            )
        if self._is_draining():
            from agent_bridge.session_manager import DaemonDrainingError

            raise DaemonDrainingError("turn")

        from agent_bridge.session_prompts import SessionNotRunningError, SessionStoppedError

        async with self._turn_lock_for(session_id):
            fresh = self._registry.get(session_id)
            if fresh is None:
                raise KeyError(f"Session {session_id} not found")
            if expected_native_session_id is not None:
                if (
                    not expected_native_session_id
                    or fresh.acp_session_id != expected_native_session_id
                ):
                    raise ValueError(
                        "expected_native_mismatch: retained native conversation changed"
                    )
                no_resume = True

            # Idempotent retry for an already-admitted dedup_key returns the same turn_index.
            if dedup_key is not None:
                p_hash = canonical_payload_hash({"prompt": prompt})
                # Peek without mutating if already admitted; allocate_turn_index handles conflict too.
                existing_turn = self._peek_existing_turn_key(session_id, dedup_key, p_hash)
                if existing_turn is not None:
                    return existing_turn

            actor = await self._ensure_actor_for_record(fresh)
            snap = actor.snapshot()
            if snap.state is SessionState.RUNNING or self._has_active_turn_task(session_id):
                raise ValueError(f"Session {session_id} is running, not idle")
            if self._registry.count_pending_prompts(session_id) > 0:
                raise ValueError(f"Session {session_id} has queued prompts, not idle")
            if no_resume and snap.state is SessionState.STOPPED:
                raise SessionStoppedError(
                    f"{SessionStoppedError.code}: Session {session_id} is stopped"
                )
            if no_resume and (snap.state is SessionState.DISCONNECTED or actor.driver is None):
                raise SessionNotRunningError(
                    f"{SessionNotRunningError.code}: Session {session_id} has no running client"
                )
            if snap.state is SessionState.STOPPED:
                snap = await actor.ensure()
                self._sync_record(snap, background_recovery_enabled=True)

            return await self._admit_turn_locked(
                session_id,
                actor,
                prompt,
                dedup_key=dedup_key,
            )

    def _peek_existing_turn_key(
        self,
        session_id: str,
        dedup_key: str,
        payload_hash: str,
    ) -> int | None:
        from .operations import OperationConflictError

        with self._registry._lock:
            row = self._registry._conn.execute(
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
        record = self._registry.get(session_id)
        if record is None:
            return dict(
                await self._legacy.submit_or_queue_prompt(
                    session_id,
                    prompt,
                    caller_id=caller_id,
                    no_resume=no_resume,
                    **kwargs,
                )
            )

        from agent_bridge.session_prompts import SessionNotRunningError, SessionStoppedError

        async with self._turn_lock_for(session_id):
            fresh = self._registry.get(session_id)
            if fresh is None:
                raise KeyError(f"Session {session_id} not found")
            actor = await self._ensure_actor_for_record(fresh)
            snap = actor.snapshot()
            if no_resume and snap.state is SessionState.STOPPED:
                raise SessionStoppedError(
                    f"{SessionStoppedError.code}: Session {session_id} is stopped"
                )
            must_queue = (
                snap.state is SessionState.RUNNING
                or self._has_active_turn_task(session_id)
                or self._registry.count_pending_prompts(session_id) > 0
                or self._is_draining()
            )
            if must_queue:
                qid, pos = self._registry.enqueue_pending_prompt(
                    session_id,
                    prompt,
                    caller_id=caller_id,
                    dedup_key=dedup_key,
                )
                return {
                    "queued": True,
                    "queue_id": qid,
                    "position": pos,
                    "status": STATE_TO_STATUS[snap.state].value,
                    "session_id": session_id,
                }
            if no_resume and (snap.state is SessionState.DISCONNECTED or actor.driver is None):
                raise SessionNotRunningError(
                    f"{SessionNotRunningError.code}: Session {session_id} has no running client"
                )
            if snap.state is SessionState.STOPPED:
                snap = await actor.ensure()
                self._sync_record(snap, background_recovery_enabled=True)
            turn_index = await self._admit_turn_locked(
                session_id,
                actor,
                prompt,
                dedup_key=dedup_key,
            )
            return {
                "queued": False,
                "turn_index": turn_index,
                "status": SessionStatus.RUNNING.value,
                "session_id": session_id,
            }

    def list_pending_queue(self, session_id: str) -> list[dict[str, Any]]:
        if self._registry.get(session_id) is not None:
            return self._registry.list_pending_prompts(session_id)
        return list(self._legacy.list_pending_queue(session_id))

    def remove_pending_prompt(self, session_id: str, queue_id: int) -> bool:
        if self._registry.get(session_id) is not None:
            return self._registry.remove_pending_prompt(session_id, queue_id)
        return bool(self._legacy.remove_pending_prompt(session_id, queue_id))

    def clear_pending_queue(self, session_id: str) -> None:
        if self._registry.get(session_id) is not None:
            self._registry.clear_pending_prompts(session_id)
            return
        self._legacy.clear_pending_queue(session_id)

    async def interrupt_turn(self, session_id: str) -> Any:
        record = self._registry.get(session_id)
        if record is None:
            return await self._legacy.interrupt_turn(session_id)
        actor = await self._ensure_actor_for_record(record)
        await actor.interrupt()
        snap = actor.snapshot()
        self._sync_record(snap)
        return self._view_from_record(self._require_record(session_id), snapshot=snap)

    async def stop_session(
        self,
        session_id: str,
        *,
        force: bool = False,
        reap_host: bool = False,
        cancel_turn: bool = True,
        allow_background_recovery: bool | None = None,
        _automatic_reap: bool = False,
        expected_native_session_id: str | None = None,
        _pending_retry: bool = False,
        dedup_key: str | None = None,
    ) -> Any:
        record = self._registry.get(session_id)
        if record is None:
            return await self._legacy.stop_session(
                session_id,
                force=force,
                reap_host=reap_host,
                cancel_turn=cancel_turn,
                allow_background_recovery=allow_background_recovery,
                _automatic_reap=_automatic_reap,
                expected_native_session_id=expected_native_session_id,
                _pending_retry=_pending_retry,
            )

        if expected_native_session_id is not None:
            if (
                not expected_native_session_id
                or record.acp_session_id != expected_native_session_id
            ):
                raise ValueError(
                    "expected_native_mismatch: retained native conversation changed"
                )
            if (
                force
                or reap_host
                or not cancel_turn
                or allow_background_recovery
                or _automatic_reap
            ):
                raise ValueError("native_stop_options_unsupported")
            # Matches legacy Host-backed exact-stop refusal without weakening checks.
            raise ValueError("native_stop_detach_unavailable")

        actor = await self._ensure_actor_for_record(record)
        bg_recovery = (
            (not cancel_turn)
            if allow_background_recovery is None
            else bool(allow_background_recovery)
        )
        if not reap_host:
            snap = await actor.detach(cancel_turn=cancel_turn)
            self._sync_record(snap, background_recovery_enabled=bg_recovery)
            return self._view_from_record(self._require_record(session_id), snapshot=snap)

        snap = await actor.stop(dedup_key=dedup_key)
        self._sync_record(snap, background_recovery_enabled=False)
        return self._view_from_record(self._require_record(session_id), snapshot=snap)

    async def end_session(
        self,
        session_id: str,
        *,
        force: bool = False,
        dedup_key: str | None = None,
    ) -> Any:
        if not self._is_core_v2_session(session_id):
            return await self._legacy.end_session(session_id, force=force)
        return await self.stop_session(
            session_id,
            force=force,
            reap_host=True,
            cancel_turn=True,
            allow_background_recovery=False,
            dedup_key=dedup_key,
        )

    async def end_session_if_idle(
        self,
        session_id: str,
        *,
        force: bool = False,
        dedup_key: str | None = None,
    ) -> Any:
        record = self._registry.get(session_id)
        if record is None:
            return await self._legacy.end_session_if_idle(session_id, force=force)
        if force:
            return await self.end_session(session_id, force=True, dedup_key=dedup_key)
        actor = await self._ensure_actor_for_record(record)
        snap = await actor.stop_if_idle(
            dedup_key=dedup_key,
            extra_busy_check=lambda: (
                self._has_active_turn_task(session_id)
                or self._registry.count_pending_prompts(session_id) > 0
            ),
        )
        self._sync_record(snap, background_recovery_enabled=False)
        return self._view_from_record(self._require_record(session_id), snapshot=snap)

    async def reattach_session_hosts(self) -> int:
        """Passively rediscover/reattach persisted ``core_v2`` sessions plus legacy hosts."""
        reattached = 0
        for record in self._registry.list_all():
            if record.state is SessionState.STOPPED and not record.background_recovery_enabled:
                continue
            actor = await self._ensure_actor_for_record(record)
            snap = await actor.try_reattach(passive=True)
            if snap is not None:
                self._sync_record(snap)
                reattached += 1
                self._schedule_pending_drain(record.session_id)
        legacy_reattach = getattr(self._legacy, "reattach_session_hosts", None)
        if callable(legacy_reattach):
            reattached += int(await legacy_reattach())
        return reattached

    async def drain(self, *args: Any, **kwargs: Any) -> Any:
        """Open the reversible drain gate across v2 and legacy without closing stores.

        Reads remain served and ``set_draining(False)`` restores admission if a
        cutover aborts. Always invokes ``legacy.drain()`` even when a v2 step
        raises so legacy admission is never left open.
        """
        v2_error: BaseException | None = None
        legacy_result: Any = {"drained": True}
        legacy_error: BaseException | None = None

        # Open the shared drain gate first so new v2 and legacy work stops immediately.
        set_draining = getattr(self._legacy, "set_draining", None)
        if callable(set_draining):
            with contextlib.suppress(Exception):
                set_draining(
                    True,
                    reason=kwargs.get("reason"),
                    source=kwargs.get("source", "drain-endpoint"),
                )

        if getattr(self._legacy, "_cancel_turns_on_redeploy", False):
            exclude_sid = kwargs.get("exclude_session_id")
            for record in self._registry.list_all():
                if record.session_id == exclude_sid:
                    continue
                actor = self._engine.get_actor(record.session_id)
                if actor is not None and actor.snapshot().state is SessionState.RUNNING:
                    try:
                        await actor.interrupt()
                    except Exception as exc:
                        if v2_error is None:
                            v2_error = exc

        legacy_drain = getattr(self._legacy, "drain", None)
        if callable(legacy_drain):
            try:
                legacy_result = await legacy_drain(*args, **kwargs)
            except Exception as exc:
                legacy_error = exc

        if v2_error is not None and legacy_error is not None:
            raise RuntimeError(
                f"drain failed in both core_v2 ({v2_error}) and legacy ({legacy_error})"
            ) from v2_error
        if legacy_error is not None:
            raise legacy_error
        if v2_error is not None:
            raise v2_error
        return legacy_result

    async def shutdown_core_v2(self) -> None:
        """Final non-destructive teardown of the ``core_v2`` engine, transports, and registry."""
        self._closed = True
        errors: list[BaseException] = []
        for drain_task in list(self._drain_tasks):
            if not drain_task.done():
                drain_task.cancel()
        if self._drain_tasks:
            await asyncio.gather(*self._drain_tasks, return_exceptions=True)
            self._drain_tasks.clear()
        for task in list(self._turn_tasks.values()):
            if not task.done():
                task.cancel()
        if self._turn_tasks:
            await asyncio.gather(*self._turn_tasks.values(), return_exceptions=True)
            self._turn_tasks.clear()
        try:
            await self._engine.shutdown()
        except Exception as exc:
            errors.append(exc)
        finally:
            try:
                for transport in list(self._transports.values()):
                    aclose = getattr(transport, "aclose", None)
                    if callable(aclose):
                        try:
                            await aclose()
                        except Exception as exc:
                            errors.append(exc)
            finally:
                with contextlib.suppress(Exception):
                    self._registry.close()
        if len(errors) == 1:
            raise errors[0]
        if len(errors) > 1:
            summary = "; ".join(str(err) for err in errors)
            raise RuntimeError(
                f"core_v2 shutdown encountered {len(errors)} errors: {summary}"
            ) from errors[0]

    def __getattr__(self, name: str) -> Any:
        return getattr(self._legacy, name)


def create_core_v2_facade(
    *,
    legacy_manager: Any,
    db_path: Path | str,
    enabled: bool,
    transport_factory: TransportFactory | None = None,
) -> CoreV2SessionFacade:
    """Construct a wired ``CoreV2SessionFacade`` backed by ``AcpSessionDriver``."""
    registry = SessionRegistryStore(db_path)
    facade_box: list[CoreV2SessionFacade] = []

    def _driver_factory(connected: ConnectedHost) -> AcpSessionDriver:
        sid = connected.registration.session_id
        facade = facade_box[0]
        cfg = facade._acp_driver_config_for(sid)
        actor = facade.engine.get_actor(sid)

        def _on_transport_lost() -> None:
            if actor is not None:
                with contextlib.suppress(RuntimeError):
                    asyncio.get_running_loop().create_task(
                        actor.on_disconnect("acp-transport-lost")
                    )

        return AcpSessionDriver(
            connected,
            cfg,
            on_transport_lost=_on_transport_lost,
        )

    engine = SessionEngine(db_path, driver_factory=_driver_factory)
    facade = CoreV2SessionFacade(
        legacy_manager=legacy_manager,
        engine=engine,
        registry=registry,
        transport_factory=transport_factory or build_venue_transport,
        enabled=enabled,
    )
    facade_box.append(facade)
    return facade
