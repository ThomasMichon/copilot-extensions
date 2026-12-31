"""ACP WS uses ordinary JSON-RPC, sharing the retained TCP Host controller."""

from __future__ import annotations

import asyncio
from asyncio import open_connection as open_fixture_tcp
from collections.abc import AsyncIterator, Awaitable
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace
from typing import Any, cast

from agent_procutil import no_window_kwargs
import pytest
import pytest_asyncio
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.typing import Subprotocol

from agent_remote_driver.session_host.bundle import build_session_host_bundle
from agent_remote_driver.session_host.client import HostConnection, SessionHostClient, connect_receiving_host
from agent_remote_driver.session_host.protocol import ReplayWindow
from agent_remote_driver.session_host.host import ChildProcess, SessionHost
from agent_remote_driver.session_host.support import support_info
from agent_remote_driver.session_host.ws_front import DirectWebSocket, WebSocketMessages
from agent_remote_driver.session_host.ws_transport import WebSocketTransport
from agent_remote_driver.session_host import launcher
from agent_remote_driver.session_host import ws_transport
from agent_remote_driver.session_host import protocol
from agent_remote_driver.service import DriverService
from agent_remote_driver.session_host.registered_inventory import HostEndpoint


class _Child:
    pid: int | None = None
    returncode: int | None = None

    def __init__(self) -> None:
        self.stdin = self
        self.stdout = asyncio.StreamReader()
        self.writes: list[bytes] = []
        self.done = asyncio.Event()

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    async def drain(self) -> None:
        pass

    def kill(self) -> None:
        self.returncode = 0
        self.stdout.feed_eof()
        self.done.set()

    async def wait(self) -> int:
        await self.done.wait()
        assert self.returncode is not None
        return self.returncode


Broker = tuple[_Child, SessionHost, int, WebSocketTransport]
Driver = tuple[_Child, SessionHost, int, list[HostEndpoint], DriverService, str]
Direct = tuple[_Child, SessionHost, DirectWebSocket, dict[str, Any], dict[str, Any]]


@pytest_asyncio.fixture
async def broker() -> AsyncIterator[Broker]:
    child = _Child()
    host = SessionHost(cast(ChildProcess, child), nonce="fixture-tcp", lifetime_policy="acp")
    tcp = await host.serve()
    websocket = WebSocketTransport(tcp, "fixture-tcp")
    await websocket.serve()
    try:
        yield child, host, tcp, websocket
    finally:
        await websocket.close()
        await host.close()
        child.kill()


def _connect(websocket: WebSocketTransport | DirectWebSocket, **kwargs: Any) -> connect:
    return connect(
        f"ws://127.0.0.1:{websocket.port}/acp",
        subprotocols=[Subprotocol("acp.v1"), Subprotocol("bearer." + websocket.nonce)],
        compression=None, proxy=None, **kwargs,
    )


async def _released(host: SessionHost) -> None:
    for _ in range(100):
        if host._front is None:
            return
        await asyncio.sleep(0.005)
    pytest.fail("controller did not release its broker connection")


@pytest_asyncio.fixture
async def direct(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Direct]:
    child = _Child()
    host = SessionHost(
        cast(ChildProcess, child), nonce="fixture-direct", lifetime_policy="acp",
        replay_window=ReplayWindow(max_frames=2, drain_timeout=.10),
    )
    tcp = await host.serve()
    websocket = DirectWebSocket(host, "fixture-direct")
    websocket.max_message_bytes = 8192
    await websocket.serve()
    support = support_info(legacy=False, headed_available=False, lifetime_policies=("acp",))
    facts = {"port": tcp, "nonce": websocket.nonce, "websocket": websocket.publication()}

    async def deny_secondary(*args: Any, **kwargs: Any) -> Any:
        pytest.fail("Direct WebSocket attempted a secondary TCP connection")

    monkeypatch.setattr(asyncio, "open_connection", deny_secondary)
    try:
        yield child, host, websocket, support, facts
    finally:
        await websocket.close()
        await host.close()
        child.kill()


@pytest.mark.asyncio
async def test_direct_host_replays_only_unacked_frames_and_drains_after_explicit_stop(
    direct: Direct,
) -> None:
    child, host, _, support, facts = direct
    first = await connect_receiving_host(support, facts, transport="acp.v1")
    try:
        await first.attach()
        child.stdout.feed_data(b"one\ntwo\nthree\n")
        assert await asyncio.wait_for(anext(first.frames()), 2) == (1, b"one\n")
        assert await asyncio.wait_for(anext(first.frames()), 2) == (2, b"two\n")
        first_snapshot = await first.inspect()
        assert first_snapshot["snapshot"]["max_seq"] == 2
        assert first_snapshot["snapshot"]["frontend_ack"] == 0
        await first.ack(1)
        assert await asyncio.wait_for(anext(first.frames()), 2) == (3, b"three\n")
        await first.detach(reapable=True)
    finally:
        await first.close()
    await _released(host)
    assert child.returncode is None
    second = await connect_receiving_host(support, facts, transport="acp.v1")
    try:
        assert (await second.attach(last_acked=1)).max_seq == 3
        assert await asyncio.wait_for(anext(second.frames()), 2) == (2, b"two\n")
        assert await asyncio.wait_for(anext(second.frames()), 2) == (3, b"three\n")
        await second.ack(3)
        child.stdout.feed_data(b"final\n")
        await second.terminate()
        assert await asyncio.wait_for(anext(second.frames()), 2) == (4, b"final\n")
        assert await asyncio.wait_for(anext(second.frames(), None), 2) is None
        assert not second.child_alive
    finally:
        await second.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("natural_exit", [False, True])
