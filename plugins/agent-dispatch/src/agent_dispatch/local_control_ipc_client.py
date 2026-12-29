"""Synchronous and asynchronous ``httpx`` transports for OS-authenticated local control IPC."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
import os
from pathlib import Path
import socket
import stat
import sys
from typing import TYPE_CHECKING

import h11
import httpx

if TYPE_CHECKING:
    from .local_control_ipc import LocalControlEndpoint, _ByteStream
    from .local_control_ipc_win import WinPipeAPI


class _LocalIPCByteStream(httpx.SyncByteStream):
    """Incremental HTTP/1.1 streaming body over an authenticated local IPC channel."""

    def __init__(
        self,
        stream: _ByteStream,
        conn: h11.Connection,
        request: httpx.Request,
        read_timeout: float | None,
    ) -> None:
        self._stream = stream
        self._conn = conn
        self._request = request
        self._read_timeout = read_timeout
        self._closed = False

    def __iter__(self) -> Iterator[bytes]:
        try:
            while not self._closed:
                event = self._conn.next_event()
                if event is h11.NEED_DATA:
                    while not self._closed:
                        slice_timeout = 1.0 if self._read_timeout is None else self._read_timeout
                        try:
                            chunk = self._stream.read(65536, slice_timeout)
                        except TimeoutError as exc:
                            if self._read_timeout is None:
                                continue
                            raise httpx.ReadTimeout(str(exc), request=self._request) from exc
                        if not chunk:
                            self._conn.receive_data(b"")
                            break
                        self._conn.receive_data(chunk)
                        break
                    continue
                if isinstance(event, h11.Data):
                    if event.data:
                        yield bytes(event.data)
                elif isinstance(event, h11.EndOfMessage):
                    return
                elif isinstance(event, h11.ConnectionClosed):
                    return
        except h11.ProtocolError as exc:
            raise httpx.RemoteProtocolError(str(exc), request=self._request) from exc
        except OSError as exc:
            raise httpx.ReadError(str(exc), request=self._request) from exc
        finally:
            self.close()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._stream.close()


class _AsyncLocalIPCByteStream(httpx.AsyncByteStream):
    """Async adapter over ``_LocalIPCByteStream`` for ``async_stream_events``."""

    def __init__(self, inner: _LocalIPCByteStream) -> None:
        self._inner = inner

    async def __aiter__(self) -> AsyncIterator[bytes]:
        it = iter(self._inner)
        sentinel = object()
        try:
            while True:
                item = await asyncio.to_thread(next, it, sentinel)
                if item is sentinel:
                    return
                assert isinstance(item, bytes)
                yield item
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        await asyncio.to_thread(self._inner.close)


class LocalControlIPCTransport(httpx.BaseTransport):
    """Mutually OS-authenticated ``httpx.BaseTransport`` over local UDS or Named Pipe."""

    def __init__(self, endpoint: LocalControlEndpoint, *, timeout: float = 30.0) -> None:
        self.endpoint = endpoint
        self._timeout = timeout
        self._win_api: WinPipeAPI | None = None
        if sys.platform == "win32":
            from .local_control_ipc_win import WinPipeAPI

            self._win_api = WinPipeAPI()
        self._closed = False

    def _open_stream(self, timeout: float) -> _ByteStream:
        from .local_control_ipc import _UnixStream, _process_birth, _unix_peer_cred

        if self.endpoint.transport == "pipe":
            if self._win_api is None:
                raise httpx.ConnectError("named pipe transport is only available on Windows")
            return self._win_api.connect_client_pipe(
                pipe_name=self.endpoint.endpoint,
                expected_pid=self.endpoint.pid,
                expected_birth=self.endpoint.process_start_time,
                birth_fn=_process_birth,
                timeout=timeout,
            )
        sock_path = Path(self.endpoint.endpoint)
        try:
            parent = sock_path.parent.lstat()
            sinfo = sock_path.lstat()
        except OSError as exc:
            raise httpx.ConnectError(f"local control socket unavailable: {exc}") from exc
        geteuid = getattr(os, "geteuid", None)
        if (
            not stat.S_ISDIR(parent.st_mode)
            or stat.S_ISLNK(parent.st_mode)
            or not stat.S_ISSOCK(sinfo.st_mode)
            or (geteuid is not None and (parent.st_uid != geteuid() or sinfo.st_uid != geteuid()))
            or bool(parent.st_mode & 0o077)
            or bool(sinfo.st_mode & 0o077)
        ):
            raise httpx.ConnectError("local control socket permissions or ownership failed verification")
        af_unix = getattr(socket, "AF_UNIX")
        sock = socket.socket(af_unix, socket.SOCK_STREAM)
        sock.settimeout(max(0.2, timeout))
        try:
            sock.connect(str(sock_path))
            peer = _unix_peer_cred(sock)
            if peer is None or peer.pid != self.endpoint.pid:
                raise httpx.ConnectError("local control socket server OS peer verification failed")
            live_birth = _process_birth(peer.pid)
            if live_birth is not None and live_birth != self.endpoint.process_start_time:
                raise httpx.ConnectError("local control socket server generation mismatch")
            return _UnixStream(sock)
        except BaseException:
            sock.close()
            raise

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if self._closed:
            raise httpx.ConnectError("local control transport is closed", request=request)
        ext_timeout = (request.extensions or {}).get("timeout") or {}
        connect_timeout = float(ext_timeout.get("connect") or self._timeout)
        write_timeout = float(ext_timeout.get("write") or self._timeout)
        has_read_key = "read" in ext_timeout
        read_timeout: float | None = (
            None if (has_read_key and ext_timeout["read"] is None)
            else float(ext_timeout.get("read") or self._timeout)
        )
        body = request.read()
        target = request.url.raw_path or b"/"
        headers: list[tuple[bytes, bytes]] = []
        has_host = False
        for k, v in request.headers.raw:
            lk = k.lower()
            if lk == b"host":
                has_host = True
            if lk in (b"connection", b"content-length", b"transfer-encoding"):
                continue
            headers.append((k, v))
        if not has_host:
            headers.append((b"host", b"localhost"))
        headers.append((b"content-length", str(len(body)).encode("ascii")))
        headers.append((b"connection", b"close"))

        # ONLY opening the stream before transmission may raise httpx.ConnectError
        # (so ConnectRetryClient never replays an already-transmitted mutation).
        stream = self._open_stream(connect_timeout)
        keep_open = False
        try:
            conn = h11.Connection(h11.CLIENT)
            wire = (
                conn.send(h11.Request(method=request.method.encode("ascii"), target=target, headers=headers))
                + (conn.send(h11.Data(data=body)) if body else b"")
                + conn.send(h11.EndOfMessage())
            )
            try:
                stream.write_all(wire, write_timeout)
            except TimeoutError as exc:
                raise httpx.WriteTimeout(str(exc), request=request) from exc
            except OSError as exc:
                raise httpx.WriteError(f"local control IPC write failed: {exc}", request=request) from exc

            # Phase 1: read response headers.
            status_code = 500
            resp_headers: list[tuple[bytes, bytes]] = []
            header_timeout = self._timeout if read_timeout is None else read_timeout
            while True:
                try:
                    event = conn.next_event()
                except h11.ProtocolError as exc:
                    raise httpx.RemoteProtocolError(str(exc), request=request) from exc
                if event is h11.NEED_DATA:
                    try:
                        chunk = stream.read(65536, header_timeout)
                    except TimeoutError as exc:
                        raise httpx.ReadTimeout(str(exc), request=request) from exc
                    except OSError as exc:
                        raise httpx.ReadError(str(exc), request=request) from exc
                    if not chunk:
                        raise httpx.RemoteProtocolError(
                            "local control peer closed connection before response", request=request,
                        )
                    conn.receive_data(chunk)
                    continue
                if isinstance(event, h11.Response):
                    status_code = event.status_code
                    resp_headers = [(bytes(k), bytes(v)) for k, v in event.headers]
                    break
                raise httpx.RemoteProtocolError(
                    "unexpected response framing from local control peer", request=request,
                )

            is_sse = any(
                k.lower() == b"content-type" and b"text/event-stream" in v.lower()
                for k, v in resp_headers
            )
            if is_sse:
                keep_open = True
                return httpx.Response(
                    status_code=status_code,
                    headers=resp_headers,
                    stream=_LocalIPCByteStream(stream, conn, request, read_timeout),
                    request=request,
                )

            # Phase 2: ordinary response -> require complete h11.EndOfMessage (reject truncated EOF).
            resp_chunks: list[bytes] = []
            saw_end = False
            while True:
                try:
                    event = conn.next_event()
                except h11.ProtocolError as exc:
                    raise httpx.RemoteProtocolError(str(exc), request=request) from exc
                if event is h11.NEED_DATA:
                    try:
                        chunk = stream.read(65536, header_timeout)
                    except TimeoutError as exc:
                        raise httpx.ReadTimeout(str(exc), request=request) from exc
                    except OSError as exc:
                        raise httpx.ReadError(str(exc), request=request) from exc
                    conn.receive_data(chunk)
                    continue
                if isinstance(event, h11.Data):
                    resp_chunks.append(bytes(event.data))
                elif isinstance(event, h11.EndOfMessage):
                    saw_end = True
                    break
                elif isinstance(event, h11.ConnectionClosed):
                    break
            if not saw_end:
                raise httpx.RemoteProtocolError(
                    "incomplete response body from local control peer (premature EOF)",
                    request=request,
                )
            return httpx.Response(
                status_code=status_code,
                headers=resp_headers,
                content=b"".join(resp_chunks),
                request=request,
            )
        finally:
            if not keep_open:
                stream.close()

    def close(self) -> None:
        self._closed = True


class AsyncLocalControlIPCTransport(httpx.AsyncBaseTransport):
    """Async ``httpx.AsyncBaseTransport`` over OS-authenticated local IPC for SSE clients."""

    def __init__(self, endpoint: LocalControlEndpoint, *, timeout: float = 30.0) -> None:
        self._sync = LocalControlIPCTransport(endpoint, timeout=timeout)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        resp = await asyncio.to_thread(self._sync.handle_request, request)
        if isinstance(resp.stream, _LocalIPCByteStream):
            return httpx.Response(
                status_code=resp.status_code,
                headers=resp.headers,
                stream=_AsyncLocalIPCByteStream(resp.stream),
                request=request,
            )
        return resp

    async def aclose(self) -> None:
        self._sync.close()
