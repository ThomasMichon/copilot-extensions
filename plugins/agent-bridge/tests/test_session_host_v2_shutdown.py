"""Session Host v2 shutdown: one bounded routine, a verified ``X`` and the drain."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
import io
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from typing import Any

import agent_remote_driver
import pytest
from agent_remote_driver.session_host import host as host_module
from agent_remote_driver.session_host import host_auth, host_custody, host_shutdown, osutil
from agent_remote_driver.session_host import protocol as proto
from agent_remote_driver.session_host.host import SessionHost

from test_session_host import _FakeChild, _as_child, _stub_tree_kill as _stub_tree_kill
from test_session_host_v2_auth import _LAUNCH, _auth, _closed, _connect, _expected

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("process"),
    pytest.mark.effect("network"),
]


class _StuckChild(_FakeChild):
    """A child whose exit is never observed: kill() does not finish it."""

    def kill(self) -> None:
        self.killed = True


class _CliChild(_FakeChild):
    """A ``cli`` child whose graceful terminate() never returns."""

    def __init__(self) -> None:
        super().__init__()
        self.terminating = False

    def kill(self) -> None:
        self.killed = True

    async def terminate(self) -> None:
        self.terminating = True
        await asyncio.Event().wait()


@asynccontextmanager
async def _host(child: _FakeChild, **kwargs: Any) -> AsyncIterator[tuple[SessionHost, int]]:
    host = SessionHost(_as_child(child), v2_auth=_auth(), **kwargs)
    port = await host.serve(port=0)
    try:
        yield host, port
    finally:
        await host.close()


async def _terminate(port: int) -> tuple[str, int]:
    reader, writer = await _connect(port)
    try:
        return await asyncio.wait_for(
            host_auth.client_terminate(reader, writer, _auth(), _expected(port)), 10,
        )
    finally:
        writer.close()
        with suppress(ConnectionResetError, BrokenPipeError):
            await writer.wait_closed()


async def _refused(port: int) -> bool:
    """True when a new connection is refused or closed without a word."""
    try:
        reader, writer = await _connect(port)
    except ConnectionRefusedError:
        return True
    try:
        return await _closed(reader)
    finally:
        writer.close()


def _subreaper(monkeypatch: pytest.MonkeyPatch, children: set[int]) -> list[int]:
    """Pretend to be a subreaper whose listing returns ``children``."""
    killed: list[int] = []
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: True)
    monkeypatch.setattr(host_shutdown, "list_children", lambda: set(children))
    monkeypatch.setattr(host_shutdown, "kill_child", killed.append)
    monkeypatch.setattr(host_shutdown, "reap_child", lambda _pid: None)
    return killed


def test_termination_fits_inside_the_owner_stop_bound() -> None:
    # Shutdown, then the X write, with margin for close and process exit.
    assert (host_shutdown.SHUTDOWN_DEADLINE_S + host_shutdown.X_WRITE_BOUND_S + 8
            <= host_custody._OWNER_STOP_BOUND_S)


@pytest.mark.parametrize(("status", "remaining"), [
    (b"complete", b"1"), (b"incomplete", b"0"), (b"done", b"0"), (b"complete", b"-0"),
    (b"\xff", b"0"),
])
def test_terminated_payload_rejects_inconsistent_outcomes(status: bytes, remaining: bytes) -> None:
    payload = host_auth.encode_fields(_LAUNCH, status, remaining, b"\0" * host_auth.MAC_BYTES)
    with pytest.raises(proto.ProtocolError):
        host_auth.parse_terminated(payload)
    session = host_auth.HandshakeSession("terminate", None, b"a" * 32, b"b" * 32, 1)
    with pytest.raises(ValueError, match="inconsistent"):
        session.terminated(_auth(), "complete", 1)


async def _fake_host(payload_for: Any) -> tuple[asyncio.Server, int]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        port = writer.get_extra_info("sockname")[1]
        session = await host_auth.serve_handshake_session(
            reader, writer, _auth(), _expected(port, {"host_generation": "a" * 32}),
        )
        payload = payload_for(session)
        if payload is not None:
            await proto.write_message(writer, proto.MsgType.TERMINATED, payload)
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def _forged_status(session: host_auth.HandshakeSession) -> bytes:
    real = session.terminated(_auth(), "incomplete", 1)
    mac = host_auth.decode_fields(real, 4)[3]
    return host_auth.pack_terminated(_LAUNCH, "complete", 0, mac)


def _other_connection(session: host_auth.HandshakeSession) -> bytes:
    other = host_auth.HandshakeSession("terminate", None, b"x" * 32, session.c2, session.port)
    return other.terminated(_auth(), "complete", 0)


def _other_launch(session: host_auth.HandshakeSession) -> bytes:
    auth = host_auth.HostAuth(key=bytes(range(32)), sid="sid-1", launch_id="f" * 32)
    return session.terminated(auth, "complete", 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(("payload_for", "message"), [
    (_forged_status, "terminal ack rejected"),
    (_other_connection, "terminal ack rejected"),
    (_other_launch, "unexpected launch id"),
    (lambda _session: None, "closed before terminal ack"),
])
async def test_client_accepts_only_this_connections_terminal_ack(
    payload_for: Any, message: str,
) -> None:
    server, port = await _fake_host(payload_for)
    async with server:
        with pytest.raises(host_auth.HandshakeError, match=message):
            await _terminate(port)


@pytest.mark.asyncio
async def test_terminate_outside_a_subreaper_is_verified_but_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: False)
    drained: list[bool] = []
    child = _FakeChild()
    async with _host(child, drain_complete=lambda: drained.append(True)) as (host, port):
        # The unverifiable drain counts one process; copilot's wait finished.
        assert await _terminate(port) == ("incomplete", 1)
        assert child.killed and not drained
        await asyncio.wait_for(host.wait_child(), 5)
        assert await _refused(port)


@pytest.mark.asyncio
async def test_drain_complete_runs_only_after_a_complete_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _subreaper(monkeypatch, set())
    drained: list[bool] = []
    async with _host(_FakeChild(), drain_complete=lambda: drained.append(True)) as (_h, port):
        assert await _terminate(port) == ("complete", 0)
    assert drained == [True]


@pytest.mark.asyncio
async def test_a_surviving_descendant_is_incomplete_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    killed = _subreaper(monkeypatch, {9999})
    monkeypatch.setattr(host_shutdown, "SHUTDOWN_DEADLINE_S", 0.3)
    drained: list[bool] = []
    async with _host(_FakeChild(), drain_complete=lambda: drained.append(True)) as (_h, port):
        assert await _terminate(port) == ("incomplete", 1)
    assert 9999 in killed and not drained


@pytest.mark.asyncio
async def test_a_failed_drain_complete_step_reports_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _subreaper(monkeypatch, set())

    def fail() -> None:
        raise OSError("registration still present")

    async with _host(_FakeChild(), drain_complete=fail) as (_h, port):
        assert await _terminate(port) == ("incomplete", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("policy", ["legacy", "cli"])
async def test_a_wait_or_terminate_that_never_finishes_ends_at_the_deadline(
    monkeypatch: pytest.MonkeyPatch, policy: str,
) -> None:
    _subreaper(monkeypatch, set())
    monkeypatch.setattr(host_shutdown, "SHUTDOWN_DEADLINE_S", 0.3)
    child = _CliChild() if policy == "cli" else _StuckChild()
    async with _host(child, lifetime_policy=policy) as (host, port):
        started = time.monotonic()
        # Copilot's unfinished wait is the one remaining process.
        assert await _terminate(port) == ("incomplete", 1)
        assert time.monotonic() - started < 3
        await asyncio.wait_for(host.wait_child(), 1)
    assert child.terminating if isinstance(child, _CliChild) else child.killed


@pytest.mark.asyncio
async def test_an_x_write_that_never_completes_is_abandoned_at_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_shutdown, "X_WRITE_BOUND_S", 0.2)
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: False)

    class _Blocked:
        def write(self, _data: bytes) -> None:
            return None

        async def drain(self) -> None:
            await asyncio.Event().wait()

    child = _FakeChild()
    child.finish(0)

    async def nothing() -> None:
        return None

    shutdown = host_shutdown.Shutdown(
        child, stop_accepting=lambda: None, terminate=nothing, drain_complete=None,
    )
    session = host_auth.HandshakeSession("terminate", None, b"a" * 32, b"b" * 32, 1)
    await asyncio.wait_for(shutdown.acknowledge(_Blocked(), session, _auth()), 2)  # type: ignore[arg-type]
    assert shutdown.finished.is_set()


@pytest.mark.asyncio
async def test_the_watch_reaps_orphans_and_starts_shutdown_on_a_hidden_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_shutdown, "ORPHAN_REAP_INTERVAL_S", 0.01)
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: True)
    children = {4242, 7001}
    monkeypatch.setattr(host_shutdown, "has_exited_child", lambda: 7001 in children)
    monkeypatch.setattr(host_shutdown, "list_children", lambda: set(children))
    reaped: list[int] = []
    killed: list[int] = []

    def reap(pid: int) -> None:
        reaped.append(pid)
        children.discard(pid)

    monkeypatch.setattr(host_shutdown, "reap_child", reap)
    monkeypatch.setattr(host_shutdown, "kill_child", killed.append)
    child = _FakeChild()

    async def nothing() -> None:
        return None

    shutdown = host_shutdown.Shutdown(
        child, stop_accepting=lambda: None, terminate=nothing, drain_complete=None,
    )
    watch = asyncio.create_task(shutdown.watch())
    try:
        while not reaped:
            await asyncio.sleep(0.01)
        assert not watch.done() and 4242 not in reaped
        # Copilot has exited but its stdout never reached end-of-file.
        children.discard(4242)
        child._returncode = 0
        child._exited.set()
        await asyncio.wait_for(watch, 2)
        assert await asyncio.wait_for(shutdown.run(), 2) == ("complete", 0)
        await asyncio.wait_for(shutdown.finished.wait(), 2)
    finally:
        watch.cancel()
    assert reaped == [7001] and not killed


@pytest.mark.asyncio
async def test_a_terminate_handshake_in_flight_when_copilot_exits_still_gets_x(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: False)
    child = _FakeChild()
    async with _host(child) as (host, port):
        # Accepted before shutdown; its handshake is still to come.
        reader, writer = await _connect(port)
        await asyncio.sleep(0.05)
        child.finish(0)
        assert await asyncio.wait_for(host.shutdown(), 5) == ("incomplete", 1)
        await asyncio.sleep(0.05)
        assert not host._shutdown.finished.is_set()  # type: ignore[union-attr]
        outcome = await asyncio.wait_for(
            host_auth.client_terminate(reader, writer, _auth(), _expected(port)), 5,
        )
        assert outcome == ("incomplete", 1)
        writer.close()
        await asyncio.wait_for(host.wait_child(), 5)
        # A connection after shutdown started is refused.
        assert await _refused(port)


@pytest.mark.asyncio
async def test_an_attach_handshake_completed_after_shutdown_started_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: False)
    child = _FakeChild()
    async with _host(child) as (host, port):
        reader, writer = await _connect(port)
        await asyncio.sleep(0.05)
        child.finish(0)
        await asyncio.wait_for(host.shutdown(), 5)
        await host_auth.client_handshake(
            reader, writer, _auth(), _expected(port), purpose="attach", last_acked=0,
        )
        assert await _closed(reader)
        writer.close()
        await asyncio.wait_for(host.wait_child(), 5)


@pytest.mark.asyncio
async def test_an_attached_front_receives_final_frames_and_liveness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: False)
    child = _FakeChild()
    async with _host(child) as (host, port):
        reader, writer = await _connect(port)
        await host_auth.client_handshake(
            reader, writer, _auth(), _expected(port), purpose="attach", last_acked=0,
        )
        hello = await proto.read_message(reader)
        assert hello is not None and hello[0] == proto.MsgType.HELLO
        child.feed_frame(b'{"id":1}')
        frame = await asyncio.wait_for(proto.read_message(reader), 5)
        assert frame is not None and frame[0] == proto.MsgType.FRAME
        # An ACK while shutting down must not drop the front.
        child.finish(3)
        await proto.write_message(writer, proto.MsgType.ACK, proto.pack_u64(1))
        liveness = await asyncio.wait_for(proto.read_message(reader), 5)
        assert liveness == (proto.MsgType.LIVENESS, proto.pack_liveness(False, 3))
        await asyncio.wait_for(host.wait_child(), 5)
        writer.close()


class _FinalWordsChild(_FakeChild):
    """A child that writes one last frame when it is killed."""

    def kill(self) -> None:
        self.killed = True
        if self._returncode is None:
            self.feed_frame(b'{"final":true}')
            self.finish(-9)


async def _attach(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    reader, writer = await _connect(port)
    await host_auth.client_handshake(
        reader, writer, _auth(), _expected(port), purpose="attach", last_acked=0,
    )
    hello = await proto.read_message(reader)
    assert hello is not None and hello[0] == proto.MsgType.HELLO
    return reader, writer


@pytest.mark.asyncio
async def test_an_in_band_terminate_keeps_a_v2_front_for_final_frames(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: False)
    child = _FinalWordsChild()
    # The default ``legacy`` policy: a v1 Host drops the front here.
    async with _host(child) as (host, port):
        reader, writer = await _attach(port)
        await proto.write_message(writer, proto.MsgType.TERMINATE)
        frame = await asyncio.wait_for(proto.read_message(reader), 5)
        assert frame == (proto.MsgType.FRAME, proto.pack_frame(1, b'{"final":true}\n'))
        liveness = await asyncio.wait_for(proto.read_message(reader), 5)
        assert liveness == (proto.MsgType.LIVENESS, proto.pack_liveness(False, -9))
        await asyncio.wait_for(host.wait_child(), 5)
        writer.close()


@pytest.mark.asyncio
async def test_shutdown_finishes_only_after_a_backpressured_front_gets_final_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _subreaper(monkeypatch, set())
    child = _FinalWordsChild()
    async with _host(child) as (host, port):
        reader, writer = await _attach(port)
        # The front stops draining: every send to it waits for ``ready``.
        ready = asyncio.Event()
        flush = host._flush_front

        async def backpressured(front: Any) -> None:
            await ready.wait()
            await flush(front)

        monkeypatch.setattr(host, "_flush_front", backpressured)
        child.feed_frame(b'{"id":1}')
        await asyncio.sleep(0.05)
        # The drain completes while the reader is still owed to the front.
        assert await asyncio.wait_for(host.shutdown(), 5) == ("complete", 0)
        await asyncio.sleep(0.1)
        assert host._shutdown is not None and not host._shutdown.finished.is_set()
        ready.set()
        received = [await asyncio.wait_for(proto.read_message(reader), 5) for _ in range(3)]
        assert received == [
            (proto.MsgType.FRAME, proto.pack_frame(1, b'{"id":1}\n')),
            (proto.MsgType.FRAME, proto.pack_frame(2, b'{"final":true}\n')),
            (proto.MsgType.LIVENESS, proto.pack_liveness(False, -9)),
        ]
        await asyncio.wait_for(host.wait_child(), 5)
        writer.close()


@pytest.mark.asyncio
async def test_a_front_that_never_reads_holds_shutdown_only_to_the_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: False)
    monkeypatch.setattr(host_shutdown, "SHUTDOWN_DEADLINE_S", 0.3)
    child = _FakeChild()
    child.finish(0)

    async def nothing() -> None:
        return None

    shutdown = host_shutdown.Shutdown(
        child, stop_accepting=lambda: None, terminate=nothing, drain_complete=None,
    )
    with shutdown.forwarding():
        started = asyncio.get_running_loop().time()
        assert await asyncio.wait_for(shutdown.run(), 2) == ("incomplete", 1)
        assert not shutdown.finished.is_set()
        await asyncio.wait_for(shutdown.finished.wait(), 2)
        assert asyncio.get_running_loop().time() - started >= 0.25


@pytest.mark.asyncio
async def test_the_exit_relay_ends_by_the_deadline_plus_the_x_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: False)
    monkeypatch.setattr(host_shutdown, "SHUTDOWN_DEADLINE_S", 0.1)
    monkeypatch.setattr(host_shutdown, "X_WRITE_BOUND_S", 0.2)
    child = _FakeChild()
    child.finish(0)

    async def nothing() -> None:
        return None

    async def stuck(_code: int) -> None:
        await asyncio.Event().wait()

    shutdown = host_shutdown.Shutdown(
        child, stop_accepting=lambda: None, terminate=nothing, drain_complete=None,
    )
    shutdown.start()
    # The reader reached copilot's EOF only after the bound had passed.
    await asyncio.sleep(0.4)
    started = asyncio.get_running_loop().time()
    await asyncio.wait_for(shutdown.follow_exit(stuck), 1)
    assert asyncio.get_running_loop().time() - started < 0.1
    assert shutdown.finished.is_set()


def _fake_proc(
    monkeypatch: pytest.MonkeyPatch, tasks: list[Any], files: dict[str, Any],
) -> None:
    """Serve ``/proc`` listings and reads to host_shutdown from fakes."""
    files = {"/proc/self/mountinfo": _mountinfo(), **files}
    listings = iter(tasks)
    real_listdir = os.listdir

    def listdir(path: Any = ".") -> list[str]:
        if path == "/proc/self/task":
            listing = next(listings)
            if isinstance(listing, BaseException):
                raise listing
            return [str(name) for name in listing]
        if path == "/proc":
            return [name.split("/")[2] for name in files if name.endswith("/stat")]
        return real_listdir(path)

    def fake_open(path: str, _mode: str = "r") -> Any:
        content = files[path]
        if isinstance(content, BaseException):
            raise content
        return io.BytesIO(content)

    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(host_shutdown, "open", fake_open, raising=False)


def _mountinfo(proc_options: str = "", *, proc_type: str = "proc") -> bytes:
    return (
        "22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n"
        "23 22 0:21 / /proc rw,nosuid,nodev,noexec,relatime shared:12 - "
        f"{proc_type} proc rw{proc_options}\n"
    ).encode()


def _stat(pid: int, parent: int) -> bytes:
    return f"{pid} (a) b) S {parent} 1 1 0".encode()


def test_the_proc_scan_skips_only_a_process_that_is_gone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    me = os.getpid()
    _fake_proc(monkeypatch, [], {
        "/proc/11/stat": _stat(11, me),
        "/proc/12/stat": _stat(12, 1),
        "/proc/13/stat": FileNotFoundError(),
        "/proc/14/stat": ProcessLookupError(),
    })
    assert host_shutdown._scan_children() == {11}


@pytest.mark.parametrize("unreadable", [PermissionError(), OSError(5, "EIO"), b"", b"15 (a) S x"])
def test_an_unreadable_or_malformed_stat_makes_the_scan_incomplete(
    monkeypatch: pytest.MonkeyPatch, unreadable: Any,
) -> None:
    _fake_proc(monkeypatch, [], {
        "/proc/11/stat": _stat(11, os.getpid()), "/proc/15/stat": unreadable,
    })
    assert host_shutdown._scan_children() is None


@pytest.mark.parametrize(("mountinfo", "expected"), [
    (_mountinfo(), {11}),
    (_mountinfo(",hidepid=0"), {11}),
    (_mountinfo(",hidepid=off"), {11}),
    # Any hiding at all is refused; from 2 on, other users' entries are absent.
    (_mountinfo(",hidepid=1"), None),
    (_mountinfo(",hidepid=2"), None),
    (_mountinfo(",hidepid=invisible"), None),
    (_mountinfo(",hidepid=ptraceable"), None),
    (_mountinfo(",hidepid=noaccess"), None),
    (_mountinfo(",hidepid=2") + b"24 23 0:22 / /proc rw - proc proc rw\n", None),
    (_mountinfo() + b"24 23 0:22 / /proc rw - tmpfs none rw\n", None),
    (b"22 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw\n", None),
    (b"23 22 0:21 / /proc rw proc proc rw\n", None),
    (b"\xff\n", None),
    (PermissionError(), None),
    (FileNotFoundError(), None),
])
def test_the_proc_scan_refuses_a_proc_that_may_hide_pids(
    monkeypatch: pytest.MonkeyPatch, mountinfo: Any, expected: set[int] | None,
) -> None:
    _fake_proc(monkeypatch, [], {
        "/proc/self/mountinfo": mountinfo, "/proc/11/stat": _stat(11, os.getpid()),
    })
    assert host_shutdown._scan_children() == expected


@pytest.mark.parametrize(("tasks", "children", "expected"), [
    ([["1", "2"], ["2", "1"]], [b"21 22\n", b""], {21, 22}),
    # A thread ended (or began) while the files were read.
    ([["1", "2"], ["1"]], [b"21\n", b"22\n"], {99}),
    ([["1", "2"], OSError()], [b"21\n", b"22\n"], {99}),
    # A missing or unreadable children file is never read as "no children".
    ([["1", "2"], ["1", "2"]], [b"21\n", FileNotFoundError()], {99}),
    ([["1", "2"], ["1", "2"]], [b"21\n", PermissionError()], {99}),
    ([["1", "2"], ["1", "2"]], [b"21\n", b"2x\n"], {99}),
])
def test_children_listing_falls_back_to_the_scan_on_any_doubt(
    monkeypatch: pytest.MonkeyPatch, tasks: list[Any], children: list[Any], expected: set[int],
) -> None:
    _fake_proc(monkeypatch, tasks, {
        f"/proc/self/task/{tid}/children": content for tid, content in zip(("1", "2"), children)
    })
    monkeypatch.setattr(host_shutdown, "_scan_children", lambda: {99})
    assert host_shutdown.list_children() == expected


@pytest.mark.asyncio
async def test_owner_stop_runs_a_v2_hosts_shutdown_instead_of_signalling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(host_custody, "_arm_exit_deadline", lambda _bound: None)
    # A negative-call sentinel; Windows has no killpg to replace.
    monkeypatch.setattr(os, "killpg", lambda *_a: calls.append("killpg"), raising=False)

    class _Host:
        v2 = True

        async def shutdown(self) -> tuple[str, int]:
            calls.append("shutdown")
            return "complete", 0

        async def wait_child(self) -> None:
            calls.append("wait_child")

        async def close(self) -> None:
            calls.append("close")

    child = _FakeChild()
    await host_custody._owner_stop(_Host(), child)
    assert calls == ["shutdown", "wait_child", "close"] and not child.killed


def _inherited(monkeypatch: pytest.MonkeyPatch, children: set[int]) -> list[int]:
    """Pretend to be a subreaper whose listed children exit once killed."""
    killed: list[int] = []

    def kill(pid: int) -> None:
        killed.append(pid)
        children.discard(pid)

    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: True)
    monkeypatch.setattr(host_shutdown, "list_children", lambda: set(children))
    monkeypatch.setattr(host_shutdown, "kill_child", kill)
    monkeypatch.setattr(host_shutdown, "reap_child", lambda _pid: None)
    return killed


async def _stop(path: str, host: SessionHost, port: int, child: _FakeChild) -> None:
    if path == "terminate":
        assert await _terminate(port) == ("complete", 0)
    elif path == "in-band":
        _reader, writer = await _attach(port)
        await proto.write_message(writer, proto.MsgType.TERMINATE)
        await asyncio.wait_for(host.wait_child(), 5)
        writer.close()
    elif path == "owner stop":
        await host_custody._owner_stop(host, child)
    else:
        await host._self_reap("idle")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["terminate", "in-band", "owner stop", "self-reap"])
async def test_a_v2_stop_never_signals_a_census_pid_that_may_have_been_reused(
    monkeypatch: pytest.MonkeyPatch, path: str,
) -> None:
    # A descendant census would list a grandchild that has since been reaped,
    # and whose PID now belongs to an unrelated process.
    reused = 5555
    signalled: list[int] = []

    def census(pid: int, *, force: bool = False) -> None:
        signalled.extend((reused, pid))

    def descendants(pid: int) -> list[int]:
        signalled.append(pid)
        return [reused]

    monkeypatch.setattr(host_module, "_tree_kill", census)
    monkeypatch.setattr(osutil, "kill_pid", census)
    monkeypatch.setattr(osutil, "_posix_descendant_pids", descendants)
    monkeypatch.setattr(host_custody, "_arm_exit_deadline", lambda _bound: None)
    monkeypatch.setattr(os, "killpg", lambda *_a: signalled.append(-1), raising=False)
    killed = _inherited(monkeypatch, {6001})
    child = _FakeChild()
    async with _host(child) as (host, port):
        await _stop(path, host, port, child)
        await asyncio.wait_for(host.wait_child(), 5)
    # Copilot dies through its retained process object, and the orphan the
    # Host inherited is killed by its own unreaped PID.
    assert signalled == [] and reused not in killed
    assert child.killed and killed == [6001]


_DRAIN_SCRIPT = r"""
import asyncio, json, os, sys
from agent_remote_driver.session_host import host_shutdown

