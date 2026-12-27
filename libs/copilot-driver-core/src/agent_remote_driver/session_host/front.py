"""The Session Host's transport-neutral frontend state."""

from __future__ import annotations

import asyncio
from typing import Protocol

from . import protocol as proto


class MessageChannel(Protocol):
    async def receive(self) -> proto.Message | None: ...

    async def send(self, mtype: proto.MsgType, payload: bytes = b"") -> None: ...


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

    def __init__(self, max_frames: int = 4096, high_water_bytes: int = proto.MAX_MESSAGE_BYTES) -> None:
        self._max_frames = max_frames
        self._high_water_bytes = high_water_bytes
        self._frames = self._bytes = 0
        self.available = asyncio.Event()
        self.available.set()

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
