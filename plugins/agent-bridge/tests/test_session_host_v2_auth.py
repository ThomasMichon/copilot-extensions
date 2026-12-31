"""Session Host v2 challenge-response: mutual proof, replay, bounds and refusal."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import replace
import json
import os
import secrets
import socket
import sys
from typing import Any

import pytest
from agent_remote_driver.session_host import host as host_mod
from agent_remote_driver.session_host import host_auth, host_peer
from agent_remote_driver.session_host import protocol as proto
from agent_remote_driver.session_host.host import SessionHost
from agent_remote_driver.session_host.host_custody import boot_id, process_start_ticks
from agent_remote_driver.session_host.inspection import CONTRACT

from test_session_host import _FakeChild, _as_child, _stub_tree_kill as _stub_tree_kill

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("process"),
    pytest.mark.effect("network"),
]

_LAUNCH = "0123456789abcdef0123456789abcdef"


def _auth(key: bytes | None = None) -> host_auth.HostAuth:
    return host_auth.HostAuth(key=key or bytes(range(32)), sid="sid-1", launch_id=_LAUNCH)


@asynccontextmanager
async def _v2_host(child: _FakeChild | None = None) -> AsyncIterator[tuple[SessionHost, int]]:
    host = SessionHost(_as_child(child or _FakeChild()), v2_auth=_auth())
    port = await host.serve(port=0)
    try:
        yield host, port
    finally:
        await host.close()


def _expected(port: int, changes: dict[str, Any] | None = None) -> host_auth.HostIdentity:
    ident = host_auth.HostIdentity(
        port=port, host_pid=os.getpid(), host_start_ticks=process_start_ticks(os.getpid()),
        boot_id=boot_id(),
    )
    return replace(ident, **(changes or {}))


async def _connect(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection("127.0.0.1", port)


async def _closed(reader: asyncio.StreamReader) -> bool:
    try:
        return await asyncio.wait_for(reader.read(), 5) == b""
    except ConnectionResetError:
        # The Host closed with our unread bytes queued, which resets.
        return True


async def _with(port: int, body: Callable[[asyncio.StreamReader, asyncio.StreamWriter],
                                         Awaitable[Any]]) -> Any:
    reader, writer = await _connect(port)
    try:
        return await body(reader, writer)
    finally:
        writer.close()
        with suppress(ConnectionResetError, BrokenPipeError):
            await writer.wait_closed()


@pytest.mark.asyncio
async def test_inspect_handshake_returns_bound_snapshot_without_sending_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[bytes] = []
    async with _v2_host() as (host, port):
        async def body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> Any:
            real_write = writer.write

            def capture(data: bytes | bytearray | memoryview) -> None:
                sent.append(bytes(data))
                real_write(data)

            monkeypatch.setattr(writer, "write", capture)
            generation = await host_auth.client_handshake(
                reader, writer, _auth(), _expected(port), purpose="inspect",
            )
            reply = await proto.read_message(reader)
            assert await _closed(reader)
            return generation, reply

        generation, reply = await _with(port, body)
    assert generation == host._inspection_generation
    assert reply is not None and reply[0] == proto.MsgType.PONG
    snap = json.loads(reply[1])
    assert snap["contract"] == CONTRACT and snap["version"] == 2
    assert snap["launch_id"] == _LAUNCH and snap["port"] == port
    assert snap["host_pid"] == os.getpid() and snap["boot_id"] == boot_id()
    assert "nonce" not in snap and "credential" not in snap
    wire = b"".join(sent)
    assert bytes(range(32)) not in wire and b"sid-1" not in wire


@pytest.mark.asyncio
async def test_attach_handshake_admits_front_and_replays_from_cursor() -> None:
    child = _FakeChild()
    async with _v2_host(child) as (host, port):
        child.feed_frame(b'{"id":1}')
        child.feed_frame(b'{"id":2}')
        await asyncio.sleep(.05)

        async def body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> Any:
            await host_auth.client_handshake(
                reader, writer, _auth(), _expected(port), purpose="attach",
                last_acked=1,
            )
            hello = await proto.read_message(reader)
            frame = await proto.read_message(reader)
            return hello, frame

        hello, frame = await _with(port, body)
    assert hello is not None and hello[0] == proto.MsgType.HELLO
    assert proto.unpack_u64(hello[1][:8]) == 2
    assert frame is not None and frame[0] == proto.MsgType.FRAME
    assert proto.unpack_frame(frame[1]) == (2, b'{"id":2}\n')


@pytest.mark.asyncio
async def test_wrong_key_is_rejected_by_bridge_before_proof_is_sent() -> None:
    async with _v2_host() as (host, port):
        async def body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            with pytest.raises(host_auth.HandshakeError, match="host proof"):
                await host_auth.client_handshake(
                    reader, writer, _auth(b"\x01" * 32), _expected(port),
                    purpose="inspect",
                )

        await _with(port, body)


@pytest.mark.parametrize("change", [
    {"port": 1}, {"host_pid": 1}, {"host_start_ticks": "999"}, {"boot_id": "other"},
    {"host_generation": "f" * 32},
])
@pytest.mark.asyncio
async def test_bridge_rejects_a_host_that_is_not_the_expected_process(
    change: dict[str, Any],
) -> None:
    async with _v2_host() as (host, port):
        async def body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            with pytest.raises(host_auth.HandshakeError):
                await host_auth.client_handshake(
                    reader, writer, _auth(), _expected(port, change),
                    purpose="inspect",
                )

        await _with(port, body)


async def _run_c_r(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                   purpose: str = "inspect") -> tuple[bytes, bytes, bytes]:
    c1 = secrets.token_bytes(32)
    await proto.write_message(writer, proto.MsgType.CHALLENGE,
                              host_auth.pack_challenge(purpose, c1))
    reply = await proto.read_message(reader)
    assert reply is not None and reply[0] == proto.MsgType.RESPONSE
    c2, _launch, _gen, mac_h = host_auth.parse_response(reply[1])
    return c1, c2, mac_h


@pytest.mark.asyncio
async def test_host_rejects_replayed_and_reflected_proofs() -> None:
    auth = _auth()
    async with _v2_host() as (_host, port):
        async def first(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bytes:
            c1, c2, _ = await _run_c_r(reader, writer)
            prove = host_auth.pack_prove(
                "inspect", b"", host_auth.client_mac(auth, c1, c2, port, "inspect", b""),
            )
            await proto.write_message(writer, proto.MsgType.PROVE, prove)
            reply = await proto.read_message(reader)
            assert reply is not None and reply[0] == proto.MsgType.PONG
            return prove

        old_prove = await _with(port, first)

        async def replay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await _run_c_r(reader, writer)
            await proto.write_message(writer, proto.MsgType.PROVE, old_prove)
            assert await _closed(reader)

        async def reflect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            _c1, _c2, mac_h = await _run_c_r(reader, writer)
            await proto.write_message(writer, proto.MsgType.PROVE,
                                      host_auth.pack_prove("inspect", b"", mac_h))
            assert await _closed(reader)

        await _with(port, replay)
        await _with(port, reflect)


@pytest.mark.asyncio
async def test_host_rejects_purpose_change_between_challenge_and_proof() -> None:
    auth = _auth()
    async with _v2_host() as (_host, port):
        async def body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            c1, c2, _ = await _run_c_r(reader, writer, "inspect")
            args = host_auth.op_args("attach", 0)
            await proto.write_message(writer, proto.MsgType.PROVE, host_auth.pack_prove(
                "attach", args, host_auth.client_mac(auth, c1, c2, port, "attach", args),
            ))
            assert await _closed(reader)

        await _with(port, body)


@pytest.mark.parametrize("payload", [
    proto.encode(proto.MsgType.PING, b"{}"),
    proto.encode(proto.MsgType.ATTACH, proto.pack_attach(0)),
    proto.encode(proto.MsgType.PROVE, b""),
    proto.encode(proto.MsgType.CHALLENGE, b"\x00\x00\x00\x01"),
    proto.encode(proto.MsgType.CHALLENGE,
                 host_auth.pack_challenge("inspect", bytes(32)) + b"x"),
    proto.encode(proto.MsgType.CHALLENGE,
                 host_auth.encode_fields(3, "inspect", bytes(32))),
    proto.encode(proto.MsgType.CHALLENGE, host_auth.pack_challenge("shutdown", bytes(32))),
    proto.encode(proto.MsgType.CHALLENGE, host_auth.pack_challenge("inspect", bytes(31))),
    b"\x00\x00\x02\x01C" + bytes(512),
])
@pytest.mark.asyncio
async def test_host_closes_on_malformed_oversized_or_v1_first_frames(payload: bytes) -> None:
    async with _v2_host() as (_host, port):
        async def body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            with suppress(ConnectionResetError, BrokenPipeError):
                writer.write(payload)
                await writer.drain()
            assert await _closed(reader)

        await _with(port, body)


@pytest.mark.asyncio
async def test_host_drops_a_handshake_that_misses_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_auth, "PREAUTH_DEADLINE_S", 0.2)
    async with _v2_host() as (_host, port):
        async def body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await _run_c_r(reader, writer)
            assert await _closed(reader)

        await _with(port, body)


@pytest.mark.asyncio
async def test_unauthenticated_connections_are_capped() -> None:
    async with _v2_host() as (host, port):
        idle = [await _connect(port) for _ in range(host_auth.MAX_PREAUTH)]
        try:
            for _ in range(50):
                if host._preauth == host_auth.MAX_PREAUTH:
                    break
                await asyncio.sleep(.01)
            assert host._preauth == host_auth.MAX_PREAUTH
            reader, writer = await _connect(port)
            assert await _closed(reader)
            writer.close()
        finally:
            for _reader, writer in idle:
                writer.close()
        for _ in range(100):
            if host._preauth == 0:
                break
            await asyncio.sleep(.01)
        assert host._preauth == 0

        async def body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await host_auth.client_handshake(
                reader, writer, _auth(), _expected(port), purpose="inspect",
            )

        await _with(port, body)


@pytest.mark.asyncio
async def test_connection_from_another_user_is_closed_before_the_handshake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not hasattr(os, "getuid"):
        pytest.skip("POSIX uids only")
    monkeypatch.setattr(host_mod, "_peer_uid", lambda _s, _p: os.getuid() + 1)
    async with _v2_host() as (_host, port):
        async def body(reader: asyncio.StreamReader, _writer: asyncio.StreamWriter) -> None:
            assert await _closed(reader)

        await _with(port, body)
        assert _host._preauth == 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux inet_diag lookup")
@pytest.mark.asyncio
async def test_peer_uid_finds_the_connecting_socket_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if not hasattr(os, "getuid"):
        pytest.skip("POSIX uids only")

    def no_table_scan(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the peer lookup must not read a socket table")

    # One exact kernel lookup per connection; a table walk would let an
    # unauthenticated flood stall the Host's event loop.
    monkeypatch.setattr("builtins.open", no_table_scan)
    seen: list[int | None] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        seen.append(host_peer._peer_uid(writer.get_extra_info("sockname"),
                                        writer.get_extra_info("peername")))
        writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        reader, writer = await _connect(port)
        await reader.read()
        writer.close()
    finally:
        server.close()
        await server.wait_closed()
    assert seen == [os.getuid()]
    assert host_peer._peer_uid(("not-an-ip", 1), ("127.0.0.1", 2)) is None
    assert host_peer._peer_uid(("127.0.0.1", port), ("127.0.0.1", 1)) is None
    assert host_peer._peer_uid(("127.0.0.1", port), ("::1", 2)) is None


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux inet_diag lookup")
def test_peer_uid_has_no_owner_for_a_peer_that_already_closed() -> None:
    # The kernel answers for a closed peer with a time-wait entry whose uid
    # reads as 0; that must not be taken as the peer's owner.
    if not hasattr(os, "getuid"):
        pytest.skip("POSIX uids only")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client = socket.create_connection(listener.getsockname())
        conn, _ = listener.accept()
        with client, conn:
            sockname, peername = conn.getsockname(), conn.getpeername()
            assert host_peer._peer_uid(sockname, peername) == os.getuid()
            client.close()
            conn.settimeout(5)
            assert conn.recv(1) == b""
            assert host_peer._peer_uid(sockname, peername) is None


@pytest.mark.asyncio
async def test_v1_host_refuses_a_v2_challenge() -> None:
    host = SessionHost(_as_child(_FakeChild()), nonce="v1-nonce")
    port = await host.serve(port=0)
    try:
        async def body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            with pytest.raises(host_auth.HandshakeError):
                await host_auth.client_handshake(
                    reader, writer, _auth(), _expected(port), purpose="inspect",
                )

        await _with(port, body)
        assert host._front is None
    finally:
        await host.close()


@pytest.mark.asyncio
async def test_auth_values_are_validated_and_the_key_is_never_rendered() -> None:
    auth = _auth()
    assert bytes(range(32)).hex() not in repr(auth) and "key" not in repr(auth)
    for bad in ({"key": b"short"}, {"sid": ""}, {"launch_id": "A" * 32}):
        with pytest.raises(ValueError):
            replace(auth, **bad)
    with pytest.raises(TypeError):
        host_auth.encode_fields(True)
    with pytest.raises(ValueError):
        host_auth.op_args("attach", None)
    with pytest.raises(ValueError):
        SessionHost(_as_child(_FakeChild()), nonce="v1", v2_auth=auth)
    with pytest.raises(proto.ProtocolError):
        host_auth.decode_fields(host_auth.encode_fields(b"a") + b"\x00", 1)
    with pytest.raises(proto.ProtocolError):
        host_auth._decimal(b"01")
