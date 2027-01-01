"""``SessionManager`` seam facade routing new sessions onto ``core_v2``.

``CoreV2SessionFacade`` sits behind the existing ~22-method ``SessionManager``
interface without introducing new app names, slots, CLI commands, or HTTP
routes. It preserves full compatibility with existing v1 and process-owned
sessions across both default-on flips and rollbacks.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import uuid
from collections.abc import Callable, Mapping
from typing import Any

from agent_bridge.events import EventLog
from agent_bridge.transport import SpawnTarget

from .acp_driver import AcpDriverConfig
from .actor import SessionActor, SessionSnapshot, SessionState
from .engine import SessionEngine
from .facade_compat import _FacadeCompatMixin, resolve_keyed_create_id
from .facade_event_logs import _FacadeEventLogsMixin
from .facade_ops import _FacadeOpsMixin
from .facade_prompts import _FacadePromptsMixin, _TurnHandle
from .facade_resume import _FacadeResumeMixin
from .legacy_inflight import (
    DELEGATE_TO_LEGACY,
    assert_not_starting_for_stop,
    end_if_idle_in_flight_legacy_session,
    end_in_flight_legacy_session,
    get_in_flight_legacy_session,
    has_in_flight_legacy_session,
    list_in_flight_legacy_sessions,
    resume_in_flight_legacy_session,
    start_legacy_session,
)
from .session_lineage import require_resolved_reap_origin
from .session_view import (
    STATE_TO_STATUS,
    CoreV2SessionRecord,
    CoreV2SessionView,
    SessionRegistryStore,
    build_session_view,
    serialize_spawn_target,
)
from .transport_builder import supports_core_v2_target
from .transports import VenueTransport

log = logging.getLogger("agent-bridge.core-v2.facade")

CORE_V2_ENV = "AGENT_BRIDGE_CORE_V2"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})

TransportFactory = Callable[[str, Mapping[str, Any]], VenueTransport]


def core_v2_enabled_from_env(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether ``AGENT_BRIDGE_CORE_V2`` enables ``core_v2`` for new launches (default True)."""
    env = os.environ if environ is None else environ
    raw = env.get(CORE_V2_ENV)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return True
    return isinstance(raw, str) and raw.strip().lower() not in _FALSY


