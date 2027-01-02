"""Far-side v2 handshake client against a real in-process v2 Session Host."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
import json
import os
import sys
from typing import Any

import pytest

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("process"),
    pytest.mark.effect("network"),
]

if sys.platform != "linux":
    pytest.skip("the v2 Host binds Linux boot and start-tick identity", allow_module_level=True)

from agent_remote_driver.session_host import host_auth, inspection
from agent_remote_driver.session_host import protocol as proto
from agent_remote_driver.session_host.host import SessionHost
from agent_remote_driver.session_host.host_custody import boot_id, process_start_ticks
from agent_remote_driver.session_preferences import MAX_RECEIPT_BYTES

from agent_bridge.session_host import far_side_client as client
from agent_bridge.session_host import far_side_v2 as fs
from test_session_host import _FakeChild, _as_child, _stub_tree_kill as _stub_tree_kill
from test_session_host_v2_auth import _LAUNCH
from test_session_host_v2_shutdown import _subreaper

_SECRET = bytes(range(32)).hex()
_LOOPBACK = "127.0.0.1"


def _auth(secret: str = _SECRET) -> host_auth.HostAuth:
    return fs.make_auth(secret, "sid-1", _LAUNCH)


def _expected(port: int, **changes: Any) -> host_auth.HostIdentity:
    values: dict[str, Any] = {
        "port": port, "host_pid": os.getpid(),
        "host_start_ticks": int(process_start_ticks(os.getpid())), "boot_id": boot_id(),
    }
    values.update(changes)
    return fs.expected_identity(**values)


@asynccontextmanager
async def _host(child: _FakeChild | None = None,
                **kwargs: Any) -> AsyncIterator[tuple[SessionHost, int]]:
    host = SessionHost(_as_child(child or _FakeChild()), v2_auth=_auth(), **kwargs)
    port = await host.serve(port=0)
    try:
        yield host, port
    finally:
        await host.close()


@asynccontextmanager
async def _server(
    handle: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
) -> AsyncIterator[int]:
    """A loopback listener standing in for a forward whose far end misbehaves."""
    async def close_after_reply(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await handle(reader, writer)
        finally:
            writer.close()

    server = await asyncio.start_server(close_after_reply, _LOOPBACK, 0)
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        server.close()
        await server.wait_closed()


async def _close_at_once(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    writer.close()


async def _never_answer(reader: asyncio.StreamReader, _writer: asyncio.StreamWriter) -> None:
    await reader.read()


async def _wrong_frame(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    await proto.read_message(reader)
    await proto.write_message(writer, proto.MsgType.PONG, b"{}")
    await reader.read()


_GENERATION = "e" * 32


def _answer_then_close(
    fault: str,
) -> Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]:
    """A far end that sends one RESPONSE and then closes without answering.

    ``fault`` is what is wrong with the RESPONSE: ``launch``, ``generation``
    or ``mac``. With ``none`` it is correct, and the close follows the proof.
    """
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        message = await proto.read_message(reader)
        assert message is not None
        purpose, c1 = host_auth.parse_challenge(message[1])
        c2 = bytes(host_auth.NONCE_BYTES)
        generation = "d" * 32 if fault == "generation" else _GENERATION
        ident = _expected(writer.get_extra_info("sockname")[1], host_generation=generation)
        mac = host_auth.host_mac(_auth(), c1, c2, ident, purpose)
        if fault == "mac":
            mac = bytes(byte ^ 0xFF for byte in mac)
        launch_id = "f" * 32 if fault == "launch" else _LAUNCH
        await proto.write_message(writer, proto.MsgType.RESPONSE, host_auth.pack_response(
            c2, launch_id, generation, mac,
        ))
        if fault == "none":
            await proto.read_message(reader)
        writer.close()

    return handle


def test_make_auth_matches_the_host_key_binding() -> None:
    auth = _auth()
    assert (auth.key, auth.sid, auth.launch_id) == (bytes(range(32)), "sid-1", _LAUNCH)
    assert repr(auth.key) not in repr(auth)


@pytest.mark.asyncio
async def test_inspect_returns_the_bound_snapshot() -> None:
    async with _host() as (host, port):
        result = await client.inspect(_LOOPBACK, port, _auth(), _expected(port))
    assert result["state"] == "responsive"
    assert result["generation"] == host._inspection_generation
    snapshot = result["snapshot"]
    assert set(snapshot) == set(client._SNAPSHOT_KEYS)
    assert snapshot["host_pid"] == os.getpid() and snapshot["child_pid"] == 4242


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"secret": "ff" * 32}, {"port": 1}, {"host_pid": 2}, {"host_start_ticks": 1},
    {"boot_id": "00000000-0000-4000-8000-000000000009"}, {"host_generation": "e" * 32},
])
async def test_inspect_rejects_a_host_that_does_not_prove_the_record(
    change: dict[str, Any],
) -> None:
    secret = change.pop("secret", _SECRET)
    async with _host() as (_host_obj, port):
        values = {"port": port, **change}
        result = await client.inspect(_LOOPBACK, port, _auth(secret), _expected(**values))
    assert result == {"state": "rejected", "reason": "host-inspection-rejected"}


@pytest.mark.asyncio
async def test_inspect_reports_a_snapshot_that_disagrees_with_the_record_as_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _host() as (host, port):
        real = host._inspection_snapshot

        def drifted() -> dict[str, Any]:
            return {**real(), "host_pid": os.getpid() + 1}

        monkeypatch.setattr(host, "_inspection_snapshot", drifted)
        result = await client.inspect(_LOOPBACK, port, _auth(), _expected(port))
    assert result == {"state": "invalid", "reason": "host-inspection-invalid"}


@pytest.mark.asyncio
@pytest.mark.parametrize(("handle", "state"), [
    (_close_at_once, "unavailable"), (_never_answer, "timed_out"), (_wrong_frame, "rejected"),
])
async def test_inspect_failures_are_value_free_and_never_prove_death(
    handle: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]],
    state: str,
) -> None:
    async with _server(handle) as port:
        result = await client.inspect(
            _LOOPBACK, port, _auth(), _expected(port), timeout=0.5,
        )
    assert result == {"state": state, "reason": f"host-inspection-{state}"}


@pytest.mark.asyncio
async def test_inspect_of_a_closed_port_is_unavailable() -> None:
    async with _server(_close_at_once) as port:
        pass
    result = await client.inspect(_LOOPBACK, port, _auth(), _expected(port), timeout=2)
    assert result["state"] == "unavailable"


def _pong(**changes: Any) -> bytes:
    value: dict[str, Any] = {
        "contract": inspection.CONTRACT, "version": 2, "launch_id": _LAUNCH,
        "host_pid": 4000, "host_generation": "d" * 32, "child_pid": 4242,
        "child_alive": True, "turn_in_flight": False, "turn_tracking_reliable": True,
        "max_seq": 3, "frontend_ack": 2, "buffer_depth": 1, "last_child_frame_age_s": 0.5,
        "host_start_ticks": "77", "boot_id": "00000000-0000-4000-8000-000000000001",
        "port": 40000,
    }
    value.update(changes)
    return json.dumps(value).encode()


@pytest.mark.asyncio
@pytest.mark.parametrize("opted_in", [False, True])
async def test_attachment_inspection_does_not_change_standard_v2_pong(opted_in: bool) -> None:
    async with _host(v2_attachment_evidence=opted_in) as (_host_instance, port):
        auth, expected = _auth(), _expected(port)
        ordinary = await client.inspect(_LOOPBACK, port, auth, expected)
        assert ordinary["state"] == "responsive"
        assert set(ordinary["snapshot"]) == set(client._SNAPSHOT_KEYS)
        extension = await client.inspect(_LOOPBACK, port, auth, expected, include_attachment=True)
        if opted_in:
            assert extension["state"] == "responsive"
            assert extension["snapshot"][inspection.ATTACHMENT_EPOCH] is None
        else:
            assert extension["state"] != "responsive"


@pytest.mark.asyncio
async def test_ordinary_attach_keeps_legacy_preference_wire_on_opted_host() -> None:
    from agent_remote_driver.session_preferences import execution_receipt, validate_receipt

    child = _FakeChild()
    receipt = execution_receipt([], None, child.pid)
    async with _host(child, preference_receipt=receipt, v2_attachment_evidence=True) as (_host_instance, port):
        reader, writer = await asyncio.open_connection(_LOOPBACK, port)
        try:
            await host_auth.client_handshake(reader, writer, _auth(), _expected(port), purpose="attach", last_acked=0)
            hello = await proto.read_message(reader)
            assert hello is not None and hello[0] is proto.MsgType.HELLO
            assert validate_receipt(json.loads(hello[1][16:]), child.pid) == receipt
        finally:
            writer.close()
            await writer.wait_closed()


def test_optional_hello_epoch_preserves_receipt_and_prefix() -> None:
    from agent_remote_driver.session_preferences import MAX_RECEIPT_BYTES, execution_receipt

    receipt = execution_receipt([], None, 4242)
    padding = MAX_RECEIPT_BYTES - len(json.dumps({**receipt, "reason": ""}))
    large = {**receipt, "reason": "x" * padding}
    old_wire = inspection.hello_payload(3, 4242, large, attachment_epoch=None)
    assert len(old_wire) == MAX_RECEIPT_BYTES + 16
    hello, epoch = client._parse_hello(inspection.hello_payload(3, 4242, large, attachment_epoch=1))
    assert (hello.max_seq, hello.child_pid, hello.preference_receipt, epoch) == (3, 4242, large, None)

    malformed = old_wire[:16] + json.dumps({
        inspection.ATTACHMENT_EPOCH: True,
        "preference_receipt": receipt,
    }).encode()
    hello, epoch = client._parse_hello(malformed)
    assert (hello.max_seq, hello.child_pid, hello.preference_receipt, epoch) == (3, 4242, receipt, None)


def test_pong_attachment_field_must_match_requested_mode() -> None:
    with pytest.raises(fs.FarSideError, match="bad-reply"):
        client.parse_pong(_pong(attachment_epoch=1), _auth(), _pong_expected(), "d" * 32)
    with pytest.raises(fs.FarSideError, match="bad-reply"):
        client.parse_pong(_pong(), _auth(), _pong_expected(), "d" * 32, include_attachment=True)
    observed = client.parse_pong(
        _pong(attachment_epoch=None), _auth(), _pong_expected(), "d" * 32, include_attachment=True,
    )
    assert observed["attachment_epoch"] is None


@pytest.mark.asyncio
async def test_old_host_refuses_attachment_evidence_without_displacing_front(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_auth, "PURPOSES", frozenset({"inspect", "attach", "terminate"}))
    child = _FakeChild()
    async with _host(child, lifetime_policy="acp") as (host, port):
        auth, expected = _auth(), _expected(port)
        child.stdout.feed_data(b'{"jsonrpc":"2.0","method":"session/update"}\n')
        async def first_frame() -> None:
            while host.max_seq < 1:
                await asyncio.sleep(.005)

        await asyncio.wait_for(first_frame(), 2)
        first = await client.open_attach(_LOOPBACK, port, auth, expected, last_acked=1)
        front = host._front
        assert front is not None and host.ack_cursor == 1
        try:
            with pytest.raises(fs.FarSideError):
                await client.open_attach(_LOOPBACK, port, auth, expected, last_acked=0, include_attachment=True)
            assert host._front is front and not front.closed and host.ack_cursor == 1
        finally:
            await first.client.close()

        async def detached() -> None:
            while host._front is not None:
                await asyncio.sleep(.005)

        await asyncio.wait_for(detached(), 2)
        later = await client.open_attach(_LOOPBACK, port, auth, expected, last_acked=1)
        try:
            assert later.attachment_epoch is None and host._front is not front and host.ack_cursor == 1
        finally:
            await later.client.close()


def _pong_expected() -> host_auth.HostIdentity:
    return fs.expected_identity(
        port=40000, host_pid=4000, host_start_ticks=77,
        boot_id="00000000-0000-4000-8000-000000000001",
    )


def test_parse_pong_keeps_only_the_snapshot() -> None:
    snapshot = client.parse_pong(_pong(), _auth(), _pong_expected(), "d" * 32)
    assert snapshot["max_seq"] == 3 and "launch_id" not in snapshot and "port" not in snapshot


@pytest.mark.parametrize("change", [
    {"contract": "other"}, {"version": 1}, {"launch_id": "f" * 32},
    {"host_generation": "e" * 32}, {"host_pid": 4001}, {"port": 40001},
    {"host_start_ticks": 77}, {"boot_id": "00000000-0000-4000-8000-000000000002"},
    {"child_pid": -1}, {"max_seq": True}, {"child_alive": 1},
    {"last_child_frame_age_s": -1}, {"last_child_frame_age_s": "1"}, {"extra": 1},
])
def test_parse_pong_refuses_any_unbound_or_malformed_field(change: dict[str, Any]) -> None:
    with pytest.raises(fs.FarSideError) as error:
        client.parse_pong(_pong(**change), _auth(), _pong_expected(), "d" * 32)
    assert error.value.code == "bad-reply"


@pytest.mark.parametrize("payload", [
    b"{", b"[]", b'{"contract": 1, "contract": 2}', b"x" * (inspection.MAX_BYTES + 1),
])
def test_parse_pong_refuses_unparseable_payloads(payload: bytes) -> None:
    with pytest.raises(fs.FarSideError) as error:
        client.parse_pong(payload, _auth(), _pong_expected(), "d" * 32)
    assert error.value.code == "bad-reply"


@pytest.mark.asyncio
async def test_open_attach_admits_the_front_and_replays_after_the_cursor() -> None:
    child = _FakeChild()
    async with _host(child) as (host, port):
        child.feed_frame(b'{"id":1}')
        child.feed_frame(b'{"id":2}')
        await asyncio.sleep(0.05)
        attachment = await client.open_attach(
            _LOOPBACK, port, _auth(), _expected(port), last_acked=1,
        )
        try:
            assert attachment.generation == host._inspection_generation
            assert (attachment.hello.max_seq, attachment.hello.child_pid) == (2, 4242)
            frames = attachment.client.frames()
            seq, data = await asyncio.wait_for(frames.__anext__(), 5)
            assert (seq, data.rstrip(b"\n")) == (2, b'{"id":2}')
            assert "client" not in repr(attachment)
        finally:
            await attachment.client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt", [
    # A malformed optional receipt of the wrong JSON type is dropped, not fatal.
    {"version": 1, "child_pid": 4242, "status": []},
    {"version": 1, "child_pid": 4242, "status": {"unsupported": True}},
    # The largest HELLO the Host sends: a receipt of exactly MAX_RECEIPT_BYTES.
    {"pad": "x" * (MAX_RECEIPT_BYTES - len(json.dumps({"pad": ""})))},
])
async def test_open_attach_tolerates_any_receipt_the_host_can_send(
    receipt: dict[str, Any],
) -> None:
    async with _host() as (host, port):
        host._preference_receipt = receipt  # as sent, bypassing the Host's own check
        attachment = await client.open_attach(
            _LOOPBACK, port, _auth(), _expected(port), last_acked=0,
        )
        try:
            assert attachment.hello.child_pid == 4242
            assert attachment.hello.preference_receipt is None
        finally:
            await attachment.client.close()


@pytest.mark.asyncio
async def test_open_attach_beyond_the_buffer_is_refused() -> None:
    async with _host(lifetime_policy="acp") as (_host_obj, port):
        with pytest.raises(fs.FarSideError) as error:
            await client.open_attach(_LOOPBACK, port, _auth(), _expected(port), last_acked=9)
    assert error.value.code == "refused"


@pytest.mark.asyncio
async def test_open_attach_with_the_wrong_key_is_rejected_and_admits_nothing() -> None:
    async with _host() as (host, port):
        with pytest.raises(fs.FarSideError) as error:
            await client.open_attach(
                _LOOPBACK, port, _auth("ff" * 32), _expected(port), last_acked=0,
            )
        assert host._front is None
    assert error.value.code == "rejected"


@pytest.mark.asyncio
async def test_terminate_returns_the_verified_terminal_ack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _subreaper(monkeypatch, set())
    async with _host() as (_host_obj, port):
        assert await client.terminate(_LOOPBACK, port, _auth(), _expected(port)) == (
            "complete", 0,
        )


@pytest.mark.asyncio
async def test_terminate_can_refuse_dispatch_after_host_authentication() -> None:
    child = _FakeChild()
    entered = False

    async def refuse_dispatch() -> None:
        nonlocal entered
        entered = True
        raise RuntimeError("fixture refused dispatch")

    async with _host(child) as (_host_obj, port):
        with pytest.raises(fs.FarSideError, match="rejected"):
            await client.terminate(_LOOPBACK, port, _auth("ff" * 32), _expected(port), before_dispatch=refuse_dispatch)
        assert not entered and not child.killed
        with pytest.raises(RuntimeError, match="fixture refused dispatch"):
            await client.terminate(_LOOPBACK, port, _auth(), _expected(port), before_dispatch=refuse_dispatch)
        assert entered and not child.killed


@pytest.mark.asyncio
async def test_terminate_with_the_wrong_key_proves_nothing_and_stops_nothing() -> None:
    child = _FakeChild()
    async with _host(child) as (_host_obj, port):
        with pytest.raises(fs.FarSideError) as error:
            await client.terminate(_LOOPBACK, port, _auth("ff" * 32), _expected(port))
        assert not child.killed
    assert error.value.code == "rejected"


@pytest.mark.asyncio
async def test_terminate_closed_without_an_ack_is_unavailable() -> None:
    async with _server(_close_at_once) as port:
        with pytest.raises(fs.FarSideError) as error:
            await client.terminate(_LOOPBACK, port, _auth(), _expected(port), timeout=2)
    assert error.value.code == "unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["launch", "generation", "mac"])
async def test_a_bad_response_stays_rejected_when_the_peer_closes_straight_after(
    fault: str,
) -> None:
    async with _server(_answer_then_close(fault)) as port:
        expected = _expected(port, host_generation=_GENERATION)
        result = await client.inspect(_LOOPBACK, port, _auth(), expected, timeout=2)
        with pytest.raises(fs.FarSideError) as attach:
            await client.open_attach(
                _LOOPBACK, port, _auth(), expected, last_acked=0, timeout=2,
            )
        with pytest.raises(fs.FarSideError) as terminate:
            await client.terminate(_LOOPBACK, port, _auth(), expected, timeout=2)
    assert result == {"state": "rejected", "reason": "host-inspection-rejected"}
    assert attach.value.code == terminate.value.code == "rejected"


@pytest.mark.asyncio
async def test_a_close_after_a_verified_response_is_not_a_rejection() -> None:
    async with _server(_answer_then_close("none")) as port:
        expected = _expected(port, host_generation=_GENERATION)
        result = await client.inspect(_LOOPBACK, port, _auth(), expected, timeout=2)
        with pytest.raises(fs.FarSideError) as attach:
            await client.open_attach(
                _LOOPBACK, port, _auth(), expected, last_acked=0, timeout=2,
            )
        with pytest.raises(fs.FarSideError) as terminate:
            await client.terminate(_LOOPBACK, port, _auth(), expected, timeout=2)
    assert result == {"state": "unavailable", "reason": "host-inspection-unavailable"}
    assert (attach.value.code, terminate.value.code) == ("refused", "unavailable")


def test_terminate_waits_past_the_shutdown_deadline_and_ack_bound() -> None:
    from agent_remote_driver.session_host import host_shutdown

    assert client.TERMINATE_TIMEOUT_S > (
        host_shutdown.SHUTDOWN_DEADLINE_S + host_shutdown.X_WRITE_BOUND_S
    )