GRANDCHILD = ("import subprocess, sys, time; "
              "p = subprocess.Popen(['sleep', '60'], start_new_session=True); "
              "print(p.pid, flush=True); time.sleep(60)")

async def main():
    if not host_shutdown.set_child_subreaper():
        print(json.dumps({"skip": "no child subreaper"}))
        return
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", GRANDCHILD, stdout=asyncio.subprocess.PIPE)
    grandchild = int((await proc.stdout.readline()).decode())

    async def terminate():
        proc.kill()  # only copilot itself; the setsid grandchild is orphaned

    shutdown = host_shutdown.Shutdown(
        proc, stop_accepting=lambda: None, terminate=terminate,
        drain_complete=lambda: print("drained", file=sys.stderr))
    status, remaining = await shutdown.run()
    try:
        os.kill(grandchild, 0)
        alive = True
    except ProcessLookupError:
        alive = False
    print(json.dumps({"status": status, "remaining": remaining, "alive": alive,
                      "children": sorted(host_shutdown.list_children() or [])}))

asyncio.run(main())
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux subreaper drain")
def test_the_drain_kills_and_reaps_an_orphaned_setsid_grandchild() -> None:
    # Never in pytest's own process: becoming a subreaper is irreversible.
    src = Path(agent_remote_driver.__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        [str(src), *filter(None, [os.environ.get("PYTHONPATH")])])}
    result = subprocess.run(
        [sys.executable, "-c", _DRAIN_SCRIPT], capture_output=True, text=True,
        timeout=60, env=env, check=True,
    )
    outcome = json.loads(result.stdout.strip().splitlines()[-1])
    if "skip" in outcome:
        pytest.skip(outcome["skip"])
    # The grandchild held copilot's stdout, so copilot's wait finished only
    # after the drain killed it.
    assert outcome == {"status": "complete", "remaining": 0, "alive": False, "children": []}
    assert "drained" in result.stderr


