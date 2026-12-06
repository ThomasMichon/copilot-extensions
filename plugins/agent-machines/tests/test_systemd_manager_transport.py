"""Real library handshake deadlines on private IPC, not manager qualification."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import socket
import sys
from uuid import uuid4

import pytest

from agent_machines import systemd_manager_reader as reader

if sys.platform != "linux":
    pytest.skip("Linux abstract UNIX sockets are required", allow_module_level=True)


@pytest.mark.parametrize("phase", ["authentication", "hello"])
def test_stalled_library_handshake_closes_the_peer_within_the_shared_budget(
    monkeypatch: pytest.MonkeyPatch, phase: str,
) -> None:
    async def exercise() -> None:
        address = "ce-manager-reader-" + uuid4().hex
        original = reader._new_bus
        monkeypatch.setattr(
            reader, "_new_bus", lambda selected: original("unix:abstract=" + address),
        )
        accepted = asyncio.Event()
        eof = asyncio.Event()
        handlers: set[asyncio.Task[None]] = set()
        errors: list[BaseException] = []
        hello_bytes: list[bytes] = []

        async def hold_handshake(
            stream: asyncio.StreamReader, writer: asyncio.StreamWriter,
        ) -> None:
            accepted.set()
            try:
                await stream.readuntil(b"\r\n")
                if phase == "hello":
                    writer.write(b"OK " + b"a" * 32 + b"\r\n")
                    await writer.drain()
                    assert await stream.readuntil(b"\r\n") == b"BEGIN\r\n"
                while data := await stream.read(4096):
                    hello_bytes.append(data)
                eof.set()
            except BaseException as exc:
                errors.append(exc)
            finally:
                writer.close()
                await writer.wait_closed()

        def accept(stream: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            task = asyncio.create_task(hold_handshake(stream, writer))
            handlers.add(task)
            task.add_done_callback(handlers.discard)

        server = await asyncio.start_unix_server(accept, path="\0" + address)
        try:
            with pytest.raises(reader.ManagerReadError, match="deadline-exceeded"):
                await reader.read_manager_units(
                    ("example.service",), bus_path=Path("/fixture/explicit-bus"),
                    account_uid=os.getuid(), timeout=0.2,
                )
            assert accepted.is_set()
            await asyncio.wait_for(eof.wait(), timeout=1.0)
            if phase == "hello":
                assert b"".join(hello_bytes)
            assert not errors
        finally:
            server.close()
            await server.wait_closed()
            for task in tuple(handlers):
                task.cancel()
            await asyncio.gather(*handlers, return_exceptions=True)

    asyncio.run(exercise())


def test_cancelled_library_connect_closes_its_created_socket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        sockets: list[socket.socket] = []

        async def stall_connect(sock: socket.socket, address: object) -> None:
            sockets.append(sock)
            await asyncio.Event().wait()

        monkeypatch.setattr(asyncio.get_running_loop(), "sock_connect", stall_connect)
        with pytest.raises(reader.ManagerReadError, match="deadline-exceeded"):
            await reader.read_manager_units(
                ("example.service",), bus_path=Path("/fixture/explicit-bus"),
                account_uid=os.getuid(), timeout=0.1,
            )
        assert len(sockets) == 1 and sockets[0].fileno() == -1

    asyncio.run(exercise())
