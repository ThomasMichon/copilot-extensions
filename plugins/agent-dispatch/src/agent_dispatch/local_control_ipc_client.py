"""Synchronous and asynchronous ``httpx`` transports for OS-authenticated local control IPC."""

from __future__ import annotations

import asyncio
import hashlib
import os
import socket
import stat
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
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
                if isinstance(item, bytes):
                    yield item
        finally:
            await self.aclose()

    async def aclose(self) -> None:
        await asyncio.to_thread(self._inner.close)


class LocalControlIPCTransport(httpx.BaseTransport):
    """Mutually OS-authenticated ``httpx.BaseTransport`` over local UDS or Named Pipe."""

    def __init__(
        self,
        endpoint: LocalControlEndpoint,
        *,
        timeout: float = 30.0,
        run_directory: Path | None = None,
    ) -> None:
        self.endpoint = endpoint
        self._timeout = timeout
        scope_key = (
            os.path.normcase(os.path.abspath(str(run_directory)))
            if run_directory is not None
            else endpoint.endpoint
        )
        digest = hashlib.sha256(scope_key.encode("utf-8")).hexdigest()[:16]
        self.base_url = f"http://local-ipc-{digest}.localhost"
        self._remaining_deadline: Callable[[], float | None] | None = None
        self._win_api: WinPipeAPI | None = None
        if sys.platform == "win32":
            from .local_control_ipc_win import WinPipeAPI

            self._win_api = WinPipeAPI()
        self._closed = False

    def set_remaining_deadline(self, fn: Callable[[], float | None] | None) -> None:
        """Bind ``ConnectRetryClient.remaining_deadline`` so IPC I/O honors ``deadline_scope``."""
        self._remaining_deadline = fn

    def _effective_timeout(
        self,
        phase_timeout: float | None,
        *,
        hard_deadline: float | None,
        request: httpx.Request,
        exc_cls: type[httpx.TimeoutException],
    ) -> float:
        candidates: list[float] = []
        if phase_timeout is not None:
            candidates.append(float(phase_timeout))
        if hard_deadline is not None:
            candidates.append(hard_deadline - time.monotonic())
        if self._remaining_deadline is not None:
            rem = self._remaining_deadline()
            if rem is not None:
                candidates.append(float(rem))
        if not candidates:
            return self._timeout
        eff = min(candidates)
        if eff <= 0.0:
            raise exc_cls("dispatch request deadline exceeded", request=request)
        return eff

    def _open_stream(self, timeout: float) -> _ByteStream:
        from .local_control_ipc import _process_birth, _unix_peer_cred, _UnixStream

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
            raise httpx.ConnectError(
                "local control socket permissions or ownership failed verification",
            )
        if sys.platform == "win32":
            raise httpx.ConnectError("unix domain sockets are unsupported on Windows")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(max(0.05, timeout))
        try:
            try:
                sock.connect(str(sock_path))
            except TimeoutError as exc:
                raise httpx.ConnectTimeout(
                    f"local control socket connect timed out: {exc}",
                ) from exc
            except OSError as exc:
                raise httpx.ConnectError(f"cannot connect to local control socket: {exc}") from exc
            peer = _unix_peer_cred(sock)
            if peer is None or peer.pid != self.endpoint.pid:
                raise httpx.ConnectError("local control socket server OS peer verification failed")
            live_birth = _process_birth(peer.pid)
            if live_birth is None or live_birth != self.endpoint.process_start_time:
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
        hard_deadline = (
            None if read_timeout is None else time.monotonic() + read_timeout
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
        eff_connect = self._effective_timeout(
            connect_timeout,
            hard_deadline=hard_deadline,
            request=request,
            exc_cls=httpx.ConnectTimeout,
        )
        try:
            stream = self._open_stream(eff_connect)
        except httpx.ConnectTimeout as exc:
            raise httpx.ConnectTimeout(str(exc), request=request) from exc
        except httpx.ConnectError as exc:
            raise httpx.ConnectError(str(exc), request=request) from exc
        keep_open = False
        try:
            conn = h11.Connection(h11.CLIENT)
            req = h11.Request(
                method=request.method.encode("ascii"), target=target, headers=headers,
            )
            wire = (
                conn.send(req)
                + (conn.send(h11.Data(data=body)) if body else b"")
                + conn.send(h11.EndOfMessage())
            )
            eff_write = self._effective_timeout(
                write_timeout,
                hard_deadline=hard_deadline,
                request=request,
                exc_cls=httpx.WriteTimeout,
            )
            try:
                stream.write_all(wire, eff_write)
            except TimeoutError as exc:
                raise httpx.WriteTimeout(str(exc), request=request) from exc
            except OSError as exc:
                raise httpx.WriteError(
                    f"local control IPC write failed: {exc}", request=request,
                ) from exc

            # Phase 1: read response headers (clamping every read against the active deadline).
            status_code = 500
            resp_headers: list[tuple[bytes, bytes]] = []
            while True:
                try:
                    event = conn.next_event()
                except h11.ProtocolError as exc:
                    raise httpx.RemoteProtocolError(str(exc), request=request) from exc
                if event is h11.NEED_DATA:
                    eff_read = self._effective_timeout(
                        self._timeout if read_timeout is None else read_timeout,
                        hard_deadline=hard_deadline,
                        request=request,
                        exc_cls=httpx.ReadTimeout,
                    )
                    try:
                        chunk = stream.read(65536, eff_read)
                    except TimeoutError as exc:
                        raise httpx.ReadTimeout(str(exc), request=request) from exc
                    except OSError as exc:
                        raise httpx.ReadError(str(exc), request=request) from exc
                    if not chunk:
                        raise httpx.RemoteProtocolError(
                            "local control peer closed connection before response",
                            request=request,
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

            # Phase 2: ordinary response -> require complete h11.EndOfMessage within deadline.
            resp_chunks: list[bytes] = []
            saw_end = False
            while True:
                try:
                    event = conn.next_event()
                except h11.ProtocolError as exc:
                    raise httpx.RemoteProtocolError(str(exc), request=request) from exc
                if event is h11.NEED_DATA:
                    eff_read = self._effective_timeout(
                        self._timeout if read_timeout is None else read_timeout,
                        hard_deadline=hard_deadline,
                        request=request,
                        exc_cls=httpx.ReadTimeout,
                    )
                    try:
                        chunk = stream.read(65536, eff_read)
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