@pytest.mark.asyncio
async def test_the_drain_never_signals_a_held_pid_before_its_wait_settles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    first, second = loop.create_future(), loop.create_future()
    alive = {10, 20, 30}
    killed = _subreaper(monkeypatch, set())
    # A held process leaves the listing once its watcher reaps it, which
    # happens before its wait settles.
    monkeypatch.setattr(host_shutdown, "list_children", lambda: set(alive))
    monkeypatch.setattr(host_shutdown, "reap_child", alive.discard)
    held: list[tuple[asyncio.Future[object], int | None]] = [(first, 10), (second, 20)]

    remaining = await host_shutdown.drain(held, loop.time() + 0.2, clock=loop.time)
    assert (remaining, killed) == (2, [30])

    alive.discard(10)
    first.set_result(0)
    remaining = await host_shutdown.drain(held, loop.time() + 0.2, clock=loop.time)
    assert (remaining, killed) == (1, [30])

    async def settle() -> None:
        await asyncio.sleep(0.05)
        alive.discard(20)
        second.set_result(0)

    settling = asyncio.ensure_future(settle())
    assert await host_shutdown.drain(held, loop.time() + 5, clock=loop.time) == 0
    await settling
    assert killed == [30]


@pytest.mark.asyncio
async def test_a_drain_without_a_subreaper_counts_every_unsettled_held_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(host_shutdown, "is_child_subreaper", lambda: False)
    done = loop.create_future()
    done.set_result(0)
    held: list[tuple[asyncio.Future[object], int | None]] = [
        (done, 10), (loop.create_future(), 20), (loop.create_future(), 30),
    ]
    assert await host_shutdown.drain(held, loop.time() + 0.05, clock=loop.time) == 3


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX drain kill")
@pytest.mark.parametrize(("parent", "require_pin", "failure", "signalled", "bare"), [
    ("self", False, None, True, False),
    ("self", True, None, True, False),
    # A reused PID now belongs to someone else: never signalled.
    ("other", False, None, False, False),
    ("other", True, None, False, False),
    # An unwatched orphan stays unreaped, so its PID cannot have been reused.
    (None, False, None, True, False),
    (None, True, None, False, False),
    ("self", False, ("open", ProcessLookupError()), False, False),
    ("self", False, ("open", RuntimeError("no pidfd")), False, True),
    ("self", True, ("open", RuntimeError("no pidfd")), False, False),
    ("self", True, ("open", OSError(38, "ENOSYS")), False, False),
    ("self", False, ("send", RuntimeError("no pidfd")), False, True),
    ("self", True, ("send", RuntimeError("no pidfd")), False, False),
    ("self", True, ("send", ProcessLookupError()), False, False),
])
def test_the_drain_kill_is_pinned_to_the_listed_child(
    monkeypatch: pytest.MonkeyPatch, parent: str | None, require_pin: bool,
    failure: tuple[str, BaseException] | None, signalled: bool, bare: bool,
) -> None:
    if sys.platform == "win32":
        return
    sent: list[tuple[int, int]] = []
    bare_kills: list[int] = []
    opened: list[int] = []

    def open_pidfd(_pid: int) -> int:
        if failure is not None and failure[0] == "open":
            raise failure[1]
        descriptor = os.open(os.devnull, os.O_RDONLY)
        opened.append(descriptor)
        return descriptor

    def send(descriptor: int, number: int) -> None:
        if failure is not None and failure[0] == "send":
            raise failure[1]
        sent.append((descriptor, number))

    parents = {"self": os.getpid(), "other": 1, None: None}
    monkeypatch.setattr(host_shutdown, "open_pidfd", open_pidfd)
    monkeypatch.setattr(host_shutdown, "send_pidfd_signal", send)
    monkeypatch.setattr(host_shutdown, "_stat_parent", lambda _pid: parents[parent])
    monkeypatch.setattr(os, "kill", lambda pid, _sig: bare_kills.append(pid))

    host_shutdown.kill_child(4242, require_pin=require_pin)

    assert sent == ([(opened[0], signal.SIGKILL)] if signalled else [])
    assert bare_kills == ([4242] if bare else [])
    for descriptor in opened:
        with pytest.raises(OSError):
            os.fstat(descriptor)


