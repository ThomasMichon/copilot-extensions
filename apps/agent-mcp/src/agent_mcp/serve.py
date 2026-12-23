"""Resident warmth tier: a local daemon holding warm upstream MCP sessions.

``agent-mcp call`` and the materialized stubs pay a per-call upstream cold-start
(spawn ``npx``/``bunx``/``node`` + the MCP ``initialize`` handshake) on *every*
invocation. ``agent-mcp serve`` keeps one warm :class:`OneShotSession` per bridge
and answers ``call``/``list`` requests over a local IPC socket, so repeated
calls skip the cold-start entirely.

The IPC transport is chosen per platform. On POSIX the daemon binds an
**AF_UNIX** socket at the configured path, gated by ordinary filesystem
permissions. Windows' asyncio event loops don't implement AF_UNIX, so there the
daemon binds a **loopback TCP** listener (``127.0.0.1:0``) and publishes the
chosen port plus a per-daemon auth **token** in an ``<socket>.endpoint`` sidecar
file (port-discovery); the client reads that file to dial the port and presents
the token on every request, reproducing the single-user gating the unix socket's
file permissions provide. Both ends derive the transport from the same
:data:`_HAS_AF_UNIX` probe, so they always agree.

The client (``agent-mcp call`` and thus every materialized stub, unchanged)
transparently falls back to the stateless one-shot path when the daemon is
absent, so ``serve`` is an **optional accelerator, never a dependency**.

The key observation is that :class:`OneShotSession` is already 90% of a warm
session -- it connects, runs ``initialize``, and can ``call_tool`` repeatedly; it
only tears down on ``__aexit__``. :class:`WarmPool` keeps a set of them open,
keyed by bridge config, reused across requests.
"""

from __future__ import annotations

from agent_procutil.daemon_instances import daemon_entrypoint

import asyncio
import contextlib
import json
import logging
import os
import secrets
import time
from pathlib import Path
from typing import Any

from . import backend, execution_context, incoming, source_serving
from .client import (
    OneShotSession,
    UpstreamError,
    result_is_error,
    result_structured,
    result_text,
)
from .config import load_config
from .ipc import (
    IpcFrameTooLarge,
    _HAS_AF_UNIX,
    _TCP_HOST,
    _connect,
    _endpoint_path,
    _is_limit_overrun,
    _join_cleanup,
    _read_endpoint,
    _read_frame,
    aclose_writer,
    call_via_socket,
    default_socket_path,
    ipc_frame_limit,
    open_attached_session,
    request_via_socket,
    serve_socket_if_available,
)
from .custody_wire import MAX_FRAME
from .pipeline import error_response
from .session import BridgeSession
from .request_context import CONTEXT_VERSION, request_root
from .warm_pool import _DEFAULT_IDLE_TIMEOUT, WarmPool


def _control_token_path(config_dir: str | Path, pid: int) -> Path:
    """Owner-only, **pid-keyed** sidecar carrying one generation's control-
    channel auth token -- lets a cutover orchestrator authenticate to a
    daemon it did not itself spawn (the currently-active one, being cut over
    away from).

    Keyed by pid (not a single shared filename) so that a *second* cutover
    attempt in the same home can never read a stale/wrong token left behind
    by an unrelated generation (e.g. a passive daemon from a prior, rolled-
    back cutover attempt that also started a control listener and would
    otherwise clobber a single shared file). The cutover script always reads
    this keyed on the *specific* pid it just resolved from the routing
    table, so there is nothing to disambiguate.
    """
    return Path(config_dir) / f"serve-control-{pid}.token"

try:
    from single_instance_lease import AlreadyRunningError, SingleInstance
except ImportError:  # pragma: no cover - the vendored lib is always installed
    AlreadyRunningError = None  # type: ignore[assignment,misc]
    SingleInstance = None  # type: ignore[assignment,misc]

log = logging.getLogger("agent-mcp.serve")

_SWEEP_INTERVAL = 30.0  # seconds between idle sweeps
_LATE_LEASE_RETRY_INTERVAL = 1.0  # seconds between promoted-passive lease retries


# The serve IPC transport + client-attach primitives now live in agent_mcp.ipc
# (stdlib-only) so the thin forwarder can import them without dragging in this
# module's heavy bridge tree. They are re-exported here for backward
# compatibility -- callers and tests still ``from agent_mcp.serve import ...``.
# WarmPool (agent_mcp.warm_pool) is re-exported the same way.
__all__ = [
    "_HAS_AF_UNIX",
    "_TCP_HOST",
    "OneShotSession",
    "Server",
    "WarmPool",
    "_connect",
    "_control_token_path",
    "_endpoint_path",
    "_read_endpoint",
    "call_via_socket",
    "default_socket_path",
    "flip_data_handle",
    "open_attached_session",
    "request_via_socket",
    "serve_socket_if_available",
]


