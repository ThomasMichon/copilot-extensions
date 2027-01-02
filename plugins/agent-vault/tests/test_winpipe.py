"""Tests for the Windows named-pipe transport (Stage C).

The round-trip tests run only on Windows (named pipes are Windows-only); the
off-Windows guards run everywhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sys
import threading
import uuid
from typing import Any

import pytest

from agent_vault import winpipe


def _unique_pipe() -> str:
    return rf"\\.\pipe\agent-vault-test-{uuid.uuid4().hex}"


class _PipeEcho:
    """Run a proactor-loop pipe server in a thread that echoes a canned reply."""

    def __init__(self, pipe_path: str, response: dict[str, Any]) -> None:
        self.pipe_path = pipe_path
        self.response = response
        self.loop: asyncio.AbstractEventLoop | None = None
        self.servers: list[Any] = []
        self._ready = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        if not self._ready.wait(5):
            raise RuntimeError("pipe server did not start")

    def _run(self) -> None:
        if sys.platform != "win32":
            return
        loop = asyncio.ProactorEventLoop()
        self.loop = loop
        asyncio.set_event_loop(loop)
        loop.run_until_complete(self._start())
        loop.run_forever()

    async def _start(self) -> None:
        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        ) -> None:
            try:
                if await reader.readline():
                    writer.write((json.dumps(self.response) + "\n").encode())
                    await writer.drain()
            finally:
                writer.close()

        self.servers = await winpipe.start_pipe_server(self.pipe_path, handle)
        self._ready.set()

    def close(self) -> None:
        loop = self.loop
        if loop is not None:
            def _shutdown() -> None:
                for s in self.servers:
                    with contextlib.suppress(Exception):
                        s.close()
                loop.stop()

            loop.call_soon_threadsafe(_shutdown)
            self.thread.join(timeout=3)
            with contextlib.suppress(Exception):
                loop.close()


# ---------------------------------------------------------------------------
# Off-Windows guards (run everywhere)
# ---------------------------------------------------------------------------


def test_pipe_send_none_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(winpipe, "IS_WINDOWS", False)
    assert winpipe.pipe_send(r"\\.\pipe\whatever", {"action": "ping"}) is None


@pytest.mark.skipif(sys.platform == "win32", reason="off-Windows behavior")
def test_start_pipe_server_raises_off_windows() -> None:
    async def _call() -> None:
        await winpipe.start_pipe_server(r"\\.\pipe\x", lambda r, w: None)

    with pytest.raises(RuntimeError):
        asyncio.run(_call())


# ---------------------------------------------------------------------------
# Windows round-trip
# ---------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "win32", reason="named pipes are Windows-only")
def test_pipe_round_trip() -> None:
    pipe = _unique_pipe()
    server = _PipeEcho(pipe, {"ok": True, "value": "pong"})
    try:
        resp = winpipe.pipe_send(pipe, {"action": "ping", "n": 7})
    finally:
        server.close()
    assert resp is not None
    assert resp["ok"] is True
    assert resp["value"] == "pong"


@pytest.mark.skipif(sys.platform != "win32", reason="named pipes are Windows-only")
def test_pinned_pipe_binds_the_server_birth() -> None:
    from zdd.private_protocol import PeerIdentity

    from agent_vault.service_handoff import peer_identity

    pipe = _unique_pipe()
    server = _PipeEcho(pipe, {"ok": True})
    try:
        peer = peer_identity(os.getpid())
        wrong = PeerIdentity(peer.pid, str(int(peer.start_time) + 1), peer.principal)
        assert winpipe.pipe_send(pipe, {"action": "ping"}, expected_peer=wrong) is None
        assert winpipe.pipe_send(pipe, {"action": "ping"}, expected_peer=peer) == {"ok": True}
    finally:
        server.close()


@pytest.mark.skipif(sys.platform != "win32", reason="named pipes are Windows-only")
def test_pipe_round_trip_multiple_connections() -> None:
    pipe = _unique_pipe()
    server = _PipeEcho(pipe, {"ok": True})
    try:
        for _ in range(4):
            assert winpipe.pipe_send(pipe, {"action": "ping"}) == {"ok": True}
    finally:
        server.close()


@pytest.mark.skipif(sys.platform != "win32", reason="named pipes are Windows-only")
def test_pipe_send_missing_pipe_returns_none() -> None:
    # No server bound -> CreateFileW fails -> None (caller falls through).
    assert winpipe.pipe_send(_unique_pipe(), {"action": "ping"}, timeout=1.0) is None


@pytest.mark.skipif(sys.platform != "win32", reason="named pipes are Windows-only")
def test_pipe_send_times_out_when_connected_peer_stalls() -> None:
    import time

    pipe = _unique_pipe()
    ready = threading.Event()
    done_handler = threading.Event()
    loop_holder: list[asyncio.AbstractEventLoop] = []
    release_holder: list[asyncio.Event] = []
    servers: list[Any] = []

    def _run() -> None:
        if sys.platform != "win32":
            return
        loop = asyncio.ProactorEventLoop()
        loop_holder.append(loop)
        asyncio.set_event_loop(loop)
        release_evt = asyncio.Event()
        release_holder.append(release_evt)

        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        ) -> None:
            try:
                await reader.readline()
                await release_evt.wait()
            finally:
                with contextlib.suppress(Exception):
                    writer.close()
                done_handler.set()

        async def _start() -> None:
            servers.extend(await winpipe.start_pipe_server(pipe, handle))
            ready.set()

        loop.run_until_complete(_start())
        loop.run_forever()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    assert ready.wait(5)
    try:
        t0 = time.monotonic()
        resp = winpipe.pipe_send(pipe, {"action": "ping"}, timeout=0.25)
        elapsed = time.monotonic() - t0
        assert resp is None
        assert winpipe.last_pipe_error() == "timeout"
        assert elapsed < 2.0
    finally:
        if loop_holder and release_holder:
            loop_holder[0].call_soon_threadsafe(release_holder[0].set)
            done_handler.wait(timeout=2.0)

            def _shutdown() -> None:
                for s in servers:
                    with contextlib.suppress(Exception):
                        s.close()
                loop_holder[0].stop()

            loop_holder[0].call_soon_threadsafe(_shutdown)
        thread.join(timeout=3)
        if loop_holder:
            with contextlib.suppress(Exception):
                loop_holder[0].close()


@pytest.mark.skipif(sys.platform != "win32", reason="named pipes are Windows-only")
def test_pipe_send_timeout_none_allows_delayed_response_past_connect_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(winpipe, "_DEFAULT_CONNECT_TIMEOUT_S", 0.1)
    pipe = _unique_pipe()
    ready = threading.Event()
    done_handler = threading.Event()
    loop_holder: list[asyncio.AbstractEventLoop] = []
    servers: list[Any] = []

    def _run() -> None:
        if sys.platform != "win32":
            return
        loop = asyncio.ProactorEventLoop()
        loop_holder.append(loop)
        asyncio.set_event_loop(loop)

        async def handle(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
        ) -> None:
            try:
                await reader.readline()
                await asyncio.sleep(0.25)
                writer.write((json.dumps({"ok": True, "delayed": True}) + "\n").encode())
                await writer.drain()
            finally:
                with contextlib.suppress(Exception):
                    writer.close()
                done_handler.set()

        async def _start() -> None:
            servers.extend(await winpipe.start_pipe_server(pipe, handle))
            ready.set()

        loop.run_until_complete(_start())
        loop.run_forever()

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    assert ready.wait(5)
    try:
        resp = winpipe.pipe_send(pipe, {"action": "unlock"}, timeout=None)
        assert resp == {"ok": True, "delayed": True}
    finally:
        done_handler.wait(timeout=2.0)
        if loop_holder:
            def _shutdown() -> None:
                for s in servers:
                    with contextlib.suppress(Exception):
                        s.close()
                loop_holder[0].stop()

            loop_holder[0].call_soon_threadsafe(_shutdown)
        thread.join(timeout=3)
        if loop_holder:
            with contextlib.suppress(Exception):
                loop_holder[0].close()
