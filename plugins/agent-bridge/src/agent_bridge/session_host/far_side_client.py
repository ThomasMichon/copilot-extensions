"""Bridge-side handshake client for the far-side Session Host v2 (design section 7).

``inspect``, ``attach`` and ``terminate`` each run the v2 challenge-response
on one new connection under one deadline, over a route the caller already
holds (the ``LocalForward`` to the Host's far-side port). The expected
identity comes from the Host record, never from what the Host claims, and
no failure here is evidence that the Host is gone.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from agent_remote_driver.session_host import host_auth, host_shutdown, inspection
from agent_remote_driver.session_host import protocol as proto
from agent_remote_driver.session_host.client import Hello, SessionHostClient
from agent_remote_driver.session_host.strict_json import StrictJsonError, strict_loads
from agent_remote_driver.session_preferences import MAX_RECEIPT_BYTES, validate_receipt

from .far_side_v2 import VERSION, FarSideError, _int_in, _obj, _require

if TYPE_CHECKING:
    from ssh_manager import UnixEndpoint

# A terminating Host answers within its shutdown deadline plus the ``X``
# write bound; the margin covers the forward and the handshake.
TERMINATE_TIMEOUT_S = host_shutdown.SHUTDOWN_DEADLINE_S + host_shutdown.X_WRITE_BOUND_S + 3.0
INSPECT_TIMEOUT_S = 5.0
ATTACH_TIMEOUT_S = 10.0
CLOSE_TIMEOUT_S = 1.0

_PONG_KEYS = frozenset({
    "contract", "version", "launch_id", "host_pid", "host_generation", "child_pid",
    "child_alive", "turn_in_flight", "turn_tracking_reliable", "max_seq",
    "frontend_ack", "buffer_depth", "last_child_frame_age_s", "host_start_ticks",
    "boot_id", "port",
})
_SNAPSHOT_KEYS = (
    "host_pid", "host_generation", "child_pid", "child_alive", "turn_in_flight",
    "turn_tracking_reliable", "max_seq", "frontend_ack", "last_child_frame_age_s",
    "buffer_depth",
)

_T = TypeVar("_T")


class StopFrameDispatch(Protocol):
    def __call__(self, write: Callable[[], None] | None = None, /) -> None: ...


class StopDispatch(Protocol):
    def __call__(self, deadline: float | None = None, /) -> Awaitable[StopFrameDispatch | None]: ...


def parse_pong(
    payload: bytes, auth: host_auth.HostAuth, expected: host_auth.HostIdentity,
    generation: str, *, include_attachment: bool = False,
) -> dict[str, Any]:
    """A v2 inspection snapshot bound to the authenticated Host."""
    _require(len(payload) <= inspection.MAX_BYTES)
    try:
        value = _obj(strict_loads(payload))
    except StrictJsonError:
        raise FarSideError("bad-reply") from None
    epoch = value.get(inspection.ATTACHMENT_EPOCH)
    keys = _PONG_KEYS | {inspection.ATTACHMENT_EPOCH} if include_attachment else _PONG_KEYS
    _require(set(value) == keys
             and (epoch is None or _int_in(epoch, 1, (1 << 64) - 1)))
    age = value["last_child_frame_age_s"]
    _require(
        value["contract"] == inspection.CONTRACT
        and _int_in(value["version"], VERSION, VERSION)
        and value["launch_id"] == auth.launch_id and value["host_generation"] == generation
        and type(value["host_pid"]) is int and value["host_pid"] == expected.host_pid
        and type(value["port"]) is int and value["port"] == expected.port
        and value["host_start_ticks"] == expected.host_start_ticks
        and value["boot_id"] == expected.boot_id
        and all(
            _int_in(value[key], 0, (1 << 64) - 1)
            for key in ("child_pid", "max_seq", "frontend_ack", "buffer_depth")
        )
        and all(
            type(value[key]) is bool
            for key in ("child_alive", "turn_in_flight", "turn_tracking_reliable")
        )
        and (age is None or (type(age) in (int, float) and math.isfinite(age) and age >= 0))
    )
    snapshot = {key: value[key] for key in _SNAPSHOT_KEYS}
    if inspection.ATTACHMENT_EPOCH in value:
        snapshot[inspection.ATTACHMENT_EPOCH] = epoch
    return snapshot


def _failure(error: BaseException) -> str:
    """The value-free outcome of a failed exchange. None of these prove death."""
    if isinstance(error, FarSideError):
        return error.code
    if isinstance(error, host_auth.HandshakeError):
        return "rejected"
    if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
        return "timed_out"
    if isinstance(error, (OSError, ConnectionError)):
        return "unavailable"
    return "invalid"


_EXCHANGE_ERRORS = (
    FarSideError, host_auth.HandshakeError, proto.ProtocolError, TimeoutError,
    asyncio.TimeoutError, OSError, ConnectionError, ValueError, UnicodeError,
    OverflowError, RecursionError,
)


class _EofTrackingReader(asyncio.StreamReader):
    """A reader that records whether a framed read ran into the peer's EOF.

    A handshake that fails because its read reached EOF is a close; one that
    fails on a frame it did receive is a verification failure, even if the
    peer closes straight after sending it.
    """

    read_hit_eof = False

    async def readexactly(self, n: int) -> bytes:
        try:
            return await super().readexactly(n)
        except asyncio.IncompleteReadError:
            self.read_hit_eof = True
            raise


async def _close(writer: asyncio.StreamWriter) -> None:
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), CLOSE_TIMEOUT_S)
    except (TimeoutError, asyncio.TimeoutError, OSError, ConnectionError):
        writer.transport.abort()


async def _exchange(
    connect_host: str | UnixEndpoint, connect_port: int | None, limit: int, timeout: float,
    body: Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[_T]],
    *, keep_open: Callable[[_T], bool] = lambda _result: False,
) -> _T:
    """Run ``body`` on a new connection under one deadline; close it unless kept."""
    reader: _EofTrackingReader | None = None
    writer: asyncio.StreamWriter | None = None
    kept = False

    async def run() -> _T:
        nonlocal reader, writer
        # asyncio.open_connection, with a reader that records an EOF read.
        loop = asyncio.get_running_loop()
        reader = _EofTrackingReader(limit=limit)
        protocol = asyncio.StreamReaderProtocol(reader)
        if isinstance(connect_host, str) and connect_port is not None:
            transport, _ = await loop.create_connection(
                lambda: protocol, connect_host, connect_port,
            )
        else:
            from ssh_manager import UnixEndpoint

            if not isinstance(connect_host, UnixEndpoint) or connect_port is not None:
                raise FarSideError("bad-arguments")
            transport, _ = await connect_host.connect(loop, lambda: protocol)
        writer = asyncio.StreamWriter(transport, protocol, reader, loop)
        return await body(reader, writer)

    try:
        result = await asyncio.wait_for(run(), timeout)
        kept = keep_open(result)
        return result
    except _EXCHANGE_ERRORS as error:
        # A forward accepts locally and then closes when nothing answers at
        # the far port, so a handshake read that reaches EOF reads as
        # unavailable. A frame that arrived and failed verification stays
        # rejected, even when the peer closes straight after sending it.
        closed = isinstance(error, host_auth.HandshakeError) and (
            reader is not None and reader.read_hit_eof
        )
        raise FarSideError("unavailable" if closed else _failure(error)) from None
    finally:
        if writer is not None and not kept:
            await _close(writer)


async def inspect(
    connect_host: str | UnixEndpoint, connect_port: int | None, auth: host_auth.HostAuth,
    expected: host_auth.HostIdentity, *, timeout: float = INSPECT_TIMEOUT_S,
    include_attachment: bool = False,
) -> dict[str, Any]:
    """One authenticated inspection over an existing route; never retries.

    ``state`` is ``responsive`` with ``generation`` and ``snapshot``, or one
    of ``rejected``, ``invalid``, ``unavailable`` and ``timed_out`` (the
    states of the v1 probe, plus ``rejected``), none of which proves the
    Host gone.
    """
    started = time.monotonic()

    async def body(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> tuple[str, dict[str, Any]]:
        generation = await host_auth.client_handshake(
            reader, writer, auth, expected, purpose=host_auth.ATTACHMENT_INSPECTION if include_attachment else "inspect",
        )
        reply = await proto.read_message(reader, max_bytes=inspection.MAX_BYTES + 1)
        if reply is None:
            raise FarSideError("unavailable")
        _require(reply[0] is proto.MsgType.PONG, "invalid")
        return generation, parse_pong(reply[1], auth, expected, generation, include_attachment=include_attachment)

    try:
        generation, snapshot = await _exchange(
            connect_host, connect_port, inspection.MAX_BYTES + 5, timeout, body,
        )
    except FarSideError as error:
        state = "invalid" if error.code == "bad-reply" else error.code
        return {"state": state, "reason": f"host-inspection-{state}"}
    return {
        "state": "responsive", "rtt_s": time.monotonic() - started,
        "generation": generation, "snapshot": snapshot,
    }


@dataclass
class Attachment:
    """An admitted front: the frame client, the Host's HELLO and its generation."""

    client: SessionHostClient = field(repr=False)
    hello: Hello
    generation: str
    attachment_epoch: int | None = None


