"""Fixture-only qualification of a minimal independently authenticated receipt.

The two peers use a temporary private Unix channel with exact native peer
custody. The wire carries only a one-use correlation and its verdict. Native
placement and the near callback observation are separate, synthetic inputs to
the fixture, not new runtime discovery or serving paths.
"""

from __future__ import annotations

import errno
import multiprocessing
import os
import secrets
import select
import socket
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path
from typing import Protocol

import pytest

if sys.platform != "linux":
    pytest.skip("the proof fixture uses native Unix peer custody", allow_module_level=True)

import fcntl

from agent_remote_driver.session_host.far_frontend import FrontendReceipt
from zdd.diagnostics import process_start_time
from zdd.private_protocol import Deadline, PeerIdentity, PrivateIPCError, Refusal
from zdd.private_unix import _SO_PEERPIDFD, UnixChannel, UnixListener, connect

pytestmark = [
    pytest.mark.portfolio_tier("T2"),
    pytest.mark.effect("filesystem"),
    pytest.mark.effect("process"),
    pytest.mark.effect("network"),
]

_CORRELATION_SIZE = 16
_REQUEST_SIZE = bytes([_CORRELATION_SIZE])


class _Verdict(Enum):
    MATCH = b"\x01"
    REFUSED = b"\x02"
    UNKNOWN = b"\x03"


class _HarnessSignal(Protocol):
    def send(self, value: object) -> None: ...
    def recv(self) -> object: ...
    def poll(self, timeout: float) -> bool: ...
    def close(self) -> None: ...


class _HarnessEvent(Protocol):
    def set(self) -> None: ...
    def clear(self) -> None: ...
    def is_set(self) -> bool: ...
    def wait(self, timeout: float) -> bool: ...


@dataclass(frozen=True)
class _FixtureSignals:
    request_prefix: _HarnessEvent
    release_reply_trailer: _HarnessEvent
    placement_live: _HarnessEvent


@dataclass(frozen=True)
class _Grant:
    near: PeerIdentity
    expected: FrontendReceipt = field(repr=False)
    correlation: bytes = field(repr=False)
    valid_until: float


@dataclass(frozen=True)
class _NearObservation:
    connection: object = field(repr=False)
    waiter: object = field(repr=False)
    cursor: int


def _peer(pid: int) -> PeerIdentity:
    start = process_start_time(pid)
    geteuid = getattr(os, "geteuid", None)
    assert start is not None and geteuid is not None
    return PeerIdentity(pid, start, str(geteuid()))


def _different_birth(peer: PeerIdentity) -> PeerIdentity:
    return replace(peer, start_time="1" if peer.start_time != "1" else "2")


def _different_correlation(correlation: bytes) -> bytes:
    return bytes([correlation[0] ^ 1]) + correlation[1:]


@pytest.fixture(scope="module", autouse=True)
def _native_peer_custody_is_available() -> None:
    near, far = socket.socketpair()
    with closing(near), closing(far):
        try:
            peer_fd = near.getsockopt(socket.SOL_SOCKET, _SO_PEERPIDFD)
        except OSError as exc:
            if exc.errno in (errno.ENOPROTOOPT, errno.EOPNOTSUPP, errno.EINVAL):
                pytest.skip("requires native SO_PEERPIDFD custody")
            raise
        os.close(peer_fd)


def _require_message_end(
    channel: UnixChannel, deadline: Deadline, prefix_read: Callable[[], None] | None = None,
) -> None:
    # Inspect the test socket's read half without closing its reply half on EOF.
    poller = select.poll()
    poller.register(channel._socket, select.POLLIN)
    if prefix_read is not None:
        prefix_read()
    while True:
        channel.check_peer(deadline)
        if poller.poll(max(1, int(deadline.wait_slice() * 1000))):
            try:
                extra = channel._socket.recv(1, socket.MSG_PEEK)
            except BlockingIOError:
                continue
            except OSError:
                raise PrivateIPCError(Refusal.IO) from None
            if extra:
                raise PrivateIPCError(Refusal.PROTOCOL)
            channel.check_peer(deadline)
            return