@pytest.mark.parametrize("disconnect", [False, True])
async def test_direct_child_exit_cannot_wait_forever_for_ack_of_a_full_window(
    direct: Direct, disconnect: bool, natural_exit: bool,
) -> None:
    child, host, _, support, facts = direct
    client = await connect_receiving_host(support, facts, transport="acp.v1")
    try:
        await client.attach()
        child.stdout.feed_data(b"one\ntwo\nthree\n")
        assert await asyncio.wait_for(anext(client.frames()), 2) == (1, b"one\n")
        assert await asyncio.wait_for(anext(client.frames()), 2) == (2, b"two\n")
        if natural_exit:
            child.kill()
        else:
            await client.terminate()
        await asyncio.wait_for(child.done.wait(), 2)
        if disconnect:
            await client.close()
        else:
            with pytest.raises(ConnectionError, match="output drain incomplete"):
                await asyncio.wait_for(anext(client.frames(), None), 2)
            assert not client.child_alive
        await asyncio.wait_for(host.wait_child(), 2)
        assert host.child_exit_code == 0 and host.ack_cursor == 0
        assert host.buffered_seqs == [1, 2]
        if disconnect:
            await _released(host)
            reattached = await connect_receiving_host(support, facts, transport="acp.v1")
            try:
                assert (await reattached.attach()).max_seq == 2
                assert await asyncio.wait_for(anext(reattached.frames()), 2) == (1, b"one\n")
                assert await asyncio.wait_for(anext(reattached.frames()), 2) == (2, b"two\n")
                with pytest.raises(ConnectionError, match="output drain incomplete"):
                    await asyncio.wait_for(anext(reattached.frames(), None), 2)
                assert not reattached.child_alive and host.ack_cursor == 0
            finally:
                await reattached.close()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_exactly_full_replay_can_report_confirmed_clean_eof_without_ack(direct: Direct) -> None:
    child, host, _, support, facts = direct
    client = await connect_receiving_host(support, facts, transport="acp.v1")
    try:
        await client.attach()
        child.stdout.feed_data(b"one\ntwo\n")
        assert await asyncio.wait_for(anext(client.frames()), 2) == (1, b"one\n")
        assert await asyncio.wait_for(anext(client.frames()), 2) == (2, b"two\n")
        child.kill()
        assert await asyncio.wait_for(anext(client.frames(), None), 2) is None
        assert not client.child_alive and host.ack_cursor == 0
        assert host.buffered_seqs == [1, 2]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_full_replay_ack_and_stop_are_read_while_child_stdin_is_stalled(
    direct: Direct, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child, host, _, support, facts = direct
    stalled, cancelled = asyncio.Event(), asyncio.Event()

    async def drain() -> None:
        stalled.set()
        try:
            await asyncio.Future[None]()
        finally:
            cancelled.set()

    monkeypatch.setattr(child, "drain", drain)
    client = await connect_receiving_host(support, facts, transport="acp.v1")
    try:
        await client.attach()
        child.stdout.feed_data(b"one\ntwo\nthree\n")
        assert await asyncio.wait_for(anext(client.frames()), 2) == (1, b"one\n")
        assert await asyncio.wait_for(anext(client.frames()), 2) == (2, b"two\n")
        await client.write(b"fixture input\n")
        await asyncio.wait_for(stalled.wait(), 2)
        await client.ack(2)
        assert await asyncio.wait_for(anext(client.frames()), 2) == (3, b"three\n")
        await client.terminate()
        await asyncio.wait_for(child.done.wait(), 2)
        assert await asyncio.wait_for(anext(client.frames(), None), 2) is None
        await asyncio.wait_for(cancelled.wait(), 2)
        assert host.ack_cursor == 2 and child.writes == [b"fixture input\n"]
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["healthy", "stalled", "missing", "broken", "terminal"])
async def test_detach_never_confirms_or_replays_queued_input(
    direct: Direct, monkeypatch: pytest.MonkeyPatch, scenario: str,
) -> None:
    child, host, _, support, facts = direct
    attempted, cancelled = asyncio.Event(), asyncio.Event()
    actual_write = host._on_write

    async def track_write(payload: bytes) -> None:
        attempted.set()
        await actual_write(payload)

    async def drain() -> None:
        if scenario == "broken":
            raise BrokenPipeError
        if scenario == "stalled":
            try:
                await asyncio.Future[None]()
            finally:
                cancelled.set()

    monkeypatch.setattr(host, "_on_write", track_write)
    monkeypatch.setattr(child, "drain", drain)
    if scenario == "missing":
        monkeypatch.setattr(child, "stdin", None)
    client = await connect_receiving_host(support, facts, transport="acp.v1")
    try:
        await client.attach()
        await client.write(b"one\n")
        await asyncio.wait_for(attempted.wait(), 2)
        await client.write(b"two\n")
        if scenario == "terminal":
            child.kill()
            assert await asyncio.wait_for(anext(client.frames(), None), 2) is None
            assert not client.child_alive
        assert await asyncio.wait_for(client.detach(reapable=False), 2) == "input-unconfirmed"
        await _released(host)
        assert (child.returncode is not None) == (scenario == "terminal")
        if scenario == "missing":
            assert not child.writes
        if scenario == "stalled":
            await asyncio.wait_for(cancelled.wait(), 2)
            assert child.writes == [b"one\n"]
            replacement = await connect_receiving_host(support, facts, transport="acp.v1")
            try:
                await replacement.attach()
                assert await replacement.detach(reapable=False) == "input-unconfirmed"
                assert child.writes == [b"one\n"]
            finally:
                await replacement.close()
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_buffered_write_burst_gives_healthy_child_a_turn(direct: Direct) -> None:
    child, _, websocket, _, facts = direct
    payloads = [f"fixture {index}\n".encode() for index in range(8)]
    scheme = "bear" + "er."
    async with connect(
        facts["websocket"]["host_control_url"],
        subprotocols=[Subprotocol("acp.v1"), Subprotocol(scheme + websocket.nonce)], proxy=None,
    ) as connection:
        await connection.send(
            protocol.MsgType.ATTACH.value + protocol.pack_attach(0, websocket.nonce.encode()),
        )
        for payload in payloads:
            await connection.send(protocol.MsgType.WRITE.value + payload)
        hello = await asyncio.wait_for(connection.recv(), 2)
        assert isinstance(hello, bytes) and hello.startswith(protocol.MsgType.HELLO.value)
        for _ in range(100):
            if len(child.writes) >= len(payloads):
                break
            await asyncio.sleep(.005)
        assert child.writes == payloads


