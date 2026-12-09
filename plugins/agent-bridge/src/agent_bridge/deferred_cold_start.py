"""Defer a passive cutover frontend's cold start until it owns sessions.

A passive bridge starts beside the still-serving predecessor. Loading session
state then would run the destructive startup reconciliation against sessions
the predecessor still serves. Instead the passive frontend starts unloaded,
refuses session requests with the retryable drain error, and runs the
ordinary cold start once the routing table names it active and any previous
frontend has exited.

The load reads and normalizes the database in a worker thread so ``/health``
and the retryable refusals keep answering. It restores into a private table
(the database is thread-safe; fresh ``Session`` and ``EventLog`` objects bind
to no loop), and the event loop then publishes that table and binds consumer
telemetry. The Host index refresh and the Session-Host reattach stay on the
loop. Session maintenance is gated on ``settled``, so nothing else touches the
session table while the worker runs.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from pathlib import Path
from typing import TYPE_CHECKING

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.websockets import WebSocket
from zdd import process_exit, routing
from zdd.diagnostics import process_start_time

from . import consumer_telemetry
from .passive_refresh import JUST_LOADED
from .routes.acp_ws import reject_unauthenticated
from .session_manager import DaemonDrainingError
from .session_state import hydrating
from .sessions_loading import RETRY_AFTER_S, SESSIONS_LOADING_CODE, SESSIONS_LOADING_WINDOW_S

if TYPE_CHECKING:
    from collections.abc import Callable

    from .session_manager import Session, SessionManager

log = logging.getLogger("agent-bridge")

# Endpoints that never read or mutate session state stay available while
# unloaded, so the cutover health check, routing flip, relay adoption and
# post-cutover reattach trigger still work.
_ALLOWED_PREFIXES = (
    "/health", "/docs", "/openapi.json", "/redoc", "/ui",
    "/api/v1/agents", "/api/v1/machines", "/api/v1/execution-context",
    "/api/v1/status", "/api/v1/drain", "/api/v1/undrain", "/api/v1/shutdown",
    "/api/v1/relay/adopt", "/api/v1/session-hosts/reattach",
)


def maintenance_blocker(root: Path, port: int | None) -> str | None:
    """Why this process does not own session maintenance, or ``None`` if it does.

    Ownership requires that the routing table names this process active (pid,
    port and process start time) and that any previous endpoint has exited.
    """
    try:
        table = routing.read_table(root, strict=True)
        if not table:
            return "no routing table"
        raw = table.get("active")
        active = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
        pid = os.getpid()
        if (
            active is None
            or active.pid != pid
            or active.port != port
            or not active.process_start_time
            or active.process_start_time != process_start_time(pid)
        ):
            return "not the routing active endpoint"
        if "previous" not in table:
            return None
        raw = table["previous"]
        previous = routing.Endpoint.from_dict(raw) if isinstance(raw, dict) else None
        if previous is None or previous.pid is None or not previous.process_start_time:
            return "predecessor identity unavailable"
        if process_exit.observe_original_exit(previous.pid, previous.process_start_time):
            return None
        return "predecessor still running"
    except Exception as exc:  # any routing read failure means not owned
        return f"routing unreadable: {exc}"


class DeferredColdStart:
    """Run a passive frontend's ordinary cold start once, after it owns sessions."""

    # Warn once a client's sessions_loading retry window would have expired.
    OWNERSHIP_WARN_S = SESSIONS_LOADING_WINDOW_S
    REATTACH_WAIT_S = 10.0
    # A failing load backs off (2 s doubling to 30 s) instead of rerunning
    # the full rehydrate on every unloaded heartbeat tick.
    LOAD_RETRY_BASE_S = 2.0
    LOAD_RETRY_MAX_S = 30.0

    def __init__(
        self, manager: SessionManager, root: Path, port: int | None,
        shutting_down: Callable[[], bool] = lambda: False,
    ) -> None:
        self._manager = manager
        self._root = root
        self._port = port
        self._shutting_down = shutting_down
        self._closed = False
        self.loaded = False
        self.reason: str | None = "awaiting route ownership"
        self._started = time.monotonic()
        self._warned = False
        self._rehydrated = False
        self._failures = 0
        self._retry_at = 0.0
        # Each row's (status, updated_at) before any attempt normalized it, so
        # a retry after a partial failure restores what one load would have.
        self._first_seen: dict[str, tuple[str, float]] = {}
        self._task: asyncio.Task[bool] | None = None
        self._worker: asyncio.Future[dict[str, Session]] | None = None
        self._reattach: asyncio.Future[int] | None = None

    @property
    def settled(self) -> bool:
        """Loaded and the startup Session Host reattach has finished."""
        return self.loaded and self._reattach is not None and self._reattach.done()

    async def ensure_loaded(self) -> bool:
        """Load once ownership is reached; safe to call repeatedly."""
        if self.loaded:
            return True
        if self._stopping():
            return False
        if self._task is None or self._task.done():
            self._task = asyncio.ensure_future(self._attempt())
        task = self._task
        # ``wait`` neither cancels the load when this caller is cancelled nor
        # raises when close() cancelled the load.
        await asyncio.wait([task])
        return False if task.cancelled() else task.result()

    async def close(self) -> None:
        """Cancel and await an in-flight load and its Session-Host reattach.

        Shutdown calls this before detaching sessions and releasing host
        claims, so the reattach cannot claim a Host after the release. A load
        thread cannot be cancelled, so this also waits for it to finish.
        Idempotent; a no-op when nothing was started.
        """
        self._closed = True
        pending = [t for t in (self._task, self._reattach) if t is not None and not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        worker = self._worker
        if worker is not None:
            await asyncio.wait([worker])
            if not worker.cancelled():
                worker.exception()  # a load failure was already reported

    def _stopping(self) -> bool:
        return self._closed or self._shutting_down()

    async def reattached(self) -> int:
        """The startup reattach count; requires a completed load."""
        if self._reattach is None:
            raise RuntimeError("sessions are not loaded")
        return await asyncio.shield(self._reattach)

    async def _attempt(self) -> bool:
        blocker = await asyncio.to_thread(maintenance_blocker, self._root, self._port)
        if blocker is not None:
            waited = time.monotonic() - self._started
            if waited >= self.OWNERSHIP_WARN_S:
                blocker = f"ownership not reached within {self.OWNERSHIP_WARN_S:.0f}s: {blocker}"
                if not self._warned:
                    self._warned = True
                    log.warning("Passive frontend has not loaded sessions: %s", blocker)
            self.reason = blocker
            return False
        if self._stopping():  # never load, reattach or recover while shutting down
            self.reason = "shutting down"
            return False
        mgr = self._manager
        if not self._rehydrated:
            if time.monotonic() < self._retry_at:
                return False  # backing off; ``reason`` keeps the failure
            try:
                index = getattr(mgr, "_host_index", None)
                if index is not None:
                    index.refresh()
                self._worker = asyncio.ensure_future(
                    asyncio.to_thread(_load, mgr, self._first_seen),
                )
                staged = await asyncio.shield(self._worker)
                if self._stopping():
                    self.reason = "shutting down"
                    return False
                mgr._sessions.update(staged)
                for session in staged.values():
                    consumer_telemetry.bind(mgr, session)
            except Exception as exc:  # stay unloaded and retry
                mgr._sessions.clear()
                self._failures += 1
                # Saturate the exponent; 2.0 * 2 ** 1024 overflows a float.
                delay = self.LOAD_RETRY_BASE_S * 2 ** min(self._failures - 1, 32)
                self._retry_at = time.monotonic() + min(delay, self.LOAD_RETRY_MAX_S)
                self.reason = f"load failed: {exc}"
                log.warning("Deferred session load failed; will retry", exc_info=True)
                return False
            self._rehydrated = True
            self._reattach = asyncio.ensure_future(_reattach_loaded(mgr))
            self._reattach.add_done_callback(_log_reattach)
        reattach = self._reattach
        # Serve after a bounded wait, as an ordinary start serves while its
        # background reattach finishes; maintenance waits for ``settled``.
        if reattach is not None:
            with contextlib.suppress(Exception, asyncio.TimeoutError):
                await asyncio.wait_for(asyncio.shield(reattach), self.REATTACH_WAIT_S)
        self.loaded = True
        self.reason = None
        log.info("Passive frontend owns session maintenance; sessions loaded")
        return True


def _load(mgr: SessionManager, first_seen: dict[str, tuple[str, float]]) -> dict[str, Session]:
    """The ordinary destructive rehydrate, restored into a private table."""
    staged: dict[str, Session] = {}
    with hydrating():
        mgr._rehydrate(into=staged, first_seen=first_seen)
    return staged


async def _reattach_loaded(mgr: SessionManager) -> int:
    """The ordinary startup reattach, keeping the sessions just loaded off-loop."""
    JUST_LOADED.set(True)  # this task's context only
    return await mgr.reattach_session_hosts(recover_cold=True)


def _log_reattach(task: asyncio.Future[int]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.warning("Session-Host reattach on deferred start failed", exc_info=exc)
    elif task.result():
        log.info("Reattached %d session(s) to surviving Session Hosts", task.result())


def _allowed(path: str, method: str | None) -> bool:
    if path == "/api/v1/worktrees" and method == "GET":
        return True
    return any(path == p or path.startswith(p + "/") for p in _ALLOWED_PREFIXES)


class SessionsUnloadedGate:
    """Refuse session-scoped requests with the retryable drain error while unloaded."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        state = getattr(scope.get("app"), "state", None)
        deferred = getattr(state, "deferred_cold_start", None)
        if (
            deferred is None or deferred.loaded or scope["type"] not in ("http", "websocket")
            or _allowed(scope.get("path", ""), scope.get("method"))
        ):
            await self.app(scope, receive, send)
            return
        # Credentials are checked before refusing: a bad token stays terminal.
        if scope["type"] == "websocket" and await reject_unauthenticated(
            WebSocket(scope, receive, send),
        ):
            return
        if scope["type"] == "websocket" and "websocket.http.response" not in scope.get(
            "extensions", {}
        ):
            await send({"type": "websocket.close", "code": 1013,
                        "reason": f"{SESSIONS_LOADING_CODE}: agent-bridge sessions are loading"})
            return
        # A websocket handshake gets the same 503 as a denial response: a
        # close before accept would reach the client only as a bare 403.
        await sessions_loading_response()(scope, receive, send)


def sessions_loading_response(what: str = "session request") -> JSONResponse:
    """The retryable 503 for a session request while sessions are unloaded."""
    return JSONResponse(
        {"detail": str(DaemonDrainingError(what)), "code": SESSIONS_LOADING_CODE},
        status_code=503, headers={"Retry-After": str(RETRY_AFTER_S)},
    )