# -- failures inside the Host (design 7.1 "Failure teardown") ---------------


@pytest.mark.asyncio
async def test_a_routine_that_raises_is_answered_incomplete_and_keeps_the_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def broken_drain(*_args: Any, **_kwargs: Any) -> int:
        raise RuntimeError("drain failed")

    monkeypatch.setattr(host_shutdown, "drain", broken_drain)
    drained: list[bool] = []
    async with _host(_FakeChild(), drain_complete=lambda: drained.append(True)) as (host, port):
        assert await _terminate(port) == ("incomplete", 1)
        await asyncio.wait_for(host.wait_child(), 5)
        shutdown = host.v2_shutdown
        assert shutdown is not None and shutdown.failed
    assert not drained


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["raises", "returns"])
async def test_a_watch_that_ends_early_shuts_the_host_down_as_failed(
    monkeypatch: pytest.MonkeyPatch, ending: str,
) -> None:
    async def watch(_self: host_shutdown.Shutdown) -> None:
        if ending == "raises":
            raise RuntimeError("watch failed")

    monkeypatch.setattr(host_shutdown.Shutdown, "watch", watch)
    _subreaper(monkeypatch, set())
    drained: list[bool] = []
    child = _FakeChild()
    async with _host(child, drain_complete=lambda: drained.append(True)) as (host, port):
        await asyncio.wait_for(host.wait_child(), 5)
        shutdown = host.v2_shutdown
        assert shutdown is not None and shutdown.failed
        assert child.killed and await _refused(port)
    # The drain found nothing, but a failed Host never removes its claim.
    assert not drained


