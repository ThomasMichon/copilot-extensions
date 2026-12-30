"""HTTP/1.1 (h11) and ASGI streaming bridge for OS-authenticated local control IPC."""

from __future__ import annotations

import asyncio
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import Executor
from typing import IO, TYPE_CHECKING, Any
from urllib.parse import unquote, urlsplit

import h11

if TYPE_CHECKING:
    from .local_control_ipc import LocalOSPeer, _ByteStream

_BODY_SPOOL_THRESHOLD_BYTES = 4 * 1024 * 1024
_BODY_READ_CHUNK_BYTES = 1024 * 1024


class _WorkerSlot:
    """Tracks whether an active IPC worker holds a control slot or a streaming slot."""

    def __init__(
        self,
        control_sem: threading.BoundedSemaphore,
        stream_sem: threading.BoundedSemaphore,
    ) -> None:
        self._control_sem = control_sem
        self._stream_sem = stream_sem
        self._lock = threading.Lock()
        self._kind: str = "control"

    def promote_to_stream(self) -> bool:
        """Transfer slot ownership from the control pool to the streaming pool."""
        with self._lock:
            if self._kind == "stream":
                return True
            if self._kind != "control":
                return False
            if not self._stream_sem.acquire(blocking=False):
                return False
            self._kind = "stream"
            self._control_sem.release()
            return True

    @property
    def is_stream(self) -> bool:
        with self._lock:
            return self._kind == "stream"

    def release(self) -> None:
        with self._lock:
            kind = self._kind
            self._kind = "released"
        if kind == "control":
            self._control_sem.release()
        elif kind == "stream":
            self._stream_sem.release()


def _is_streaming_request(method: str, target: str) -> bool:
    return method.upper() == "GET" and unquote(urlsplit(target).path or "/") == "/events"


def _send_stream_capacity_exhausted(
    conn: h11.Connection, stream: _ByteStream, timeout: float,
) -> None:
    payload = b'{"detail":"local control stream capacity exhausted"}'
    wire = (
        conn.send(
            h11.Response(
                status_code=503,
                headers=[
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(payload)).encode("ascii")),
                    (b"connection", b"close"),
                ],
            )
        )
        + conn.send(h11.Data(data=payload))
        + conn.send(h11.EndOfMessage())
    )
    stream.write_all(wire, timeout)