@pytest.mark.asyncio
async def test_same_host_preserves_tcp_order_during_ws_opt_in(
    direct: Direct, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child, host, _, support, facts = direct
    client = await connect_receiving_host(support, facts, transport="acp.v1")
    try:
        await client.attach()
        child.stdout.feed_data(b"one\n")
        assert await asyncio.wait_for(anext(client.frames()), 1) == (1, b"one\n")
        assert await client.detach(reapable=False) == "input-unconfirmed"
    finally:
        await client.close()
    await _released(host)
    began, release, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()
    readline = child.stdout.readline

    async def track_read() -> bytes:
        line = await readline()
        if line == b"three\n":
            release.set()
        return line

    async def drain() -> None:
        began.set()
        await release.wait()
        drained.set()

    monkeypatch.setattr(child, "drain", drain)
    monkeypatch.setattr(child.stdout, "readline", track_read)
    reader, writer = await open_fixture_tcp("127.0.0.1", facts["port"])
    try:
        await protocol.write_message(writer, protocol.MsgType.ATTACH, protocol.pack_attach(0, facts["nonce"].encode()))
        for expected in (protocol.MsgType.HELLO, protocol.MsgType.FRAME):
            received = await asyncio.wait_for(protocol.read_message(reader), 1)
            assert received is not None and received[0] == expected
        child.stdout.feed_data(b"two\nthree\n")
        received = await asyncio.wait_for(protocol.read_message(reader), 1)
        assert received == (protocol.MsgType.FRAME, protocol.pack_frame(2, b"two\n"))
        assert host.buffered_seqs == [1, 2]
        await protocol.write_message(writer, protocol.MsgType.WRITE, b"one input\n")
        await asyncio.wait_for(began.wait(), 1)
        writer.write(
            protocol.encode(protocol.MsgType.WRITE, b"two input\n")
            + protocol.encode(protocol.MsgType.DETACH, protocol.pack_flag(False))
            + protocol.encode(protocol.MsgType.ACK, protocol.pack_u64(2)),
        )
        await writer.drain()
        # The fixture releases stdin only when ACK lets the full stdout window advance.
        await asyncio.wait_for(drained.wait(), 1)
        await _released(host)
        assert child.writes == [b"one input\n", b"two input\n"]
        assert child.returncode is None and host.ack_cursor == 2
    finally:
        release.set()
        writer.close()
        await writer.wait_closed()
    final = await connect_receiving_host(support, facts, transport="acp.v1")
    try:
        await final.attach(last_acked=2)
        assert await asyncio.wait_for(anext(final.frames()), 1) == (3, b"three\n")
        assert not child.stdout.at_eof() and host.buffered_seqs == [3]
        child.returncode = 0
        child.done.set()
        with pytest.raises(ConnectionError, match="output drain incomplete"):
            await asyncio.wait_for(anext(final.frames(), None), 1)
        await asyncio.wait_for(host.wait_child(), 1)
        assert host.child_exit_code == 0 and not child.stdout.at_eof()
    finally:
        await final.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("expiry", ["between_reads", "while_receiving"])
async def test_tcp_detach_rejects_buffered_controls_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch, expiry: str,
) -> None:
    now = [100.0]
    monkeypatch.setattr(protocol, "monotonic", lambda: now[0])
    buffered: list[protocol.Message] = [
        (protocol.MsgType.ACK, protocol.pack_u64(1)),
        (protocol.MsgType.ACK, protocol.pack_u64(2)),
        (protocol.MsgType.TERMINATE, b""),
    ]
    began = asyncio.Event()
    acked: list[int] = []

    async def receive() -> protocol.Message:
        if expiry == "while_receiving":
            now[0] = 102.0
        return buffered.pop(0)

    def ack(seq: int) -> None:
        acked.append(seq)
        now[0] = 102.0

    async def write(_: bytes) -> None:
        began.set()
        await asyncio.Future[None]()

    pump = protocol.ChildWritePump(write)
    front = protocol.Front(SimpleNamespace(receive=receive))
    try:
        await pump.submit(b"pending\n")
        await asyncio.wait_for(began.wait(), 1)
        assert await pump.settle_detach(front, ack) is None
        assert acked == ([1] if expiry == "between_reads" else [])
        assert [kind for kind, _ in buffered] == [protocol.MsgType.ACK, protocol.MsgType.TERMINATE]
    finally:
        await pump.close()