def _registrar(
    path: Path, grant: _Grant, observed: FrontendReceipt | None, exchanges: int, report: _HarnessSignal,
    wrong_echo: bool, trailing_reply: bool, signals: _FixtureSignals, receive_seconds: float,
) -> None:
    looked_up = 0
    used = False
    with closing(report), closing(UnixListener(path)) as listener:
        report.send("ready")
        for _ in range(exchanges):
            budget = Deadline(receive_seconds)
            try:
                with closing(listener.accept(budget, expected=grant.near)) as channel:
                    if channel.read_exact(len(_REQUEST_SIZE), budget) != _REQUEST_SIZE:
                        raise PrivateIPCError(Refusal.PROTOCOL)
                    correlation = channel.read_exact(_CORRELATION_SIZE, budget)
                    _require_message_end(channel, budget, signals.request_prefix.set)
                    if correlation != grant.correlation or used:
                        verdict = _Verdict.REFUSED
                    elif time.monotonic() >= grant.valid_until:
                        verdict = _Verdict.UNKNOWN
                    else:
                        used = True
                        looked_up += 1
                        current = observed if signals.placement_live.is_set() else None
                        if current is None or time.monotonic() >= grant.valid_until:
                            verdict = _Verdict.UNKNOWN
                        else:
                            verdict = _Verdict.MATCH if current == grant.expected else _Verdict.REFUSED
                    channel.check_peer(budget)
                    if wrong_echo:
                        correlation = _different_correlation(correlation)
                    channel.write_all(correlation + verdict.value, budget)
                    if trailing_reply:
                        if not signals.release_reply_trailer.wait(budget.remaining()):
                            raise PrivateIPCError(Refusal.DEADLINE)
                        channel.write_all(b"x", budget)
                    channel._socket.shutdown(socket.SHUT_WR)
            except PrivateIPCError:
                continue
        report.send(looked_up)
        report.recv()


@dataclass(frozen=True)
class _Endpoint:
    path: Path
    peer: PeerIdentity
    report: _HarnessSignal = field(repr=False)
    signals: _FixtureSignals = field(repr=False)


@contextmanager
def _fixture(
    grant: _Grant, observed: FrontendReceipt | None, exchanges: int = 1, *,
    wrong_echo: bool = False, trailing_reply: bool = False, receive_seconds: float = 5,
) -> Iterator[_Endpoint]:
    context = multiprocessing.get_context("spawn")
    with tempfile.TemporaryDirectory(prefix="receipt-proof-", dir="/tmp") as directory:
        path = Path(directory) / "proof.sock"
        parent, child = context.Pipe()
        signals = _FixtureSignals(context.Event(), context.Event(), context.Event())
        signals.placement_live.set()
        process = context.Process(
            target=_registrar, args=(path, grant, observed, exchanges, child, wrong_echo, trailing_reply, signals, receive_seconds),
        )
        process.start()
        child.close()
        try:
            assert parent.poll(5) and parent.recv() == "ready"
            assert process.pid is not None
            yield _Endpoint(path, _peer(process.pid), parent, signals)
            parent.send("close")
            process.join(5)
            assert process.exitcode == 0
        finally:
            parent.close()
            if process.is_alive():
                process.terminate()
                process.join(2)
            if process.is_alive():
                process.kill()
                process.join(2)
            process.close()


def _qualify(
    path: Path, issuer: PeerIdentity, correlation: bytes, observe_near: Callable[[], _NearObservation],
    *, reply_prefix: Callable[[], None] | None = None, timeout: float = 2,
    on_refusal: Callable[[Refusal], None] | None = None,
) -> _Verdict:
    before = observe_near()
    budget = Deadline(timeout)
    try:
        with closing(connect(path, issuer, budget)) as channel:
            channel.write_all(_REQUEST_SIZE + correlation, budget)
            channel._socket.shutdown(socket.SHUT_WR)
            reply = channel.read_exact(_CORRELATION_SIZE + 1, budget)
            _require_message_end(channel, budget, reply_prefix)
            if reply[:-1] != correlation:
                return _Verdict.REFUSED
            verdict = _Verdict(reply[-1:])
            after = observe_near()
            if before.connection is not after.connection or before.waiter is not after.waiter or before.cursor != after.cursor:
                return _Verdict.REFUSED
            budget.remaining()
            return verdict
    except PrivateIPCError as exc:
        if on_refusal is not None:
            on_refusal(exc.reason)
        return (
            _Verdict.REFUSED
            if exc.reason in (Refusal.IDENTITY, Refusal.PRINCIPAL, Refusal.PROTOCOL) else _Verdict.UNKNOWN
        )
    except ValueError:
        return _Verdict.REFUSED


def _sample_grant() -> _Grant:
    near = _peer(os.getpid())
    synthetic_frontend = PeerIdentity(32101, "2048", near.principal)
    placement = FrontendReceipt("synthetic-session", "synthetic-launch", "synthetic-boot", 32100, 1024, synthetic_frontend)
    return _Grant(near, placement, secrets.token_bytes(_CORRELATION_SIZE), time.monotonic() + 30)


