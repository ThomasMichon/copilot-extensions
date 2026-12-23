"""Spoke federation runtime: snapshot/delta sync, bounded event pump, and ASGI RPC."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import posixpath
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from .federation_config import FederationSpokeConfig, build_federation_auth_headers
from .federation_freshness import supports_freshness
from .federation_freshness_publisher import CoveragePublisher
from .federation_local_snapshot import local_agents, local_owned_worktrees
from .federation_snapshot_replay import (
    LegacySnapshotReplay,
    collection_deltas,
    live_registration_visible,
    supersede_live_endings,
)
from .federation_spoke_client import FederationSpokeClient
from .federation_wire import (
    CollectionStatus,
    DeltaKind,
    HelloAckFrame,
    LiveSessionEventFrame,
    RpcRequestFrame,
    RpcResponseFrame,
    SessionEventFrame,
    SnapshotCompleteness,
    SnapshotFrame,
    StateDeltaFrame,
    supports_collection_snapshots,
)

if TYPE_CHECKING:
    from fastapi import FastAPI

log = logging.getLogger("agent-bridge.federation.runtime")

_SYNC_POLL_INTERVAL_S = 1.0
_EVENT_POLL_INTERVAL_S = 0.2
_EVENT_BATCH_LIMIT = 200
_LOCAL_SNAPSHOT_TIMEOUT_S = 10.0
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
        event_batch_limit: int = _EVENT_BATCH_LIMIT,
        max_queue_size: int = 2048,
        max_concurrent_rpcs: int = 32,
        rpc_admission_cap: int = 64,
        enforce_active_routing: bool = False,
    ) -> None:
        self._app = app
        self.config = config
        self.spoke_id = _resolve_spoke_id(config)
        self.epoch = epoch or f"ep-{uuid.uuid4().hex[:12]}"
        self._enforce_active_routing = enforce_active_routing
        self._observed_active_ownership = False
        self._local_token = (
            local_auth_token
            if local_auth_token is not None
            else str(getattr(app.state, "auth_token", "") or "")
        )
        self._sync_poll_interval_s = max(0.05, sync_poll_interval_s)
        self._event_poll_interval_s = max(0.05, event_poll_interval_s)
        self._event_batch_limit = max(1, event_batch_limit)

        self._asgi_client: httpx.AsyncClient | None = None
        self._stop_event = asyncio.Event()
        self._sync_wake = asyncio.Event()
        self._event_wake = asyncio.Event()
        self._sync_task: asyncio.Task[None] | None = None
        self._event_task: asyncio.Task[None] | None = None

        self._last_snapshot_at: float = 0.0
        self._snapshot_pending = False
        self._collection_snapshots = False
        self._last_completeness: SnapshotCompleteness | None = None
        self._legacy_replay = LegacySnapshotReplay()
        self._connection_generation = 0
        self._prev_agents: dict[str, dict[str, Any]] = {}
        self._prev_worktrees: dict[str, dict[str, Any]] = {}
        self._prev_sessions: dict[str, dict[str, Any]] = {}
        self._prev_live_sessions: dict[str, dict[str, Any]] = {}
        self._session_cursors: dict[str, int] = {}
        self._live_cursors: dict[str, int] = {}
        self._session_continuities: dict[str, str | None] = {}
        self._live_continuities: dict[str, str | None] = {}
        self._ending_live_sessions: dict[str, dict[str, Any]] = {}
        self._retiring_session_logs: dict[str, Any] = {}

        self.client = FederationSpokeClient(
            config,
            spoke_id=self.spoke_id,
            epoch=self.epoch,
            rpc_handler=self.execute_rpc,
            on_connected=self._handle_connected,
            should_reconnect=self._should_reconnect,
            ws_connector=ws_connector,
            http_client_factory=http_client_factory,
            max_queue_size=max_queue_size,
            max_concurrent_rpcs=max_concurrent_rpcs,
            rpc_admission_cap=rpc_admission_cap,
            publish_freshness=True,
        )
        self._freshness = CoveragePublisher(app, self.client)

    async def _should_reconnect(self) -> bool:
        """Yield spoke ownership once this daemon is draining, shutting down, or superseded."""
        state = self._app.state
        if getattr(state, "shutting_down", False) or getattr(state, "draining", False):
            return False
        sr_status = getattr(state, "self_retire_status", None)
        if isinstance(sr_status, dict) and sr_status.get("superseded"):
            return False
        if getattr(state, "source_retire_drain", None):
            return False
        if self._enforce_active_routing:
            try:
                import os as _os

                from zdd import routing
                from zdd.routing import Endpoint

                from .config import config_dir

                my_pid = _os.getpid()
                while not self._stop_event.is_set():
                    if getattr(state, "shutting_down", False) or getattr(state, "draining", False):
                        return False
                    data = await asyncio.to_thread(routing.read_table, config_dir())
                    raw = data.get("active") if isinstance(data, dict) else None
                    ep = Endpoint.from_dict(raw) if isinstance(raw, dict) else None
                    if ep is None or ep.pid is None:
                        return True
                    if ep.pid == my_pid:
                        self._observed_active_ownership = True
                        return True
                    if self._observed_active_ownership:
                        # Previously owned the active slot and have now been superseded.
                        return False
                    # Pre-publish startup (e.g. source-build replacement before server.started):
                    # wait for initial route publication rather than exiting permanently.
                    with contextlib.suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self._stop_event.wait(), timeout=0.5)
                return False
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
        return True

    def _get_asgi_client(self) -> httpx.AsyncClient:
        if self._asgi_client is None:
            self._asgi_client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self._app),
                base_url="http://spoke.local",
                headers=build_federation_auth_headers(self._local_token),
                timeout=self.config.rpc_timeout_s,
            )
        return self._asgi_client

    def _on_managed_event_log_retired(self, session_id: str, ev_log: Any) -> None:
        """Retain a retiring managed session's EventLog until final events are delivered and reconciled."""
        if len(self._retiring_session_logs) >= 256 and session_id not in self._retiring_session_logs:
            oldest = next(iter(self._retiring_session_logs))
            self._retiring_session_logs.pop(oldest, None)
        self._retiring_session_logs[session_id] = ev_log
        self._event_wake.set()

    def start(self) -> None:
        self._stop_event.clear()
        mgr = getattr(self._app.state, "session_manager", None)
        add_cb = getattr(mgr, "add_event_log_retired_callback", None)
        if callable(add_cb):
            add_cb(self._on_managed_event_log_retired)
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
        self._event_wake.set()
        mgr = getattr(self._app.state, "session_manager", None)
        rem_cb = getattr(mgr, "remove_event_log_retired_callback", None)
        if callable(rem_cb):
            rem_cb(self._on_managed_event_log_retired)
        for attr in ("_sync_task", "_event_task"):
            task = getattr(self, attr)
            setattr(self, attr, None)
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await self.client.stop()
        await self._freshness.stop()
        if self._asgi_client is not None:
            await self._asgi_client.aclose()
            self._asgi_client = None

    def trigger_sync(self) -> None:
        """Wake the delta sync loop immediately after a local state change."""
        self._sync_wake.set()

    def _drain_ending_live_session(self, session_id: str, pending: dict[str, Any]) -> bool:
        """Drain remaining EventLog output for an ending live session before emitting session_ended.

        Returns True when the ending session is completely drained and finalized, or False
        when disconnected or backpressured so a subsequent tick preserves strict event order.
        """
        if not self.client.connected:
            return False
        ev_log = pending.get("ev_log")
        if ev_log is None:
            live_store = getattr(self._app.state, "live_event_store", None)
            if live_store is not None:
                ev_log = live_store.get(session_id)
                pending["ev_log"] = ev_log
        wt_id = pending.get("worktree_id")
        if not isinstance(wt_id, str):
            row = self._prev_live_sessions.get(session_id)
            row_wt = row.get("worktree_id") if isinstance(row, dict) else None
            wt_id = row_wt if isinstance(row_wt, str) else None
            pending["worktree_id"] = wt_id

        already_ended = bool(pending.get("ended_emitted"))
        log_latest = 0
        if ev_log is not None:
            latest_attr = getattr(ev_log, "latest_id", None)
            if isinstance(latest_attr, int) and latest_attr > 0:
                log_latest = latest_attr
            while True:
                after = self._live_cursors.get(session_id, 0)
                batch = self._read_bounded_events(ev_log, after)
                if not batch:
                    break
                for evt in batch:
                    enqueued = self.client.enqueue_frame(
                        LiveSessionEventFrame(
                            spoke_id=self.spoke_id,
                            epoch=self.epoch,
                            session_id=session_id,
                            worktree_id=wt_id,
                            seq=evt.id,
                            event=evt.event,
                            data=dict(evt.data),
                            timestamp=evt.timestamp,
                        )
                    )
                    if not enqueued:
                        return False
                    self._live_cursors[session_id] = evt.id
                    if evt.event == "session_ended":
                        already_ended = True
                        pending["ended_emitted"] = True
                        pending["terminal_seq"] = evt.id

        if not already_ended:
            cur_watermark = max(self._live_cursors.get(session_id, 0), log_latest)
            req_seq = pending.get("terminal_seq") or pending.get("seq")
            terminal_seq = (
                req_seq
                if isinstance(req_seq, int) and req_seq > cur_watermark
                else cur_watermark + 1
            )
            payload: dict[str, Any] = {
                "reason": pending["reason"],
                "source": pending["source"],
            }
            if pending.get("exit_code") is not None:
                payload["exit_code"] = pending["exit_code"]
            if wt_id:
                payload["worktree_id"] = wt_id
            enqueued = self.client.enqueue_frame(
                LiveSessionEventFrame(
                    spoke_id=self.spoke_id,
                    epoch=self.epoch,
                    session_id=session_id,
                    worktree_id=wt_id,
                    seq=terminal_seq,
                    event="session_ended",
                    data=payload,
                )
            )
            if not enqueued:
                return False
            self._live_cursors[session_id] = terminal_seq
            pending["ended_emitted"] = True
            pending["terminal_seq"] = terminal_seq

        delta_ok = self.client.enqueue_frame(
            StateDeltaFrame(
                spoke_id=self.spoke_id,
                epoch=self.epoch,
                kind="live_session",
                action="remove",
                key=session_id,
            )
        )
        if not delta_ok:
            return False
        if not self._collection_snapshots:
            self._legacy_replay.remember("live_session", {session_id: None}, {})
        self._prev_live_sessions.pop(session_id, None)
        # Retain ending session metadata/log until delivery is confirmed via reconnect
        # cursor reconciliation (or bounded eviction) so a drop after enqueue still replays.
        pending["enqueued_all"] = True
        return True

    def notify_live_session_ended(
        self,
        session_id: str,
        *,
        worktree_id: str | None = None,
        reason: str = "cli_exit",
        exit_code: int | None = None,
        source: str = "live_sessions",
        seq: int | None = None,
        registered_at: float | None = None,
    ) -> None:
        """Retain ending log across outages, drain pending output, then push session_ended."""
        live_store = getattr(self._app.state, "live_event_store", None)
        ev_log = live_store.get(session_id) if live_store is not None else None
        existing = self._ending_live_sessions.get(session_id)
        if ev_log is None and isinstance(existing, dict):
            ev_log = existing.get("ev_log")
        row = self._prev_live_sessions.get(session_id)
        if worktree_id is None:
            row_wt = row.get("worktree_id") if isinstance(row, dict) else None
            if isinstance(row_wt, str):
                worktree_id = row_wt
        pending: dict[str, Any] = {
            "ev_log": ev_log,
            "worktree_id": worktree_id,
            "reason": reason,
            "exit_code": exit_code,
            "source": source,
            "seq": seq,
            "terminal_seq": None,
            "ended_emitted": False,
            "enqueued_all": False,
            "registered_at": registered_at if registered_at is not None else (row or {}).get(
                "registered_at",
            ),
        }
        if len(self._ending_live_sessions) >= 256 and session_id not in self._ending_live_sessions:
            oldest = next(iter(self._ending_live_sessions))
            self._ending_live_sessions.pop(oldest, None)
        self._ending_live_sessions[session_id] = pending
        self._legacy_replay.invalidate_upsert("live_session", session_id)
        if not self.client.connected:
            return
        finished = self._drain_ending_live_session(session_id, pending)
        if not finished:
            self._event_wake.set()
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
        # httpx.ASGITransport awaits the ASGI app directly without enforcing
        # httpx timeouts, so enforce an explicit asyncio deadline here.
        try:
            resp = await asyncio.wait_for(
                client.request(frame.method, normalized, **kwargs),
                timeout=timeout,
            )
        except (asyncio.TimeoutError, httpx.TimeoutException):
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
            resp = await asyncio.wait_for(
                client.get(path, params=params, timeout=_LOCAL_SNAPSHOT_TIMEOUT_S),
                timeout=_LOCAL_SNAPSHOT_TIMEOUT_S,
            )
        except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
            raise RuntimeError(f"Local snapshot GET {path} timed out") from exc
        if resp.status_code != 200:
            raise RuntimeError(
                f"Local snapshot GET {path} returned HTTP {resp.status_code}"
            )
        try:
            return resp.json()
        except ValueError as exc:
            raise RuntimeError(f"Local snapshot GET {path} returned invalid JSON") from exc

    async def _managed_session_rows(self) -> list[dict[str, Any]]:
        deferred = getattr(self._app.state, "deferred_cold_start", None)
        if deferred is not None and not deferred.loaded:
            raise RuntimeError("local managed session inventory is not loaded")
        sessions_raw = await self._local_get_json("/api/v1/sessions")
        if not isinstance(sessions_raw, dict) or not isinstance(
            sessions_raw.get("sessions"), list
        ):
            raise RuntimeError("Invalid /api/v1/sessions snapshot payload")
        mgr = getattr(self._app.state, "session_manager", None)
        event_log_map: dict[str, Any] | None = None
        if mgr is not None:
            iter_logs = getattr(mgr, "iter_event_logs", None)
            if callable(iter_logs):
                event_log_map = dict(iter_logs())
        sessions: list[dict[str, Any]] = []
        for s in sessions_raw["sessions"]:
            if not isinstance(s, dict):
                raise RuntimeError("Invalid managed session snapshot row")
            row = dict(s)
            sid = row.get("session_id") or row.get("id")
            if isinstance(sid, str):
                ev_log = None
                if event_log_map is not None:
                    ev_log = event_log_map.get(sid)
                elif mgr is not None:
                    sess_obj = mgr.get_session(sid)
                    ev_log = getattr(sess_obj, "event_log", None) if sess_obj is not None else None
                if ev_log is not None:
                    cid = getattr(ev_log, "continuity_id", None)
                    if isinstance(cid, str) and cid:
                        row["continuity_id"] = cid
            sessions.append(row)
        return sessions

    async def _live_session_rows(self) -> list[dict[str, Any]]:
        live_raw = await self._local_get_json("/api/v1/live-sessions")
        if not isinstance(live_raw, dict) or not isinstance(
            live_raw.get("live_sessions"), list
        ):
            raise RuntimeError("Invalid /api/v1/live-sessions snapshot payload")
        live_store = getattr(self._app.state, "live_event_store", None)
        live_sessions: list[dict[str, Any]] = []
        for ls in live_raw["live_sessions"]:
            if not isinstance(ls, dict):
                raise RuntimeError("Invalid live session snapshot row")
            row = dict(ls)
            sid = row.get("session_id") or row.get("id")
            if live_store is not None and isinstance(sid, str):
                ev_log = live_store.get(sid)
                if ev_log is not None:
                    cid = getattr(ev_log, "continuity_id", None)
                    if isinstance(cid, str) and cid:
                        row["continuity_id"] = cid
            live_sessions.append(row)
        return live_sessions

    async def _observe_collection(
        self, name: str, reader: Callable[[], Awaitable[list[dict[str, Any]]]],
        keys: tuple[str, ...],
    ) -> tuple[list[dict[str, Any]], CollectionStatus]:
        try:
            rows = await asyncio.wait_for(reader(), timeout=_LOCAL_SNAPSHOT_TIMEOUT_S)
            if len(_index_rows(rows, keys)) != len(rows):
                raise ValueError("unidentifiable or duplicate snapshot rows")
        except Exception as exc:
            log.debug("Federation collection %s incomplete (%s)", name, type(exc).__name__)
            return [], "incomplete"
        return rows, "complete"

    async def _observe_worktrees(self) -> tuple[list[dict[str, Any]], CollectionStatus]:
        try:
            rows, completeness = await asyncio.wait_for(
                local_owned_worktrees(self._app), timeout=_LOCAL_SNAPSHOT_TIMEOUT_S,
            )
            if len(_index_rows(rows, ("id", "worktree_id"))) != len(rows):
                raise ValueError("unidentifiable or duplicate snapshot rows")
        except Exception as exc:
            log.debug("Federation collection worktrees incomplete (%s)", type(exc).__name__)
            return [], "incomplete"
        return rows, completeness

    async def collect_snapshot(self) -> SnapshotFrame:
        """Observe each local source independently; failure is not absence."""
        (agents, a), (worktrees, w), (sessions, s), (live_sessions, live) = await asyncio.gather(
            self._observe_collection("agents", lambda: local_agents(self._app), ("name",)),
            self._observe_worktrees(),
            self._observe_collection(
                "sessions", self._managed_session_rows, ("session_id", "id"),
            ),
            self._observe_collection(
                "live_sessions", self._live_session_rows, ("session_id", "id"),
            ),
        )
        return SnapshotFrame(
            spoke_id=self.spoke_id,
            epoch=self.epoch,
            agents=agents,
            worktrees=worktrees,
            sessions=sessions,
            live_sessions=[
                row for row in live_sessions
                if live_registration_visible(
                    row,
                    self._ending_live_sessions.get(_item_key(row, ("session_id", "id")) or ""),
                )
            ],
            cursors=dict(self._session_cursors),
            live_cursors=dict(self._live_cursors),
            completeness=SnapshotCompleteness(
                agents=a, worktrees=w, sessions=s, live_sessions=live,
            ),
        )

    async def _handle_connected(self, ack: HelloAckFrame) -> None:
        self._connection_generation += 1
        self._legacy_replay.pending.clear()
        negotiated = supports_freshness(ack.capabilities or {})
        self._collection_snapshots = supports_collection_snapshots(ack.capabilities)
        self._freshness.attach(enabled=negotiated)
        self._snapshot_pending = negotiated
        # Align watermarks before waking the bounded event pump.
        self._session_cursors = {
            sid: int(seq) for sid, seq in ack.known_cursors.items() if isinstance(seq, int)
        }
        self._live_cursors = {
            sid: int(seq) for sid, seq in ack.live_cursors.items() if isinstance(seq, int)
        }
        # Reconcile retained retiring managed session logs against hub known_cursors.
        for sid, ev_log in list(self._retiring_session_logs.items()):
            latest = getattr(ev_log, "latest_id", 0)
            if isinstance(latest, int) and self._session_cursors.get(sid, 0) >= latest:
                self._retiring_session_logs.pop(sid, None)
        # Reconcile retained ending live sessions against the hub's known cursors
        # rather than discarding them so outage/interrupted drains replay cleanly.
        for sid, pending in list(self._ending_live_sessions.items()):
            hub_cursor = self._live_cursors.get(sid, 0)
            recorded_terminal = pending.get("terminal_seq")
            if isinstance(recorded_terminal, int) and hub_cursor >= recorded_terminal:
                self._ending_live_sessions.pop(sid, None)
            else:
                pending["ended_emitted"] = False
                pending["enqueued_all"] = False
        if not negotiated:
            await self._push_full_snapshot()
        else:
            # A broad snapshot failure cannot prevent an independent coverage
            # publication (or its carrier) from reaching the hub.
            self._sync_wake.set()
        self._event_wake.set()

    async def _push_full_snapshot(self) -> None:
        generation = self._connection_generation
        snap = await self.collect_snapshot()
        if generation != self._connection_generation:
            return
        self._publish_snapshot(snap)

    def _publish_snapshot(self, snap: SnapshotFrame) -> None:
        completeness = snap.completeness
        if (
            not self._collection_snapshots and completeness is not None
            and "incomplete" in completeness.model_dump().values()
        ):
            # A legacy hub treats missing snapshot rows as authoritative deletes.
            self._publish_collection_deltas(snap, replay=True)
            self._advance_legacy_replay()
            self._last_snapshot_at = time.monotonic()
            return
        outbound = snap if self._collection_snapshots else snap.model_dump(
            mode="json", exclude={"completeness"},
        )
        if not self.client.enqueue_frame(outbound):
            return
        self._publish_collection_deltas(snap, emit=False)
        self._last_completeness = completeness
        self._last_snapshot_at = time.monotonic()
        self._snapshot_pending = False
        if completeness is not None and completeness.worktrees == "incomplete" and snap.worktrees:
            # Existing hubs keep cached rows on incomplete snapshots; send positives as deltas.
            self._publish_partial_worktrees(snap.worktrees, replay=True)
            self._advance_legacy_replay()
        self._event_wake.set()

    def _advance_legacy_replay(self) -> None:
        self._drain_live_endings()
        self._snapshot_pending = not self._legacy_replay.drain(self.client)
        if not self._snapshot_pending:
            self._event_wake.set()

    async def _sync_once(self) -> None:
        if not self.client.connected:
            return
        if self._legacy_replay.pending:
            self._advance_legacy_replay()
            return
        now = time.monotonic()
        periodic_due = (
            self.config.snapshot_interval_s > 0
            and now - self._last_snapshot_at >= self.config.snapshot_interval_s
        )
        overflowed = self.client.consume_overflow_flag()
        if self._snapshot_pending or periodic_due or overflowed:
            await self._push_full_snapshot()
            return
        generation = self._connection_generation
        snap = await self.collect_snapshot()
        if generation != self._connection_generation:
            return
        if self._collection_snapshots and snap.completeness != self._last_completeness:
            self._publish_snapshot(snap)
        else:
            self._publish_collection_deltas(snap)

    def _publish_collection_deltas(
        self, snap: SnapshotFrame, *, replay: bool = False, emit: bool = True,
    ) -> None:
        states = snap.completeness.model_dump() if snap.completeness is not None else {}
        collections: tuple[tuple[str, DeltaKind, dict[str, dict[str, Any]], tuple[str, ...]], ...]
        collections = (
            ("agents", "agent", self._prev_agents, ("name",)),
            ("worktrees", "worktree", self._prev_worktrees, ("id", "worktree_id")),
            ("sessions", "session", self._prev_sessions, ("session_id", "id")),
            ("live_sessions", "live_session", self._prev_live_sessions, ("session_id", "id")),
        )
        for name, kind, prev, keys in collections:
            if states.get(name) == "incomplete":
                if kind == "worktree" and emit:
                    self._publish_partial_worktrees(snap.worktrees, replay=replay)
                continue
            current = _index_rows(getattr(snap, name), keys)
            if kind == "live_session":
                supersede_live_endings(current, self._ending_live_sessions, self._live_continuities)
            retained = (
                None if self._collection_snapshots
                else self._legacy_replay.remember(kind, prev, current)
            )
            if emit:
                frames = collection_deltas(
                    self.spoke_id, self.epoch, kind, prev, current,
                    replay=replay, retained=retained if replay else None,
                )
                if replay:
                    self._legacy_replay.extend(frames)
                else:
                    for frame in frames:
                        self.client.enqueue_frame(frame)
            prev.clear()
            prev.update(current)

    def _publish_partial_worktrees(self, rows: list[dict[str, Any]], *, replay: bool) -> None:
        current = _index_rows(rows, ("id", "worktree_id"))
        # An unavailable owner cannot disambiguate a known ID that now points elsewhere.
        current = {
            key: row for key, row in current.items()
            if key not in self._prev_worktrees
            or row.get("path") == self._prev_worktrees[key].get("path")
        }
        if not current:
            return
        if not self._collection_snapshots:
            self._legacy_replay.remember("worktree", current, current)
        previous = {
            key: self._prev_worktrees[key] for key in current if key in self._prev_worktrees
        }
        frames = collection_deltas(
            self.spoke_id, self.epoch, "worktree", previous, current, replay=replay,
        )
        if replay:
            self._legacy_replay.extend(frames)
        else:
            for frame in frames:
                self.client.enqueue_frame(frame)
        self._prev_worktrees.update(current)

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

    def _rotate_epoch_on_continuity_change(self, stream_label: str, session_id: str) -> None:
        """Rotate spoke epoch so the hub clears stale per-epoch watermarks before replay."""
        new_epoch = f"ep-{uuid.uuid4().hex[:12]}"
        log.info(
            "Log continuity changed for %s %s; rotating spoke epoch %s -> %s",
            stream_label,
            session_id,
            self.epoch,
            new_epoch,
        )
        self.epoch = new_epoch
        self._session_cursors.clear()
        self._live_cursors.clear()
        self._session_continuities.clear()
        self._live_continuities.clear()
        self._legacy_replay.reset_epoch()
        self.client.request_epoch_rotation(new_epoch)

    def _read_bounded_events(self, ev_log: Any, after: int) -> list[Any]:
        """O(1) skip when unchanged; bounded bisect window when new events exist."""
        latest = getattr(ev_log, "latest_id", None)
        if isinstance(latest, int) and latest <= after:
            return []
        snap_fn = getattr(ev_log, "snapshot_window_with_floor", None)
        if callable(snap_fn):
            _cid, _floor, _head, rows = snap_fn(after=after, limit=self._event_batch_limit)
            return list(rows)
        return list(ev_log.get_events(after=after))[: self._event_batch_limit]

    async def _pump_events_once(self) -> bool:
        """Pump one bounded batch per changed log; return True when more events remain."""
        if not self.client.connected:
            return False
        more_pending = False

        mgr = getattr(self._app.state, "session_manager", None)
        session_log_pairs: list[tuple[str, Any]] = []
        seen_sids: set[str] = set()
        if mgr is not None:
            iter_logs = getattr(mgr, "iter_event_logs", None)
            if callable(iter_logs):
                for sid, ev_log in iter_logs():
                    if ev_log is not None and sid not in seen_sids:
                        session_log_pairs.append((sid, ev_log))
                        seen_sids.add(sid)
            else:
                for session in mgr.list_sessions():
                    ev_log = getattr(session, "event_log", None)
                    if ev_log is not None and session.session_id not in seen_sids:
                        session_log_pairs.append((session.session_id, ev_log))
                        seen_sids.add(session.session_id)
        for sid, ev_log in list(self._retiring_session_logs.items()):
            if ev_log is not None and sid not in seen_sids:
                session_log_pairs.append((sid, ev_log))
                seen_sids.add(sid)
        for sid, ev_log in session_log_pairs:
            if ev_log is None:
                continue
            cid = getattr(ev_log, "continuity_id", None)
            prev_cid = self._session_continuities.get(sid)
            if prev_cid is not None and cid is not None and prev_cid != cid:
                self._rotate_epoch_on_continuity_change("session", sid)
                return False
            if cid is not None:
                self._session_continuities[sid] = cid
            after = self._session_cursors.get(sid, 0)
            batch = self._read_bounded_events(ev_log, after)
            if not batch:
                continue
            for evt in batch:
                enqueued = self.client.enqueue_frame(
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
                if not enqueued:
                    more_pending = True
                    break
                self._session_cursors[sid] = evt.id
            latest = getattr(ev_log, "latest_id", 0)
            if isinstance(latest, int) and self._session_cursors.get(sid, 0) < latest:
                more_pending = True

        more_pending = self._drain_live_endings() or more_pending

        live_store = getattr(self._app.state, "live_event_store", None)
        if live_store is not None:
            for sid, row in list(self._prev_live_sessions.items()):
                if not live_registration_visible(row, self._ending_live_sessions.get(sid)):
                    continue
                ev_log = live_store.get(sid)
                if ev_log is None:
                    continue
                cid = getattr(ev_log, "continuity_id", None)
                prev_cid = self._live_continuities.get(sid)
                if prev_cid is not None and cid is not None and prev_cid != cid:
                    self._rotate_epoch_on_continuity_change("live_session", sid)
                    return False
                if cid is not None:
                    self._live_continuities[sid] = cid
                after = self._live_cursors.get(sid, 0)
                batch = self._read_bounded_events(ev_log, after)
                if not batch:
                    continue
                wt_id = row.get("worktree_id") if isinstance(row, dict) else None
                for evt in batch:
                    enqueued = self.client.enqueue_frame(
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
                    if not enqueued:
                        more_pending = True
                        break
                    self._live_cursors[sid] = evt.id
                latest = getattr(ev_log, "latest_id", 0)
                if isinstance(latest, int) and self._live_cursors.get(sid, 0) < latest:
                    more_pending = True

        return more_pending

    def _drain_live_endings(self) -> bool:
        retry = False
        for sid, pending in list(self._ending_live_sessions.items()):
            if not pending.get("enqueued_all") and not self._drain_ending_live_session(
                sid, pending,
            ):
                retry = True
        return retry

    async def _event_pump_loop(self) -> None:
        while not self._stop_event.is_set():
            self._event_wake.clear()
            more = False
            try:
                self._freshness.kick()
                if not self._snapshot_pending:
                    more = await self._pump_events_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.debug("Federation spoke event pump tick failed", exc_info=True)
            if self._stop_event.is_set():
                return
            wait_s = 0.01 if more else self._event_poll_interval_s
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._event_wake.wait(), timeout=wait_s)


def start_spoke_federation(
    app: FastAPI, *, allow_promoted: bool = False
) -> FederationSpokeRuntime | None:
    """Start the opt-in spoke federation runtime when configured; no-op when unset."""
    existing = getattr(app.state, "federation_spoke", None)
    if isinstance(existing, FederationSpokeRuntime):
        return existing
    from .elevated import is_subdaemon

    if is_subdaemon():
        return None
    cfg = getattr(app.state, "config", None)
    fed_cfg = getattr(cfg, "federation", None)
    if fed_cfg is None or not fed_cfg.is_active:
        return None
    if getattr(app.state, "passive", False) and not allow_promoted:
        return None
    runtime = FederationSpokeRuntime(
        app,
        fed_cfg,
        enforce_active_routing=getattr(app.state, "bound_port", None) is not None,
    )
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
