"""The Session Host: owns one Copilot ``--acp`` child and serves a reattachable
endpoint, relaying ACP frames 1:1 with a seq/ack control channel.

Asyncio-based to match agent-bridge. The host is intentionally child-agnostic:
it accepts any object satisfying :class:`ChildProcess` (a real
``asyncio.subprocess.Process`` does), so it is unit-testable in-process with a
fake child and has no hard dependency on the spawn path.

Frame identity: ACP over stdio is newline-delimited JSON-RPC, so each
newline-terminated line from the child's stdout is one frame. The host assigns a
**monotonic sequence** it never renumbers -- that stable sequence is what lets a
reattaching frontend (or a cold frontend rebuild) preserve delivery-cursor
identity (Phase 3 anchors event IDs to it).
"""

from __future__ import annotations

from agent_procutil.daemon_instances import admit_daemon_instance

import asyncio
import contextlib
import json
import logging
import os
from pathlib import Path
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ..session_preferences import MAX_RECEIPT_BYTES, validate_receipt

from . import host_auth
from . import host_shutdown
from . import osutil
from . import protocol as proto
from .protocol import AcpFrontProtocol, Front, ReplayWindow, StreamFront as _Front
from .host_custody import boot_id, process_start_ticks
from .host_peer import _peer_uid

if TYPE_CHECKING:
    from agent_procutil.daemon_instances import DaemonInstanceGuard

    from .acp_boundary import AcpWireBoundary

log = logging.getLogger("agent-bridge.session-host")

# Indirection seam for a v1 Host's in-host child reap tree-kill (dotfiles #911). Bound
# to osutil.kill_pid; kept as a module attribute so tests can stub *only* the
# in-host reap without touching the session-manager's own osutil.kill_pid reap.
_tree_kill = osutil.kill_pid


@runtime_checkable
class ChildProcess(Protocol):
    """The subset of ``asyncio.subprocess.Process`` the host relies on."""

    stdin: asyncio.StreamWriter | None
    stdout: asyncio.StreamReader | None

    @property
    def pid(self) -> int | None: ...

    @property
    def returncode(self) -> int | None: ...

    async def wait(self) -> int: ...