class Server:
    """A local-IPC server fronting a :class:`WarmPool` (AF_UNIX / loopback TCP).

    The host is a **losable, refcounted, idle-exiting** accelerator (#744):

    * A **single-instance lease** (keyed on the socket handle's directory, i.e.
      ``AGENT_MCP_HOME``) guarantees at most one live host per home. A second host
      that can't take the lease stands down before binding the socket -- so the
      thin forwarders can race-spawn the host on demand without ever creating a
      duplicate.
    * Attached multiplexer sessions are **refcounted**; when the last one detaches
      and no ``call``/``list`` activity or warm session remains for
      ``idle_timeout`` seconds, the host **evicts itself**, freeing its RAM until
      the next forwarder spawns a fresh one.
    """

    def __init__(self, socket_path: str | Path, *, pool: WarmPool | None = None,
                 idle_timeout: float = _DEFAULT_IDLE_TIMEOUT,
                 enable_lease: bool = True,
                 lease_service: str = "agent-mcp-serve",
                 passive: bool = False,
                 publish_control: bool = True,
                 close_grace: float = 5.0,
                 max_lifetime: float = 0.0,
                 on_ready: Any = None,
                 on_closed: Any = None,
                 context_cwd: str | None = None,
                 control_port: int | None = None,
                 control_token: str | None = None,
                 version: str | None = None) -> None:
        self.socket_path = Path(os.path.abspath(socket_path))
        self.pool = pool or WarmPool(idle_timeout=idle_timeout)
        self._frame_limit = ipc_frame_limit()
        self._idle_timeout = idle_timeout
        self._publish_control = publish_control
        self._close_grace = close_grace
        self._max_lifetime = max_lifetime
        self._on_ready = on_ready
        self._on_closed = on_closed
        self._context_cwd = context_cwd
        self._started_at = time.monotonic()
        self._stop = asyncio.Event()
        self._server: asyncio.AbstractServer | None = None
        # Per-daemon auth token, minted only for the loopback-TCP transport
        # (``None`` on AF_UNIX, where filesystem permissions gate access).
        self._token: str | None = None
        # The port this daemon itself bound for the Windows data-plane
        # transport (``None`` on AF_UNIX, or before that bind completes) --
        # lets _cleanup_endpoint() tell "my own still-current handle" apart
        # from "a cutover flip already repointed this path elsewhere".
        self._token_port: int | None = None
        # Attached-session refcount + last-activity clock drive the host's own
        # idle self-eviction (distinct from the WarmPool's per-session idle).
        self._attached = 0
        self._last_active = time.monotonic()
        # Single-instance lease: one host per AGENT_MCP_HOME. Disabled only in
        # tests that intentionally run two hosts on one home, and permanently
        # for a ``--passive`` cutover instance (see ``passive`` below).
        self._enable_lease = enable_lease and SingleInstance is not None
        self._lease_service = lease_service
        self._lease: SingleInstance | None = None
        # Zero-downtime cutover state (docs/patterns/graceful-daemon-cutover.md,
        # libs/zdd). ``passive`` marks a daemon spawned *beside* an already-active
        # one during a cutover: it must bind its own distinct socket_path (the
        # caller's job, e.g. ``serve-g<N>.sock``) and never contend for the
        # home-wide single-instance lease -- the routing flip that promotes it,
        # not a lease, is what makes it the one real clients reach. ``draining``
        # is armed by the ``drain`` control op (refuse new ``attach`` sessions;
        # already-attached ones and in-flight ``call``/``list`` requests are
        # unaffected) and cleared by ``undrain`` (cutover rollback).
        self._passive = passive
        self._draining = False
        self._control_port_request = control_port
        self._control_server: asyncio.AbstractServer | None = None
        self._connections: set[asyncio.Task[Any]] = set()
        self._busy_connections: set[asyncio.Task[Any]] = set()
        self._attached_connections: set[asyncio.Task[Any]] = set()
        self._control_connections: set[asyncio.Task[Any]] = set()
        self._closing = False
        # A caller-supplied token (the cutover CLI injects one via
        # AGENT_MCP_CONTROL_TOKEN so it knows the token of a daemon it spawns
        # *before* that daemon publishes anything) always wins; otherwise mint
        # one so a plain, non-cutover ``serve`` still has a control channel a
        # future cutover attempt can authenticate to via the token sidecar
        # (see ``_start_control_listener``).
        self._control_token = control_token or secrets.token_hex(16)
        self._runtime_root, self._version = source_serving.installed_generation(version)

    @property
    def attached(self) -> int:
        """Number of live attached multiplexer sessions (test/diagnostic hook)."""
        return self._attached

    @property
    def draining(self) -> bool:
        """Whether this generation is refusing new attach sessions (test hook)."""
        return self._draining

    def _touch(self) -> None:
        """Mark host activity so the idle self-eviction clock resets."""
        self._last_active = time.monotonic()

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        owner = asyncio.current_task()
        if owner is None:  # asyncio runs every connection callback as a task
            raise RuntimeError("connection handler must run as an asyncio task")
        self._connections.add(owner)
        try:
            while not self._closing and not reader.at_eof():
                line = await _read_frame(reader, MAX_FRAME, "request")
                if not line:
                    break
                try:
                    req = json.loads(line)
                except (ValueError, TypeError):
                    if len(line) > self._frame_limit:
                        raise IpcFrameTooLarge(
                            f"request exceeds IPC frame limit ({self._frame_limit} bytes)")
                    await self._send(writer, {"ok": False, "error": "invalid JSON"})
                    continue
                is_backend = isinstance(req, dict) and req.get("op") == "backend"
                if not is_backend and len(line) > self._frame_limit:
                    raise IpcFrameTooLarge(
                        f"request exceeds IPC frame limit ({self._frame_limit} bytes)")
                self._busy_connections.add(owner)
                if is_backend:
                    try:
                        await backend.run_backend(self, req, reader, writer)
                    except (asyncio.LimitOverrunError, ValueError) as exc:
                        if not _is_limit_overrun(exc):
                            raise
                        log.warning("backend request exceeds custody frame limit (%d bytes)",
                                    MAX_FRAME)
                    return
                # A full-session attach hands the whole connection over to a
                # resident BridgeSession (the work-coalescing multiplexer, #744):
                # after this the stream carries raw MCP JSON-RPC, not ops.
                if isinstance(req, dict) and req.get("op") == "attach":
                    if self._draining:
                        # Cutover in progress: refuse new long-lived sessions so
                        # this generation trends to idle (the safe cutover point,
                        # see docs/patterns/graceful-daemon-cutover.md). The
                        # client's existing fallback (a live host that refuses an
                        # attach -> direct in-process bridge, no respawn) already
                        # covers this refusal correctly; already-attached sessions
                        # are untouched and keep running to their natural close.
                        await self._send(writer, {
                            "ok": False, "attached": False,
                            "error": "serve: draining for cutover, "
                                     "reconnect to pick up the new generation",
                        })
                        return
                    await self._run_session(req, reader, writer)
                    return
                resp = await self._dispatch(req)
                if isinstance(req, dict) and req.get("op") == "ping":
                    await self._send(writer, resp)
                else:
                    await self._send_bounded(writer, resp)
                self._busy_connections.discard(owner)
                if req.get("op") == "shutdown" and resp.get("ok"):
                    self._stop.set()
                    break
        except IpcFrameTooLarge as exc:
            log.warning("%s", exc)
            with contextlib.suppress(OSError):
                await self._send(writer, {"ok": False, "error": str(exc)})
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            self._busy_connections.discard(owner)
            try:
                await _join_cleanup(asyncio.create_task(aclose_writer(writer)))
            finally:
                self._connections.discard(owner)

    async def _dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        # TCP requires the per-daemon token; AF_UNIX uses filesystem permissions.
        if self._token is not None and req.get("token") != self._token:
            return {"ok": False, "error": "unauthorized"}
        op = req.get("op")
        if op == "ping":
            # Health/generation probes remain readable even after selection moves
            # so callers can identify and retire superseded hosts; never resets idle.
            return {
                **incoming.ping_reply(self), "configuration_context": CONTEXT_VERSION,
                "caller_path": True,
                **backend.capability(self),
            }
        if op == "shutdown":
            return {"ok": True}
        if not incoming.accepts(self, req):
            return {"ok": False, "error": "serving generation changed; request not accepted"}
        if self._draining and op in ("call", "list"):
            return {"ok": False, "shared_execution": False, "error": "serve: draining for cutover; request not accepted"}
        self._touch()  # real work resets the idle self-evict clock
        if op in ("call", "list"):
            bridge = req.get("bridge")
            if not bridge:
                return {"ok": False, "error": "missing 'bridge'"}
            try:
                root = request_root(req)
                cfg = execution_context.load_config(
                    bridge, req, load_config, repository_root=root,
                    scoped=not self._publish_control,
                    cwd=self._context_cwd,
                )
            except Exception as exc:
                return execution_context.config_failure(exc)
            raw_caller_path = req.get("caller_path")
            if isinstance(raw_caller_path, str) and raw_caller_path:
                from .path_env import sanitize_inherited_path

                ws: list[Path] = [root]
                if cfg.owner_repo_root is not None:
                    ws.append(cfg.owner_repo_root)
                sanitized = sanitize_inherited_path(raw_caller_path, workspace_roots=ws)
                if sanitized:
                    cfg.inherited_path = sanitized
                    if cfg.routing is not None:
                        for target_cfg in cfg.routing.targets.values():
                            target_cfg.inherited_path = sanitized
            if cfg.owner_repo is not None or cfg.inherited_path is not None:
                key = json.dumps([
                    str(cfg.owner_repo_root or root),
                    str(cfg.source_path),
                    cfg.owner_repo or "",
                    cfg.inherited_path or "",
                ])
            else:
                key = json.dumps([str(root), str(cfg.source_path)])
            try:
                if op == "list":
                    tools = await self.pool.list(key, cfg)
                    return {"ok": True, "tools": tools}
                tool = req.get("tool")
                if not tool:
                    return {"ok": False, "error": "missing 'tool'"}
                result = await self.pool.call(key, cfg, tool, req.get("arguments") or {})
                return {
                    "ok": True,
                    "content": result_text(result),
                    "structured": result_structured(result),
                    "isError": result_is_error(result),
                }
            except UpstreamError as exc:
                return {"ok": False, "error": str(exc)}
            except Exception as exc:
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        return {"ok": False, "error": f"unknown op: {op!r}"}

    def _response_limit_error(self, limit: int | None = None) -> str:
        active = self._frame_limit if limit is None else limit
        return f"response exceeds IPC frame limit ({active} bytes)"

    async def _send_with_limit(self, writer: asyncio.StreamWriter,
                               obj: dict[str, Any], limit: int) -> None:
        data = (json.dumps(obj) + "\n").encode()
        if len(data) > limit:
            data = (json.dumps({"ok": False, "error": self._response_limit_error(limit)}) + "\n").encode()
        writer.write(data)
        await writer.drain()

    async def _send(self, writer: asyncio.StreamWriter, obj: dict[str, Any]) -> None:
        await self._send_with_limit(writer, obj, MAX_FRAME)

    async def _send_bounded(self, writer: asyncio.StreamWriter, obj: dict[str, Any]) -> None:
        await self._send_with_limit(writer, obj, self._frame_limit)

    async def _run_session(self, req: dict[str, Any], reader: asyncio.StreamReader,
                           writer: asyncio.StreamWriter) -> None:
        """Host a full MCP session for one attached client over this connection.

        After the ``attach`` op is accepted, the connection stops speaking the
        op protocol: subsequent lines are raw client->server JSON-RPC dispatched
        through a per-client :class:`~agent_mcp.session.BridgeSession`, and the
        session writes responses / decorator pushes / upstream notifications back
        over the same socket. One resident ``serve`` process can host many such
        sessions in a single interpreter (#744), each with its own upstream and
        decorator pipeline, so a stateless-per-call reuse across clients (which
        MCP's per-session initialize + notification stream forbids) is never
        attempted.
        """
        # Same token gate as the op path (a no-op on AF_UNIX where _token is None).
        if self._token is not None and req.get("token") != self._token:
            await self._send(writer, {"ok": False, "error": "unauthorized"})
            return
        if not incoming.accepts(self, req):
            await self._send(writer, {"ok": False, "error": "serving generation changed; attach not accepted"})
            return
        bridge = req.get("bridge")
        if not bridge:
            await self._send(writer, {"ok": False, "error": "missing 'bridge'"})
            return
        try:
            root = request_root(req)
            cfg = execution_context.load_config(
                bridge, req, load_config, repository_root=root)
        except Exception as exc:
            await self._send(writer, execution_context.config_failure(exc))
            return
        raw_caller_path = req.get("caller_path")
        if isinstance(raw_caller_path, str) and raw_caller_path:
            from .path_env import sanitize_inherited_path

            ws: list[Path] = [root]
            if cfg.owner_repo_root is not None:
                ws.append(cfg.owner_repo_root)
            sanitized = sanitize_inherited_path(raw_caller_path, workspace_roots=ws)
            if sanitized:
                cfg.inherited_path = sanitized
                if cfg.routing is not None:
                    for target_cfg in cfg.routing.targets.values():
                        target_cfg.inherited_path = sanitized

        # Client-bound sink: write one complete JSON-RPC line per message and
        # await the drain so an idle client that stops reading applies real
        # backpressure (the transport buffer can't grow without bound). A
        # per-connection lock serializes concurrent dispatch/notification writes
        # so their lines and drains never interleave.
        write_lock = asyncio.Lock()

        async def sink(msg: dict[str, Any]) -> None:
            data = (json.dumps(msg) + "\n").encode()
            async with write_lock:
                if len(data) > self._frame_limit:
                    if "id" in msg and "method" not in msg:
                        data = (json.dumps(error_response(msg, self._response_limit_error())) + "\n").encode()
                    else:
                        log.warning("closing attached session %s: %s", bridge, self._response_limit_error())
                        writer.close()
                        return
                    if len(data) > self._frame_limit:
                        log.warning("closing attached session %s: %s", bridge, self._response_limit_error())
                        writer.close()
                        return
                writer.write(data)
                try:
                    await writer.drain()
                except (ConnectionResetError, BrokenPipeError):
                    pass  # a closed/broken client just drops the push

        session = BridgeSession(cfg, sink)
        # Opening an upstream is live work too: reserve before the first await,
        # or a slow connect can let the idle sweeper evict this host mid-attach.
        owner = asyncio.current_task()
        if owner is not None:
            self._attached_connections.add(owner)
        self._attached += 1
        self._touch()
        try:
            try:
                await session.start()
            except Exception as exc:
                await self._send(writer, {"ok": False, "error": f"session start: {exc}"})
                return
            # Ack; from here the stream is raw MCP JSON-RPC in both directions.
            await self._send(writer, {"ok": True, "attached": True})
            log.info("session attached: %s (%d decorators; %d live)", bridge,
                     session.decorator_count, self._attached)
            while not reader.at_eof():
                line = await _read_frame(reader, self._frame_limit, "attached request")
                if not line:
                    break
                text = line.strip()
                if not text:
                    continue
                try:
                    msg = json.loads(text)
                except (ValueError, TypeError):
                    log.warning("invalid JSON on attached session %s: %s",
                                bridge, text[:200])
                    continue
                session.submit(msg)
        except IpcFrameTooLarge as exc:
            log.warning("%s", exc)
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            # The reservation covers request drain and teardown, including
            # caller cancellation, but must still release if cleanup fails.
            try:
                cleanup = asyncio.create_task(session.aclose())
                try:
                    await _join_cleanup(cleanup)
                except Exception as exc:
                    log.warning("session aclose error for %s: %s", bridge, exc)
            finally:
                if owner is not None:
                    self._attached_connections.discard(owner)
                self._attached -= 1
                self._touch()
                log.info("session detached: %s (%d live)", bridge, self._attached)

    def _acquire_lease(self) -> bool:
        """Take the single-instance lease; return ``False`` to stand down.

        Keyed on the socket handle's directory (``AGENT_MCP_HOME``) so at most one
        host runs per home. A second host that loses the race returns ``False``
        and must exit **before** binding the socket, so it never disturbs the live
        host's handle.

        A ``--passive`` cutover instance skips this entirely at startup: it binds
        its own distinct ``socket_path`` (the caller's job -- e.g. a generation-
        suffixed path), so it never contends with the active daemon's lease while
        it's still being health-gated. What makes it the daemon real clients reach
        is the routing flip the cutover orchestrator performs, not lease
        ownership. ``_late_lease_loop`` (started for passive daemons in
        ``serve_forever``) retries acquiring this SAME lease in the background
        once promoted, restoring the one-host-per-home invariant post-cutover.
        """
        if self._passive or not self._enable_lease:
            return True
        self._lease = SingleInstance(
            self.socket_path.parent, service=self._lease_service, logger=log)
        try:
            self._lease.acquire()
        except AlreadyRunningError as exc:
            log.info("serve: another host already holds the lease (%s); "
                     "standing down", exc.holder_pid)
            self._lease = None
            return False
        return True

    def _release_lease(self) -> None:
        if self._lease is not None:
            with contextlib.suppress(Exception):
                self._lease.release()
            self._lease = None

    async def _late_lease_loop(self) -> None:
        """Background retry: a promoted ``--passive`` daemon claims the
        normal (un-suffixed) lease once the old generation actually retires.

        ``_acquire_lease`` skips the lease entirely for a ``--passive``
        daemon so it never contends with the still-live old generation while
        health-gating is in progress. But if this generation is promoted
        (the cutover commits), it keeps running indefinitely afterward with
        NO lease held at all -- silently weakening the one-host-per-home
        invariant ``forward._ensure_serve()`` depends on (a transient
        connect failure + ``discard_stale_handle()`` could let a THIRD
        ``serve`` spawn and bind the fixed handle while this one is still
        serving, splitting attached sessions across two daemons).

        Retries on a short interval (the old daemon's own shutdown after a
        successful drain is typically sub-second) until it succeeds, then
        stops -- from that point on this generation holds the lease exactly
        like a plain daemon, and ``_release_lease`` at shutdown releases it
        like normal. If this generation is instead rolled back (health check
        failed, orchestrator kills it), the loop just dies with the process;
        it never held anything to clean up.
        """
        if not self._passive or not self._enable_lease:
            return
        while not self._stop.is_set():
            candidate = SingleInstance(
                self.socket_path.parent, service=self._lease_service,
                logger=log)
            try:
                candidate.acquire()
            except AlreadyRunningError:
                await asyncio.sleep(_LATE_LEASE_RETRY_INTERVAL)
                continue
            self._lease = candidate
            log.info("serve: promoted passive daemon acquired the "
                     "single-instance lease; one-host-per-home restored")
            return

    @daemon_entrypoint(
        "agent-mcp", source=__file__, purpose="production",
        runtime_root=lambda self: self.socket_path.parent,
    )
    async def serve_forever(self) -> None:
        if not source_serving.generation_selected(self):
            return
        # Take the single-instance lease before binding so a losing host never
        # touches the winner's socket handle. Standing down is a clean no-op exit.
        if not self._acquire_lease():
            return
        try:
            with contextlib.ExitStack() as startup:
                if self._publish_control and not startup.enter_context(
                    source_serving.startup_transaction(self)
                ):
                    return
                self.socket_path.parent.mkdir(parents=True, exist_ok=True)
                if _HAS_AF_UNIX:
                    # The lease and cutover transaction exclude other fixed-handle
                    # writers, including a committed passive successor.
                    if self.socket_path.exists() or self.socket_path.is_symlink():
                        self.socket_path.unlink()
                    # Unix-only API: absent from the Windows stubs, unreachable there.
                    self._server = await asyncio.start_unix_server(  # type: ignore[attr-defined,unused-ignore]
                        self._handle, path=str(self.socket_path), limit=MAX_FRAME)
                    log.info("serving on unix:%s", self.socket_path)
                else:
                    self._token = secrets.token_hex(16)
                    self._server = await asyncio.start_server(
                        self._handle, host=_TCP_HOST, port=0, limit=MAX_FRAME)
                    port = self._server.sockets[0].getsockname()[1]
                    self._token_port = port
                    self._write_endpoint(port, self._token)
                    log.info("serving on tcp:%s:%d (handle %s)", _TCP_HOST, port,
                             self.socket_path)
                sweeper = late_lease = None
                try:
                    if self._publish_control:
                        await self._start_control_listener()
                    # Only listener admission/publication is serialized, not the
                    # resident lifetime, readiness callbacks or natural drain.
                    startup.close()
                    if self._on_ready is not None:
                        self._on_ready()
                    sweeper = asyncio.create_task(self._sweep_loop())
                    if self._publish_control:
                        late_lease = asyncio.create_task(self._late_lease_loop())
                    await self._stop.wait()
                finally:
                    startup.close()
                    try:
                        await _join_cleanup(asyncio.create_task(self._close(sweeper, late_lease)))
                    finally:
                        if self._on_closed is not None:
                            with contextlib.suppress(Exception):
                                self._on_closed()
        finally:
            self._release_lease()

    async def _close(self, sweeper: asyncio.Task[None] | None,
                     late_lease: asyncio.Task[None] | None) -> None:
        server = self._server
        if server is None:  # bound before the serving loop can close
            raise RuntimeError("serve socket was never bound")
        self._closing = True
        server.close()
        if self._control_server is not None:
            self._control_server.close()
        background = {task for task in (sweeper, late_lease) if task is not None}
        attached = set(self._attached_connections)
        non_attached = set(self._connections) - attached
        for task in background | (non_attached - self._busy_connections):
            task.cancel()
        bounded = background | non_attached
        if bounded:
            _, pending = await asyncio.wait(
                bounded, timeout=self._close_grace if self._close_grace > 0 else None,
            )
            if pending:
                log.warning("serve: %d task(s) did not finish in %.1fs; cancelling",
                            len(pending), self._close_grace)
                for task in pending:
                    task.cancel()
                await asyncio.wait(pending, timeout=1.0)
        if attached:
            await asyncio.gather(*attached, return_exceptions=True)
        wc = asyncio.create_task(server.wait_closed())
        await asyncio.wait({wc}, timeout=2.0)
        if not wc.done():
            wc.cancel()
        await self._stop_control_listener()
        pool_budget = (
            max(self._close_grace, self.pool.close_budget()) if self._close_grace > 0 else None
        )
        pc = asyncio.create_task(self.pool.close_all())
        if (await asyncio.wait({pc}, timeout=pool_budget))[1]:
            log.warning("serve: warm pool close timed out after %.1fs", pool_budget or 0.0)
            pc.cancel()
        self._cleanup_endpoint()

    async def _start_control_listener(self) -> None:
        """Bind the always-on lifecycle control listener (loopback TCP),
        publish it to the ``zdd`` routing table for cutover discovery (unless
        ``--passive``), and write its auth token to an owner-only sidecar so
        an orchestrator that did *not* spawn this daemon (i.e. the
        currently-active generation being cut over away from) can still
        authenticate to it.

        Separate from the data-plane transport above (AF_UNIX on POSIX, or the
        same-purpose loopback TCP on Windows): the control channel exists purely
        so a `cutover` orchestrator can health/drain/undrain/shutdown *this*
        generation without needing to speak agent-mcp's full data-plane op set,
        and without requiring the data transport to be TCP. A **plain** (non-
        ``--passive``) daemon self-publishes on start, so the very first
        cutover after this ships has something to discover (agent-mcp has no
        static/well-known control port to fall back on the way agent-bridge's
        data port does). A **passive** daemon must NOT self-publish: the
        orchestrator's own ``CutoverOrchestrator.run()`` already calls
        ``routing.publish_active`` at the flip step, using the exact port it
        chose and passed to ``spawn_passive`` -- a passive daemon publishing
        *itself* first would race ahead of health-gating (a crash between
        self-publish and a failed health check would leave the table pointing
        at a dead daemon) and corrupt the orchestrator's own demote-to-
        ``previous`` bookkeeping (it would see the passive's own premature
        entry as "old" and demote *that*, not the real predecessor). (The
        first cutover ever run against a pre-existing daemon that predates
        this feature has nothing to dial here -- see docs/patterns/
        graceful-daemon-cutover.md and the agent-mcp cutover effort for that
        one-time bootstrap boundary.)
        """
        from zdd import routing

        self._control_server = await asyncio.start_server(
            self._handle_control, host=_TCP_HOST,
            port=self._control_port_request or 0)
        control_port = self._control_server.sockets[0].getsockname()[1]
        token_path = _control_token_path(self._config_dir(), os.getpid())
        # Write via a temp file + os.replace() so a crash/interruption mid
        # write can never leave a truncated/empty token file on disk -- the
        # code and tests explicitly treat an empty token as "missing", and a
        # torn write here would make a live, control-capable daemon look
        # "pre-feature" to a subsequent `agent-mcp cutover`.
        tmp_token_path = token_path.with_name(token_path.name + f".tmp{os.getpid()}")
        tmp_token_path.write_text(self._control_token, encoding="utf-8")
        with contextlib.suppress(OSError):
            os.chmod(tmp_token_path, 0o600)
        os.replace(tmp_token_path, token_path)
        if not self._passive:
            if not source_serving.generation_selected(self):
                from .cutover import ControlError

                raise ControlError("MCP startup slot is not the selected generation")
            try:
                source_serving.publish_control_route(self, bind=_TCP_HOST, port=control_port)
            except Exception as error:
                if (
                    self._runtime_root is not None
                    and isinstance(error, routing.ActivePublicationRefused)
                ):
                    raise
                log.warning(
                    "serve: failed to publish control endpoint to the "
                    "routing table; a future `agent-mcp cutover` may not "
                    "find this daemon", exc_info=True)
        log.info("serve: control channel on tcp:%s:%d", _TCP_HOST, control_port)

    async def _stop_control_listener(self) -> None:
        if self._control_server is None:
            return
        self._control_server.close()
        with contextlib.suppress(Exception):
            await self._control_server.wait_closed()
        from zdd import routing
        with contextlib.suppress(Exception):
            routing.clear_if_owner(self._config_dir(), os.getpid())
        with contextlib.suppress(OSError):
            _control_token_path(self._config_dir(), os.getpid()).unlink()


    def _config_dir(self) -> Path:
        """Where the ``zdd`` control routing table + cutover breadcrumb live.

        Deliberately the socket handle's own directory (``AGENT_MCP_HOME``),
        matching every other per-home artifact (the lease, the data endpoint
        sidecar) -- one home, one place to look.
        """
        return self.socket_path.parent

    async def _handle_control(self, reader: asyncio.StreamReader,
                              writer: asyncio.StreamWriter) -> None:
        """Serve the lifecycle control op set: ``ping``, ``drain``, ``undrain``,
        ``shutdown``. Deliberately does not carry ``call``/``list``/``attach`` --
        those stay data-plane-only; control exists purely for cutover signaling."""
        owner = asyncio.current_task()
        if owner is None:  # asyncio runs every connection callback as a task
            raise RuntimeError("connection handler must run as an asyncio task")
        self._connections.add(owner)
        self._control_connections.add(owner)
        try:
            while not self._closing and not reader.at_eof():
                line = await reader.readline()
                if not line:
                    break
                try:
                    req = json.loads(line)
                except (ValueError, TypeError):
                    await self._send(writer, {"ok": False, "error": "invalid JSON"})
                    continue
                self._busy_connections.add(owner)
                resp = self._control_dispatch(req)
                await self._send(writer, resp)
                self._busy_connections.discard(owner)
                if req.get("op") == "shutdown" and resp.get("ok"):
                    self._stop.set()
                    break
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            self._busy_connections.discard(owner)
            self._control_connections.discard(owner)
            try:
                await _join_cleanup(asyncio.create_task(aclose_writer(writer)))
            finally:
                self._connections.discard(owner)

    def _control_dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        if req.get("token") != self._control_token:
            return {"ok": False, "error": "unauthorized"}
        op = req.get("op")
        if op in ("ping", "health"):
            from .source_serving import control_ping_reply

            return control_ping_reply(self)
        if op == "drain":
            self._draining = True
            # Include attached sessions and active data calls in the drain count.
            busy_data = len(self._busy_connections - self._control_connections - self._attached_connections)
            return {"ok": True, "busy_sessions": self._attached + busy_data, "sessions": self.pool.size}
        if op == "undrain":
            self._draining = False
            return {"ok": True}
        if op == "shutdown":
            return {"ok": True}
        return {"ok": False, "error": f"unknown control op: {op!r}"}

    def _write_endpoint(self, port: int, token: str) -> None:
        """Publish the loopback port + token to the endpoint sidecar (owner-only)."""
        ep = _endpoint_path(self.socket_path)
        ep.write_text(json.dumps({"port": port, "token": token}), encoding="utf-8")
        # Best-effort: restrict the token file to the owner so another local user
        # can't read it (parity with the unix socket's default permissions).
        with contextlib.suppress(OSError):
            os.chmod(ep, 0o600)

    def _cleanup_endpoint(self) -> None:
        """Remove the transport's on-disk handle on clean shutdown -- but
        only if it is still genuinely **this daemon's own** handle.

        Guarded against a real hazard: this daemon's own ``socket_path`` may
        be the **fixed, client-facing handle** (any non-``--passive`` daemon
        uses it directly, never a generation-suffixed one) -- and if a
        cutover has meanwhile flipped that exact path to the newly-promoted
        generation, a naive unconditional cleanup here would destroy the
        *new* generation's handle out from under it right after commit, the
        moment this (correctly retired) old daemon finishes shutting down.

        * **POSIX** -- the flip repoints the path via a **symlink**. This
          daemon always bound a plain file/real socket, never a symlink, so
          finding one here means "someone else's flip owns this path now";
          leave it alone.
        * **Windows** -- the flip **rewrites the sidecar's content** in
          place (no symlink concept). Re-read it and compare the port: if it
          no longer matches the port *this* daemon actually bound, someone
          else's flip owns it now; leave it alone. Matches on port only
          (not token) since the port is the durable per-generation identity
          the flip carries.
        """
        if _HAS_AF_UNIX:
            target = self.socket_path
            if target.is_symlink():
                return
        else:
            target = _endpoint_path(self.socket_path)
            current = _read_endpoint(self.socket_path)
            if current is not None and current.get("port") != self._token_port:
                return
        try:
            if target.exists():
                target.unlink()
        except OSError:
            pass

    def stop(self) -> None:
        self._stop.set()

    def _ready_replacement(self) -> bool:
        return source_serving.ready_replacement(self)

    async def _sweep_loop(self) -> None:
        # Check at least twice per idle or max-lifetime window (capped at 30s)
        # so small bounds evict promptly and large ones stay cheap.
        bounds = [v for v in (self._idle_timeout, self._max_lifetime) if v > 0]
        interval = _SWEEP_INTERVAL
        if bounds:
            interval = max(0.05, min(_SWEEP_INTERVAL, min(bounds) / 2))
        try:
            while True:
                await asyncio.sleep(interval)
                if self._publish_control and await source_serving.inspect_replacement(self):
                    if not self._draining:
                        log.info("serve: ready replacement published; draining displaced owner")
                        self._draining = True
                    if self._attached == 0 and not self._busy_connections:
                        self._stop.set()
                        return
                await self.pool.sweep_idle()
                self._maybe_idle_evict()
        except asyncio.CancelledError:
            pass

    def _maybe_idle_evict(self) -> None:
        """Self-evict when idle for ``idle_timeout`` or past ``max_lifetime``."""
        now = time.monotonic()
        if (self._max_lifetime > 0 and self._attached == 0
                and not self._busy_connections and now - self._started_at >= self._max_lifetime):
            log.info("serve: reached max lifetime %.0fs; evicting host", self._max_lifetime)
            self._stop.set()
            return
        if self._idle_timeout <= 0 or self._attached > 0 or self.pool.size > 0:
            return
        if now - self._last_active > self._idle_timeout:
            log.info("serve: idle for %.0fs with no attached sessions; evicting host",
                     self._idle_timeout)
            self._stop.set()


