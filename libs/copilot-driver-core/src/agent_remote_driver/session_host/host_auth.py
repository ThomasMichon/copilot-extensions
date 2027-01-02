"""Session Host v2 connection authentication: a mutual challenge-response.

A v1 Host authenticates a frontend by comparing a credential the frontend
sends in clear. A v2 Host never receives the key. Each connection runs three
bounded frames before anything else:

* ``C`` (bridge to Host): version, purpose and a fresh 32-byte challenge ``c1``;
* ``R`` (Host to bridge): a fresh ``c2``, the public launch id, the Host
  generation and ``mac_h``;
* ``V`` (bridge to Host): purpose, operation arguments and ``mac_c``.

Both MACs are HMAC-SHA256 keyed with the launch secret over canonical
length-prefixed fields with distinct domain labels, so a captured frame cannot
be replayed on a new connection or reflected as the other side's proof.

What a completed handshake proves: the peer holds the launch key; its proof
is bound to this launch id, the Host's port, PID, start ticks and boot id, and
both fresh nonces, so a recycled PID or another launch's Host fails. The
session id is bound into both MACs but never sent.

What it does not prove: that nothing sits between the two parties. An on-path
relay can pass ``C``, ``R`` and ``V`` through unchanged, and the frames after
the handshake are not authenticated, so such a relay could observe or alter
inspection results and attachment traffic. Integrity of the stream after the
handshake relies on the transport protecting the whole path to the Host: an
ssh forward to the far side's loopback, plus the Linux peer-uid filter that
closes connections from other far-side users.

A ``terminate`` connection ends with ``X``, the one frame after the
handshake that carries its own MAC. ``mac_t`` binds the drain status and the
remaining count to both nonces of that connection, so a relay can withhold
``X`` but cannot forge it or replay one from another connection.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
import hashlib
import hmac
import secrets
import struct

from . import protocol as proto

VERSION = 2
KEY_BYTES = 32
NONCE_BYTES = 32
MAC_BYTES = 32
# Pre-authentication bounds. The Host reads the deadline through this module at
# call time, so a test can shorten it.
MAX_PREAUTH_FRAME = 512
PREAUTH_DEADLINE_S = 5.0
MAX_PREAUTH = 8
ATTACHMENT_INSPECTION = "inspect-attachment"
ATTACH_WITH_EVIDENCE = "attach-evidence"
PURPOSES = frozenset({"inspect", ATTACHMENT_INSPECTION, "attach", ATTACH_WITH_EVIDENCE, "terminate"})
TERM_STATUSES = frozenset({"complete", "incomplete"})

_LEN = struct.Struct(">I")
_HOST_LABEL = b"cdh/v2/host"
_CLIENT_LABEL = b"cdh/v2/client"
_TERM_LABEL = b"cdh/v2/term"
_HEX = frozenset(b"0123456789abcdef")


class HandshakeError(Exception):
    """A v2 handshake failed. Messages never carry key or MAC material."""


def _is_token(value: object) -> bool:
    return (
        type(value) is str and len(value) == 32
        and all(ord(c) in _HEX for c in value)
    )


@dataclass(frozen=True)
class HostAuth:
    """The launch secret and the identifiers it is bound to."""

    key: bytes = field(repr=False)
    sid: str
    launch_id: str

    def __post_init__(self) -> None:
        if type(self.key) is not bytes or len(self.key) != KEY_BYTES:
            raise ValueError("launch secret must be 32 bytes")
        if type(self.sid) is not str or not self.sid:
            raise ValueError("session id must be a non-empty string")
        if not _is_token(self.launch_id):
            raise ValueError("launch id must be 32 lowercase hex characters")


@dataclass(frozen=True)
class HostIdentity:
    """The process facts ``mac_h`` binds.

    The Host fills every field from itself. The bridge fills them from the
    values it expects; it may leave ``host_generation`` unset on a first
    connection, in which case the authenticated value from ``R`` is used.
    """

    port: int
    host_pid: int
    host_start_ticks: str
    boot_id: str
    host_generation: str | None = None

    def __post_init__(self) -> None:
        if type(self.port) is not int or not 1 <= self.port <= 65535:
            raise ValueError("port out of range")
        if type(self.host_pid) is not int or not 1 <= self.host_pid <= 2**31 - 1:
            raise ValueError("host pid out of range")
        if type(self.host_start_ticks) is not str or type(self.boot_id) is not str:
            raise ValueError("start ticks and boot id must be strings")
        if self.host_generation is not None and not _is_token(self.host_generation):
            raise ValueError("host generation must be 32 lowercase hex characters")


def encode_fields(*values: bytes | str | int) -> bytes:
    """Canonical encoding: each field is a big-endian u32 length plus its bytes.

    ``str`` is UTF-8, ``int`` is unsigned decimal ASCII below 2**64 and
    ``bytes`` is raw. ``bool`` is rejected rather than read as an int.
    """
    out = bytearray()
    for value in values:
        if type(value) is int:
            if not 0 <= value < 2**64:
                raise ValueError("integer field out of range")
            data = str(value).encode("ascii")
        elif type(value) is str:
            data = value.encode("utf-8")
        elif type(value) is bytes:
            data = value
        else:
            raise TypeError("unsupported handshake field type")
        out += _LEN.pack(len(data)) + data
    return bytes(out)


def decode_fields(payload: bytes, count: int) -> list[bytes]:
    """Split exactly ``count`` fields; truncation or trailing bytes is an error."""
    fields: list[bytes] = []
    pos = 0
    for _ in range(count):
        if len(payload) - pos < _LEN.size:
            raise proto.ProtocolError("truncated handshake field")
        (size,) = _LEN.unpack_from(payload, pos)
        pos += _LEN.size
        if size > len(payload) - pos:
            raise proto.ProtocolError("truncated handshake field")
        fields.append(payload[pos:pos + size])
        pos += size
    if pos != len(payload):
        raise proto.ProtocolError("trailing handshake bytes")
    return fields


def _decimal(raw: bytes) -> int:
    if (
        not raw or len(raw) > 20 or not raw.isdigit()
        or (len(raw) > 1 and raw[:1] == b"0")
    ):
        raise proto.ProtocolError("malformed handshake integer")
    value = int(raw)
    if value >= 2**64:
        raise proto.ProtocolError("malformed handshake integer")
    return value


def _token(raw: bytes) -> str:
    if len(raw) != 32 or any(b not in _HEX for b in raw):
        raise proto.ProtocolError("malformed handshake token")
    return raw.decode("ascii")


def _purpose(raw: bytes) -> str:
    try:
        purpose = raw.decode("ascii")
    except UnicodeDecodeError:
        raise proto.ProtocolError("unknown handshake purpose") from None
    if purpose not in PURPOSES:
        raise proto.ProtocolError("unknown handshake purpose")
    return purpose


def _nonce(raw: bytes, size: int) -> bytes:
    if len(raw) != size:
        raise proto.ProtocolError("malformed handshake nonce")
    return raw


def op_args(purpose: str, last_acked: int | None) -> bytes:
    """The canonical operation arguments for ``purpose``."""
    if purpose in ("attach", ATTACH_WITH_EVIDENCE):
        if type(last_acked) is not int or not 0 <= last_acked < 2**64:
            raise ValueError("attach needs a last-acked cursor")
        return str(last_acked).encode("ascii")
    if purpose in ("inspect", ATTACHMENT_INSPECTION, "terminate") and last_acked is None:
        return b""
    raise ValueError("unsupported purpose or arguments")


def _parse_op_args(purpose: str, raw: bytes) -> int | None:
    if purpose in ("attach", ATTACH_WITH_EVIDENCE):
        return _decimal(raw)
    if raw:
        raise proto.ProtocolError("unexpected handshake arguments")
    return None


def host_mac(
    auth: HostAuth, c1: bytes, c2: bytes, ident: HostIdentity, purpose: str,
) -> bytes:
    if ident.host_generation is None:
        raise ValueError("host generation is required for mac_h")
    data = encode_fields(
        _HOST_LABEL, VERSION, c1, c2, auth.sid, auth.launch_id, ident.port,
        ident.host_pid, ident.host_start_ticks, ident.boot_id,
        ident.host_generation, purpose,
    )
    return hmac.new(auth.key, data, hashlib.sha256).digest()


def client_mac(
    auth: HostAuth, c1: bytes, c2: bytes, port: int, purpose: str, args: bytes,
) -> bytes:
    data = encode_fields(
        _CLIENT_LABEL, VERSION, c1, c2, auth.sid, auth.launch_id, port, purpose, args,
    )
    return hmac.new(auth.key, data, hashlib.sha256).digest()


def term_mac(
    auth: HostAuth, c1: bytes, c2: bytes, port: int, status: str, remaining: int,
) -> bytes:
    data = encode_fields(
        _TERM_LABEL, VERSION, c1, c2, auth.sid, auth.launch_id, port, status,
        remaining,
    )
    return hmac.new(auth.key, data, hashlib.sha256).digest()


def pack_challenge(purpose: str, c1: bytes) -> bytes:
    return encode_fields(VERSION, purpose, c1)


def parse_challenge(payload: bytes) -> tuple[str, bytes]:
    version, purpose, c1 = decode_fields(payload, 3)
    if version != str(VERSION).encode("ascii"):
        raise proto.ProtocolError("unsupported handshake version")
    return _purpose(purpose), _nonce(c1, NONCE_BYTES)


def pack_response(c2: bytes, launch_id: str, generation: str, mac_h: bytes) -> bytes:
    return encode_fields(c2, launch_id, generation, mac_h)


def parse_response(payload: bytes) -> tuple[bytes, str, str, bytes]:
    c2, launch_id, generation, mac_h = decode_fields(payload, 4)
    return (
        _nonce(c2, NONCE_BYTES), _token(launch_id), _token(generation),
        _nonce(mac_h, MAC_BYTES),
    )


def pack_prove(purpose: str, args: bytes, mac_c: bytes) -> bytes:
    return encode_fields(purpose, args, mac_c)


def parse_prove(payload: bytes) -> tuple[str, bytes, bytes]:
    purpose, args, mac_c = decode_fields(payload, 3)
    return _purpose(purpose), args, _nonce(mac_c, MAC_BYTES)


def pack_terminated(launch_id: str, status: str, remaining: int, mac_t: bytes) -> bytes:
    return encode_fields(launch_id, status, remaining, mac_t)


def parse_terminated(payload: bytes) -> tuple[str, str, int, bytes]:
    launch_id, raw_status, raw_remaining, mac_t = decode_fields(payload, 4)
    try:
        status = raw_status.decode("ascii")
    except UnicodeDecodeError:
        raise proto.ProtocolError("unknown drain status") from None
    if status not in TERM_STATUSES:
        raise proto.ProtocolError("unknown drain status")
    remaining = _decimal(raw_remaining)
    if (status == "complete") != (remaining == 0):
        raise proto.ProtocolError("drain status disagrees with remaining count")
    return _token(launch_id), status, remaining, _nonce(mac_t, MAC_BYTES)


@dataclass(frozen=True)
class HandshakeSession:
    """What a verified Host-side handshake leaves for the rest of the connection."""

    purpose: str
    last_acked: int | None
    c1: bytes = field(repr=False)
    c2: bytes = field(repr=False)
    port: int

    def terminated(self, auth: HostAuth, status: str, remaining: int) -> bytes:
        """The ``X`` payload reporting this drain outcome on this connection."""
        if status not in TERM_STATUSES or (status == "complete") != (remaining == 0):
            raise ValueError("inconsistent drain outcome")
        return pack_terminated(auth.launch_id, status, remaining, term_mac(
            auth, self.c1, self.c2, self.port, status, remaining,
        ))


async def _read_frame(
    reader: asyncio.StreamReader, expected: proto.MsgType,
) -> bytes:
    message = await proto.read_message(reader, max_bytes=MAX_PREAUTH_FRAME)
    if message is None:
        raise HandshakeError("peer closed during handshake")
    if message[0] is not expected:
        raise HandshakeError("unexpected handshake frame")
    return message[1]


async def serve_handshake(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    auth: HostAuth, ident: HostIdentity,
) -> tuple[str, int | None]:
    """Host side: run C, R, V and return ``(purpose, last_acked)``."""
    session = await serve_handshake_session(reader, writer, auth, ident)
    return session.purpose, session.last_acked


async def serve_handshake_session(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    auth: HostAuth, ident: HostIdentity,
) -> HandshakeSession:
    """Host side: run C, R, V and return the verified session.

    Raises :class:`HandshakeError` or :class:`protocol.ProtocolError` on any
    violation; the caller closes the connection.
    """
    purpose, c1 = parse_challenge(await _read_frame(reader, proto.MsgType.CHALLENGE))
    c2 = secrets.token_bytes(NONCE_BYTES)
    generation = ident.host_generation
    if generation is None:
        raise ValueError("the Host must supply its generation")
    await proto.write_message(writer, proto.MsgType.RESPONSE, pack_response(
        c2, auth.launch_id, generation, host_mac(auth, c1, c2, ident, purpose),
    ))
    proved, args, mac_c = parse_prove(await _read_frame(reader, proto.MsgType.PROVE))
    if proved != purpose:
        raise HandshakeError("purpose changed during handshake")
    expected = client_mac(auth, c1, c2, ident.port, purpose, args)
    if not hmac.compare_digest(expected, mac_c):
        raise HandshakeError("client proof rejected")
    return HandshakeSession(
        purpose, _parse_op_args(purpose, args), c1, c2, ident.port,
    )


async def client_handshake(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    auth: HostAuth, expected: HostIdentity, *, purpose: str,
    last_acked: int | None = None,
) -> str:
    """Bridge side: authenticate the Host, then prove the key for ``purpose``.

    Nothing that depends on the Host's identity is sent before ``mac_h``
    verifies. Returns the authenticated Host generation.
    """
    generation, _c1, _c2 = await _client_handshake(
        reader, writer, auth, expected, purpose=purpose, last_acked=last_acked,
    )
    return generation


async def client_terminate(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    auth: HostAuth, expected: HostIdentity,
    *, before_dispatch: Callable[[], Awaitable[None]] | None = None,
    write_prove: Callable[[Callable[[], None]], Awaitable[None]] | None = None,
) -> tuple[str, int]:
    """Bridge side: ask the Host to shut down and return its verified outcome.

    Returns ``(status, remaining)`` from a MAC-verified ``X``. The Host may
    take up to its shutdown deadline plus the ``X`` write bound to answer;
    the caller bounds the wait. A connection that closes without ``X``
    raises :class:`HandshakeError` and proves nothing.
    """
    _generation, c1, c2 = await _client_handshake(
        reader, writer, auth, expected, purpose="terminate", before_prove=before_dispatch, write_prove=write_prove,
    )
    message = await proto.read_message(reader, max_bytes=MAX_PREAUTH_FRAME)
    if message is None:
        raise HandshakeError("closed before terminal ack")
    if message[0] is not proto.MsgType.TERMINATED:
        raise HandshakeError("unexpected frame before terminal ack")
    launch_id, status, remaining, mac_t = parse_terminated(message[1])
    if not hmac.compare_digest(launch_id.encode(), auth.launch_id.encode()):
        raise HandshakeError("unexpected launch id")
    computed = term_mac(auth, c1, c2, expected.port, status, remaining)
    if not hmac.compare_digest(computed, mac_t):
        raise HandshakeError("terminal ack rejected")
    return status, remaining


async def _client_handshake(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
    auth: HostAuth, expected: HostIdentity, *, purpose: str,
    last_acked: int | None = None,
    before_prove: Callable[[], Awaitable[None]] | None = None,
    write_prove: Callable[[Callable[[], None]], Awaitable[None]] | None = None,
) -> tuple[str, bytes, bytes]:
    args = op_args(purpose, last_acked)
    c1 = secrets.token_bytes(NONCE_BYTES)
    await proto.write_message(writer, proto.MsgType.CHALLENGE, pack_challenge(purpose, c1))
    c2, launch_id, generation, mac_h = parse_response(
        await _read_frame(reader, proto.MsgType.RESPONSE),
    )
    if not hmac.compare_digest(launch_id.encode(), auth.launch_id.encode()):
        raise HandshakeError("unexpected launch id")
    if expected.host_generation is not None and generation != expected.host_generation:
        raise HandshakeError("unexpected host generation")
    ident = replace(expected, host_generation=generation)
    if not hmac.compare_digest(host_mac(auth, c1, c2, ident, purpose), mac_h):
        raise HandshakeError("host proof rejected")
    if before_prove is not None:
        await before_prove()
    payload = pack_prove(
        purpose, args, client_mac(auth, c1, c2, expected.port, purpose, args),
    )
    if write_prove is None:
        await proto.write_message(writer, proto.MsgType.PROVE, payload)
    else:
        frame = proto.encode(proto.MsgType.PROVE, payload)
        await write_prove(lambda: writer.write(frame))
        await writer.drain()
    return generation, c1, c2