class CoreV2SessionFacade(
    _FacadeResumeMixin, _FacadeCompatMixin, _FacadePromptsMixin, _FacadeOpsMixin, _FacadeEventLogsMixin
):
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
        self._progress: dict[str, dict[str, Any]] = {}
        self._usage_cache: dict[str, dict[str, Any]] = {}
        self._last_output_at: dict[str, float] = {}
        self._pending_meta_patches: dict[str, dict[str, Any]] = {}
        self._meta_flush_task: asyncio.Task[None] | None = None
        self._replay_capture: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        self._crossed_thresholds: dict[str, set[str]] = {}
        self._adopted_hosts: set[str] = {r.session_id for r in self._registry.list_all() if r.state is SessionState.RUNNING}
        self._reattach_pending: set[str] = set()
        self._unreattached_v2_sessions: set[str] = set()
        self._handoffs_in_progress: set[str] = set()
        self._reserved_ws_keys: dict[tuple[str, ...], str] = {}
        self._turn_locks: dict[str, asyncio.Lock] = {}
        self._turn_tasks: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._turn_handles: dict[str, _TurnHandle] = {}
        self._turn_generations: dict[str, int] = {}
        self._drain_tasks: set[asyncio.Task[None]] = set()
        self._active_v2_starts = 0
        self._active_v2_admissions = 0
        self._register_lock = asyncio.Lock()
        self._closed = False
        self._hook_legacy_drain_gate()

    def _hook_legacy_drain_gate(self) -> None:
        """Wake queued v2 prompts whenever the shared drain gate closes (including watchdog)."""
        orig = getattr(self._legacy, "_change_drain_gate", None)
        if not callable(orig):
            return

        def _wrapped(value: bool, *, reason: str | None = None, source: str | None = None) -> None:
            orig(value, reason=reason, source=source)
            if not value:
                self._wake_queued_sessions()

        try:
            self._legacy._change_drain_gate = _wrapped
        except Exception:
            log.debug("Could not hook legacy _change_drain_gate", exc_info=True)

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

    def _resolve_v2_record(self, ref: str, *, exact: bool = False) -> CoreV2SessionRecord | None:
        """Resolve a bridge session ID or (when ``exact=False``) native ACP session ID."""
        record = self._registry.get(ref)
        if record is not None or exact:
            return record
        return self._registry.get_by_acp_session_id(ref)

    def _is_core_v2_session(self, session_id: str) -> bool:
        if self._engine.get_actor(session_id) is not None:
            return True
        return self._resolve_v2_record(session_id) is not None

    def _legacy_db(self) -> Any:
        db = getattr(self._legacy, "_db", None)
        if db is None:
            db = getattr(self._legacy, "db", None)
        if (
            db is not None
            and callable(getattr(db, "get_events", None))
            and callable(getattr(db, "flush", None))
            and callable(getattr(db, "append_event", None))
        ):
            return db
        return None

    def _ensure_db_session_row(self, db: Any, record: CoreV2SessionRecord | None, session_id: str) -> None:
        get_sess = getattr(db, "get_session", None)
        create_sess = getattr(db, "create_session", None)
        if not (callable(get_sess) and callable(create_sess)):
            return
        if get_sess(session_id) is not None:
            return
        if record is None or record.exact_end_phase in ("deleting", "unqualified"):
            return
        from .session_view import STATE_TO_STATUS, deserialize_spawn_target

        meta = record.metadata
        target = deserialize_spawn_target(meta.get("target"), record.cwd)
        # Mark core_v2 ownership on the history-parent row so legacy rehydration
        # and GC never mutate or prune v2-owned transcripts while EventLog stays durable.
        venue = dict(target.venue) if isinstance(target.venue, dict) else {}
        venue["_core_v2_owned"] = True
        target.venue = venue
        raw_name = meta.get("name")
        name = str(raw_name) if isinstance(raw_name, str) and raw_name else session_id
        raw_agent = meta.get("agent_name")
        agent_name = str(raw_agent) if isinstance(raw_agent, str) and raw_agent else None
        raw_caller = meta.get("caller_id")
        caller_id = str(raw_caller) if isinstance(raw_caller, str) and raw_caller else None
        raw_csid = meta.get("caller_session_id")
        caller_session_id = str(raw_csid) if isinstance(raw_csid, str) and raw_csid else None
        with contextlib.suppress(Exception):
            create_sess(
                session_id,
                name,
                agent_name,
                record.cwd,
                target.type,
                STATE_TO_STATUS[record.state].value,
                record.created_at,
                target_json=target.to_json(),
                caller_id=caller_id,
                caller_session_id=caller_session_id,
                acp_session_id=record.acp_session_id,
                background_recovery_enabled=record.background_recovery_enabled,
            )

    def _event_log_for(self, session_id: str) -> EventLog:
        existing = self._event_logs.get(session_id)
        if existing is not None:
            return existing
        record = self._registry.get(session_id)
        db = self._legacy_db()
        if db is not None:
            self._ensure_db_session_row(db, record, session_id)
            worktree_id: str | None = None
            acp_sid: str | None = None
            if record is not None:
                acp_sid = record.acp_session_id
                raw_target = record.metadata.get("target")
                if isinstance(raw_target, Mapping):
                    wt = raw_target.get("worktree_id")
                    if isinstance(wt, str) and wt:
                        worktree_id = wt
            ev_log = EventLog.from_db(
                db,
                session_id,
                acp_session_id=acp_sid,
                worktree_id=worktree_id,
            )
        else:
            ev_log = EventLog()
        self._event_logs[session_id] = ev_log
        return ev_log

    def _turn_lock_for(self, session_id: str) -> asyncio.Lock:
        lock = self._turn_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._turn_locks[session_id] = lock
        return lock

    def _has_active_turn_task(self, session_id: str) -> bool:
        task = self._turn_tasks.get(session_id)
        return task is not None and not task.done()

    def _acp_driver_config_for(
        self,
        session_id: str,
        *,
        initial_last_acked: int | None = None,
        default_adopt: bool = False,
    ) -> AcpDriverConfig:
        record = self._registry.get(session_id)
        meta = record.metadata if record is not None else {}
        from .transport_builder import acp_session_cwd

        cwd = acp_session_cwd(meta, record.cwd if record is not None else os.getcwd())
        acp_sid = record.acp_session_id if record is not None else None
        last_acked = (
            initial_last_acked
            if initial_last_acked is not None
            else (record.last_acked if record is not None else 0)
        )
        mcp_servers: tuple[dict[str, Any], ...] | None = None
        if "mcp_servers" in meta and isinstance(meta["mcp_servers"], list):
            mcp_servers = tuple(
                dict(item) for item in meta["mcp_servers"] if isinstance(item, Mapping)
            )
        perm_cb = self._permission_callbacks.get(session_id)
        requires_manual = bool(meta.get("requires_manual_permission", False))
        # Preserve external authorization posture across restarts: never silently
        # flip a session created with an external permission callback to auto-approve.
        auto_approve = True if (perm_cb is not None or not requires_manual) else False
        raw_model = meta.get("model")
        model_override = str(raw_model) if isinstance(raw_model, str) and raw_model else None
        raw_effort = meta.get("effort")
        effort_override = str(raw_effort) if isinstance(raw_effort, str) and raw_effort else None
        def _on_acp_event(event_type: str, data: dict[str, Any]) -> None:
            self._reduce_acp_event(session_id, event_type, data)

        def _on_acp_session_id(created_id: str) -> None:
            self._registry.update_acp_session_id(session_id, created_id)

        def _on_before_adopt_streams(client: Any) -> None:
            from agent_bridge.session_activity import restore_client_activity_from_event_log
            actor = self._engine.get_actor(session_id)
            lid = actor.snapshot().launch_id if actor is not None else (record.launch_id if record is not None else None)
            restore_client_activity_from_event_log(client, self._event_log_for(session_id), launch_id=lid)

        from agent_bridge.acp_defaults import driver_acp_meta
        from agent_bridge.acp_turn_continuity import make_v2_untracked_recorder
        return AcpDriverConfig(
            cwd=cwd, acp_session_id=acp_sid, mcp_servers=mcp_servers,
            on_acp_event=_on_acp_event, on_acp_session_id=_on_acp_session_id,
            on_before_adopt_streams=_on_before_adopt_streams,
            on_untracked_turn=make_v2_untracked_recorder(self, session_id),
            permission_callback=perm_cb,
            auto_approve=auto_approve, model_override=model_override, effort_override=effort_override,
            initial_last_acked=last_acked, default_adopt=bool(default_adopt and acp_sid),
            **driver_acp_meta(meta, cwd),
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
        from .adopted_reconcile import has_unsettled_adopted_turn

        view = build_session_view(
            record,
            snapshot=snap,
            event_log=self._event_log_for(record.session_id),
            client=client,
            pid=pid,
            pending_queue_count=self._registry.count_pending_prompts(record.session_id),
            prompt_task=self._turn_tasks.get(record.session_id),
            progress=self._progress.get(record.session_id),
            subscriber_state=self._subscriber_state_for(record.session_id),
            stopping=self._is_stopping(record.session_id, actor=actor),
            starting=self._is_starting(record.session_id, actor=actor),
            resume_queued=self._has_queued_resume(record.session_id),
            adopted_turn=has_unsettled_adopted_turn(self, record.session_id, client=client),
            reattach_pending=(record.session_id in self._reattach_pending),
        )
        if (cached := self._usage_cache.get(record.session_id)) is not None:
            for key in ("context_size", "context_used", "usage_model", "last_usage_at"):
                if cached.get(key) is not None and (key != "usage_model" or cached[key]):
                    setattr(view, key, cached[key])
        if record.session_id in self._last_output_at:
            view.last_output_at = self._last_output_at[record.session_id]
        return view

    def _on_actor_reconnected(self, session_id: str) -> None:
        self._adopted_hosts.add(session_id)
        self._reattach_pending.discard(session_id)
        actor = self._engine.get_actor(session_id)
        if actor is not None:
            client = getattr(actor.driver, "acp_client", None) if actor.driver is not None else None
            if client is not None:
                from agent_bridge.session_activity import restore_client_activity_from_event_log
                restore_client_activity_from_event_log(client, self._event_log_for(session_id), launch_id=actor.snapshot().launch_id)
            self._sync_record(actor.snapshot())
        self._schedule_pending_drain(session_id)
        self._schedule_managed_message_drain(session_id)

    async def _ensure_actor_for_record(self, record: CoreV2SessionRecord) -> SessionActor:
        if record.exact_end_phase == "unqualified":
            from .transports import TransportUnavailableError
            raise TransportUnavailableError("session-end-retirement-unqualified")
        async with self._register_lock:
            existing = self._engine.get_actor(record.session_id)
            if existing is not None:
                return existing
            transport = self._transports.get(record.session_id)
            if transport is None:
                transport = self._transport_factory(record.session_id, dict(record.metadata))
                from .end_observer import restore_observer
                restore_observer(self._registry, record, transport)
                register_secret = getattr(transport, "register_secret", None)
                if callable(register_secret) and record.launch_id is not None:
                    register_secret(record.session_id, record.launch_id, record.secret_hex)
                self._transports[record.session_id] = transport
            initial_state = (
                SessionState.DISCONNECTED
                if (
                    record.state in (SessionState.IDLE, SessionState.RUNNING, SessionState.DISCONNECTED)
                    or (record.state is SessionState.STOPPED and record.background_recovery_enabled)
                )
                else SessionState.STOPPED
            )
            actor = self._engine.register_session(
                session_id=record.session_id,
                transport=transport,
                secret_hex=record.secret_hex,
                launch_id=record.launch_id,
                last_acked=record.last_acked,
                initial_state=initial_state,
                on_reconnected=self._on_actor_reconnected,
            )
            self._configure_end_launch_birth(actor, record)
            return actor

    def _require_record(self, session_id: str) -> CoreV2SessionRecord:
        record = self._registry.get(session_id)
        if record is None:
            raise KeyError(f"Session {session_id} not found")
        return record

    def mark_startup_reattach_pending(self) -> None:
        from .adopted_reconcile import mark_startup_reattach_pending
        mark_startup_reattach_pending(self)

    def _sync_record(
        self, snap: SessionSnapshot, *, acp_session_id: str | None = None,
        background_recovery_enabled: bool | None = None, preserve_ownership: bool = False,
    ) -> None:
        from .adopted_reconcile import sync_effective_state
        eff_state = sync_effective_state(self, snap)
        preserve_ownership = preserve_ownership or bool(
            getattr(self._engine.get_actor(snap.session_id), "_preserve_end_ownership", False)
        )
        self._registry.update_runtime(
            snap.session_id, state=eff_state, launch_id=snap.launch_id, last_acked=snap.last_acked,
            acp_session_id=acp_session_id, background_recovery_enabled=background_recovery_enabled,
        )
        self._sync_legacy_db_status(
            snap.session_id, STATE_TO_STATUS[eff_state].value, acp_session_id=acp_session_id,
            preserve_ownership=preserve_ownership,
        )

    async def _connect_driver_if_supported(
        self,
        actor: SessionActor,
        *,
        adopt: bool,
    ) -> str | None:
        driver = actor.driver
        connect = getattr(driver, "connect", None) if driver is not None else None
        if not callable(connect):
            return None
        params = inspect.signature(connect).parameters
        if "adopt" in params:
            acp_sid = await connect(adopt=adopt)
        else:
            acp_sid = await connect()
        if isinstance(acp_sid, str) and acp_sid:
            self._registry.update_acp_session_id(actor.session_id, acp_sid)
            return acp_sid
        return None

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
        """Start a new session via ``core_v2`` when enabled and supported, else legacy."""
        route_v2 = self._enabled if use_core_v2 is None else bool(use_core_v2)
        supported = supports_core_v2_target(target, extra_kwargs=kwargs)
        if route_v2 and not supported:
            if use_core_v2 is True:
                raise ValueError("Requested target or creation options are not supported by core_v2")
            route_v2 = False

        if not route_v2:
            return await start_legacy_session(
                self, target, agent_name=agent_name, caller_id=caller_id,
                caller_session_id=caller_session_id, permission_callback=permission_callback,
                mcp_servers=mcp_servers, copilot_args=copilot_args, env_overrides=env_overrides,
                caller_owner_ref=caller_owner_ref, model=model, effort=effort,
                session_id=session_id, cwd=cwd, extra_kwargs=kwargs,
            )

        if self._is_draining():
            from agent_bridge.session_manager import DaemonDrainingError

            raise DaemonDrainingError("session")

        self._active_v2_starts += 1
        reserved_ws_key: tuple[str, ...] | None = None
        reserved_sid: str | None = None
        try:
            from agent_bridge.session_manager import SessionConflictError, _workspace_key
            from agent_bridge.session_status import SessionStatus
            from .end_retirement import discard_caller_end_metadata

            replace_session_id = kwargs.get("replace_session_id")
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
            if permission_callback is not None:
                meta["requires_manual_permission"] = True
            if mcp_servers is not None:
                # Preserve explicit empty list [] as an intentional override.
                meta["mcp_servers"] = [dict(item) for item in mcp_servers]
            elif effective_target.mcp_servers:
                meta["mcp_servers"] = [dict(item) for item in effective_target.mcp_servers]
            if copilot_args is not None:
                meta["copilot_args"] = list(copilot_args)
            if env_overrides is not None:
                meta["env_overrides"] = dict(env_overrides)
            for key, value in kwargs.items():
                if key == "replace_session_id":
                    continue
                if isinstance(value, (str, int, float, bool)) or value is None:
                    meta.setdefault(key, value)
            discard_caller_end_metadata(meta)

            if effective_key is not None:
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
                    **(
                        {
                            "creation_prompt_present": meta.get("creation_prompt_present"),
                            "creation_prompt": meta.get("creation_prompt"),
                        }
                        if "creation_prompt_present" in meta
                        else {}
                    ),
                }
                sid = resolve_keyed_create_id(
                    self._registry,
                    effective_key,
                    create_payload,
                    session_id or f"v2-{uuid.uuid4().hex[:12]}",
                )
            elif session_id is not None:
                sid = session_id
            else:
                sid = f"v2-{uuid.uuid4().hex[:12]}"

            meta.setdefault("name", sid)
            if has_in_flight_legacy_session(self, sid):
                raise ValueError(f"session_id {sid!r} is already owned by an in-flight legacy start")
            ws_key = _workspace_key(agent_name, effective_target, caller_id)
            record = self._registry.get(sid)
            if record is None and ws_key is not None:
                conflict = self._find_active_ws_conflict(ws_key, include_legacy=True)
                if conflict is not None:
                    ex_sid, ex_status, ex_acp, in_flight = conflict
                    if (
                        not in_flight
                        and ex_sid != sid
                        and ex_sid != replace_session_id
                        and ex_status == SessionStatus.STOPPED
                        and not ex_acp
                    ):
                        await self.end_session(ex_sid, force=True)
                        conflict = self._find_active_ws_conflict(ws_key, include_legacy=True)
                if conflict is not None and (
                    (conflict[3] and (effective_key is None or conflict[0] != sid))
                    or (conflict[0] != sid and conflict[0] != replace_session_id)
                ):
                    raise SessionConflictError(
                        agent_name=agent_name or "",
                        existing_session_id=conflict[0],
                    )
                ws_counts: dict[tuple[str, ...], int] = self.__dict__.setdefault(
                    "_reserved_ws_refcounts", {}
                )
                self._reserved_ws_keys[ws_key] = sid
                ws_counts[ws_key] = ws_counts.get(ws_key, 0) + 1
                reserved_ws_key = ws_key
                reserved_sid = sid

            from agent_bridge.placement_locality import (
                ensure_v2_local_placement_admitted,
                finalize_v2_local_placement_reservation,
            )

            direct_local_reserved_sid: str | None = None
            direct_local_succeeded = False
            try:
                if effective_target.type == "local":
                    direct_local_reserved_sid = await ensure_v2_local_placement_admitted(
                        self,
                        effective_target,
                        sid=sid,
                        agent_name=agent_name,
                        caller_id=caller_id,
                        caller_session_id=caller_session_id,
                        replace_session_id=replace_session_id,
                    )
                await self._check_hosting_policy(effective_target, operation="launch")

                record = await self._register_prepared_session(sid, meta, effective_cwd)
                if permission_callback is not None:
                    self._permission_callbacks[sid] = permission_callback
                    if not record.metadata.get("requires_manual_permission"):
                        self._registry.merge_metadata(sid, {"requires_manual_permission": True})
                        record = self._require_record(sid)

                with self._starting_scope(sid):
                    actor = await self._ensure_actor_for_record(record)
                    self._sync_transport_permission_posture(sid)
                    await actor.ensure(dedup_key=effective_key)
                    acp_sid = await self._connect_driver_if_supported(actor, adopt=False)
                    self._sync_record(
                        actor.snapshot(),
                        acp_session_id=acp_sid,
                        background_recovery_enabled=True,
                    )
                direct_local_succeeded = True
                self._schedule_pending_drain(sid)
                self._schedule_managed_message_drain(sid)
                return self._view_from_record(self._require_record(sid), snapshot=actor.snapshot())
            finally:
                finalize_v2_local_placement_reservation(
                    self, direct_local_reserved_sid, succeeded=direct_local_succeeded,
                )
        finally:
            if (
                reserved_ws_key is not None
                and reserved_sid is not None
                and self._reserved_ws_keys.get(reserved_ws_key) == reserved_sid
            ):
                ws_counts_fin: dict[tuple[str, ...], int] = self.__dict__.setdefault(
                    "_reserved_ws_refcounts", {}
                )
                rem_ws = ws_counts_fin.get(reserved_ws_key, 1) - 1
                if rem_ws <= 0:
                    ws_counts_fin.pop(reserved_ws_key, None)
                    self._reserved_ws_keys.pop(reserved_ws_key, None)
                else:
                    ws_counts_fin[reserved_ws_key] = rem_ws
            self._active_v2_starts -= 1

    def get_session(self, session_id: str, *, exact: bool = False) -> Any:
        record = self._resolve_v2_record(session_id, exact=exact)
        if record is not None:
            return self._view_from_record(record)
        legacy_get = self._legacy.get_session
        found = (
            legacy_get(session_id, exact=True)
            if exact and "exact" in inspect.signature(legacy_get).parameters
            else legacy_get(session_id)
        )
        return found if found is not None else get_in_flight_legacy_session(self, session_id)

    def list_sessions(self) -> list[Any]:
        v2_records = self._registry.list_all()
        v2_views = [self._view_from_record(rec) for rec in v2_records]
        v2_ids = {view.session_id for view in v2_views}
        legacy_sessions = [
            sess
            for sess in self._legacy.list_sessions()
            if getattr(sess, "session_id", None) not in v2_ids
        ]
        seen_ids = v2_ids | {
            str(sid) for sess in legacy_sessions if (sid := getattr(sess, "session_id", None))
        }
        return [*v2_views, *legacy_sessions, *list_in_flight_legacy_sessions(self, seen_ids)]

    async def interrupt_turn(self, session_id: str) -> Any:
        record = self._resolve_v2_record(session_id)
        if record is None:
            return await self._legacy.interrupt_turn(session_id)
        sid = record.session_id
        # Fence admitted-but-unsent facade turn tasks AND queued actor turns immediately
        # BEFORE acquiring the turn lock so an interrupt in any pre-send window drops them.
        self._turn_generations[sid] = self._turn_generations.get(sid, 0) + 1
        handle = self._turn_handles.get(sid)
        if handle is not None:
            handle.interrupted = True
            if not handle.dispatched:
                self._registry.update_turn_status(sid, handle.turn_index, "interrupted")
        async with self._turn_lock_for(sid):
            cleared = self._registry.clear_pending_prompts(sid) + self._clear_legacy_managed_queue(sid)
            if cleared > 0:
                self._event_log_for(sid).append("queue_cleared", {"cleared": cleared})
            actor = await self._ensure_actor_for_record(record)
            driver = actor.driver
            client = getattr(driver, "acp_client", None) if driver is not None else None
            force_adopted = sid in self._adopted_hosts or bool(
                getattr(client, "adopted_hosted_turn", False)
            )
            await actor.interrupt(force=force_adopted)
            if force_adopted:
                await self._is_adopted_turn_live(sid, actor)
            snap = actor.snapshot()
            self._sync_record(snap)
            return self._view_from_record(self._require_record(sid), snapshot=snap)

    async def resume_session(
        self, session_id: str, permission_callback: Any | None = None, *,
        drain: bool = True, allow_recreate: bool = False, owner_native_resume: bool = False,
        acquisition_launch: Any | None = None, recovery_operation: Any | None = None,
        worktree_writer: Any | None = None, model: str | None = None,
        effort: str | None = None, **kwargs: Any,
    ) -> Any:
        """Resume a stopped or disconnected ``core_v2`` session, or delegate legacy IDs."""
        record = self._resolve_v2_record(session_id)
        if record is None:
            reconciled = await resume_in_flight_legacy_session(
                self, session_id, permission_callback, drain=drain, allow_recreate=allow_recreate,
                owner_native_resume=owner_native_resume, acquisition_launch=acquisition_launch,
                recovery_operation=recovery_operation, worktree_writer=worktree_writer,
                model=model, effort=effort,
            )
            if reconciled is not DELEGATE_TO_LEGACY:
                return reconciled
            legacy_kwargs: dict[str, Any] = {
                "drain": drain,
                "allow_recreate": allow_recreate,
                "owner_native_resume": owner_native_resume,
                "acquisition_launch": acquisition_launch,
                "recovery_operation": recovery_operation,
                "model": model,
                "effort": effort,
                **kwargs,
            }
            if worktree_writer is not None:
                legacy_kwargs["worktree_writer"] = worktree_writer
            return await self._legacy.resume_session(
                session_id,
                permission_callback,
                **legacy_kwargs,
            )
        sid = record.session_id
        if model is not None or effort is not None:
            raise ValueError("Resume preference overrides are not supported for core_v2 sessions")
        if worktree_writer is not None:
            raise ValueError("worktree_writer is not supported for core_v2 resume")
        if self._is_draining():
            from agent_bridge.session_manager import DaemonDrainingError

            raise DaemonDrainingError("session")

        if self._is_stopping(sid):
            return self._queue_resume_after_stop(
                sid, permission_callback=permission_callback, drain=drain
            )
        return await self._execute_resume_v2(
            sid, permission_callback=permission_callback, drain=drain
        )

    async def stop_session(
        self, session_id: str, *, force: bool = False, reap_host: bool = False,
        cancel_turn: bool = True, allow_background_recovery: bool | None = None,
        _automatic_reap: bool = False, expected_native_session_id: str | None = None,
        _pending_retry: bool = False, dedup_key: str | None = None, if_quiescent: bool = False,
        _require_end_stop: bool = False, _internal_end: bool = False, _end_deadline: float | None = None,
    ) -> Any:
        record = self._resolve_v2_record(session_id)
        if record is None:
            assert_not_starting_for_stop(self, session_id)
            leg_kw: dict[str, Any] = dict(
                force=force, reap_host=reap_host, cancel_turn=cancel_turn,
                allow_background_recovery=allow_background_recovery, _automatic_reap=_automatic_reap,
                expected_native_session_id=expected_native_session_id, _pending_retry=_pending_retry,
            )
            if if_quiescent:
                leg_kw["if_quiescent"] = True
            return await self._legacy.stop_session(session_id, **leg_kw)
        sid = record.session_id
        if expected_native_session_id is not None:
            if not expected_native_session_id or record.acp_session_id != expected_native_session_id:
                raise ValueError("expected_native_mismatch: retained native conversation changed")
            if force or reap_host or not cancel_turn or allow_background_recovery or _automatic_reap:
                raise ValueError("native_stop_options_unsupported")
            raise ValueError("native_stop_detach_unavailable")
        if if_quiescent and not force:
            from .adopted_reconcile import stop_session_if_quiescent
            return await stop_session_if_quiescent(
                self, sid, reap_host=reap_host, allow_background_recovery=allow_background_recovery, dedup_key=dedup_key,
            )
        actor = await self._ensure_actor_for_record(record)
        replay = (
            await self._require_current_end_replay(sid, dedup_key, require_known_target=True, internal=_internal_end)
            if _require_end_stop else None
        )
        recovering_end = _require_end_stop and await self._has_end_stop_witness(sid, dedup_key, internal=_internal_end)
        can_adopt_for_stop = not reap_host and not _automatic_reap and cancel_turn

        def require_stop_not_busy() -> None:
            from agent_bridge.session_manager import SessionBusyError

            if force:
                return
            if (reap_host or _automatic_reap) and sid in self._reattach_pending and not recovering_end:
                raise SessionBusyError(sid, ["reattach_pending"])
            if _automatic_reap and sid in self._adopted_hosts:
                raise SessionBusyError(sid, ["adopted_turn"])
            if busy_items := self._active_async_busy_items(
                sid, actor, include_in_flight=(reap_host or _automatic_reap), allow_unadopted=can_adopt_for_stop,
            ):
                raise SessionBusyError(sid, busy_items)

        require_stop_not_busy()
        if replay is not None:
            return self._view_from_record(self._require_record(sid), snapshot=replay)

        bg_recovery = (
            (not cancel_turn)
            if allow_background_recovery is None
            else bool(allow_background_recovery)
        )
        with self._stopping_scope(sid, dedup_key=dedup_key):
            exact_end = _require_end_stop and reap_host
            if not exact_end and not reap_host:
                self._admit_stop_turn(sid, cancel_turn=cancel_turn, ending=_require_end_stop)
            if not reap_host:
                if cancel_turn:
                    from .adopted_reconcile import adopt_reattached_for_stop

                    await adopt_reattached_for_stop(self, sid, actor, record, check_busy=(not force))
                driver = actor.driver
                client = getattr(driver, "acp_client", None) if driver is not None else None
                force_adopted = (
                    sid in self._adopted_hosts
                    or bool(getattr(client, "adopted_hosted_turn", False))
                    or actor.reattached_host
                )
                snap = await actor.detach(cancel_turn=cancel_turn, force_cancel=force_adopted)
                self._adopted_hosts.discard(sid)
                self._reattach_pending.discard(sid)
                self._sync_record(snap, background_recovery_enabled=bg_recovery)
            else:
                if exact_end:
                    snap = await self._stop_exact_end(
                        sid, actor, dedup_key, force=force, internal=_internal_end, deadline=_end_deadline,
                    )
                else:
                    def admit_reap() -> None:
                        require_stop_not_busy()
                        actor._preserve_end_ownership = False
                        self._admit_stop_turn(sid, cancel_turn=cancel_turn, ending=False)

                    snap = await actor.stop(dedup_key=dedup_key, on_stop=admit_reap,
                                            verify_settled=lambda: require_resolved_reap_origin(self._registry, sid))
                if _require_end_stop:
                    self._require_stopped_end_snapshot(snap, actor)
                self._event_log_for(sid).append("host_child_retired", {"launch_id": record.launch_id})
                self._adopted_hosts.discard(sid)
                self._reattach_pending.discard(sid)
                self._sync_record(snap, background_recovery_enabled=False, preserve_ownership=_require_end_stop)
        return self._view_from_record(self._require_record(sid), snapshot=snap)

    async def end_session(
        self,
        session_id: str,
        *,
        force: bool = False,
        dedup_key: str | None = None,
    ) -> Any:
        record = self._resolve_v2_record(session_id)
        if record is None:
            if await end_in_flight_legacy_session(self, session_id, force=force):
                return None
            return await self._legacy.end_session(session_id, force=force)
        sid = record.session_id
        async with self._end_turn_scope(sid):
            internal = dedup_key is None
            key = await self._internal_end_key(sid) if dedup_key is None else dedup_key
            replay = await self._require_current_end_replay(sid, key, require_known_target=True, internal=internal)

            if replay is not None:
                return await self._retire_ended_session(
                    sid, replay,
                    check_busy=None if force else lambda: self._require_end_not_busy(sid, check_persisted=False),
                )
            await self._retry_owned_unsent_end(sid, key, internal=internal)
            if not force:
                self._require_end_not_busy(sid, check_persisted=False)
            await self.stop_session(
                sid,
                force=force,
                reap_host=True,
                cancel_turn=True,
                allow_background_recovery=False,
                dedup_key=key,
                _require_end_stop=True, _internal_end=internal,
            )
            actor_after = self._engine.get_actor(sid)
            snap = (
                actor_after.snapshot()
                if actor_after is not None
                else SessionSnapshot(sid, record.venue_id, SessionState.STOPPED, None, 0, 0, None)
            )
            return await self._retire_ended_session(sid, snap)

    async def end_session_if_idle(
        self,
        session_id: str,
        *,
        force: bool = False,
        dedup_key: str | None = None,
        extra_busy_check: Callable[[], bool] | None = None,
        _after_stop_busy_check: Callable[[], bool] | None = None,
    ) -> Any:
        record = self._resolve_v2_record(session_id)
        if record is None:
            if await end_if_idle_in_flight_legacy_session(
                self, session_id, force=force, extra_busy_check=extra_busy_check,
            ):
                return None
            return await self._legacy.end_session_if_idle(
                session_id, force=force, extra_busy_check=extra_busy_check,
            )
        sid = record.session_id
        if force:
            return await self.end_session(sid, force=True, dedup_key=dedup_key)

        def check_idle() -> None:
            self._require_end_not_busy(sid, check_persisted=True, extra_busy_check=extra_busy_check)

        def check_retirement() -> None:
            mutable_check = extra_busy_check if _after_stop_busy_check is None else _after_stop_busy_check
            self._require_end_not_busy(sid, check_persisted=True, extra_busy_check=mutable_check)

        with self._exact_end_fence_scope(sid):
            async with self._turn_lock_for(sid):
                internal = dedup_key is None
                key = await self._internal_end_key(sid) if dedup_key is None else dedup_key
                replay = await self._require_current_end_replay(
                    sid, key, internal=internal,
                )
                await self._retry_owned_unsent_end(sid, key, internal=internal)
                fresh = self._require_record(sid)
                if extra_busy_check is not None and extra_busy_check():
                    from agent_bridge.session_manager import SessionBusyError
                    raise SessionBusyError(sid, [])
                if replay is not None:
                    return await self._retire_ended_session(sid, replay, check_busy=check_retirement)
                actor = await self._ensure_actor_for_record(fresh)
                recovering_end = await self._has_end_stop_witness(sid, key, internal=internal)
                absence_only = actor.driver is None
                if not recovering_end and absence_only and (
                    fresh.state is not SessionState.STOPPED or fresh.background_recovery_enabled
                ):
                    await self._discover_idle_end(sid, actor)
                if not recovering_end and (sid in self._reattach_pending or await self._is_adopted_turn_live(sid, actor)):
                    from agent_bridge.session_manager import SessionBusyError
                    raise SessionBusyError(sid, [])
                discovered = actor.snapshot()
                if (
                    dedup_key is not None and not recovering_end
                    and discovered.launch_id is not None and discovered.launch_id != fresh.launch_id
                ):
                    self._sync_record(discovered, preserve_ownership=True)
                if replay := await self._require_current_end_replay(sid, key, require_known_target=True, internal=internal):
                    return await self._retire_ended_session(sid, replay, check_busy=check_retirement)
                with self._stopping_scope(sid, dedup_key=key):
                    snap = await self._stop_exact_end(
                        sid, actor, key, force=False, check_idle=check_idle,
                        absence_only=absence_only, internal=internal,
                    )
                    self._require_stopped_end_snapshot(snap, actor)
                    self._sync_record(snap, background_recovery_enabled=False, preserve_ownership=True)
                    return await self._retire_ended_session(sid, snap, check_busy=check_retirement)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._legacy, name)


from .wiring import create_core_v2_facade as create_core_v2_facade  # noqa: E402