def test_native_receipt_matches_once_and_never_acts() -> None:
    grant = _sample_grant()
    incumbent = _NearObservation(object(), object(), 17)
    observation = replace(grant.expected)
    with _fixture(grant, observation, exchanges=2) as endpoint:
        assert _qualify(endpoint.path, endpoint.peer, grant.correlation, lambda: incumbent) is _Verdict.MATCH
        assert _qualify(endpoint.path, endpoint.peer, grant.correlation, lambda: incumbent) is _Verdict.REFUSED
        assert endpoint.report.poll(2) and endpoint.report.recv() == 1


@pytest.mark.parametrize(
    ("case", "verdict", "lookups"),
    [
        ("wrong-correlation", _Verdict.REFUSED, 0),
        ("wrong-reply-correlation", _Verdict.REFUSED, 1),
        ("unbound-native-frontend", _Verdict.REFUSED, 1),
        ("wrong-launch", _Verdict.REFUSED, 1),
        ("expired", _Verdict.UNKNOWN, 0),
        ("absent", _Verdict.UNKNOWN, 1),
        ("wrong-issuer", _Verdict.REFUSED, 0),
        ("wrong-consumer", _Verdict.UNKNOWN, 0),
        ("near-connection-changed", _Verdict.REFUSED, 1),
        ("near-waiter-changed", _Verdict.REFUSED, 1),
        ("near-cursor-changed", _Verdict.REFUSED, 1),
    ],
)
def test_receipt_requires_fresh_authority_binding_and_the_same_near_observation(
    case: str, verdict: _Verdict, lookups: int,
) -> None:
    grant = _sample_grant()
    observed: FrontendReceipt | None = grant.expected
    correlation = grant.correlation
    incumbent = _NearObservation(object(), object(), 17)
    after = incumbent
    if case == "wrong-correlation":
        correlation = _different_correlation(correlation)
    elif case == "unbound-native-frontend":
        observed = replace(grant.expected, frontend=_different_birth(grant.expected.frontend))
    elif case == "wrong-launch":
        observed = replace(grant.expected, launch_id="different-synthetic-launch")
    elif case == "expired":
        grant = replace(grant, valid_until=time.monotonic() - 1)
    elif case == "absent":
        observed = None
    elif case == "wrong-consumer":
        grant = replace(grant, near=_different_birth(grant.near))
    elif case == "near-connection-changed":
        after = replace(incumbent, connection=object())
    elif case == "near-waiter-changed":
        after = replace(incumbent, waiter=object())
    elif case == "near-cursor-changed":
        after = replace(incumbent, cursor=18)
    witnesses = iter((incumbent, after))
    with _fixture(grant, observed, wrong_echo=case == "wrong-reply-correlation") as endpoint:
        issuer = _different_birth(endpoint.peer) if case == "wrong-issuer" else endpoint.peer
        assert _qualify(endpoint.path, issuer, correlation, lambda: next(witnesses)) is verdict
        assert endpoint.report.poll(2) and endpoint.report.recv() == lookups


@pytest.mark.parametrize("valid_prefix", [False, True])
def test_extra_bytes_are_not_a_proof_request(valid_prefix: bool) -> None:
    grant = _sample_grant()
    with _fixture(grant, grant.expected) as endpoint:
        budget = Deadline(2)
        with closing(connect(endpoint.path, endpoint.peer, budget)) as channel:
            prefix = _REQUEST_SIZE if valid_prefix else bytes([_CORRELATION_SIZE + 1])
            channel.write_all(prefix + grant.correlation, budget)
            if valid_prefix:
                assert endpoint.signals.request_prefix.wait(2) and not endpoint.report.poll(0)
                channel.write_all(b"x", budget)
            channel._socket.shutdown(socket.SHUT_WR)
            with pytest.raises(PrivateIPCError) as refused:
                channel.read_exact(1, budget)
            assert refused.value.reason in (Refusal.CLOSED, Refusal.IO)
        assert endpoint.report.poll(2) and endpoint.report.recv() == 0