def flip_data_handle(new_data_socket_path: str | Path, *,
                     legacy_path: str | Path | None = None,
                     expected_state: tuple[Any, ...] | None = None) -> None:
    """Atomically repoint the **fixed, client-facing** data handle at a newly
    promoted generation's real socket -- the actual "cutover" clients feel.

    Deliberately separate from the ``zdd`` control-plane routing table (which
    only the cutover orchestrator and control ops consult): every existing data
    client -- :func:`serve_socket_if_available`, the forwarder's ``attach``, one-
    shot ``call``/``materialize`` -- already re-resolves the *fixed* handle fresh
    on every invocation and needs **zero code changes** to follow a cutover,
    because that fixed handle is what this function repoints:

    * **POSIX** -- the fixed handle is a **symlink** to the real, generation-
      suffixed socket file. Repointing is ``os.symlink`` to a temp name +
      ``os.replace`` (atomic rename), so a reader never observes a missing or
      half-written link. Upgrades the very first cutover's fixed path in place
      even when it is still a plain (pre-cutover) socket file, not yet a link.
    * **Windows** -- the fixed handle has no real socket at all, only its
      ``<fixed>.endpoint`` sidecar (port + token). Repointing copies the new
      generation's own ``<new_data_socket_path>.endpoint`` content over the
      fixed sidecar, atomically (temp file + ``os.replace``).

    Called by the ``cutover`` CLI after ``CutoverOrchestrator`` commits -- never
    by the daemon itself (a promoted daemon does not know or care that it was
    promoted; it just keeps answering requests on the socket it already bound).
    """
    from .ipc import default_socket_path
    fixed = Path(legacy_path) if legacy_path is not None else default_socket_path()
    new_path = Path(new_data_socket_path)
    fixed.parent.mkdir(parents=True, exist_ok=True)

    def check_destination() -> None:
        if expected_state is not None:
            from .cutover import ControlError, source_handle_state

            actual = source_handle_state(fixed)
            if actual != expected_state and actual[0] != "absent":
                raise ControlError("MCP data handle changed before source publication")

    if _HAS_AF_UNIX:
        tmp_link = fixed.with_name(fixed.name + f".tmp-{os.getpid()}")
        with contextlib.suppress(OSError):
            tmp_link.unlink()
        os.symlink(new_path, tmp_link)
        try:
            check_destination()
            os.replace(tmp_link, fixed)
        finally:
            tmp_link.unlink(missing_ok=True)
        return
    new_ep = _endpoint_path(new_path)
    fixed_ep = _endpoint_path(fixed)
    data = new_ep.read_text(encoding="utf-8")
    tmp_ep = fixed_ep.with_name(fixed_ep.name + f".tmp-{os.getpid()}")
    tmp_ep.write_text(data, encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(tmp_ep, 0o600)
    try:
        check_destination()
        os.replace(tmp_ep, fixed_ep)
    finally:
        tmp_ep.unlink(missing_ok=True)