@pytest.mark.asyncio
async def test_tcp_can_stop_while_ordered_detach_is_waiting_on_stdin(
    direct: Direct, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child, host, _, _, facts = direct
    began, cancelled = asyncio.Event(), asyncio.Event()

    async def drain() -> None:
        began.set()
        try:
            await asyncio.Future[None]()
        finally:
            cancelled.set()

    monkeypatch.setattr(child, "drain", drain)
    reader, writer = await open_fixture_tcp("127.0.0.1", facts["port"])
    try:
        await protocol.write_message(writer, protocol.MsgType.ATTACH, protocol.pack_attach(0, facts["nonce"].encode()))
        hello = await asyncio.wait_for(protocol.read_message(reader), 1)
        assert hello is not None and hello[0] == protocol.MsgType.HELLO
        child.stdout.feed_data(b"one\ntwo\nthree\n")
        for seq, line in ((1, b"one\n"), (2, b"two\n")):
            assert await asyncio.wait_for(protocol.read_message(reader), 1) == (
                protocol.MsgType.FRAME, protocol.pack_frame(seq, line),
            )
        await protocol.write_message(writer, protocol.MsgType.WRITE, b"pending\n")
        await asyncio.wait_for(began.wait(), 1)
        writer.write(
            protocol.encode(protocol.MsgType.DETACH, protocol.pack_flag(False))
            + protocol.encode(protocol.MsgType.TERMINATE),
        )
        await writer.drain()
        await asyncio.wait_for(child.done.wait(), 1)
        terminal = await asyncio.wait_for(protocol.read_message(reader), 1)
        assert terminal is not None and terminal[0] == protocol.MsgType.DRAIN_INCOMPLETE
        assert host.child_exit_code == 0
    finally:
        writer.close()
        await writer.wait_closed()
    await asyncio.wait_for(cancelled.wait(), 1)


@pytest.mark.asyncio
async def test_replay_expiry_emits_only_incomplete_when_a_final_frame_stalls(
    direct: Direct, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child, host, _, support, facts = direct
    attempted = asyncio.Event()
    original = WebSocketMessages.send
    sent: list[protocol.MsgType] = []

    async def send(channel: WebSocketMessages, kind: protocol.MsgType, payload: bytes = b"") -> None:
        if kind == protocol.MsgType.FRAME:
            attempted.set()
            await asyncio.Future[None]()
        await original(channel, kind, payload)
        sent.append(kind)

    monkeypatch.setattr(WebSocketMessages, "send", send)
    client = await connect_receiving_host(support, facts, transport="acp.v1")
    try:
        await client.attach()
        child.stdout.feed_data(b"last frame\n")
        child.kill()
        await asyncio.wait_for(attempted.wait(), 1)
        with pytest.raises(ConnectionError, match="output drain incomplete"):
            await asyncio.wait_for(anext(client.frames(), None), 1)
        await asyncio.wait_for(host.wait_child(), 1)
        assert sent == [protocol.MsgType.ATTACH, protocol.MsgType.HELLO, protocol.MsgType.DRAIN_INCOMPLETE]
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_completed_replay_does_not_retract_a_written_terminal_when_transport_stalls(
    direct: Direct, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child, host, websocket, _, facts = direct
    original = WebSocketMessages.send
    sent: list[protocol.MsgType] = []

    async def send(channel: WebSocketMessages, kind: protocol.MsgType, payload: bytes = b"") -> None:
        await original(channel, kind, payload)
        sent.append(kind)
        if kind == protocol.MsgType.LIVENESS:
            await asyncio.Future[None]()

    monkeypatch.setattr(WebSocketMessages, "send", send)
    async with connect(
        facts["websocket"]["host_control_url"],
        subprotocols=[Subprotocol("acp.v1"), Subprotocol("bearer." + websocket.nonce)], proxy=None,
    ) as client:
        await client.send(protocol.MsgType.ATTACH.value + protocol.pack_attach(0, websocket.nonce.encode()))
        hello = await asyncio.wait_for(client.recv(), 1)
        assert isinstance(hello, bytes) and hello.startswith(protocol.MsgType.HELLO.value)
        child.stdout.feed_data(b"last frame\n")
        assert await asyncio.wait_for(client.recv(), 1) == (
            protocol.MsgType.FRAME.value + protocol.pack_frame(1, b"last frame\n")
        )
        child.kill()
        assert await asyncio.wait_for(client.recv(), 1) == (
            protocol.MsgType.LIVENESS.value + protocol.pack_liveness(False, 0)
        )
        with pytest.raises(ConnectionClosed) as closed:
            await asyncio.wait_for(client.recv(), 2)
        assert closed.value.rcvd is not None
        assert (closed.value.rcvd.code, closed.value.rcvd.reason) == (1011, "Host terminal delivery unconfirmed")
    await asyncio.wait_for(host.wait_child(), 1)
    assert sent == [protocol.MsgType.HELLO, protocol.MsgType.FRAME, protocol.MsgType.LIVENESS]


@pytest.mark.asyncio
async def test_expiry_settlement_during_hello_cannot_overtake_replay(
    direct: Direct, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child, host, _, support, facts = direct
    settling, release_exit = asyncio.Event(), asyncio.Event()
    hello_started, release_hello = asyncio.Event(), asyncio.Event()
    original_send = WebSocketMessages.send

    async def settle(_: ChildProcess) -> int:
        settling.set()
        await release_exit.wait()
        return 0

    async def send(messages: WebSocketMessages, mtype: protocol.MsgType, payload: bytes = b"") -> None:
        if mtype == protocol.MsgType.HELLO:
            hello_started.set()
            await release_hello.wait()
        await original_send(messages, mtype, payload)

    first = await connect_receiving_host(support, facts, transport="acp.v1")
    await first.attach()
    child.stdout.feed_data(b"one\ntwo\nthree\n")
    assert await asyncio.wait_for(anext(first.frames()), 2) == (1, b"one\n")
    assert await asyncio.wait_for(anext(first.frames()), 2) == (2, b"two\n")
    monkeypatch.setattr(protocol, "settle_child_after_expired_drain", settle)
    child.kill()
    await first.close()
    await _released(host)
    await asyncio.wait_for(settling.wait(), 2)
    monkeypatch.setattr(WebSocketMessages, "send", send)
    replacement = await connect_receiving_host(support, facts, transport="acp.v1")
    attaching = asyncio.create_task(replacement.attach())
    try:
        await asyncio.wait_for(hello_started.wait(), 2)
        release_exit.set()
        await asyncio.wait_for(host.wait_child(), 2)
        release_hello.set()
        assert (await asyncio.wait_for(attaching, 2)).max_seq == 2
        assert await asyncio.wait_for(anext(replacement.frames()), 2) == (1, b"one\n")
        assert await asyncio.wait_for(anext(replacement.frames()), 2) == (2, b"two\n")
        with pytest.raises(ConnectionError, match="output drain incomplete"):
            await asyncio.wait_for(anext(replacement.frames(), None), 2)
        assert not replacement.child_alive and host.ack_cursor == 0
    finally:
        release_exit.set()
        release_hello.set()
        attaching.cancel()
        await asyncio.gather(attaching, return_exceptions=True)
        await replacement.close()


@pytest.mark.asyncio
async def test_direct_plain_front_shares_owner_and_releases_on_backpressured_disconnect(
    direct: Direct, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child, host, websocket, support, facts = direct
    blocked, released = asyncio.Event(), asyncio.Event()

    async def drain() -> None:
        blocked.set()
        try:
            await asyncio.Future[None]()
        finally:
            released.set()

    monkeypatch.setattr(child, "drain", drain)
    request = '{"jsonrpc":"2.0","id":8,"method":"session/prompt","params":{}}'
    async with _connect(websocket) as plain:
        await plain.send(request)
        await asyncio.wait_for(blocked.wait(), 2)
        async with _connect(websocket) as competitor:
            with pytest.raises(ConnectionClosed) as closed:
                await competitor.recv()
            assert closed.value.rcvd is not None and closed.value.rcvd.code == 1013
        control = await connect_receiving_host(support, facts, transport="acp.v1")
        try:
            with pytest.raises(ConnectionError):
                await control.attach()
        finally:
            await control.close()
    await asyncio.wait_for(released.wait(), 2)
    await _released(host)
    assert child.writes == [request.encode() + b"\n"] and child.returncode is None


@pytest.mark.asyncio
async def test_selected_upgrade_refuses_old_evidence_bad_auth_and_oversize(direct: Direct) -> None:
    child, host, websocket, support, facts = direct
    with pytest.raises(ValueError, match="did not declare"):
        await connect_receiving_host(
            {**support, "websocket_host_control": [True]}, facts, transport="acp.v1",
        )
    wrong_nonce = "fixture-wrong"
    wrong_state = {
        **facts, "nonce": wrong_nonce,
        "websocket": {**facts["websocket"], "nonce": wrong_nonce},
    }
    with pytest.raises(ConnectionError, match="upgrade refused"):
        await connect_receiving_host(support, wrong_state, transport="acp.v1")
    scheme = "bear" + "er."
    async with connect(
        facts["websocket"]["host_control_url"],
        subprotocols=[Subprotocol("acp.v1"), Subprotocol(scheme + websocket.nonce)], proxy=None,
    ) as malformed:
        await malformed.send(protocol.MsgType.ATTACH.value + b"\0")
        with pytest.raises(ConnectionClosed) as closed:
            await malformed.recv()
        assert closed.value.rcvd is not None and closed.value.rcvd.code == 1002
    async with _connect(websocket) as plain:
        await plain.send("x" * (websocket.max_message_bytes + 1))
        with pytest.raises(ConnectionClosed) as closed:
            await plain.recv()
        assert closed.value.rcvd is not None and closed.value.rcvd.code == 1009
    await _released(host)
    assert not child.writes and child.returncode is None


@pytest.mark.asyncio
async def test_relocated_websocket_bundle_serves_and_stops_its_original_child(tmp_path: Path) -> None:
    archive, _ = build_session_host_bundle(tmp_path / "build", websocket=True)
    workdir = tmp_path / "receiver"
    workdir.mkdir()
    relocated = workdir / archive.name
    shutil.copyfile(archive, relocated)
    shutil.rmtree(archive.parent)
    python = getattr(sys, "_base_executable", sys.executable)
    argv = (python, "-I", "-S", str(relocated))
    support_process = await asyncio.create_subprocess_exec(
        *argv, "--support-json", cwd=workdir, stdout=asyncio.subprocess.PIPE, **no_window_kwargs(),
    )
    support_output, _ = await asyncio.wait_for(support_process.communicate(), 5)
    assert support_process.returncode == 0
    support = json.loads(support_output)
    assert support["websocket_host_control"] == [1] and "tcp-frame" in support["transports"]
    context = json.dumps({
        "schema": "agent-bridge.receiving-policy", "version": 1, "marketplaceId": "fixture",
    })
    state = workdir / "host.json"
    (workdir / ".git").mkdir()
    process = await asyncio.create_subprocess_exec(
        *argv, "--cwd", str(workdir), "--state-file", str(state), "--ws-port", "0",
        "--repository-policy-context", context,
        "--", python, "-I", "-S", "-u", "-c", "import sys\nfor line in sys.stdin: print(line, end='')",
        cwd=workdir, **no_window_kwargs(),
    )
    client: HostConnection | None = None
    try:
        for _ in range(200):
            if state.exists():
                break
            assert process.returncode is None, "Packaged Host exited before publishing state"
            await asyncio.sleep(.025)
        facts = json.loads(state.read_text(encoding="utf-8"))
        older = {**support, "transports": ["tcp-frame"]}
        compat = await connect_receiving_host(older, facts, transport="tcp-frame")
        try:
            assert (await compat.attach(nonce=facts["nonce"].encode())).child_pid == facts["child_pid"]
            await compat.detach(reapable=False)
            assert await asyncio.wait_for(anext(compat.frames(), None), 2) is None
        finally:
            await compat.close()
        client = await connect_receiving_host(support, facts, transport="acp.v1")
        hello = await client.attach()
        assert hello.child_pid == facts["child_pid"]
        request = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
        await client.write(request)
        assert await asyncio.wait_for(anext(client.frames()), 2) == (1, request)
        await client.ack(1)
        assert (await client.inspect())["snapshot"]["child_pid"] == hello.child_pid
        await client.terminate()
        assert await asyncio.wait_for(anext(client.frames(), None), 2) is None
        assert not client.child_alive
        assert await asyncio.wait_for(process.wait(), 5) == 0
    finally:
        if client is not None:
            await client.close()
        if process.returncode is None:
            process.kill()
            await asyncio.wait_for(process.wait(), 5)


async def _service_http(
    service: DriverService, path: str, *, credential: str | None = None, extra_headers: str = "",
) -> tuple[int, dict[str, Any]]:
    reader, writer = await asyncio.open_connection("127.0.0.1", service.port)
    prefix = "Bear" + "er "
    authorization = "" if credential is None else "Authorization: " + prefix + credential + "\r\n"
    try:
        writer.write((
            f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{service.port}\r\n"
            + authorization + extra_headers + "Connection: close\r\n\r\n"
        ).encode())
        await writer.drain()
        headers = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)).decode()
        length = next(
            int(line.split(":", 1)[1]) for line in headers.splitlines()
            if line.lower().startswith("content-length:")
        )
        body = await asyncio.wait_for(reader.readexactly(length), 3)
        return int(headers.split()[1]), json.loads(body)
    finally:
        writer.close()
        await writer.wait_closed()


@pytest_asyncio.fixture
async def driver_service(broker: Broker) -> AsyncIterator[Driver]:
    child, host, tcp, _ = broker
    records = [HostEndpoint("original-instance", "fixture-native", 0, tcp, "fixture-tcp")]
    credential = "fixture-service-capability-" + "x" * 32
    service = DriverService(
        credential, inventory=lambda: (list(records), {"availability": "available", "reason": None}),
    )
    await service.serve()
    try:
        yield child, host, tcp, records, service, credential
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_service_inventory_is_authenticated_and_does_not_export_host_capabilities(
    driver_service: Driver,
) -> None:
    child, host, _, _, service, credential = driver_service
    assert (await _service_http(service, "/health"))[0] == 403
    status, health = await _service_http(service, "/health", credential=credential)
    assert status == 200 and health["ready"] and health["transports"] == ["acp.v1"]
    status, inventory = await _service_http(service, "/sessions", credential=credential)
    assert status == 200 and inventory["sessions"] == [{
        "session_id": "fixture-native", "instance_id": "original-instance", "host_pid": 0,
        "acp_path": "/sessions/original-instance/acp",
    }]
    assert "fixture-tcp" not in json.dumps(inventory) and credential not in json.dumps(inventory)
    assert host._front is None and not child.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("headers", [
    "Origin: http://untrusted.invalid\r\n",
    "Host: untrusted.invalid\r\n",
    "Authorization: invalid-duplicate\r\n",
])
async def test_service_http_rejects_ambiguous_or_browser_credentials(
    driver_service: Driver, headers: str,
) -> None:
    child, host, _, _, service, credential = driver_service
    status, _ = await _service_http(
        service, "/sessions", credential=credential, extra_headers=headers,
    )
    assert status == 403 and host._front is None and not child.writes


@pytest.mark.asyncio
async def test_service_relays_original_host_and_detaches_without_native_termination(
    driver_service: Driver,
) -> None:
    child, host, tcp, _, service, credential = driver_service
    request = {
        "jsonrpc": "2.0", "id": 13, "method": "session/prompt",
        "params": {"sessionId": "fixture-native", "prompt": [{"type": "text", "text": "literal"}]},
    }
    async with connect(
        f"ws://127.0.0.1:{service.port}/sessions/original-instance/acp",
        subprotocols=[Subprotocol("acp.v1"), Subprotocol("bearer." + credential)], proxy=None,
    ) as connection:
        await connection.send(json.dumps(request))
        for _ in range(100):
            if child.writes:
                break
            await asyncio.sleep(.005)
        assert [json.loads(value) for value in child.writes] == [request]
        reply = {"jsonrpc": "2.0", "id": 13, "result": {"stopReason": "end_turn"}}
        child.stdout.feed_data((json.dumps(reply) + "\n").encode())
        assert json.loads(await connection.recv()) == reply
    await _released(host)
    await service.close()
    assert child.returncode is None and len(child.writes) == 1
    client = await SessionHostClient.connect(port=tcp)
    try:
        hello = await client.attach(nonce=b"fixture-tcp")
        assert hello.max_seq == host.ack_cursor == 1
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_service_never_follows_replacement_instance_or_creates_a_session(
    driver_service: Driver,
) -> None:
    child, host, tcp, records, service, credential = driver_service
    records[:] = [HostEndpoint("replacement", "fixture-native", 0, tcp, "fixture-tcp")]
    async with connect(
        f"ws://127.0.0.1:{service.port}/sessions/original-instance/acp",
        subprotocols=[Subprotocol("acp.v1"), Subprotocol("bearer." + credential)], proxy=None,
    ) as connection:
        with pytest.raises(ConnectionClosed) as refused:
            await connection.recv()
        assert refused.value.rcvd is not None and refused.value.rcvd.code == 1013
    assert host._front is None and not child.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("matching", [True, False])
async def test_service_accepts_bridge_dual_credentials_only_when_they_agree(
    driver_service: Driver, matching: bool,
) -> None:
    child, host, _, _, service, credential = driver_service
    scheme = "Bear" + "er "
    header = scheme + (credential if matching else "different-capability")
    connection = connect(
        f"ws://127.0.0.1:{service.port}/sessions/original-instance/acp",
        subprotocols=[Subprotocol("acp.v1"), Subprotocol("bearer." + credential)], proxy=None,
        additional_headers={"Authorization": header},
    )
    if matching:
        async with connection as websocket:
            assert websocket.subprotocol == "acp.v1"
    else:
        with pytest.raises(InvalidStatus):
            async with connection:
                pytest.fail("contradictory credentials accepted")
    await _released(host)
    assert child.returncode is None and not child.writes


@pytest.mark.asyncio
async def test_service_drain_keeps_accepted_native_stream_until_frontend_detaches(
    driver_service: Driver,
) -> None:
    child, host, _, _, service, credential = driver_service
    drain = None
    try:
        async with connect(
            f"ws://127.0.0.1:{service.port}/sessions/original-instance/acp",
            subprotocols=[Subprotocol("acp.v1"), Subprotocol("bearer." + credential)], proxy=None,
        ) as connection:
            request = {"jsonrpc": "2.0", "id": 29, "method": "initialize", "params": {}}
            await connection.send(json.dumps(request))
            for _ in range(100):
                if child.writes:
                    break
                await asyncio.sleep(.005)
            assert [json.loads(value) for value in child.writes] == [request]
            drain = asyncio.create_task(service.drain())
            for _ in range(100):
                if service.draining:
                    break
                await asyncio.sleep(.005)
            assert service.draining and not drain.done()
            response = {"jsonrpc": "2.0", "id": 29, "result": {"protocolVersion": 1}}
            child.stdout.feed_data((json.dumps(response) + "\n").encode())
            assert json.loads(await connection.recv()) == response
        await asyncio.wait_for(drain, 3)
        await _released(host)
        assert child.returncode is None and len(child.writes) == 1
    finally:
        if drain is not None and not drain.done():
            drain.cancel()
            await asyncio.gather(drain, return_exceptions=True)


@pytest.mark.asyncio
async def test_acp_ws_literal_permission_roundtrip_and_same_child_tcp_handover(broker: Broker) -> None:
    child, host, tcp, websocket = broker
    literal = 'first line\n"quoted" & literal $value \u00e9'
    request = {
        "jsonrpc": "2.0", "id": 7, "method": "session/prompt",
        "params": {"sessionId": "fixture-native", "prompt": [{"type": "text", "text": literal}]},
    }
    async with _connect(websocket) as connection:
        assert connection.subprotocol == "acp.v1"
        await connection.send(json.dumps(request, indent=2))
        for _ in range(100):
            if child.writes:
                break
            await asyncio.sleep(0.005)
        assert len(child.writes) == 1 and json.loads(child.writes[0]) == request
        competitor = await SessionHostClient.connect(port=tcp)
        try:
            with pytest.raises(ConnectionError):
                await competitor.attach(nonce=b"fixture-tcp")
        finally:
            await competitor.close()
        async with _connect(websocket) as other_connection:
            with pytest.raises(ConnectionClosed) as refused:
                await other_connection.recv()
            assert refused.value.rcvd is not None and refused.value.rcvd.code == 1013
        permission = {"jsonrpc": "2.0", "id": "permit",
                      "method": "session/request_permission", "params": {}}
        child.stdout.feed_data((json.dumps(permission) + "\n").encode())
        assert json.loads(await connection.recv()) == permission
        response = {"jsonrpc": "2.0", "id": "permit", "result": {"outcome": "approved"}}
        await connection.send(json.dumps(response))
        final = {"jsonrpc": "2.0", "id": 7, "result": {"stopReason": "end_turn"}}
        child.stdout.feed_data((json.dumps(final) + "\n").encode())
        assert json.loads(await connection.recv()) == final
    await _released(host)
    assert child.returncode is None and json.loads(child.writes[-1]) == response
    client = await SessionHostClient.connect(port=tcp)
    try:
        hello = await client.attach(nonce=b"fixture-tcp")
        assert hello.child_pid == 0 and hello.max_seq == 2
        assert host.ack_cursor == 2
        await client.terminate()
        assert [frame async for frame in client.frames()] == []
        assert not client.child_alive
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["nonce", "origin", "host", "path", "duplicate-auth", "protocol"])
async def test_ws_refuses_untrusted_handshake_without_controller_effects(
    broker: Broker, kind: str,
) -> None:
    child, host, _, websocket = broker
    url = f"ws://127.0.0.1:{websocket.port}/acp"
    protocols = [Subprotocol("acp.v1"), Subprotocol("bearer." + websocket.nonce)]
    headers = {}
    if kind == "nonce":
        protocols[-1] = Subprotocol("bearer.wrong")
    elif kind == "origin":
        headers["Origin"] = "http://untrusted.invalid"
    elif kind == "host":
        headers["Host"] = "untrusted.invalid"
    elif kind == "path":
        url += "/other"
    elif kind == "duplicate-auth":
        protocols += [Subprotocol("bearer.wrong")]
    else:
        protocols.remove(Subprotocol("acp.v1"))
    with pytest.raises(InvalidStatus):
        async with connect(url, subprotocols=protocols, additional_headers=headers, proxy=None):
            pytest.fail("untrusted handshake accepted")
    assert host._front is None and not child.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [b"{}", "[]", '{"jsonrpc":"1.0"}', "{}\n{}"])
async def test_ws_refuses_malformed_rpc_without_child_effects(
    broker: Broker, payload: str | bytes,
) -> None:
    child, host, _, websocket = broker
    async with _connect(websocket) as connection:
        await connection.send(payload)
        with pytest.raises(ConnectionClosed):
            await connection.recv()
    await _released(host)
    assert child.returncode is None and not child.writes


@pytest.mark.asyncio
async def test_ws_child_exit_drains_last_rpc_without_custom_envelope(broker: Broker) -> None:
    child, _, _, websocket = broker
    async with _connect(websocket) as connection:
        # A first inbound message proves attachment completed.
        await connection.send('{"jsonrpc":"2.0","method":"session/cancel","params":{}}')
        while not child.writes:
            await asyncio.sleep(0.005)
        final = '{"jsonrpc":"2.0","id":9,"result":{"stopReason":"end_turn"}}'
        child.stdout.feed_data((final + "\n").encode())
        child.kill()
        assert await connection.recv() == final
        with pytest.raises(ConnectionClosed) as closed:
            await connection.recv()
        assert closed.value.rcvd is not None and closed.value.rcvd.code == 1000


@pytest.mark.asyncio
async def test_ws_readiness_failure_closes_both_listeners_and_owned_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    child = _Child()
    child.pid = 0
    ports: list[int] = []

    async def spawn(*args: Any, **kwargs: Any) -> _Child:
        return child

    serve_tcp, serve_ws = SessionHost.serve, DirectWebSocket.serve

    async def tcp(self: SessionHost, *args: Any, **kwargs: Any) -> int:
        port = await serve_tcp(self, *args, **kwargs)
        ports.append(port)
        return port

    async def ws(self: DirectWebSocket, *args: Any, **kwargs: Any) -> int:
        port = await serve_ws(self, *args, **kwargs)
        ports.append(port)
        return port

    def failed_publish(*args: Any) -> None:
        raise OSError("fixture readiness publication failed")

    monkeypatch.setattr(launcher, "_spawn_child", spawn)
    monkeypatch.setattr(launcher, "apply_host_survival", lambda: None)
    monkeypatch.setattr(launcher, "_require_receiving_policy", lambda *args: None)
    monkeypatch.setattr(launcher, "_write_host_state", failed_publish)
    monkeypatch.setattr(SessionHost, "serve", tcp)
    monkeypatch.setattr(DirectWebSocket, "serve", ws)
    with pytest.raises(OSError, match="readiness publication failed"):
        await launcher.run_host(["inert-fixture"], state_file=tmp_path / "state.json", ws_port=0)
    assert child.returncode == 0 and len(ports) == 2
    for port in ports:
        with pytest.raises(OSError):
            await asyncio.open_connection("127.0.0.1", port)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy,ws_port", [("acp", None), ("acp", 0), ("legacy", None)])
async def test_standalone_authentication_is_mandatory_except_explicit_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, policy: str, ws_port: int | None,
) -> None:
    child = _Child()
    child.pid = 0

    async def spawn(*args: Any, **kwargs: Any) -> _Child:
        return child

    monkeypatch.delenv(launcher._NONCE_ENV, raising=False)
    monkeypatch.setattr(launcher, "_spawn_child", spawn)
    monkeypatch.setattr(launcher, "apply_host_survival", lambda: None)
    monkeypatch.setattr(launcher, "_require_receiving_policy", lambda *args: None)
    ready = asyncio.Event()
    state = tmp_path / "host.json"
    task = asyncio.create_task(launcher.run_host(
        ["inert-fixture"], state_file=state, ready=ready,
        lifetime_policy=policy, ws_port=ws_port,
    ))
    client = None
    try:
        await asyncio.wait_for(ready.wait(), 2)
        facts = json.loads(state.read_text())
        if policy == "acp":
            assert len(facts["nonce"]) == 64
            for token in (b"", b"wrong"):
                rejected = await SessionHostClient.connect(port=facts["port"])
                try:
                    with pytest.raises(ConnectionError):
                        await rejected.attach(nonce=token)
                finally:
                    await rejected.close()
            assert not child.writes and child.returncode is None
            if ws_port is not None:
                assert facts["websocket"]["nonce"] == facts["nonce"]
        else:
            assert facts["nonce"] == ""
        client = await SessionHostClient.connect(port=facts["port"])
        await client.attach(nonce=facts["nonce"].encode())
        await client.terminate()
        assert [frame async for frame in client.frames()] == []
        assert child.returncode == 0
        if policy == "acp":
            done, _ = await asyncio.wait((task,), timeout=2)
            assert done, "Child exit must finish host shutdown before the client disconnects"
            await task
    finally:
        if client is not None:
            await client.close()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", ["disconnect", "drain"])