def test_trailing_reply_refuses_even_if_prefix_is_already_waiting() -> None:
    grant = _sample_grant()
    incumbent = _NearObservation(object(), object(), 17)
    prefix_received = threading.Event()
    with _fixture(grant, grant.expected, trailing_reply=True) as endpoint, ThreadPoolExecutor(max_workers=1) as pool:
        proof = pool.submit(
            _qualify, endpoint.path, endpoint.peer, grant.correlation, lambda: incumbent,
            reply_prefix=prefix_received.set,
        )
        try:
            assert prefix_received.wait(2) and not proof.done()
        finally:
            endpoint.signals.release_reply_trailer.set()
        assert proof.result(timeout=3) is _Verdict.REFUSED
        assert endpoint.report.poll(2) and endpoint.report.recv() == 1


def test_placement_lost_during_authenticated_exchange_never_matches() -> None:
    grant = _sample_grant()
    incumbent = _NearObservation(object(), object(), 17)
    with _fixture(grant, grant.expected, exchanges=2) as endpoint:
        budget = Deadline(3)
        with closing(connect(endpoint.path, endpoint.peer, budget)) as channel:
            channel.write_all(_REQUEST_SIZE + grant.correlation, budget)
            assert endpoint.signals.request_prefix.wait(2)
            endpoint.signals.placement_live.clear()
            channel._socket.shutdown(socket.SHUT_WR)
            reply = channel.read_exact(_CORRELATION_SIZE + 1, budget)
            _require_message_end(channel, budget)
            assert reply == grant.correlation + _Verdict.UNKNOWN.value
        endpoint.signals.placement_live.set()
        assert _qualify(endpoint.path, endpoint.peer, grant.correlation, lambda: incumbent) is _Verdict.REFUSED
        assert endpoint.report.poll(2) and endpoint.report.recv() == 1


def test_unterminated_request_prefix_is_not_a_proof_request() -> None:
    grant = _sample_grant()
    with _fixture(grant, grant.expected, receive_seconds=1) as endpoint:
        budget = Deadline(3)
        with closing(connect(endpoint.path, endpoint.peer, budget)) as channel:
            channel.write_all(_REQUEST_SIZE + grant.correlation, budget)
            assert endpoint.signals.request_prefix.wait(1)
            with pytest.raises(PrivateIPCError) as refused:
                channel.read_exact(1, budget)
            assert refused.value.reason in (Refusal.CLOSED, Refusal.IO)
            assert endpoint.report.poll(1) and endpoint.report.recv() == 0


def test_unterminated_reply_prefix_is_unknown_even_if_it_claims_a_match() -> None:
    grant = _sample_grant()
    incumbent = _NearObservation(object(), object(), 17)
    prefix_received = threading.Event()
    refusals: list[Refusal] = []
    with _fixture(grant, grant.expected, trailing_reply=True) as endpoint:
        try:
            assert _qualify(
                endpoint.path, endpoint.peer, grant.correlation, lambda: incumbent,
                reply_prefix=prefix_received.set, timeout=1, on_refusal=refusals.append,
            ) is _Verdict.UNKNOWN
            assert prefix_received.is_set() and refusals == [Refusal.DEADLINE]
            assert not endpoint.signals.release_reply_trailer.is_set() and not endpoint.report.poll(0)
        finally:
            endpoint.signals.release_reply_trailer.set()
        assert endpoint.report.poll(2) and endpoint.report.recv() == 1


def test_request_end_check_accepts_a_high_socket_descriptor() -> None:
    grant = _sample_grant()
    with _fixture(grant, grant.expected) as endpoint:
        budget = Deadline(3)
        with closing(connect(endpoint.path, endpoint.peer, budget)) as original:
            try:
                descriptor = fcntl.fcntl(original._socket, fcntl.F_DUPFD_CLOEXEC, 1024)
            except OSError as exc:
                if exc.errno in (errno.EINVAL, errno.EMFILE, errno.ENFILE):
                    pytest.skip("descriptor budget is below the high-fd control")
                raise
            with closing(UnixChannel(socket.socket(fileno=descriptor), budget, expected=endpoint.peer)) as channel:
                channel.write_all(_REQUEST_SIZE + grant.correlation, budget)
                channel._socket.shutdown(socket.SHUT_WR)
                reply = channel.read_exact(_CORRELATION_SIZE + 1, budget)
                _require_message_end(channel, budget)
                assert reply == grant.correlation + _Verdict.MATCH.value
        assert endpoint.report.poll(2) and endpoint.report.recv() == 1


def test_unavailable_registrar_does_not_prove_native_absence(tmp_path: Path) -> None:
    grant = _sample_grant()
    incumbent = _NearObservation(object(), object(), 17)
    assert _qualify(tmp_path / "absent.sock", grant.near, grant.correlation, lambda: incumbent) is _Verdict.UNKNOWN
