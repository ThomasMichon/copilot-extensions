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
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_bridge.session_host import far_side_v2
from agent_bridge.session_status import SessionStatus

from .actor import SessionActor, SessionEngine, SessionSnapshot, SessionState
from .transports import VenueTransport

CORE_V2_ENV = "AGENT_BRIDGE_CORE_V2"
_TRUTHY = frozenset({"1", "true", "yes", "on"})

TransportFactory = Callable[[str, Mapping[str, Any]], VenueTransport]


def core_v2_enabled_from_env(environ: Mapping[str, str] | None = None) -> bool:
    """Return whether ``AGENT_BRIDGE_CORE_V2`` opts into ``core_v2`` for new launches."""
    env = os.environ if environ is None else environ
    raw = env.get(CORE_V2_ENV, "")
    return isinstance(raw, str) and raw.strip().lower() in _TRUTHY


_STATE_TO_STATUS: dict[SessionState, SessionStatus] = {
    SessionState.IDLE: SessionStatus.IDLE,
    SessionState.RUNNING: SessionStatus.RUNNING,
    SessionState.DISCONNECTED: SessionStatus.IDLE,
    SessionState.STOPPED: SessionStatus.STOPPED,
}


@dataclass(frozen=True)
class CoreV2SessionRecord:
    """Durable metadata row for one ``core_v2``-owned session."""

    session_id: str
    venue_id: str
    launch_id: str | None
    secret_hex: str = field(repr=False)
    acp_session_id: str | None
    cwd: str
    last_acked: int
    state: SessionState
    metadata: dict[str, Any]
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class CoreV2SessionView:
    """Read-only view of a ``core_v2`` session compatible with ``SessionManager`` callers."""

    session_id: str
    status: SessionStatus
    state: SessionState
    venue_id: str
    launch_id: str | None
    acp_session_id: str | None
    cwd: str
    last_acked: int
    queued_prompts: int
    last_error: str | None
    engine_kind: str = "core_v2"

    def liveness_state(self) -> str | None:
        if self.state is SessionState.DISCONNECTED:
            return "disconnected"
        return None