async def test_ws_disconnect_releases_backpressured_controller(
    broker: Broker, monkeypatch: pytest.MonkeyPatch, shutdown: str,
) -> None:
    child, host, tcp, websocket = broker
    client_blocked, child_blocked = asyncio.Event(), asyncio.Event()
    cancelled: set[str] = set()
    original_write = SessionHostClient.write

    async def write(client: SessionHostClient, payload: bytes) -> None:
        await original_write(client, payload)
        client_blocked.set()
        try:
            await asyncio.Future[None]()
        finally:
            cancelled.add("client")

    async def drain() -> None:
        child_blocked.set()
        try:
            await asyncio.Future[None]()
        finally:
            cancelled.add("child")

    monkeypatch.setattr(SessionHostClient, "write", write)
    monkeypatch.setattr(child, "drain", drain)
    async with _connect(websocket) as connection:
        await connection.send('{"jsonrpc":"2.0","method":"session/cancel","params":{}}')
        await asyncio.wait_for(client_blocked.wait(), 2)
        await asyncio.wait_for(child_blocked.wait(), 2)
        if shutdown == "drain":
            await asyncio.wait_for(websocket.close(drain=True), 14)
        else:
            await connection.close()
    await _released(host)
    assert cancelled == {"client", "child"}
    assert child.returncode is None and len(child.writes) == 1
    assert not websocket._handlers
    client = await SessionHostClient.connect(port=tcp)
    try:
        await client.attach(nonce=b"fixture-tcp")
    finally:
        await client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["attach", "drain"])
