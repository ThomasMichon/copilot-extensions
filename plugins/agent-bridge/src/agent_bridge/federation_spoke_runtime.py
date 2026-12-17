"""Spoke federation runtime: snapshot/delta sync, event pump, and in-process ASGI RPC."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import posixpath
import socket
import time
import uuid
from typing import TYPE_CHECKING, Any

import httpx

from .federation_config import FederationSpokeConfig, build_federation_auth_headers
from .federation_spoke_client import FederationSpokeClient
from .federation_wire import (
    HelloAckFrame,
    LiveSessionEventFrame,
    RpcRequestFrame,
    RpcResponseFrame,
    SessionEventFrame,
    SnapshotFrame,
    StateDeltaFrame,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

log = logging.getLogger("agent-bridge.federation.runtime")

_SYNC_POLL_INTERVAL_S = 1.0
_EVENT_POLL_INTERVAL_S = 0.2
_READONLY_PERMISSION_DETAIL = {
    "reason": "represented_permission_readonly",
    "message": (
        "Permissions on represented live sessions are read-only and must be "
        "answered in the terminal."
    ),
}


def _resolve_spoke_id(config: FederationSpokeConfig) -> str:
    if config.spoke_id and config.spoke_id.strip():
        return config.spoke_id.strip()
    if config.machine and config.machine.strip():
        env = (config.environment or "").strip()
        return f"{config.machine.strip()}-{env}" if env else config.machine.strip()
    return socket.gethostname() or "spoke-local"


def _normalize_rpc_path(raw_path: str) -> str | None:
    if not isinstance(raw_path, str) or not raw_path.startswith("/"):
        return None
    if "?" in raw_path or "#" in raw_path or "\\" in raw_path:
        return None
    normalized = posixpath.normpath(raw_path)
    if not normalized.startswith("/api/v1/"):
        return None
    return normalized


def _permission_target_session(path: str) -> tuple[bool, str | None]:
    """Return (is_live_path, session_id) when *path* targets a permission endpoint."""
    stripped = path.rstrip("/")
    parts = stripped.split("/")
    if (
        len(parts) == 6
        and parts[1:3] == ["api", "v1"]
        and parts[5] in {"permission", "permissions"}
    ):
        if parts[3] == "live-sessions":
            return True, parts[4]
        if parts[3] == "sessions":
            return False, parts[4]
    return False, None


def _item_key(row: dict[str, Any], candidates: tuple[str, ...]) -> str | None:
    for field in candidates:
        val = row.get(field)
        if isinstance(val, str) and val:
            return val
    return None


def _index_rows(
    rows: list[dict[str, Any]], candidates: tuple[str, ...]
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        key = _item_key(row, candidates)
        if key is not None:
            out[key] = row
    return out


class FederationSpokeRuntime:
    """Bridge between a local ``agent-bridge`` FastAPI app and its ``FederationSpokeClient``."""

    def __init__(
        self,
        app: FastAPI,
        config: FederationSpokeConfig,
        *,
        local_auth_token: str | None = None,
        epoch: str | None = None,
        ws_connector: Any = None,
        http_client_factory: Any = None,
        sync_poll_interval_s: float = _SYNC_POLL_INTERVAL_S,
        event_poll_interval_s: float = _EVENT_POLL_INTERVAL_S,
    ) -> None:
        self._app = app
        self.config = config
        self.spoke_id = _resolve_spoke_id(config)
        self.epoch = epoch or f"ep-{uuid.uuid4().hex[:12]}"
        self._local_token = (
            local_auth_token
            if local_auth_token is not None
            else str(getattr(app.state, "auth_token", "") or "")
        )
        self._sync_poll_interval_s = max(0.05, sync_poll_interval_s)
        self._event_poll_interval_s = max(0.05, event_poll_interval_s)

        self._asgi_client: httpx.AsyncClient | None = None
        self._stop_event = asyncio.Event()
        self._sync_wake = asyncio.Event()
        self._sync_task: asyncio.Task[None] | None = None
        self._event_task: asyncio.Task[None] | None = None

        self._last_snapshot_at: float = 0.0
        self._prev_agents: dict[str, dict[str, Any]] = {}
        self._prev_worktrees: dict[str, dict[str, Any]] = {}
        self._prev_sessions: dict[str, dict[str, Any]] = {}
        self._prev_live_sessions: dict[str, dict[str, Any]] = {}
        self._session_cursors: dict[str, int] = {}
        self._live_cursors: dict[str, int] = {}
        self._session_continuities: dict[str, str | None] = {}
        self._live_continuities: dict[str, str | None] = {}

        self.client = FederationSpokeClient(
            config,
            spoke_id=self.spoke_id,
            epoch=self.epoch,
            rpc_handler=self.execute_rpc,
            on_connected=self._handle_connected,
            ws_connector=ws_connector,
            http_client_factory=http_client_factory,
        )

    def _get_asgi_client(self) -> httpx.AsyncClient:
        if self._asgi_client is None:
            self._asgi_client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self._app),
                base_url="http://spoke.local",
                headers=build_federation_auth_headers(self._local_token),
                timeout=self.config.rpc_timeout_s,
            )
        return self._asgi_client

    def start(self) -> None:
        self._stop_event.clear()
        self.client.start()
        if self._sync_task is None or self._sync_task.done():
            self._sync_task = asyncio.create_task(
                self._sync_loop(), name=f"federation-sync-{self.spoke_id}"
            )
        if self._event_task is None or self._event_task.done():
            self._event_task = asyncio.create_task(
                self._event_pump_loop(), name=f"federation-events-{self.spoke_id}"
            )

    async def stop(self) -> None:
        self._stop_event.set()
        self._sync_wake.set()
        for attr in ("_sync_task", "_event_task"):
            task = getattr(self, attr)
            setattr(self, attr, None)
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self.client.stop()
        if self._asgi_client is not None:
            await self._asgi_client.aclose()
            self._asgi_client = None

    def trigger_sync(self) -> None:
        """Wake the delta sync loop immediately after a local state change."""
        self._sync_wake.set()

    def notify_live_session_ended(
        self,
        session_id: str,
        *,
        worktree_id: str | None = None,
        reason: str = "cli_exit",
        exit_code: int | None = None,
        source: str = "live_sessions",
        seq: int | None = None,
    ) -> None:
        """Immediately push terminal ``session_ended`` event + live_session removal delta."""
        if not self.client.connected:
            return
        next_seq = (
            seq
            if isinstance(seq, int) and seq > 0
            else self._live_cursors.get(session_id, 0) + 1
        )
        self._live_cursors[session_id] = max(self._live_cursors.get(session_id, 0), next_seq)
        payload: dict[str, Any] = {"reason": reason, "source": source}
        if exit_code is not None:
            payload["exit_code"] = exit_code
        if worktree_id:
            payload["worktree_id"] = worktree_id
        self.client.enqueue_frame(
            LiveSessionEventFrame(
                spoke_id=self.spoke_id,
                epoch=self.epoch,
                session_id=session_id,
                worktree_id=worktree_id,
                seq=next_seq,
                event="session_ended",
                data=payload,
            )
        )
        self._prev_live_sessions.pop(session_id, None)
        self.client.enqueue_frame(
            StateDeltaFrame(
                spoke_id=self.spoke_id,
                epoch=self.epoch,
                kind="live_session",
                action="remove",
                key=session_id,
            )
        )
        self._sync_wake.set()

    def status_summary(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "spoke_id": self.spoke_id,
            "epoch": self.epoch,
            "endpoint": self.config.endpoint,
            "connected": self.client.connected,
            "transport": self.client.transport_mode,
            "hub_id": self.client.hub_id,
            "hub_epoch": self.client.hub_epoch,
            "last_error": self.client.last_error,
        }

    async def execute_rpc(self, frame: RpcRequestFrame) -> RpcResponseFrame:
        """Execute one inbound hub RPC against this daemon's local ASGI app."""
        normalized = _normalize_rpc_path(frame.path)
        if normalized is None:
            return RpcResponseFrame(
                rpc_id=frame.rpc_id,
                status_code=400,
                error="Invalid RPC path; must target /api/v1/*",
            )
        # Defense-in-depth two-writer safety: never answer represented permissions.
        is_live_perm, perm_sid = _permission_target_session(normalized)
        if perm_sid is not None:
            is_represented = is_live_perm or (
                perm_sid in self._prev_live_sessions
                or (
                    getattr(self._app.state, "live_event_store", None) is not None
                    and self._app.state.live_event_store.get(perm_sid) is not None
                )
            )
            if frame.method != "POST":
                return RpcResponseFrame(
                    rpc_id=frame.rpc_id,
                    status_code=405,
                    body={"detail": "Permission answers require POST"},
                )
            if is_represented:
                return RpcResponseFrame(
                    rpc_id=frame.rpc_id,
                    status_code=409,
                    body={"detail": _READONLY_PERMISSION_DETAIL},
                )
        client = self._get_asgi_client()
        timeout = min(frame.timeout_s, self.config.rpc_timeout_s)
        kwargs: dict[str, Any] = {"params": frame.query or None, "timeout": timeout}
        if frame.body is not None and frame.method in {"POST", "PUT", "PATCH"}:
            kwargs["json"] = frame.body
        try:
            resp = await client.request(frame.method, normalized, **kwargs)
        except httpx.TimeoutException:
            return RpcResponseFrame(
                rpc_id=frame.rpc_id,
                status_code=504,
                error=f"Local ASGI RPC timed out after {timeout:.1f}s",
            )
        headers: dict[str, str] = {}
        ct = resp.headers.get("content-type")
        if ct:
            headers["content-type"] = ct
        body: Any
        if not resp.content:
            body = None
        elif ct and "application/json" in ct.lower():
            try:
                body = resp.json()
            except ValueError:
                body = resp.text
        else:
            body = resp.text
        return RpcResponseFrame(
            rpc_id=frame.rpc_id,
            status_code=resp.status_code,
            headers=headers,
            body=body,
        )

    async def _local_get_json(self, path: str, params: dict[str, Any] | None = None) -> Any:
        client = self._get_asgi_client()
        try:
            resp = await client.get(path, params=params, timeout=10.0)
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            log.debug("Federation local snapshot fetch failed for %s", path, exc_info=True)
        return None

    async def collect_snapshot(self) -> SnapshotFrame:
        """Capture an authoritative point-in-time snapshot of this spoke's local state."""
        agents_raw = await self._local_get_json("/api/v1/agents")
        worktrees_raw = await self._local_get_json("/api/v1/worktrees")
        sessions_raw = await self._local_get_json("/api/v1/sessions")
        live_raw = await self._local_get_json("/api/v1/live-sessions")

        agents = (
            list(agents_raw.get("agents", []))
            if isinstance(agents_raw, dict) and isinstance(agents_raw.get("agents"), list)
            else []
        )

        worktrees: list[dict[str, Any]] = []
        if isinstance(worktrees_raw, dict):
            groups = worktrees_raw.get("groups")
            if isinstance(groups, dict):
                for agent_name, items in groups.items():
                    if not isinstance(items, list):
                        continue
                    for entry in items:
                        if isinstance(entry, dict):
                            enriched = dict(entry)
                            enriched.setdefault("agent", agent_name)
                            worktrees.append(enriched)
            elif isinstance(worktrees_raw.get("worktrees"), list):
                worktrees = [dict(w) for w in worktrees_raw["worktrees"] if isinstance(w, dict)]

        mgr = getattr(self._app.state, "session_manager", None)
        sessions: list[dict[str, Any]] = []
        if isinstance(sessions_raw, dict) and isinstance(sessions_raw.get("sessions"), list):
            for s in sessions_raw["sessions"]:
                if not isinstance(s, dict):
                    continue
                row = dict(s)
                sid = row.get("session_id") or row.get("id")
                if mgr is not None and isinstance(sid, str):
                    sess_obj = mgr.get_session(sid)
                    if sess_obj is not None and getattr(sess_obj, "event_log", None) is not None:
                        cid = getattr(sess_obj.event_log, "continuity_id", None)
                        if isinstance(cid, str) and cid:
                            row["continuity_id"] = cid
                sessions.append(row)

        live_store = getattr(self._app.state, "live_event_store", None)
        live_sessions: list[dict[str, Any]] = []
        if isinstance(live_raw, dict) and isinstance(live_raw.get("live_sessions"), list):
            for ls in live_raw["live_sessions"]:
                if not isinstance(ls, dict):
                    continue
                row = dict(ls)
                sid = row.get("session_id") or row.get("id")
                if live_store is not None and isinstance(sid, str):
                    ev_log = live_store.get(sid)
                    if ev_log is not None:
                        cid = getattr(ev_log, "continuity_id", None)
                        if isinstance(cid, str) and cid:
                            row["continuity_id"] = cid
                live_sessions.append(row)

        return SnapshotFrame(
            spoke_id=self.spoke_id,
            epoch=self.epoch,
            agents=agents,
            worktrees=worktrees,
            sessions=sessions,
            live_sessions=live_sessions,
            cursors=dict(self._session_cursors),
            live_cursors=dict(self._live_cursors),
        )

    async def _handle_connected(self, ack: HelloAckFrame) -> None:
        # Align sent watermarks with the hub's known cursors for this epoch so
        # any events appended during a transient disconnect catch up cleanly.
        self._session_cursors = {
            sid: int(seq) for sid, seq in ack.known_cursors.items() if isinstance(seq, int)
        }
        self._live_cursors = {
            sid: int(seq) for sid, seq in ack.live_cursors.items() if isinstance(seq, int)
        }
        await self._push_full_snapshot()
        await self._pump_events_once()

    async def _push_full_snapshot(self) -> None:
        snap = await self.collect_snapshot()
        self._prev_agents = _index_rows(snap.agents, ("name",))
        self._prev_worktrees = _index_rows(snap.worktrees, ("id", "worktree_id"))
        self._prev_sessions = _index_rows(snap.sessions, ("session_id", "id"))
        self._prev_live_sessions = _index_rows(snap.live_sessions, ("session_id", "id"))
        self._last_snapshot_at = time.monotonic()
        self.client.enqueue_frame(snap)

    def _emit_collection_deltas(
        self,
        kind: Any,
        previous: dict[str, dict[str, Any]],
        current: dict[str, dict[str, Any]],
    ) -> None:
        for key, item in current.items():
            if previous.get(key) != item:
                self.client.enqueue_frame(
                    StateDeltaFrame(
                        spoke_id=self.spoke_id,
                        epoch=self.epoch,
                        kind=kind,
                        action="upsert",
                        key=key,
                        item=item,
                    )
                )
        for key in list(previous):
            if key not in current:
                self.client.enqueue_frame(
                    StateDeltaFrame(
                        spoke_id=self.spoke_id,
                        epoch=self.epoch,
                        kind=kind,
                        action="remove",
                        key=key,
                    )
                )

    async def _sync_once(self) -> None:
        if not self.client.connected:
            return
        now = time.monotonic()
        periodic_due = (
            self.config.snapshot_interval_s > 0
            and now - self._last_snapshot_at >= self.config.snapshot_interval_s
        )
        if periodic_due or self.client.consume_overflow_flag():
            await self._push_full_snapshot()
            return
        snap = await self.collect_snapshot()
        cur_agents = _index_rows(snap.agents, ("name",))
        cur_worktrees = _index_rows(snap.worktrees, ("id", "worktree_id"))
        cur_sessions = _index_rows(snap.sessions, ("session_id", "id"))
        cur_live = _index_rows(snap.live_sessions, ("session_id", "id"))
        self._emit_collection_deltas("agent", self._prev_agents, cur_agents)
        self._emit_collection_deltas("worktree", self._prev_worktrees, cur_worktrees)
        self._emit_collection_deltas("session", self._prev_sessions, cur_sessions)
        self._emit_collection_deltas("live_session", self._prev_live_sessions, cur_live)
        self._prev_agents = cur_agents
        self._prev_worktrees = cur_worktrees
        self._prev_sessions = cur_sessions
        self._prev_live_sessions = cur_live

    async def _sync_loop(self) -> None:
        while not self._stop_event.is_set():
            self._sync_wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    self._sync_wake.wait(), timeout=self._sync_poll_interval_s
                )
            if self._stop_event.is_set():
                return
            try:
                await self._sync_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("Federation spoke sync pass failed", exc_info=True)

    async def _pump_events_once(self) -> None:
        if not self.client.connected:
            return
        mgr = getattr(self._app.state, "session_manager", None)
        if mgr is not None:
            for session in mgr.list_sessions():
                ev_log = getattr(session, "event_log", None)
                if ev_log is None:
                    continue
                sid = session.session_id
                cid = getattr(ev_log, "continuity_id", None)
                if sid in self._session_continuities and self._session_continuities[sid] != cid:
                    self._session_cursors[sid] = 0
                    self._sync_wake.set()
                self._session_continuities[sid] = cid
                after = self._session_cursors.get(sid, 0)
                new_events = ev_log.get_events(after=after)
                for evt in new_events:
                    self.client.enqueue_frame(
                        SessionEventFrame(
                            spoke_id=self.spoke_id,
                            epoch=self.epoch,
                            session_id=sid,
                            seq=evt.id,
                            event=evt.event,
                            data=dict(evt.data),
                            timestamp=evt.timestamp,
                        )
                    )
                    self._session_cursors[sid] = evt.id

        live_store = getattr(self._app.state, "live_event_store", None)
        if live_store is not None:
            for sid, row in list(self._prev_live_sessions.items()):
                ev_log = live_store.get(sid)
                if ev_log is None:
                    continue
                cid = getattr(ev_log, "continuity_id", None)
                if sid in self._live_continuities and self._live_continuities[sid] != cid:
                    self._live_cursors[sid] = 0
                    self._sync_wake.set()
                self._live_continuities[sid] = cid
                after = self._live_cursors.get(sid, 0)
                new_events = ev_log.get_events(after=after)
                wt_id = row.get("worktree_id") if isinstance(row, dict) else None
                for evt in new_events:
                    self.client.enqueue_frame(
                        LiveSessionEventFrame(
                            spoke_id=self.spoke_id,
                            epoch=self.epoch,
                            session_id=sid,
                            worktree_id=wt_id if isinstance(wt_id, str) else None,
                            seq=evt.id,
                            event=evt.event,
                            data=dict(evt.data),
                            timestamp=evt.timestamp,
                        )
                    )
                    self._live_cursors[sid] = evt.id

    async def _event_pump_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=self._event_poll_interval_s
                )
                return
            except asyncio.TimeoutError:
                pass
            try:
                await self._pump_events_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("Federation spoke event pump tick failed", exc_info=True)


def start_spoke_federation(app: FastAPI) -> FederationSpokeRuntime | None:
    """Start the opt-in spoke federation runtime when configured; no-op when unset."""
    existing = getattr(app.state, "federation_spoke", None)
    if existing is not None:
        return existing
    cfg = getattr(app.state, "config", None)
    fed_cfg = getattr(cfg, "federation", None)
    if fed_cfg is None or not fed_cfg.is_active:
        return None
    if getattr(app.state, "passive", False):
        # Passive ZDD cutover instances must not connect under the same spoke_id
        # until promoted; standalone/active daemons connect immediately.
        return None
    runtime = FederationSpokeRuntime(app, fed_cfg)
    app.state.federation_spoke = runtime
    runtime.start()
    log.info(
        "Started federation spoke runtime (spoke_id=%s endpoint=%s)",
        runtime.spoke_id,
        fed_cfg.endpoint,
    )
    return runtime


async def stop_spoke_federation(app: FastAPI) -> None:
    """Stop the spoke federation runtime cleanly during daemon shutdown."""
    runtime = getattr(app.state, "federation_spoke", None)
    if runtime is None:
        return
    app.state.federation_spoke = None
    with contextlib.suppress(Exception):
        await runtime.stop()