def _parse_hello(payload: bytes) -> tuple[Hello, int | None]:
    _require(len(payload) >= 16, "invalid")
    child_pid = proto.unpack_u64(payload[8:16])
    receipt = None
    epoch: int | None = None
    if 16 < len(payload) <= 16 + MAX_RECEIPT_BYTES:
        # An optional receipt that fails validation in any way, including a field
        # of the wrong JSON type, is dropped rather than failing the attach.
        with contextlib.suppress(ValueError, TypeError, UnicodeError):
            value = strict_loads(payload[16:])
            if type(value) is dict and inspection.ATTACHMENT_EPOCH in value:
                marker = value[inspection.ATTACHMENT_EPOCH]
                if set(value) == {inspection.ATTACHMENT_EPOCH, "preference_receipt"}:
                    if _int_in(marker, 1, (1 << 64) - 1):
                        epoch = marker
                    value = value["preference_receipt"]
            receipt = validate_receipt(value, child_pid)
    return Hello(
        max_seq=proto.unpack_u64(payload[:8]), child_pid=child_pid,
        preference_receipt=receipt,
    ), epoch


async def open_attach(
    connect_host: str | UnixEndpoint, connect_port: int | None, auth: host_auth.HostAuth,
    expected: host_auth.HostIdentity, *, last_acked: int,
    timeout: float = ATTACH_TIMEOUT_S,
    include_attachment: bool = False,
) -> Attachment:
    """Authenticate, attach with ``last_acked`` and read the HELLO.

    A Host that closes instead of sending HELLO (another front attached, or a
    cursor beyond its buffer) raises ``FarSideError("refused")``.
    """
    async def body(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> Attachment:
        generation = await host_auth.client_handshake(
            reader, writer, auth, expected, last_acked=last_acked,
            purpose=host_auth.ATTACH_WITH_EVIDENCE if include_attachment else "attach",
        )
        # The frame length counts the type byte as well as the HELLO payload.
        message = await proto.read_message(reader, max_bytes=1 + 16 + MAX_RECEIPT_BYTES)
        if message is None:
            raise FarSideError("refused")
        _require(message[0] is proto.MsgType.HELLO, "invalid")
        hello, epoch = _parse_hello(message[1])
        return Attachment(SessionHostClient(reader, writer), hello, generation, epoch)

    return await _exchange(
        connect_host, connect_port, proto.MAX_MESSAGE_BYTES, timeout, body,
        keep_open=lambda _attachment: True,
    )


async def terminate(
    connect_host: str | UnixEndpoint, connect_port: int | None, auth: host_auth.HostAuth,
    expected: host_auth.HostIdentity, *, timeout: float = TERMINATE_TIMEOUT_S,
    before_dispatch: Callable[[], Awaitable[None]] | None = None,
    exact_dispatch: StopDispatch | None = None,
) -> tuple[str, int]:
    """Ask the Host to shut down; return its MAC-verified ``(status, remaining)``.

    Only ``("complete", 0)`` reports a full drain. Any failure, including a
    close without ``X``, raises :class:`FarSideError` and proves nothing.
    """
    guarded_write = None
    if exact_dispatch is not None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + min(timeout, host_auth.PREAUTH_DEADLINE_S)

        async def dispatch_exact(write: Callable[[], None]) -> None:
            begin = await exact_dispatch(deadline)
            if loop.time() >= deadline:
                raise host_auth.HandshakeError("terminate preauthentication deadline elapsed")
            if begin is None:
                raise host_auth.HandshakeError("terminate dispatch was not admitted")
            begin(write)

        guarded_write = dispatch_exact

    async def body(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    ) -> tuple[str, int]:
        return await host_auth.client_terminate(
            reader, writer, auth, expected,
            before_dispatch=before_dispatch if guarded_write is None else None, write_prove=guarded_write,
        )

    return await _exchange(
        connect_host, connect_port, host_auth.MAX_PREAUTH_FRAME + 5, timeout, body,
    )