async def _invoke_asgi_streaming(
    app: Any,
    *,
    conn: h11.Connection,
    stream: _ByteStream,
    method: str,
    target: str,
    headers: list[tuple[bytes, bytes]],
    body: IO[bytes],
    peer: LocalOSPeer,
    scope_key: str,
    write_timeout: float,
    register_disconnect: Callable[[asyncio.Event], None],
    unregister_disconnect: Callable[[asyncio.Event], None],
    on_stream_response: Callable[[], bool] | None = None,
    done_event: threading.Event | None = None,
    io_executor: Callable[[], Executor | None] | None = None,
) -> None:
    running_loop = asyncio.get_running_loop()

    async def _run_io(fn: Callable[..., Any], *args: Any) -> Any:
        ex = io_executor() if io_executor is not None else None
        return await running_loop.run_in_executor(ex, fn, *args)

    parsed = urlsplit(target)
    raw_path_str = parsed.path or "/"
    decoded_path = unquote(raw_path_str)
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": decoded_path,
        "raw_path": raw_path_str.encode("latin-1"),
        "query_string": parsed.query.encode("latin-1"),
        "root_path": "",
        "headers": headers,
        "client": ("local-os-peer", 0),
        "server": ("local-control", 0),
        scope_key: peer,
    }
    body_done = False
    disconnect_event = asyncio.Event()
    register_disconnect(disconnect_event)

    async def receive() -> dict[str, Any]:
        nonlocal body_done
        if not body_done:
            chunk = await _run_io(body.read, _BODY_READ_CHUNK_BYTES)
            if not chunk:
                body_done = True
                return {"type": "http.request", "body": b"", "more_body": False}
            return {"type": "http.request", "body": chunk, "more_body": True}
        await disconnect_event.wait()
        return {"type": "http.disconnect"}

    started = False
    finished = False

    async def send(message: dict[str, Any]) -> None:
        nonlocal started, finished
        if disconnect_event.is_set():
            return
        mtype = message["type"]
        if mtype == "http.response.start":
            status_code = int(message["status"])
            raw_headers = [(bytes(k), bytes(v)) for k, v in (message.get("headers") or ())]
            is_sse = any(
                k.lower() == b"content-type" and b"text/event-stream" in v.lower()
                for k, v in raw_headers
            )
            if is_sse and on_stream_response is not None and not on_stream_response():
                started = True
                finished = True
                try:
                    await _run_io(
                        _send_stream_capacity_exhausted, conn, stream, write_timeout,
                    )
                except (OSError, TimeoutError):
                    pass
                disconnect_event.set()
                return
            out_headers = [
                (k, v)
                for k, v in raw_headers
                if k.lower() not in (b"transfer-encoding", b"connection")
            ]
            has_len = any(k.lower() == b"content-length" for k, _ in out_headers)
            if not has_len:
                out_headers.append((b"transfer-encoding", b"chunked"))
            wire = conn.send(h11.Response(status_code=status_code, headers=out_headers))
            started = True
            try:
                await _run_io(stream.write_all, wire, write_timeout)
            except (OSError, TimeoutError):
                disconnect_event.set()
        elif mtype == "http.response.body":
            if not started or finished:
                return
            chunk = bytes(message.get("body") or b"")
            more_body = bool(message.get("more_body", False))
            wire = b""
            if chunk:
                wire += conn.send(h11.Data(data=chunk))
            if not more_body:
                wire += conn.send(h11.EndOfMessage())
                finished = True
            if wire:
                try:
                    await _run_io(stream.write_all, wire, write_timeout)
                except (OSError, TimeoutError):
                    disconnect_event.set()

    try:
        await app(scope, receive, send)
    finally:
        disconnect_event.set()
        unregister_disconnect(disconnect_event)
        if done_event is not None:
            done_event.set()


def _serve_h11_connection(
    stream: _ByteStream,
    *,
    initial_data: bytes,
    peer: LocalOSPeer,
    slot: _WorkerSlot,
    dispatch_stream: Callable[
        [
            h11.Connection, _ByteStream, str, str,
            list[tuple[bytes, bytes]], IO[bytes], LocalOSPeer, float, _WorkerSlot,
        ],
        None,
    ],
    idle_timeout: float = 30.0,
) -> None:
    conn = h11.Connection(h11.SERVER)
    if initial_data:
        conn.receive_data(initial_data)
    try:
        while True:
            req_event: h11.Request | None = None
            with tempfile.SpooledTemporaryFile(max_size=_BODY_SPOOL_THRESHOLD_BYTES) as body_spool:
                while True:
                    event = conn.next_event()
                    if event is h11.NEED_DATA:
                        chunk = stream.read(65536, idle_timeout)
                        if not chunk:
                            return
                        conn.receive_data(chunk)
                        continue
                    if isinstance(event, h11.Request):
                        req_event = event
                    elif isinstance(event, h11.Data):
                        if event.data:
                            body_spool.write(event.data)
                    elif isinstance(event, h11.EndOfMessage):
                        break
                    elif isinstance(event, h11.ConnectionClosed):
                        return
                if req_event is None:
                    return
                body_spool.seek(0)
                method = req_event.method.decode("ascii", errors="replace")
                target = req_event.target.decode("latin-1")
                req_headers = [(bytes(k).lower(), bytes(v)) for k, v in req_event.headers]
                if _is_streaming_request(method, target):
                    if not slot.promote_to_stream():
                        _send_stream_capacity_exhausted(conn, stream, idle_timeout)
                        return
                dispatch_stream(
                    conn,
                    stream,
                    method,
                    target,
                    req_headers,
                    body_spool,
                    peer,
                    idle_timeout,
                    slot,
                )
            if (
                slot.is_stream
                or conn.our_state is h11.MUST_CLOSE
                or conn.our_state is not h11.DONE
            ):
                return
            conn.start_next_cycle()
    except (OSError, TimeoutError, h11.ProtocolError):
        return
    finally:
        stream.close()