class _NarrowChild(_FakeChild):
    """A child whose stdout reader overflows on any line longer than 64 bytes."""

    def __init__(self) -> None:
        super().__init__()
        self.stdout = asyncio.StreamReader(limit=64)


@pytest.mark.asyncio
async def test_a_reader_failure_shuts_the_host_down_as_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _subreaper(monkeypatch, set())
    drained: list[bool] = []
    child = _NarrowChild()
    async with _host(child, drain_complete=lambda: drained.append(True)) as (host, port):
        reader, writer = await _attach(port)
        child.feed_frame(b"x" * 200)
        # The reader failed: copilot is killed, the front still hears that it
        # ended, and the routine finishes instead of waiting forever.
        liveness = await asyncio.wait_for(proto.read_message(reader), 5)
        assert liveness == (proto.MsgType.LIVENESS, proto.pack_liveness(False, -9))
        await asyncio.wait_for(host.wait_child(), 5)
        shutdown = host.v2_shutdown
        assert shutdown is not None and shutdown.failed and child.killed
        writer.close()
    assert not drained


@pytest.mark.asyncio
async def test_a_failing_front_ends_only_its_own_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _subreaper(monkeypatch, set())
    real = SessionHost._handle_front
    calls: list[int] = []

    async def handle(self: SessionHost, reader: Any, writer: Any) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("front failed")
        await real(self, reader, writer)

    monkeypatch.setattr(SessionHost, "_handle_front", handle)
    async with _host(_FakeChild()) as (host, port):
        reader, writer = await _connect(port)
        assert await _closed(reader)
        writer.close()
        # The Host still serves: the next connection's terminate completes.
        assert await _terminate(port) == ("complete", 0)
        await asyncio.wait_for(host.wait_child(), 5)
        shutdown = host.v2_shutdown
        assert shutdown is not None and not shutdown.failed