async def test_ws_handles_pre311_asyncio_timeout_class(
    broker: Broker, monkeypatch: pytest.MonkeyPatch, operation: str,
) -> None:
    child, host, _, websocket = broker

    class LegacyTimeout(Exception):
        pass

    compatibility = SimpleNamespace(**vars(asyncio))
    compatibility.TimeoutError = LegacyTimeout
    if operation == "attach":
        async def attach_timeout(*args: Any, **kwargs: Any) -> None:
            raise LegacyTimeout()

        monkeypatch.setattr(SessionHostClient, "attach", attach_timeout)
        monkeypatch.setattr(ws_transport, "asyncio", compatibility)
        async with _connect(websocket) as connection:
            with pytest.raises(ConnectionClosed) as closed:
                await connection.recv()
            assert closed.value.rcvd is not None and closed.value.rcvd.code == 1013
        await websocket.close()
    else:
        async with _connect(websocket) as connection:
            await connection.send('{"jsonrpc":"2.0","method":"session/cancel","params":{}}')
            while not child.writes:
                await asyncio.sleep(0.005)

            async def wait_timeout(awaitable: Awaitable[Any], seconds: float) -> Any:
                if seconds == 10:
                    raise LegacyTimeout()
                return await asyncio.wait_for(awaitable, seconds)

            compatibility.wait_for = wait_timeout
            monkeypatch.setattr(ws_transport, "asyncio", compatibility)
            await websocket.close(drain=True)
    await _released(host)
    assert child.returncode is None and not websocket._handlers


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_type", [protocol.MsgType.HELLO, protocol.MsgType.FRAME])
async def test_disconnect_during_initial_output_releases_controller_and_retains_replay(
    broker: Broker, monkeypatch: pytest.MonkeyPatch, blocked_type: protocol.MsgType,
) -> None:
    child, host, tcp, _ = broker
    frame = b'{"jsonrpc":"2.0","id":9,"result":{}}\n'
    child.stdout.feed_data(frame)
    while host.max_seq != 1:
        await asyncio.sleep(0.005)
    blocked = asyncio.Event()
    send = protocol.write_message

    async def backpressured(
        writer: asyncio.StreamWriter, kind: protocol.MsgType, payload: bytes = b"",
    ) -> None:
        if kind == blocked_type and not blocked.is_set():
            blocked.set()
            await asyncio.Future[None]()
        await send(writer, kind, payload)

    monkeypatch.setattr(protocol, "write_message", backpressured)
    first = await SessionHostClient.connect(port=tcp)
    try:
        await protocol.write_message(
            first._writer, protocol.MsgType.ATTACH, protocol.pack_attach(0, b"fixture-tcp"),
        )
        await asyncio.wait_for(blocked.wait(), 2)
    finally:
        await first.close()
    await _released(host)
    assert child.returncode is None and host.ack_cursor == 0
    restored = await SessionHostClient.connect(port=tcp)
    try:
        hello = await restored.attach(nonce=b"fixture-tcp")
        assert hello.max_seq == 1
        assert await asyncio.wait_for(anext(restored.frames()), 2) == (1, frame)
        await restored.ack(1)
    finally:
        await restored.close()