class SessionHost:
    """Owns a child + its pipes; serves a reattachable 1:1-ACP endpoint.

    The host keeps reading and buffering child frames whether or not a frontend
    is attached -- child progress is decoupled from frontend presence, which is
    the entire point. Buffered frames past the durable ``ack`` cursor are
    retained so a reattaching frontend resumes with no gap and no re-stream.
    """

    def __init__(self, child: ChildProcess, *, nonce: str = "",
                 unexpected_reap_seconds: float = 60.0,
                 active_reap_seconds: float = 0.0,
                 on_child_exit: Callable[[int], None] | None = None,
                 preference_receipt: dict[str, Any] | None = None,
                 lifetime_policy: str = "legacy",
                 v2_auth: host_auth.HostAuth | None = None,
                 replay_window: ReplayWindow | None = None,
                 drain_complete: Callable[[], None] | None = None,
                 v2_additional_children: tuple[asyncio.subprocess.Process, ...] = (),
                 local_child_drain: Callable[[], Awaitable[None]] | None = None) -> None:
        if lifetime_policy not in {"legacy", "acp", "cli"}:
            raise ValueError("Unsupported Session Host lifetime policy")
        if v2_auth is not None and (not isinstance(v2_auth, host_auth.HostAuth) or nonce):
            raise ValueError("A v2 Session Host takes a HostAuth and no v1 connect nonce")
        if v2_additional_children and v2_auth is None:
            raise ValueError("Additional held children require v2 shutdown")
        if lifetime_policy == "cli" and not callable(getattr(child, "terminate", None)):
            raise ValueError("CLI lifetime requires its exact native termination owner")
        self._lifetime_policy = lifetime_policy
        self._child = child
        self.local_child_drain = local_child_drain
        self._inspection_generation = secrets.token_hex(16)
        self._last_child_frame_at: float | None = None
        self._preference_receipt = validate_receipt(preference_receipt, child.pid or 0)
        self._nonce = nonce or ""
        # v2 connection authentication (host_auth). When set, every connection
        # must complete the challenge-response; v1 PING/ATTACH and the private
        # attachment are refused.
        self._v2_auth = v2_auth
        self._preauth = 0
        self._v2_start_ticks = process_start_ticks(os.getpid()) if v2_auth else ""
        self._v2_boot_id = boot_id() if v2_auth else ""
        self._frames: dict[int, bytes] = {}
        self._replay_window = replay_window
        self._max_seq = 0
        self._ack_cursor = 0
        self._front: Front | None = None
        self._attachment_epoch = 0
        self._private_attachment: Any = None
        self._private_acp_boundary: AcpWireBoundary | None = None
        self._child_exit: int | None = None
        self._on_child_exit = on_child_exit
        self._child_done = asyncio.Event()
        self._server: asyncio.base_events.Server | None = None
        self._reader_task: asyncio.Task[None] | None = None
        self._closing = False
        # False once v2 shutdown starts: no new connections, but an attached
        # front stays to receive copilot's final frames.
        self._accepting = True
        self._lifecycle_lock = asyncio.Lock()
        self._instance_guard: DaemonInstanceGuard | None = None
        self._close_task: asyncio.Task[None] | None = None
        self._connections: dict[asyncio.Task[None], asyncio.StreamWriter] = {}
        # Auto-reap of an idle child once the front is lost (#51). The front
        # continuously reports whether the child is REAPABLE (its turn completed
        # with no active background tasks) via STATUS, and signals a *graceful*
        # disconnect via DETACH. When the front is lost:
        #   * graceful (DETACH) + reapable -> reap PROMPTLY;
        #   * unexpected (bare EOF) + last-known reapable -> reap after this grace
        #     window (a reattach cancels it);
        #   * not reapable (mid-turn / active background work) -> stay alive so a
        #     reattach can resume the turn -- never reap inadvertently (goal 1).
        # 0 disables the unexpected-grace self-reap (the graceful path still acts).
        self._unexpected_reap_seconds = unexpected_reap_seconds
        # Bounded keep-alive for an ACTIVE (non-reapable, mid-turn / active
        # background work) child after the front is lost (#145). Unlike the
        # unexpected-idle grace above -- which only frees an already-idle child
        # -- this holds a child that is still mid-work so a reconnecting front
        # can resume the in-flight turn/tool call. The hold is progress-aware:
        # each window that sees new child frames re-arms (a task in progress is
        # never killed mid-flight); the child is let go only after a full window
        # with no output and no reattach (the session stays resumable from disk
        # + worktree). This is the operator's "keep the task alive after a sever"
        # bound. 0 disables (the legacy behavior: an active front-less child
        # lives until its own stop). A reattach cancels it.
        self._active_reap_seconds = active_reap_seconds
        self._last_reapable = False
        self._graceful_detach = False
        self._reap_timer: asyncio.TimerHandle | None = None
        self._active_reap_timer: asyncio.TimerHandle | None = None
        # The child-frame high-water mark captured when the active-hold timer was
        # armed. If the child has produced new frames since (``_max_seq`` moved),
        # a task is still actively streaming work, so the hold is *re-armed*
        # rather than the child killed mid-task -- we only reclaim a front-less
        # active child once it has gone quiet for a full window (wedged/idle, no
        # task in progress). This keeps a genuinely-working severed child alive
        # to its natural boundary using only the host's frame-agnostic progress
        # signal, never parsing ACP frames.
        self._active_reap_since_seq = 0
        # Protocol-aware turn state (observational only -- see ``_observe_frame``).
        # The set of ``session/prompt`` JSON-RPC request ids the host has seen
        # written toward the child but not yet answered; non-empty == a turn is
        # genuinely in flight. Used ONLY to make front-less reap decisions
        # turn-boundary-accurate -- so a long turn that falls *silent* (a slow
        # test emitting no output) is held as in-progress rather than mistaken
        # for idle. Frames are still relayed verbatim; this never gates, rewrites
        # or drops them, and any unparseable/unknown frame leaves the state
        # unchanged (fail-safe: uncertainty biases toward "in a turn" -> hold).
        self._inflight_prompt_ids: set[object] = set()
        # Per-direction NDJSON carry: the bridge relays client->agent bytes in
        # bounded chunks that can split one JSON-RPC line, so a partial tail is
        # held until its newline (mirroring the child's own line framing).
        self._observe_carry: dict[bool, list[bytes]] = {True: [], False: []}
        self._observe_carry_bytes: dict[bool, int] = {True: 0, False: 0}
        self._observe_discarding: dict[bool, bool] = {True: False, False: False}
        # Latched False once a line could not be classified because it exceeded
        # the framing bound; a prompt may then be unaccounted for, so the turn
        # is held as in flight and inspections report idle evidence unreliable.
        self._turn_tracking_reliable = True
        self._self_reap_task: asyncio.Task[None] | None = None
        # v2 only: the single shutdown routine (design section 7.1).
        self._shutdown = host_shutdown.Shutdown(
            child, stop_accepting=self._stop_accepting,
            terminate=self._terminate_child, drain_complete=drain_complete,
            additional_children=v2_additional_children,
        ) if v2_auth is not None else None
        self._shutdown_watch: asyncio.Task[None] | None = None

    @property
    def v2(self) -> bool:
        return self._shutdown is not None

    @property
    def v2_shutdown(self) -> host_shutdown.Shutdown | None:
        return self._shutdown

    @property
    def max_seq(self) -> int:
        return self._max_seq

    @property
    def ack_cursor(self) -> int:
        return self._ack_cursor

    @property
    def buffered_seqs(self) -> list[int]:
        return sorted(self._frames)

    @property
    def child_pid(self) -> int | None:
        return self._child.pid

    @property
    def child_alive(self) -> bool:
        return self._child.returncode is None

    @property
    def child_exit_code(self) -> int | None:
        return self._child_exit

    @property
    def closing(self) -> bool:
        return self._closing

    @property
    def instance_id(self) -> str | None:
        """The existing daemon registration that admitted this Host."""
        return self._instance_guard.receipt.instance_id if self._instance_guard is not None else None

    def publish_state_file(self, path: str | os.PathLike[str]) -> None:
        """Publish the state locator through this Host's existing process registration."""
        from agent_procutil.daemon_observation import publish_file_observation

        if self._instance_guard is None:
            raise RuntimeError("Host is not admitted")
        publish_file_observation(self._instance_guard.receipt, "session_host_state", Path(path))

    async def _reader_loop(self) -> None:
        if self._shutdown is None:
            try:
                await self._forward_child()
            except asyncio.CancelledError:
                if self._replay_window is None or not self._replay_window.expired:
                    raise
                log.warning("Session Host output drain incomplete")
                await proto.finish_expired_read(self._child, self._record_exit, lambda: self._front)
            finally:
                if self._replay_window is not None:
                    self._replay_window.finish()
            return
        # Shutdown is finished only once the final frames are relayed.
        with self._shutdown.forwarding():
            try:
                await self._forward_child()
            except Exception:
                log.warning("Session Host child reader failed", exc_info=True)
                await self._shutdown.reader_failed(self._child.stdout, self._relay_exit)

    async def _forward_child(self) -> None:
        stdout = self._child.stdout
        assert stdout is not None
        while True:
            if self._replay_window is not None:
                await self._replay_window.wait_for_space(lambda: self.child_alive, stdout.at_eof)
            line = await stdout.readline()
            if not line:
                break
            self._max_seq += 1
            self._last_child_frame_at = time.monotonic()
            self._frames[self._max_seq] = line
            if self._replay_window is not None:
                self._replay_window.record(len(line))
            if self._private_acp_boundary is not None:
                self._private_acp_boundary.observe(line, to_child=False)
            # Observe (never gate) the agent->client frame for turn state.
            self._observe_frame(line, to_child=False)
            front = self._front
            if front is not None and not front.closed:
                await self._flush_front(front)
        if self._shutdown is not None:
            await self._shutdown.follow_exit(self._relay_exit)
            return
        try:
            code = await self._child.wait()
        except ProcessLookupError:
            code = -1
        await self._relay_exit(code)

    def _record_exit(self, code: int) -> None:
        if self._child_done.is_set():
            return
        self._child_exit = code
        self._child_done.set()
        if self._on_child_exit is not None:
            try:
                self._on_child_exit(self._child_exit)
            except Exception:
                log.warning("failed to publish child exit state", exc_info=True)

    async def _relay_exit(self, code: int) -> None:
        front = self._front
        if front is not None and front.replay_ready and not front.closed:
            await self._flush_front(front)
        if self._replay_window is not None:
            self._replay_window.finish()
        self._record_exit(code)
        if (front := self._front) is not None and front.replay_ready and not front.closed:
            terminal = self._safe_send(front, proto.MsgType.LIVENESS, proto.pack_liveness(False, self._child_exit or 0))
            await (self._replay_window.send_terminal(front, terminal) if self._replay_window is not None else terminal)

    def _accept_front(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self._closing or not self._accepting:
            writer.close()
            return
        task = asyncio.create_task(self._run_front(reader, writer))
        self._connections[task] = writer
        task.add_done_callback(self._front_done)

    def _front_done(self, task: asyncio.Task[None]) -> None:
        # A front's failure ends only that connection, never the Host.
        self._connections.pop(task, None)
        if not task.cancelled() and task.exception() is not None:
            log.warning("Session Host front failed", exc_info=task.exception())

    async def _run_front(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        tasks = []
        async def disconnected() -> None:
            await asyncio.shield(writer.wait_closed())

        try:
            if self._lifetime_policy != "legacy":
                tasks = [
                    asyncio.create_task(self._handle_front(reader, writer)),
                    asyncio.create_task(disconnected()),
                ]
                done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    await task
            else:
                await self._handle_front(reader, writer)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 2)
            except (OSError, ConnectionError, asyncio.TimeoutError):
                writer.transport.abort()

    async def _flush_front(self, front: Front) -> None:
        """Send every buffered frame the front is still owed, in order.

        Idempotent and re-entrant-safe: both the reader loop (new frame) and the
        attach handshake (replay) call it; the per-front lock serializes sends
        and ``next_seq`` guarantees no gap and no duplicate.
        """
        async with front.send_lock:
            while not front.closed:
                seq = front.next_seq
                data = self._frames.get(seq)
                if data is None:
                    if seq > self._max_seq:
                        return  # nothing more buffered yet
                    front.next_seq = seq + 1  # trimmed below ack; skip
                    continue
                try:
                    await front.channel.send(proto.MsgType.FRAME, proto.pack_frame(seq, data))
                except (OSError, ConnectionError):
                    front.closed = True
                    return
                front.next_seq = seq + 1

    async def _safe_send(self, front: Front, mtype: proto.MsgType,
                         payload: bytes) -> None:
        async with front.send_lock:
            if front.closed:
                return
            try:
                await front.channel.send(mtype, payload)
            except (OSError, ConnectionError):
                front.closed = True

    async def _handle_front(self, reader: asyncio.StreamReader,
                            writer: asyncio.StreamWriter) -> None:
        if self._v2_auth is not None:
            await self._handle_front_v2(reader, writer, self._v2_auth)
            return
        if self._private_attachment is not None:
            from zdd.private_protocol import PrivateIPCError

            try:
                ticket = await self._private_attachment.read_ticket(reader)
                front = await self._private_attachment.prepare_stream(reader, writer, ticket)
                await self._serve_front(front)
            except PrivateIPCError:
                log.warning("Private Session Host attachment refused")
            finally:
                writer.close()
            return
        try:
            await self._handle_front_v1(_Front(reader, writer))
        except proto.ProtocolError:
            log.warning("malformed frontend attachment; rejecting")

    async def serve_upgraded_front(self, front: Front) -> None:
        """Run a v1 front after its HTTP upgrade, never bypassing native custody."""
        if self._v2_auth is None and self._private_attachment is None and self._lifetime_policy == "acp":
            await self._handle_front_v1(front)

    async def _handle_front_v1(self, front: Front) -> None:
        first = await front.channel.receive()
        if self._closing or not self._accepting:
            return
        if first is not None and first[0] == proto.MsgType.PING:
            from .inspection import CONTRACT, encode, request

            inspection_nonce = request(first[1], self._nonce)
            if inspection_nonce is not None:
                await front.channel.send(proto.MsgType.PONG, encode({
                    "contract": CONTRACT, "version": 1, "nonce": inspection_nonce,
                    **self._inspection_snapshot(),
                }))
            return
        if first is None or first[0] != proto.MsgType.ATTACH:
            log.warning("frontend did not present ATTACH; rejecting")
            return
        if len(first[1]) < 8:
            log.warning("frontend presented a truncated ATTACH cursor; rejecting")
            return
        last_acked, nonce = proto.unpack_attach(first[1])
        # Connect-auth: a host launched with a nonce refuses any front that does
        # not present the matching token (defense-in-depth against a same-user
        # process dialing the loopback/forwarded port). An unsecured host (no
        # nonce configured) accepts all, preserving legacy behavior.
        if self._nonce and nonce.decode("utf-8", "replace") != self._nonce:
            log.warning("frontend presented an invalid connect nonce; rejecting")
            return
        await self._admit_front(front, last_acked)

    def _inspection_snapshot(self) -> dict[str, Any]:
        return {
            "host_pid": os.getpid(), "host_generation": self._inspection_generation,
            "child_pid": self._child.pid or 0, "child_alive": self.child_alive,
            "turn_in_flight": self._turn_in_flight,
            "turn_tracking_reliable": self._turn_tracking_reliable,
            "max_seq": self._max_seq, "frontend_ack": self._ack_cursor,
            "last_child_frame_age_s": (
                max(0.0, time.monotonic() - self._last_child_frame_at)
                if self._last_child_frame_at is not None else None
            ),
            "buffer_depth": len(self._frames),
        }

    async def _handle_front_v2(self, reader: asyncio.StreamReader,
                               writer: asyncio.StreamWriter,
                               auth: host_auth.HostAuth) -> None:
        sockname = writer.get_extra_info("sockname")
        own_uid = os.getuid() if hasattr(os, "getuid") else None
        peer_uid = _peer_uid(sockname, writer.get_extra_info("peername"))
        if own_uid is not None and peer_uid is not None and peer_uid != own_uid:
            log.warning("frontend connection owned by another user; rejecting")
            writer.close()
            return
        if self._preauth >= host_auth.MAX_PREAUTH:
            log.warning("too many unauthenticated frontend connections; rejecting")
            writer.close()
            return
        shutdown = self._shutdown
        assert shutdown is not None
        # A connection that may still ask to terminate holds shutdown open.
        with shutdown.hold():
            self._preauth += 1
            try:
                ident = host_auth.HostIdentity(
                    port=sockname[1] if isinstance(sockname, tuple) else 0,
                    host_pid=os.getpid(), host_start_ticks=self._v2_start_ticks,
                    boot_id=self._v2_boot_id, host_generation=self._inspection_generation,
                )
                session = await asyncio.wait_for(
                    host_auth.serve_handshake_session(reader, writer, auth, ident),
                    host_auth.PREAUTH_DEADLINE_S,
                )
            except (TimeoutError, asyncio.TimeoutError, host_auth.HandshakeError,
                    proto.ProtocolError, OSError, ConnectionError, ValueError, TypeError):
                log.warning("frontend failed the v2 handshake; rejecting")
                writer.close()
                return
            finally:
                self._preauth -= 1
            if session.purpose == "terminate":
                await shutdown.acknowledge(writer, session, auth)
                return
        purpose, last_acked = session.purpose, session.last_acked
        if purpose == "inspect":
            from .inspection import CONTRACT, encode

            with contextlib.suppress(OSError, ConnectionError):
                await proto.write_message(writer, proto.MsgType.PONG, encode({
                    "contract": CONTRACT, "version": host_auth.VERSION,
                    "launch_id": auth.launch_id, **self._inspection_snapshot(),
                    "host_start_ticks": ident.host_start_ticks,
                    "boot_id": ident.boot_id, "port": ident.port,
                }))
            return
        if purpose == "attach" and last_acked is not None and self._accepting:
            await self._admit_front(_Front(reader, writer), last_acked)
            return
        writer.close()

    async def _admit_front(self, front: Front, last_acked: int) -> None:
        # Only a validated attachment may displace the current front or change
        # child lifetime state. Keep this transition synchronous until publication.
        old = self._front
        if old is not None and not old.closed:
            if self._lifetime_policy != "legacy":
                return
            old.closed = True
            with contextlib.suppress(Exception):
                old.close()
        if self._lifetime_policy != "legacy" and last_acked > self._max_seq:
            return
        self._cancel_reap_timer()
        self._graceful_detach = False
        self._on_ack(last_acked)
        front.next_seq = self._ack_cursor + 1
        self._front = front
        self._attachment_epoch += 1
        await self._serve_front(front)

    async def _serve_front(self, front: Front) -> None:
        writes = proto.ChildWritePump(self._on_write) if self._replay_window is not None else None
        try:
            await self._safe_send(
                front, proto.MsgType.HELLO,
                proto.pack_u64(self._max_seq) + proto.pack_u64(self._child.pid or 0)
                + (json.dumps(self._preference_receipt).encode("utf-8")[:MAX_RECEIPT_BYTES]
                   if self._preference_receipt is not None else b""),
            )
            await self._flush_front(front)
            front.replay_ready = True
            if self._replay_window is not None and self._replay_window.expired:
                await proto.report_expired_drain(front, self._child_exit)
                return
            if self._child_done.is_set():
                await self._safe_send(front, proto.MsgType.LIVENESS,
                                      proto.pack_liveness(False, self._child_exit or 0))
            while not self._closing and not front.closed:
                msg = await front.channel.receive()
                if msg is None or front.closed or self._front is not front:
                    break  # front detached; child keeps running
                mtype, payload = msg
                if mtype == proto.MsgType.ACK:
                    self._on_ack(proto.unpack_u64(payload))
                elif mtype == proto.MsgType.WRITE:
                    if writes is None:
                        await self._on_write(payload)
                    else:
                        await writes.submit(payload)
                elif mtype == proto.MsgType.STATUS:
                    self._last_reapable = proto.unpack_flag(payload)
                elif mtype == proto.MsgType.DETACH:
                    mtype = await writes.settle_detach(front, self._on_ack) if writes and not front.discard_writes_on_detach else mtype
                    if mtype != proto.MsgType.TERMINATE:
                        self._graceful_detach = mtype == proto.MsgType.DETACH
                        self._last_reapable = self._graceful_detach and proto.unpack_flag(payload)
                        break
                if mtype == proto.MsgType.TERMINATE:
                    if self._shutdown is not None:
                        # A v2 front stays for copilot's final frames.
                        self._shutdown.start()
                        continue
                    if self._replay_window is not None:
                        self._replay_window.begin_stop(self._reader_task)
                    await self._terminate_child()
                    if self._lifetime_policy == "legacy":
                        break
        except proto.ProtocolError:
            log.warning("protocol error from frontend; dropping connection")
        finally:
            try:
                if writes is not None:
                    await writes.close()
            finally:
                front.closed = True
                if self._front is front:
                    self._front = None
                    self._on_front_lost()
                with contextlib.suppress(Exception):
                    front.close()

    def _on_ack(self, seq: int) -> None:
        if self._lifetime_policy != "legacy" and seq > self._max_seq:
            return
        self._ack_cursor = max(self._ack_cursor, seq)
        # Trim durably-acked frames from the buffer.
        for s in [s for s in self._frames if s <= self._ack_cursor]:
            line = self._frames.pop(s)
            if self._replay_window is not None:
                self._replay_window.discard(len(line))

    async def _on_write(self, payload: bytes) -> None:
        # Observe (never gate) the client->agent frame for turn state, then relay
        # the bytes verbatim.
        self._observe_frame(payload, to_child=True)
        if self._private_acp_boundary is not None:
            self._private_acp_boundary.observe(payload, to_child=True)
        stdin = self._child.stdin
        if stdin is None:
            if self._private_acp_boundary is not None:
                self._private_acp_boundary.invalidate()
            return
        try:
            stdin.write(payload)
            await stdin.drain()
        except asyncio.CancelledError:
            if self._private_acp_boundary is not None:
                self._private_acp_boundary.invalidate()
            raise
        except (OSError, ConnectionError):
            if self._private_acp_boundary is not None:
                self._private_acp_boundary.invalidate()
            log.warning("failed to relay WRITE to child stdin")

    # -- protocol-aware turn state (observational; never gates the relay) ---
    _PROMPT_METHOD = "session/prompt"

    @property
    def _turn_in_flight(self) -> bool:
        """True while a ``session/prompt`` request is unanswered, or while turn
        tracking is unreliable (fail-safe: an unaccounted prompt holds)."""
        return bool(self._inflight_prompt_ids) or not self._turn_tracking_reliable

    def _observe_frame(self, raw: bytes, *, to_child: bool) -> bool:
        """Best-effort, tolerant peek at relayed ACP bytes to track whether a
        ``session/prompt`` turn is in flight. Returns True iff these bytes closed
        the last outstanding turn (a boundary was just reached).

        Bytes are reassembled into newline-delimited lines per direction, so a
        frame split across relay chunks is classified once complete. A line
        longer than the framing bound cannot be classified; tracking is then
        latched unreliable and the turn held (never inferred idle).

        Future-compatible by construction: it keys only off JSON-RPC structural
        invariants (a request carries ``method`` + ``id``; a response carries
        ``id`` + ``result``/``error`` and no ``method``) plus the stable
        ``session/prompt`` method name, and silently ignores complete lines it
        cannot classify -- notifications, unknown methods, batch arrays or
        non-JSON. It never raises and never mutates the frame; the caller relays
        the bytes verbatim regardless.
        """
        was_in_turn = self._turn_in_flight
        carry = self._observe_carry[to_child]
        start = 0
        while True:
            end = raw.find(b"\n", start)
            if end < 0:
                break
            piece = raw[start:end]
            start = end + 1
            if self._observe_discarding[to_child]:
                self._observe_discarding[to_child] = False
                continue
            size = self._observe_carry_bytes[to_child] + len(piece)
            if carry:
                carry.append(piece)
                piece = b"".join(carry) if size <= proto.MAX_MESSAGE_BYTES else b""
                carry.clear()
                self._observe_carry_bytes[to_child] = 0
            if size > proto.MAX_MESSAGE_BYTES:
                self._lose_turn_tracking()
                continue
            self._observe_line(piece, to_child=to_child)
        tail = raw[start:]
        if tail and not self._observe_discarding[to_child]:
            size = self._observe_carry_bytes[to_child] + len(tail)
            if size > proto.MAX_MESSAGE_BYTES:
                carry.clear()
                self._observe_carry_bytes[to_child] = 0
                self._observe_discarding[to_child] = True
                self._lose_turn_tracking()
            else:
                carry.append(tail)
                self._observe_carry_bytes[to_child] = size
        return was_in_turn and not self._turn_in_flight

    def _lose_turn_tracking(self) -> None:
        if self._turn_tracking_reliable:
            log.warning("ACP line exceeds the turn-tracking bound; holding turn state")
        self._turn_tracking_reliable = False

    def _observe_line(self, line: bytes, *, to_child: bool) -> None:
        line = line.strip()
        if not line:
            return
        try:
            msg = json.loads(line)
        except (ValueError, TypeError, RecursionError):
            return
        if not isinstance(msg, dict):
            return
        mid = msg.get("id")
        if mid is None:
            return
        if to_child:
            # client -> agent: a prompt REQUEST opens a turn.
            if msg.get("method") == self._PROMPT_METHOD:
                try:
                    self._inflight_prompt_ids.add(mid)
                except TypeError:
                    pass  # unhashable id -- ignore (fail-safe)
        elif "method" not in msg and ("result" in msg or "error" in msg):
            # agent -> client: a RESPONSE to a tracked prompt closes it.
            try:
                self._inflight_prompt_ids.discard(mid)
            except TypeError:
                pass

    async def _terminate_child(self) -> None:
        """Explicit, sanctioned reap (goal 1's only allowed termination path)."""
        if self.local_child_drain is not None:
            await self.local_child_drain()
            return
        rc = self._child.returncode
        if rc is not None:
            return
        proc = self._child
        terminate = getattr(proc, "terminate", None)
        if self._lifetime_policy == "cli" and callable(terminate):
            await terminate()
            return
        # v1: tree-kill, not just the copilot pid: copilot spawns MCP-bridge
        # (agent_mcp) and sub-agent processes as descendants, and a bare
        # proc.kill() reaps only copilot and leaves that subtree orphaned to
        # accumulate as stale daemons (dotfiles #911). osutil.kill_pid collects
        # the whole tree (taskkill /T on Windows, /proc walk on POSIX). Called
        # via the module attribute so tests can stub it.
        # v2 never takes that census: a descendant reaped after it is listed
        # can have its PID reused before the signal. The subreaper drain
        # kills the descendants instead, by the PIDs of the Host's own
        # unreaped children, which cannot be reassigned.
        pid = self._child.pid
        if pid and self._shutdown is None:
            try:
                _tree_kill(int(pid), force=True)
            except Exception:  # noqa: S110 -- reaping is best-effort
                pass
        # Kill copilot through its retained process object, which polls the
        # PID and skips the signal once copilot has exited or been reaped.
        # This also settles the asyncio transport's returncode/bookkeeping.
        killer = getattr(proc, "kill", None)
        if callable(killer):
            try:
                proc.kill()  # type: ignore[attr-defined]
            except (ProcessLookupError, OSError):
                pass

    # -- front-lost auto-reap (#51) ----------------------------------------
    def _on_front_lost(self) -> None:
        """Decide the child's fate when the front connection ends.

        Called from the front handler's ``finally``. Never reaps a non-reapable
        (mid-turn / active-background-work) child, nor one whose front is still
        present (a displacing reattach already cleared these); such a child stays
        alive so a reattach resumes it. Otherwise:

        * a **graceful** detach (DETACH seen) reaps a reapable child at once;
        * an **unexpected** drop (bare EOF) arms a grace-window timer so a quick
          reattach still wins, and only then reaps.

        An **active** (non-reapable) child is never freed by the paths above; if
        an ``active_reap_seconds`` bound is set it instead arms a longer hold
        timer so a reconnecting front can resume the in-flight turn. That hold is
        **turn-aware**: while a ``session/prompt`` turn is genuinely in flight
        (protocol-observed) the child is held regardless of output silence -- a
        long, quiet turn is never killed mid-task. With no turn in flight the
        hold is progress-aware -- it re-arms while frames still stream (e.g. a
        background sub-agent working) and lets the child go only after a full
        window with no output and no reattach (idle, resumable).
        """
        if self._lifetime_policy != "legacy":
            return
        # Once v2 shutdown has started it owns the child.
        if self._closing or not self._accepting or self._front is not None:
            return
        if not self.child_alive:
            return
        if self._last_reapable:
            if self._graceful_detach:
                self._schedule_self_reap("graceful detach + idle child")
            elif self._unexpected_reap_seconds > 0:
                self._arm_reap_timer()
        elif self._active_reap_seconds > 0:
            self._arm_active_reap_timer()

    def _arm_reap_timer(self) -> None:
        self._cancel_reap_timer()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._reap_timer = loop.call_later(
            self._unexpected_reap_seconds, self._on_reap_timer,
        )

    def _cancel_reap_timer(self) -> None:
        if self._reap_timer is not None:
            self._reap_timer.cancel()
            self._reap_timer = None
        if self._active_reap_timer is not None:
            self._active_reap_timer.cancel()
            self._active_reap_timer = None

    def _arm_active_reap_timer(self) -> None:
        """Arm the bounded, progress-aware hold for an active, front-less child
        (#145). Captures the current frame high-water mark so the timer can tell
        whether the child produced work during the window (re-arm) or went quiet
        (reclaim)."""
        self._cancel_reap_timer()
        self._active_reap_since_seq = self._max_seq
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._active_reap_timer = loop.call_later(
            self._active_reap_seconds, self._on_active_reap_timer,
        )

    def _on_active_reap_timer(self) -> None:
        self._active_reap_timer = None
        # A reattach (front present) or the child exiting on its own vetoes the
        # reap.
        if self._closing or self._front is not None:
            return
        if not self.child_alive:
            return
        # A genuinely in-flight prompt turn is protected regardless of output:
        # a long turn that falls silent (a slow test with no stdout) must never
        # be reaped mid-task. Hold by re-arming; the turn's completion (observed
        # as the prompt response -> boundary) or a reattach reclaims it.
        if self._turn_in_flight:
            self._arm_active_reap_timer()
            return
        # No turn in flight. Reclaim only if the child produced nothing during
        # the window (quiet + idle -> safe, resumable). Any output -- e.g. a
        # background sub-agent still emitting -- re-arms rather than reaping.
        if self._max_seq > self._active_reap_since_seq:
            self._arm_active_reap_timer()
            return
        self._schedule_self_reap(
            f"unexpected disconnect + idle child quiet for "
            f"{self._active_reap_seconds:.0f}s with no reattach"
        )

    def _on_reap_timer(self) -> None:
        self._reap_timer = None
        # Re-check every precondition at fire time: a reattach (front present),
        # a new turn (reapable cleared), or the child already exiting all veto.
        if self._closing or self._front is not None:
            return
        if not self.child_alive or not self._last_reapable:
            return
        self._schedule_self_reap(
            f"unexpected disconnect + idle child ({self._unexpected_reap_seconds:.0f}s)"
        )

    def _schedule_self_reap(self, reason: str) -> None:
        if self._self_reap_task is not None and not self._self_reap_task.done():
            return
        self._self_reap_task = asyncio.create_task(self._self_reap(reason))

    async def _self_reap(self, reason: str) -> None:
        """Kill the idle child and stop serving so the host process exits.

        The STOPPED session is resumable from persisted state + worktree (a fresh
        child + ``load_session`` replay), so freeing an idle child here loses
        nothing -- it only reclaims the ~memory the detached host was pinning.
        """
        log.info("Session host self-reaping (child pid=%s): %s",
                 self._child.pid, reason)
        if self._shutdown is not None:
            await self._shutdown.run()
            await self._shutdown.finished.wait()
        else:
            await self._terminate_child()
        await self.close()

    # -- lifecycle ---------------------------------------------------------
    async def serve(self, host: str = "127.0.0.1", port: int = 0) -> int:
        """Start serving and return the port; retain admission until close completes."""
        guard = admit_daemon_instance(
            "agent-bridge-session-host", source=__file__, purpose="production",
        )
        try:
            async with self._lifecycle_lock:
                if self._closing or self._instance_guard is not None:
                    raise RuntimeError("Session Host is already serving or closed")
                self._instance_guard = guard
                if self._lifetime_policy != "legacy":
                    loop = asyncio.get_running_loop()
                    self._server = await loop.create_server(
                        lambda: AcpFrontProtocol(
                            asyncio.StreamReader(limit=proto.MAX_MESSAGE_BYTES),
                            self._accept_front,
                        ),
                        host, port, start_serving=False,
                    )
                else:
                    self._server = await asyncio.start_server(
                        self._accept_front, host, port, limit=proto.MAX_MESSAGE_BYTES,
                        start_serving=False,
                    )
                self._reader_task = asyncio.create_task(self._reader_loop())
                if self._shutdown is not None:
                    self._shutdown_watch = asyncio.create_task(self._shutdown.watch())
                    self._shutdown.supervise(self._reader_task, "reader")
                    self._shutdown.supervise(self._shutdown_watch, "watch")
                elif self._replay_window is not None:
                    self._shutdown_watch = asyncio.create_task(
                        self._replay_window.watch_child_exit(self._reader_task, lambda: self.child_alive),
                    )
                await self._server.start_serving()
                return int(self._server.sockets[0].getsockname()[1])
        except BaseException:
            if self._instance_guard is guard:
                await self.close()
            else:
                guard.close()
            raise

    async def serve_forever(self) -> None:
        assert self._server is not None
        if self._shutdown is not None:
            # Shutdown closes the server; serving ends when shutdown has.
            await self._shutdown.finished.wait()
            return
        async with self._server:
            await self._server.serve_forever()

    async def wait_child(self) -> None:
        """Wait until final child frames and terminal liveness have been relayed.

        A v2 Host instead waits until its shutdown has finished, including
        every ``X`` it owes a ``terminate`` connection.
        """
        if self._shutdown is not None:
            await self._shutdown.finished.wait()
            return
        assert self._reader_task is not None
        await asyncio.shield(self._reader_task)

    async def shutdown(self) -> tuple[str, int]:
        """Run the v2 shutdown routine once; return ``(status, remaining)``."""
        if self._shutdown is None:
            raise RuntimeError("Only a v2 Session Host has the shutdown routine")
        return await self._shutdown.run()

    def _stop_accepting(self) -> None:
        self._accepting = False
        self._cancel_reap_timer()
        if self._server is not None:
            self._server.close()

    async def close(self) -> None:
        if self._close_task is None:
            self._closing = True
            self._close_task = asyncio.create_task(self._close(asyncio.current_task()))
        await asyncio.shield(self._close_task)

    async def _close(self, caller: asyncio.Task[Any] | None) -> None:
        async with self._lifecycle_lock:
            self._cancel_reap_timer()
            if self._private_attachment is not None:
                self._private_attachment.close()
            if self._server is not None:
                self._server.close()
            for writer in tuple(self._connections.values()):
                writer.close()
            tasks: set[asyncio.Future[Any]] = set(self._connections)
            tasks.update(task for task in (
                self._reader_task, self._self_reap_task, self._shutdown_watch,
            ) if task is not None)
            if self._shutdown is not None:
                tasks.update(self._shutdown.cancel())
            if caller is not None and caller is self._self_reap_task:
                tasks.discard(caller)
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if self._server is not None:
                await self._server.wait_closed()
            if self._instance_guard is not None:
                self._instance_guard.close()
                self._instance_guard = None