@pytest.mark.asyncio
async def test_a_failed_v2_owner_stop_leaves_the_exit_to_the_failure_teardown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(host_custody, "_arm_exit_deadline", lambda bound: calls.append(bound))
    monkeypatch.setattr(os, "_exit", lambda code: calls.append(("exit", code)))

    class _Host:
        v2 = True

        async def shutdown(self) -> tuple[str, int]:
            raise RuntimeError("routine failed")

        async def wait_child(self) -> None:
            calls.append("wait_child")

        async def close(self) -> None:
            calls.append("close")

    child = _FakeChild()
    await host_custody._owner_stop(_Host(), child)
    # Only the bounded exit deadline remains; nothing exits mid-teardown.
    assert calls == [host_custody._OWNER_STOP_BOUND_S] and not child.killed


class _Obedient(_FakeChild):
    """A child that exits on SIGTERM; counts its ``wait()`` calls."""

    def __init__(self, *, obeys: bool) -> None:
        super().__init__()
        self.obeys = obeys
        self.waits = 0

    def terminate(self) -> None:
        if self.obeys:
            self.finish(-15)

    async def wait(self) -> int:
        self.waits += 1
        return await super().wait()


@pytest.mark.asyncio
@pytest.mark.parametrize(("obeys", "killed"), [(True, False), (False, True)])
async def test_a_graceful_reap_terminates_first_with_a_single_wait(
    obeys: bool, killed: bool,
) -> None:
    child = _Obedient(obeys=obeys)
    await asyncio.wait_for(host_custody.reap_child(child, 1, terminate_grace=0.05), 5)
    assert child.returncode is not None and child.killed is killed and child.waits == 1
