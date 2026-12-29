"""The Session-Host <-> frontend wire protocol (control + data, multiplexed).

One local connection (AF_UNIX or loopback TCP) carries both logical channels the
design calls for. Message framing is length-prefixed and byte-exact so the ACP
**data** payloads are relayed 1:1:

    <4-byte big-endian total length><1-byte type><payload>

The envelope is versioned independently of ACP (``PROTOCOL_VERSION``) and is
deliberately tiny -- it changes only on a breaking transport change, which is the
rare event the version-mux strategy (Phase 4) exists for.
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import struct
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .host import ChildProcess

# Bump only on a breaking envelope change (not on an ACP change -- ACP rides the
# data channel opaquely).
PROTOCOL_VERSION = 1

_U32 = struct.Struct(">I")
_U64 = struct.Struct(">Q")

# Largest single wire message. ACP frames can be large (e.g. a diff), so allow
# generous headroom; a frame exceeding this is a protocol violation.
MAX_MESSAGE_BYTES = 64 * 1024 * 1024


class ProtocolError(Exception):
    """Raised on a malformed or oversized wire message."""


class MsgType(bytes, enum.Enum):
    # Frontend -> Host
    ATTACH = b"A"      # payload: u64 last_acked_seq (0 == fresh attach)
    ATTACH_PRIVATE = b"P"  # payload: native-control-issued one-use staging ticket
    ACK = b"K"         # payload: u64 seq
    WRITE = b"W"       # payload: raw ACP bytes to relay into child stdin
    TERMINATE = b"T"   # payload: empty -- explicit, sanctioned reap
    STATUS = b"S"      # payload: u8 reapable(1/0) -- latest "idle + no active
                       # background tasks" signal, so the host can self-reap an
                       # idle child if the front is lost (#51 auto-reap)
    DETACH = b"D"      # payload: u8 reapable(1/0) -- the front is disconnecting
                       # GRACEFULLY (vs a hard drop, which surfaces only as EOF);
                       # lets the host reap a reapable child promptly instead of
                       # after the unexpected-disconnect grace window
    PING = b"?"        # first-message-only, read-only inspection on a separate connection
    CHALLENGE = b"C"   # v2 first message: version, purpose, c1 (see host_auth)
    PROVE = b"V"       # v2 third message: purpose, op args, mac_c

    # Host -> Frontend
    HELLO = b"H"       # payload: u64 max_seq + u64 child_pid + optional versioned
                       # execution-preference JSON (legacy clients ignore tail)
    FRAME = b"F"       # payload: u64 seq + raw ACP frame bytes (verbatim)
    LIVENESS = b"L"    # payload: u8 alive(1/0) + u32 exit_code
    DRAIN_INCOMPLETE = b"I"  # empty if exit unconfirmed, otherwise dead LIVENESS payload
    PONG = b"!"        # bounded versioned snapshot + echoed inspection nonce
    RESPONSE = b"R"    # v2 second message: c2, launch id, generation, mac_h
    TERMINATED = b"X"  # v2 terminal ack: launch id, drain status, remaining, mac_t


Message = tuple[MsgType | None, bytes]


def pack_u64(n: int) -> bytes:
    return _U64.pack(n)


def unpack_u64(b: bytes) -> int:
    return int(_U64.unpack(b[:8])[0])


def pack_frame(seq: int, data: bytes) -> bytes:
    return _U64.pack(seq) + data


def unpack_frame(payload: bytes) -> tuple[int, bytes]:
    return _U64.unpack(payload[:8])[0], payload[8:]


def pack_attach(last_acked: int, nonce: bytes = b"") -> bytes:
    """Encode an ATTACH payload: ``u64 last_acked`` + optional trailing nonce.

    The nonce (if any) rides *after* the fixed 8-byte cursor. A legacy host that
    only reads ``payload[:8]`` transparently ignores it, so adding connect-auth
    is backward-compatible without a protocol-version bump. A host launched with
    a nonce validates the trailing bytes (see :meth:`SessionHost` handling); an
    unsecured host ignores them.
    """
    return _U64.pack(last_acked) + nonce


def unpack_attach(payload: bytes) -> tuple[int, bytes]:
    """Decode an ATTACH payload into ``(last_acked, nonce)``.

    ``nonce`` is empty when the frontend sent none (legacy / unsecured).
    """
    return _U64.unpack(payload[:8])[0], payload[8:]


def pack_liveness(alive: bool, exit_code: int = 0) -> bytes:
    return (b"\x01" if alive else b"\x00") + _U32.pack(exit_code & 0xFFFFFFFF)


def pack_flag(value: bool) -> bytes:
    """Encode a single boolean (STATUS/DETACH ``reapable``) as one byte."""
    return b"\x01" if value else b"\x00"


def unpack_flag(payload: bytes) -> bool:
    """Decode a single-byte boolean; a missing/empty payload reads False."""
    return payload[:1] == b"\x01"


def unpack_liveness(payload: bytes) -> tuple[bool, int]:
    alive = payload[:1] == b"\x01"
    code = _U32.unpack(payload[1:5])[0] if len(payload) >= 5 else 0
    return alive, code


def encode(mtype: MsgType, payload: bytes = b"") -> bytes:
    body = bytes(mtype.value) + payload
    return _U32.pack(len(body)) + body


async def write_message(
    writer: asyncio.StreamWriter, mtype: MsgType, payload: bytes = b"",
) -> None:
    writer.write(encode(mtype, payload))
    await writer.drain()


async def read_message(
    reader: asyncio.StreamReader,
    *, max_bytes: int = MAX_MESSAGE_BYTES,
) -> tuple[MsgType | None, bytes] | None:
    """Read one framed message. Returns ``None`` on clean EOF.

    Returns ``(None, payload)`` for a **well-formed message whose type byte this
    build does not recognize** -- forward-compatibility (#51): a newer peer may
    send additive control messages (e.g. STATUS/DETACH) a version-skewed
    host/front has never heard of. The frame is fully consumed and reported as
    an unknown, so the caller's dispatch simply skips it (its ``if/elif`` on the
    type matches nothing) rather than dropping the connection. An **oversized or
    truncated** frame is still a genuine :class:`ProtocolError`.

    A peer that crashes hard (RST) surfaces as EOF/``IncompleteReadError`` and is
    reported as ``None`` -- a clean disconnect, never an exception the host must
    crash on.
    """
    try:
        header = await reader.readexactly(4)
    except asyncio.IncompleteReadError:
        return None
    (length,) = _U32.unpack(header)
    if length == 0:
        return None
    if length > max_bytes:
        raise ProtocolError(f"message length {length} exceeds cap {max_bytes}")
    try:
        kind = await reader.readexactly(1)
        if kind in (MsgType.PING.value, MsgType.PONG.value) and length > 4097:
            raise ProtocolError("inspection message exceeds cap")
        body = kind + await reader.readexactly(length - 1)
    except asyncio.IncompleteReadError:
        return None
    try:
        mtype: MsgType | None = MsgType(body[:1])
    except ValueError:
        # Unknown but well-formed type: skip (forward-compat, #51).
        mtype = None
    return mtype, body[1:]


async def read_private_attach(reader: asyncio.StreamReader) -> bytes:
    """Read only a staging ticket, not an arbitrary-size ACP message."""
    (length,) = _U32.unpack(await reader.readexactly(4))
    if length != 65:
        raise ProtocolError("invalid private attachment length")
    body = await reader.readexactly(65)
    if body[:1] != MsgType.ATTACH_PRIVATE.value:
        raise ProtocolError("invalid private attachment type")
    return body[1:]


class MessageChannel(Protocol):
    async def receive(self) -> Message | None: ...

    async def send(self, mtype: MsgType, payload: bytes = b"") -> None: ...


class AcpFrontProtocol(asyncio.StreamReaderProtocol):
    def eof_received(self) -> bool:
        super().eof_received()
        # A detached controller must also release a backpressured child write.
        return False


class Front:
    discard_writes_on_detach = False
    def __init__(self, channel: MessageChannel, next_seq: int = 0) -> None:
        self.channel = channel
        self.next_seq = next_seq
        self.send_lock = asyncio.Lock()
        self.closed = False
        self.replay_ready = False
        self.terminal_claimed = False

    def close(self) -> None:
        raise NotImplementedError


class StreamFront(Front):
    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, next_seq: int = 0,
    ) -> None:
        super().__init__(self, next_seq)
        self.reader = reader
        self.writer = writer

    async def receive(self) -> Message | None:
        return await read_message(self.reader)

    async def send(self, mtype: MsgType, payload: bytes = b"") -> None:
        await write_message(self.writer, mtype, payload)

    def close(self) -> None:
        self.writer.close()


class ReplayWindow:
    """Backpressure rather than dropping any unacknowledged child output."""

    def __init__(
        self, max_frames: int = 4096, high_water_bytes: int = MAX_MESSAGE_BYTES,
        drain_timeout: float = 2.0,
    ) -> None:
        self._max_frames = max_frames
        self._high_water_bytes = high_water_bytes
        self._frames = self._bytes = 0
        self.available = asyncio.Event()
        self.available.set()
        self._drain_timeout = drain_timeout
        self._drain_timer: asyncio.TimerHandle | None = None
        self._finished = False
        self.expired = False

    def record(self, size: int) -> None:
        self._frames += 1
        self._bytes += size
        if self._frames >= self._max_frames or self._bytes >= self._high_water_bytes:
            self.available.clear()

    def discard(self, size: int) -> None:
        self._frames -= 1
        self._bytes -= size
        if self._frames < self._max_frames and self._bytes < self._high_water_bytes:
            self.available.set()

    async def wait_for_space(
        self, child_alive: Callable[[], bool], output_at_eof: Callable[[], bool],
    ) -> None:
        while not self.available.is_set() and not output_at_eof():
            # Process.wait() can itself be blocked by a paused child pipe.
            if not child_alive():
                self.begin_stop(asyncio.current_task())
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                await asyncio.wait_for(self.available.wait(), .05)

    async def watch_child_exit(self, reader: asyncio.Task[None], child_alive: Callable[[], bool]) -> None:
        # The asyncio Process can report exit before its wait() settles stdout.
        while not reader.done() and child_alive():
            await asyncio.wait((reader,), timeout=.2)
        if not child_alive():
            self.begin_stop(reader)

    def begin_stop(self, reader: asyncio.Task[None] | None) -> None:
        if not self._finished and self._drain_timer is None and reader is not None and not reader.done():
            self._drain_timer = asyncio.get_running_loop().call_later(
                self._drain_timeout, self._expire, reader,
            )

    def _expire(self, reader: asyncio.Task[None]) -> None:
        self.expired = True
        reader.cancel()

    def finish(self) -> None:
        self._finished = True
        if self._drain_timer is not None:
            self._drain_timer.cancel()

    async def send_terminal(self, front: Front, send: Awaitable[None]) -> None:
        # Output drain is decided before this independent transport write.
        try:
            await asyncio.wait_for(send, 1)
        except (TimeoutError, asyncio.TimeoutError):
            front.close()


class ChildWritePump:
    """Keep ACK and TERMINATE readable while the child input pipe is paused."""

    def __init__(self, write: Callable[[bytes], Awaitable[None]]) -> None:
        self._write = write
        self._queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=4)
        self._bytes = 0
        self._task: asyncio.Task[None] | None = None

    def _full(self, size: int) -> bool:
        return self._queue.full() or self._bytes + size > MAX_MESSAGE_BYTES

    async def submit(self, payload: bytes) -> None:
        if self._full(len(payload)):
            # Buffered receives can fill the queue without letting its writer run.
            await asyncio.sleep(0)
            if self._full(len(payload)):
                raise ConnectionError("Session Host child input queue is full")
        self._queue.put_nowait(payload)
        self._bytes += len(payload)
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while True:
            payload = await self._queue.get()
            await self._write(payload)
            self._bytes -= len(payload)
            self._queue.task_done()

    async def settle_detach(self, front: Front, ack: Callable[[int], None]) -> MsgType | None:
        """Return DETACH only after prior writes drain; admit ACK and stop meanwhile."""
        drained = asyncio.create_task(self._queue.join())
        incoming: asyncio.Task[Message | None] | None = None
        deadline = monotonic() + 2.0
        try:
            while not drained.done():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return None
                incoming = asyncio.create_task(front.channel.receive())
                done, _ = await asyncio.wait(
                    (drained, incoming), timeout=remaining, return_when=asyncio.FIRST_COMPLETED,
                )
                if not done or monotonic() >= deadline:
                    return None
                if incoming not in done:
                    break
                message = incoming.result()
                if message is None:
                    await asyncio.wait((drained,), timeout=max(0.0, deadline - monotonic()))
                    break
                kind, payload = message
                if kind == MsgType.TERMINATE:
                    return kind
                if kind == MsgType.ACK:
                    ack(unpack_u64(payload))
            return MsgType.DETACH if drained.done() and monotonic() < deadline else None
        finally:
            tasks = (drained, incoming) if incoming is not None else (drained,)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


async def settle_child_after_expired_drain(child: ChildProcess) -> int | None:
    get_pipe = getattr(getattr(child, "_transport", None), "get_pipe_transport", None)
    if callable(get_pipe):
        for descriptor in (0, 1, 2):
            with contextlib.suppress(OSError, AttributeError):
                pipe = get_pipe(descriptor)
                if pipe is not None:
                    pipe.close()
    if child.returncode is not None:
        return child.returncode
    with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
        return await asyncio.wait_for(child.wait(), 1)
    return None


async def finish_expired_read(
    child: ChildProcess, record_exit: Callable[[int], None], current_front: Callable[[], Front | None],
) -> None:
    code = await settle_child_after_expired_drain(child)
    if code is not None:
        record_exit(code)
    if (front := current_front()) is not None:
        await report_expired_drain(front, code)
    if code is None:
        raise RuntimeError("Session Host child exit unconfirmed")


async def report_expired_drain(front: Front, code: int | None) -> None:
    """Before replay finishes, only the attaching front can send the terminal."""
    if not front.replay_ready or front.terminal_claimed or front.closed:
        return
    front.terminal_claimed = True
    payload = b"" if code is None else pack_liveness(False, code)
    try:
        async with front.send_lock:
            if not front.closed:
                with contextlib.suppress(OSError, TimeoutError, asyncio.TimeoutError):
                    await asyncio.wait_for(front.channel.send(MsgType.DRAIN_INCOMPLETE, payload), 1)
    finally:
        front.close()