class SessionRegistryStore:
    """Thread-safe SQLite table recording ``core_v2``-owned sessions across restarts."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        if sys.platform != "win32" and not self._db_path.exists():
            fd = os.open(self._db_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.close(fd)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self._db_path),
            isolation_level=None,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS v2_sessions (
                session_id TEXT PRIMARY KEY,
                venue_id TEXT NOT NULL,
                launch_id TEXT,
                secret_hex TEXT NOT NULL,
                acp_session_id TEXT,
                cwd TEXT NOT NULL,
                last_acked INTEGER NOT NULL DEFAULT 0,
                state TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        if sys.platform != "win32" and self._db_path.exists():
            os.chmod(self._db_path, 0o600)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _row_to_record(self, row: sqlite3.Row) -> CoreV2SessionRecord:
        try:
            raw_meta = json.loads(str(row["metadata_json"] or "{}"))
            meta = raw_meta if isinstance(raw_meta, dict) else {}
        except ValueError:
            meta = {}
        try:
            state = SessionState(str(row["state"]))
        except ValueError:
            state = SessionState.DISCONNECTED
        return CoreV2SessionRecord(
            session_id=str(row["session_id"]),
            venue_id=str(row["venue_id"]),
            launch_id=str(row["launch_id"]) if row["launch_id"] is not None else None,
            secret_hex=str(row["secret_hex"]),
            acp_session_id=(
                str(row["acp_session_id"]) if row["acp_session_id"] is not None else None
            ),
            cwd=str(row["cwd"]),
            last_acked=int(row["last_acked"] or 0),
            state=state,
            metadata=meta,
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
        )

    def upsert(
        self,
        *,
        session_id: str,
        venue_id: str,
        secret_hex: str,
        cwd: str,
        state: SessionState = SessionState.DISCONNECTED,
        launch_id: str | None = None,
        acp_session_id: str | None = None,
        last_acked: int = 0,
        metadata: Mapping[str, Any] | None = None,
    ) -> CoreV2SessionRecord:
        now = time.time()
        meta_json = json.dumps(dict(metadata or {}), sort_keys=True, separators=(",", ":"))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO v2_sessions (
                    session_id, venue_id, launch_id, secret_hex, acp_session_id,
                    cwd, last_acked, state, metadata_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    venue_id=excluded.venue_id,
                    launch_id=COALESCE(excluded.launch_id, v2_sessions.launch_id),
                    acp_session_id=COALESCE(excluded.acp_session_id, v2_sessions.acp_session_id),
                    cwd=excluded.cwd,
                    last_acked=MAX(v2_sessions.last_acked, excluded.last_acked),
                    state=excluded.state,
                    metadata_json=excluded.metadata_json,
                    updated_at=excluded.updated_at
                """,
                (
                    session_id,
                    venue_id,
                    launch_id,
                    secret_hex,
                    acp_session_id,
                    cwd,
                    int(last_acked),
                    state.value,
                    meta_json,
                    now,
                    now,
                ),
            )
            row = self._conn.execute(
                "SELECT * FROM v2_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if row is None:
                raise RuntimeError(f"v2_sessions upsert failed for {session_id!r}")
            return self._row_to_record(row)

    def update_runtime(
        self,
        session_id: str,
        *,
        state: SessionState,
        launch_id: str | None,
        last_acked: int,
        acp_session_id: str | None = None,
    ) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                UPDATE v2_sessions
                SET state = ?,
                    launch_id = ?,
                    last_acked = ?,
                    acp_session_id = COALESCE(?, acp_session_id),
                    updated_at = ?
                WHERE session_id = ?
                """,
                (state.value, launch_id, int(last_acked), acp_session_id, now, session_id),
            )

    def get(self, session_id: str) -> CoreV2SessionRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM v2_sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return self._row_to_record(row) if row is not None else None

    def list_all(self) -> list[CoreV2SessionRecord]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM v2_sessions ORDER BY created_at DESC"
            ).fetchall()
            return [self._row_to_record(row) for row in rows]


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
        self._register_lock = asyncio.Lock()

    @property
    def core_v2_enabled(self) -> bool:
        return self._enabled

    @property
    def engine(self) -> SessionEngine:
        return self._engine

    @property
    def legacy_manager(self) -> Any:
        return self._legacy

    def _is_core_v2_session(self, session_id: str) -> bool:
        if self._engine.get_actor(session_id) is not None:
            return True
        return self._registry.get(session_id) is not None

    def _view_from_snapshot(
        self,
        snap: SessionSnapshot,
        record: CoreV2SessionRecord | None,
    ) -> CoreV2SessionView:
        return CoreV2SessionView(
            session_id=snap.session_id,
            status=_STATE_TO_STATUS[snap.state],
            state=snap.state,
            venue_id=snap.venue_id,
            launch_id=snap.launch_id,
            acp_session_id=record.acp_session_id if record is not None else None,
            cwd=record.cwd if record is not None else "",
            last_acked=snap.last_acked,
            queued_prompts=snap.queued_prompts,
            last_error=snap.last_error,
        )

    def _view_from_record(self, record: CoreV2SessionRecord) -> CoreV2SessionView:
        actor = self._engine.get_actor(record.session_id)
        if actor is not None:
            return self._view_from_snapshot(actor.snapshot(), record)
        return CoreV2SessionView(
            session_id=record.session_id,
            status=_STATE_TO_STATUS[record.state],
            state=record.state,
            venue_id=record.venue_id,
            launch_id=record.launch_id,
            acp_session_id=record.acp_session_id,
            cwd=record.cwd,
            last_acked=record.last_acked,
            queued_prompts=0,
            last_error=None,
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
            return self._engine.register_session(
                session_id=record.session_id,
                transport=transport,
                secret_hex=record.secret_hex,
                launch_id=record.launch_id,
                last_acked=record.last_acked,
            )

    def _sync_record(
        self,
        snap: SessionSnapshot,
        *,
        acp_session_id: str | None = None,
    ) -> None:
        self._registry.update_runtime(
            snap.session_id,
            state=snap.state,
            launch_id=snap.launch_id,
            last_acked=snap.last_acked,
            acp_session_id=acp_session_id,
        )

    async def start_session(
        self,
        *args: Any,
        session_id: str | None = None,
        cwd: str | None = None,
        dedup_key: str | None = None,
        use_core_v2: bool | None = None,
        metadata: Mapping[str, Any] | None = None,
        **kwargs: Any,
    ) -> Any:
        """Start a new session via ``core_v2`` when enabled, or delegate to legacy."""
        route_v2 = self._enabled if use_core_v2 is None else bool(use_core_v2)
        if not route_v2:
            if session_id is not None:
                kwargs["session_id"] = session_id
            if cwd is not None:
                kwargs["cwd"] = cwd
            return await self._legacy.start_session(*args, **kwargs)

        sid = session_id or f"v2-{uuid.uuid4().hex[:12]}"
        effective_cwd = cwd or os.getcwd()
        meta: dict[str, Any] = dict(metadata or {})
        meta.setdefault("cwd", effective_cwd)
        for key, value in kwargs.items():
            if isinstance(value, (str, int, float, bool)) or value is None:
                meta.setdefault(key, value)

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
            )

        actor = await self._ensure_actor_for_record(record)
        snap = await actor.ensure(dedup_key=dedup_key)
        self._sync_record(snap)
        return self._view_from_snapshot(snap, self._registry.get(sid))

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

    async def submit_prompt(
        self,
        session_id: str,
        prompt: str,
        *,
        dedup_key: str | None = None,
        **kwargs: Any,
    ) -> Any:
        record = self._registry.get(session_id)
        if record is None:
            return await self._legacy.submit_prompt(session_id, prompt, **kwargs)
        actor = await self._ensure_actor_for_record(record)
        result = await actor.submit(prompt, dedup_key=dedup_key)
        acp_sid = result.get("acp_session_id") if isinstance(result, dict) else None
        self._sync_record(
            actor.snapshot(),
            acp_session_id=acp_sid if isinstance(acp_sid, str) and acp_sid else None,
        )
        return result

    async def submit_or_queue_prompt(
        self,
        session_id: str,
        prompt: str,
        *,
        dedup_key: str | None = None,
        **kwargs: Any,
    ) -> Any:
        if not self._is_core_v2_session(session_id):
            return await self._legacy.submit_or_queue_prompt(session_id, prompt, **kwargs)
        return await self.submit_prompt(session_id, prompt, dedup_key=dedup_key)

    async def interrupt_turn(self, session_id: str) -> Any:
        record = self._registry.get(session_id)
        if record is None:
            return await self._legacy.interrupt_turn(session_id)
        actor = await self._ensure_actor_for_record(record)
        await actor.interrupt()
        snap = actor.snapshot()
        self._sync_record(snap)
        return self._view_from_snapshot(snap, self._registry.get(session_id))

    async def stop_session(
        self,
        session_id: str,
        *,
        force: bool = False,
        reap_host: bool = True,
        dedup_key: str | None = None,
    ) -> Any:
        record = self._registry.get(session_id)
        if record is None:
            return await self._legacy.stop_session(
                session_id,
                force=force,
                reap_host=reap_host,
            )
        actor = await self._ensure_actor_for_record(record)
        if not reap_host:
            await actor.shutdown()
            snap = actor.snapshot()
            self._sync_record(snap)
            return self._view_from_snapshot(snap, self._registry.get(session_id))
        snap = await actor.stop(dedup_key=dedup_key)
        self._sync_record(snap)
        return self._view_from_snapshot(snap, self._registry.get(session_id))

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
        actor = await self._ensure_actor_for_record(record)
        snap = actor.snapshot()
        if not force and snap.state is SessionState.RUNNING:
            from agent_bridge.session_manager import SessionBusyError

            raise SessionBusyError(session_id, [])
        return await self.stop_session(
            session_id,
            force=force,
            reap_host=True,
            dedup_key=dedup_key,
        )

    async def reattach_session_hosts(self) -> int:
        """Passively rediscover/reattach persisted ``core_v2`` sessions plus legacy hosts."""
        reattached = 0
        for record in self._registry.list_all():
            if record.state is SessionState.STOPPED:
                continue
            actor = await self._ensure_actor_for_record(record)
            snap = await actor.try_reattach(passive=True)
            if snap is not None:
                self._sync_record(snap)
                reattached += 1
        legacy_reattach = getattr(self._legacy, "reattach_session_hosts", None)
        if callable(legacy_reattach):
            reattached += int(await legacy_reattach())
        return reattached

    async def drain(self, *args: Any, **kwargs: Any) -> Any:
        """Non-destructively shut down ``core_v2`` (preserving remote Hosts) and drain legacy."""
        first_error: BaseException | None = None
        try:
            await self._engine.shutdown()
        except Exception as exc:
            first_error = exc
        finally:
            try:
                for transport in list(self._transports.values()):
                    aclose = getattr(transport, "aclose", None)
                    if callable(aclose):
                        try:
                            await aclose()
                        except Exception as exc:
                            if first_error is None:
                                first_error = exc
            finally:
                self._registry.close()
        if first_error is not None:
            raise first_error
        legacy_drain = getattr(self._legacy, "drain", None)
        if callable(legacy_drain):
            return await legacy_drain(*args, **kwargs)
        return {"drained": True}

    def __getattr__(self, name: str) -> Any:
        return getattr(self._legacy, name)
