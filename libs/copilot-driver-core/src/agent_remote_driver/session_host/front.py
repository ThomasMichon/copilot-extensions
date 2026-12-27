"""The Session Host's transport-neutral frontend state."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable
from typing import Protocol

from . import protocol as proto


class MessageChannel(Protocol):
    async def receive(self) -> proto.Message | None: ...

    async def send(self, mtype: proto.MsgType, payload: bytes = b"") -> None: ...


class AcpFrontProtocol(asyncio.StreamReaderProtocol):
    def eof_received(self) -> bool:
        super().eof_received()
        # A detached controller must release a backpressured child write.
        return False


class Front:
    def __init__(self, channel: MessageChannel, next_seq: int = 0) -> None:
        self.channel = channel
        self.next_seq = next_seq
        self.send_lock = asyncio.Lock()
        self.closed = False

    def close(self) -> None:
        raise NotImplementedError


class StreamFront(Front):
    def __init__(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, next_seq: int = 0,
    ) -> None:
        super().__init__(self, next_seq)
        self.reader = reader
        self.writer = writer

    async def receive(self) -> proto.Message | None:
        return await proto.read_message(self.reader)

    async def send(self, mtype: proto.MsgType, payload: bytes = b"") -> None:
        await proto.write_message(self.writer, mtype, payload)

    def close(self) -> None:
        self.writer.close()


class ReplayWindow:
    """Backpressure rather than dropping any unacknowledged child output."""

    def __init__(
        self, max_frames: int = 4096, high_water_bytes: int = proto.MAX_MESSAGE_BYTES,
        drain_timeout: float = 2.0,
    ) -> None:
        self._max_frames = max_frames
        self._high_water_bytes = high_water_bytes
        self._frames = self._bytes = 0
        self.available = asyncio.Event()
        self.available.set()
        self._drain_timeout = drain_timeout
        self._drain_timer: asyncio.TimerHandle | None = None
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

    async def wait_for_space(self, child_alive: Callable[[], bool]) -> None:
        while not self.available.is_set() and self._drain_timer is None:
            # Process.wait() can itself be blocked by a paused child pipe.
            if not child_alive():
                self.begin_stop(asyncio.current_task())
                break
            with contextlib.suppress(TimeoutError, asyncio.TimeoutError):
                await asyncio.wait_for(self.available.wait(), .10)
        await self.available.wait()

    def begin_stop(self, reader: asyncio.Task[None] | None) -> None:
        if self._drain_timer is None and reader is not None and not reader.done():
            self._drain_timer = asyncio.get_running_loop().call_later(
                self._drain_timeout, self._expire, reader,
            )

    def _expire(self, reader: asyncio.Task[None]) -> None:
        self.expired = True
        reader.cancel()

    def finish(self) -> None:
        if self._drain_timer is not None:
            self._drain_timer.cancel()


def close_child_pipes(child: object) -> None:
    get_pipe = getattr(getattr(child, "_transport", None), "get_pipe_transport", None)
    if callable(get_pipe):
        for descriptor in (0, 1, 2):
            with contextlib.suppress(OSError, AttributeError):
                pipe = get_pipe(descriptor)
                if pipe is not None:
                    pipe.close()
