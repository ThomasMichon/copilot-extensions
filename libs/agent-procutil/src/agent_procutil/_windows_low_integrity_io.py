"""Async pipe transport and process wrapper for Windows low-integrity children."""

from __future__ import annotations

import asyncio
import ctypes
import os
import select
import signal
import sys
import threading
import weakref
from collections import deque
from collections.abc import Callable, Iterable
from ctypes import wintypes
from functools import lru_cache
from typing import Any, cast

_CTYPES: Any = ctypes
_STILL_ACTIVE = 259
_INFINITE = 0xFFFFFFFF


@lru_cache(maxsize=1)
def _pipe_kernel32() -> Any:
    kernel = _CTYPES.WinDLL("kernel32", use_last_error=True)
    kernel.ReadFile.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    kernel.ReadFile.restype = wintypes.BOOL
    kernel.WriteFile.argtypes = [
        wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ]
    kernel.WriteFile.restype = wintypes.BOOL
    kernel.CancelIoEx.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
    kernel.CancelIoEx.restype = wintypes.BOOL
    return kernel


def _on_before_win32_read() -> None:
    """Test seam invoked after registering an active read and before ``ReadFile``."""


class _AsyncPipeTransport:
    """Minimal transport shim matching ``StreamWriter.transport`` teardown hooks."""

    def __init__(self, writer: _AsyncPipeWriter) -> None:
        self._writer = writer

    def close(self) -> None:
        self._writer.close()

    def abort(self) -> None:
        self._writer._abort()

    def is_closing(self) -> bool:
        return self._writer.is_closing()


class _AsyncPipeWriter:
    """Thread-backed async writer for a native OS pipe file descriptor."""

    def __init__(self, fd: int, loop: asyncio.AbstractEventLoop) -> None:
        self._fd: int | None = fd
        self._osfhandle: int | None = None
        if sys.platform == "win32":
            import msvcrt

            msvcrt_mod: Any = msvcrt
            self._osfhandle = int(msvcrt_mod.get_osfhandle(fd))
        self._loop = loop
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._write_exited = threading.Condition(self._lock)
        self._queue: deque[bytes | None] = deque()
        self._closing = False
        self._closed = False
        self._aborted = False
        self._in_write = False
        self._write_cancel_started = False
        self._process_exited = False
        self._error: OSError | None = None
        self._drain_waiters: list[asyncio.Future[None]] = []
        self._closed_waiters: list[asyncio.Future[None]] = []
        self.transport = _AsyncPipeTransport(self)
        self._thread = threading.Thread(
            target=self._run, name="agent-procutil-low-stdin", daemon=True,
        )
        self._thread.start()

    def _notify_waiters(
        self, waiters: list[asyncio.Future[None]], error: OSError | None,
    ) -> None:
        for future in waiters:
            def _resolve(
                fut: asyncio.Future[None] = future, err: OSError | None = error,
            ) -> None:
                if not fut.done():
                    if err is not None:
                        fut.set_exception(err)
                    else:
                        fut.set_result(None)

            try:
                self._loop.call_soon_threadsafe(_resolve)
            except RuntimeError:
                pass

    def _close_fd(self) -> None:
        with self._lock:
            fd, self._fd = self._fd, None
            self._osfhandle = None
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    def _retry_cancel_until_write_exits(self) -> None:
        kernel = _pipe_kernel32()
        while True:
            with self._lock:
                if not self._in_write or self._osfhandle is None:
                    return
                kernel.CancelIoEx(self._osfhandle, None)
                self._write_exited.wait(timeout=0.002)

    def _cancel_active_write_locked(self) -> bool:
        if sys.platform != "win32" or self._osfhandle is None:
            return False
        kernel = _pipe_kernel32()
        if self._in_write:
            kernel.CancelIoEx(self._osfhandle, None)
            if not self._write_cancel_started:
                self._write_cancel_started = True
                return True
        return False

    def _write_chunk(self, fd: int, chunk: bytes) -> None:
        if sys.platform == "win32":
            kernel = _pipe_kernel32()
            offset = 0
            total = len(chunk)
            while offset < total:
                with self._lock:
                    if self._aborted or self._osfhandle is None:
                        raise BrokenPipeError("pipe writer aborted")
                    handle = self._osfhandle
                    self._in_write = True
                try:
                    part = chunk[offset:]
                    written = wintypes.DWORD()
                    ok = kernel.WriteFile(handle, part, len(part), ctypes.byref(written), None)
                    if not ok:
                        error = _CTYPES.get_last_error()
                        raise BrokenPipeError(f"pipe write failed ({error})")
                    if written.value <= 0:
                        raise BrokenPipeError("pipe closed during write")
                    offset += int(written.value)
                finally:
                    with self._lock:
                        self._in_write = False
                        self._write_exited.notify_all()
            return
        view = memoryview(chunk)
        while view:
            written_bytes = os.write(fd, view)
            if written_bytes <= 0:
                raise BrokenPipeError("pipe closed during write")
            view = view[written_bytes:]

    def _run(self) -> None:
        try:
            while True:
                with self._condition:
                    while not self._queue and not self._aborted:
                        self._condition.wait()
                    if self._aborted:
                        break
                    chunk = self._queue.popleft()
                if chunk is None:
                    break
                fd = self._fd
                if fd is None:
                    break
                try:
                    self._write_chunk(fd, chunk)
                except OSError as exc:
                    with self._lock:
                        self._error = exc
                        self._closing = True
                        waiters = list(self._drain_waiters)
                        self._drain_waiters.clear()
                    self._notify_waiters(waiters, exc)
                    break
                with self._lock:
                    if not self._queue:
                        waiters = list(self._drain_waiters)
                        self._drain_waiters.clear()
                    else:
                        waiters = []
                if waiters:
                    self._notify_waiters(waiters, None)
        finally:
            self._close_fd()
            with self._lock:
                self._closing = True
                self._closed = True
                drain_waiters = list(self._drain_waiters)
                self._drain_waiters.clear()
                closed_waiters = list(self._closed_waiters)
                self._closed_waiters.clear()
                error = self._error
            self._notify_waiters(drain_waiters, error)
            self._notify_waiters(closed_waiters, None)

    def write(self, data: bytes | bytearray | memoryview) -> None:
        raw = bytes(data)
        if not raw:
            return
        with self._condition:
            if self._process_exited and self._error is None:
                self._error = BrokenPipeError("child process exited")
                return
            if self._closing or self._closed:
                return
            self._queue.append(raw)
            self._condition.notify()

    def writelines(self, lines: Iterable[bytes | bytearray | memoryview]) -> None:
        for line in lines:
            self.write(line)

    def can_write_eof(self) -> bool:
        return True

    def write_eof(self) -> None:
        self.close()

    def is_closing(self) -> bool:
        with self._lock:
            return self._closing or self._closed

    def close(self) -> None:
        with self._condition:
            if self._closing:
                return
            self._closing = True
            self._queue.append(None)
            self._condition.notify()

    def on_process_exit(self) -> None:
        """Stop an open stdin worker cleanly once the owning child exits."""
        start_retry = False
        with self._condition:
            self._process_exited = True
            if self._closed:
                return
            if any(item is not None for item in self._queue):
                if self._error is None:
                    self._error = BrokenPipeError("child process exited")
            self._queue.clear()
            self._closing = True
            self._aborted = True
            start_retry = self._cancel_active_write_locked()
            self._condition.notify_all()
        if start_retry:
            threading.Thread(
                target=self._retry_cancel_until_write_exits,
                name="agent-procutil-low-stdin-cancel",
                daemon=True,
            ).start()

    def _abort(self) -> None:
        start_retry = False
        with self._condition:
            self._closing = True
            self._aborted = True
            self._queue.clear()
            start_retry = self._cancel_active_write_locked()
            self._condition.notify_all()
        if start_retry:
            threading.Thread(
                target=self._retry_cancel_until_write_exits,
                name="agent-procutil-low-stdin-cancel",
                daemon=True,
            ).start()

    async def drain(self) -> None:
        with self._lock:
            if self._error is not None:
                raise self._error
            if not self._queue or self._closed:
                return
            future: asyncio.Future[None] = self._loop.create_future()
            self._drain_waiters.append(future)
        await future

    async def wait_closed(self) -> None:
        with self._lock:
            if self._closed:
                return
            future: asyncio.Future[None] = self._loop.create_future()
            self._closed_waiters.append(future)
        await future


class _PipeReaderTransport:
    """Flow-controlled read transport bound to ``asyncio.StreamReader``.

    ``StreamReader`` calls :meth:`pause_reading` when buffered unread bytes
    exceed ``2 * limit`` and :meth:`resume_reading` once reads drain below
    ``limit``. Combined with single-in-flight callback synchronization in
    :func:`_start_pipe_reader`, both queued callbacks and unread bytes stay
    bounded even when the consumer stalls. :meth:`close` interrupts any blocked
    native read immediately (``CancelIoEx`` on Windows; wakeup pipe on POSIX)
    so the worker thread and descriptor settle even if the peer stays open.
    """

    def __init__(self, cancel_io: Callable[[], None]) -> None:
        self._reading_allowed = threading.Event()
        self._reading_allowed.set()
        self._in_flight_done = threading.Event()
        self._in_flight_done.set()
        self._close_lock = threading.Lock()
        self._read_exited = threading.Condition(self._close_lock)
        self._cancel_io = cancel_io
        self._fd_closed = False
        self._in_read = False
        self._cancel_worker_started = False
        self._paused = False
        self._closed = False
        self._thread: threading.Thread | None = None

    def pause_reading(self) -> None:
        self._paused = True
        self._reading_allowed.clear()

    def resume_reading(self) -> None:
        if not self._closed:
            self._paused = False
            self._reading_allowed.set()

    def is_reading(self) -> bool:
        return not self._paused and not self._closed

    def is_closing(self) -> bool:
        return self._closed

    def _retry_cancel_until_read_exits(self) -> None:
        while True:
            with self._close_lock:
                if not self._in_read or self._fd_closed:
                    return
                self._cancel_io()
                self._read_exited.wait(timeout=0.002)

    def close(self) -> None:
        start_retry = False
        with self._close_lock:
            self._closed = True
            self._reading_allowed.set()
            self._in_flight_done.set()
            if not self._fd_closed:
                self._cancel_io()
                if self._in_read and not self._cancel_worker_started:
                    self._cancel_worker_started = True
                    start_retry = True
        if start_retry:
            threading.Thread(
                target=self._retry_cancel_until_read_exits,
                name="agent-procutil-low-pipe-cancel",
                daemon=True,
            ).start()


def _start_pipe_reader(
    fd: int, loop: asyncio.AbstractEventLoop, *, limit: int,
) -> tuple[asyncio.StreamReader, _PipeReaderTransport]:
    reader = asyncio.StreamReader(limit=limit, loop=loop)
    reader_ref = weakref.ref(reader)
    chunk_size = min(65536, max(1, limit))

    def _feed_eof() -> None:
        target = reader_ref()
        if target is not None:
            target.feed_eof()

    if sys.platform == "win32":
        import msvcrt

        msvcrt_mod: Any = msvcrt
        kernel = _pipe_kernel32()
        osfhandle = int(msvcrt_mod.get_osfhandle(fd))

        def _cancel_win32() -> None:
            kernel.CancelIoEx(osfhandle, None)

        transport = _PipeReaderTransport(_cancel_win32)

        def _read_chunk(buf: ctypes.Array[ctypes.c_char]) -> bytes:
            with transport._close_lock:
                if transport._closed:
                    return b""
                transport._in_read = True
            try:
                _on_before_win32_read()
                nread = wintypes.DWORD()
                if not kernel.ReadFile(osfhandle, buf, chunk_size, ctypes.byref(nread), None):
                    return b""
                return buf.raw[: nread.value]
            finally:
                with transport._close_lock:
                    transport._in_read = False
                    transport._read_exited.notify_all()

        def _pump() -> None:
            buf = ctypes.create_string_buffer(chunk_size)
            try:
                while True:
                    transport._reading_allowed.wait()
                    if transport._closed or reader_ref() is None:
                        break
                    chunk = _read_chunk(buf)
                    if not chunk or transport._closed or reader_ref() is None:
                        break
                    transport._in_flight_done.clear()

                    def _deliver(data: bytes = chunk) -> None:
                        try:
                            target = reader_ref()
                            if target is not None and not transport._closed:
                                target.feed_data(data)
                        finally:
                            transport._in_flight_done.set()

                    try:
                        loop.call_soon_threadsafe(_deliver)
                    except RuntimeError:
                        transport._in_flight_done.set()
                        break
                    transport._in_flight_done.wait()
                    if transport._closed:
                        break
            finally:
                with transport._close_lock:
                    transport._fd_closed = True
                    transport._read_exited.notify_all()
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                try:
                    loop.call_soon_threadsafe(_feed_eof)
                except RuntimeError:
                    pass
    else:
        wake_r, wake_w = os.pipe()

        def _cancel_posix() -> None:
            try:
                os.write(wake_w, b"x")
            except OSError:
                pass

        transport = _PipeReaderTransport(_cancel_posix)

        def _pump() -> None:
            try:
                while True:
                    transport._reading_allowed.wait()
                    if transport._closed or reader_ref() is None:
                        break
                    try:
                        readable, _, _ = select.select([fd, wake_r], [], [])
                    except OSError:
                        break
                    if transport._closed or wake_r in readable or reader_ref() is None:
                        break
                    try:
                        chunk = os.read(fd, chunk_size)
                    except OSError:
                        break
                    if not chunk or transport._closed or reader_ref() is None:
                        break
                    transport._in_flight_done.clear()

                    def _deliver(data: bytes = chunk) -> None:
                        try:
                            target = reader_ref()
                            if target is not None and not transport._closed:
                                target.feed_data(data)
                        finally:
                            transport._in_flight_done.set()

                    try:
                        loop.call_soon_threadsafe(_deliver)
                    except RuntimeError:
                        transport._in_flight_done.set()
                        break
                    transport._in_flight_done.wait()
                    if transport._closed:
                        break
            finally:
                with transport._close_lock:
                    transport._fd_closed = True
                    for close_fd in (fd, wake_r, wake_w):
                        try:
                            os.close(close_fd)
                        except OSError:
                            pass
                try:
                    loop.call_soon_threadsafe(_feed_eof)
                except RuntimeError:
                    pass

    reader.set_transport(cast(asyncio.BaseTransport, transport))
    thread = threading.Thread(target=_pump, name="agent-procutil-low-pipe", daemon=True)
    transport._thread = thread
    try:
        thread.start()
    except BaseException:
        if sys.platform != "win32":
            for wake_fd in (wake_r, wake_w):
                try:
                    os.close(wake_fd)
                except OSError:
                    pass
        raise
    weakref.finalize(reader, transport.close)
    return reader, transport


class _ProcessCloseShim:
    def __init__(self, process: AsyncLowIntegrityProcess) -> None:
        self._process = process

    def close(self) -> None:
        if self._process.stdin is not None:
            self._process.stdin._abort()
        for transport in self._process._reader_transports:
            transport.close()


class AsyncLowIntegrityProcess:
    """``asyncio.subprocess.Process``-compatible handle for a low-integrity child."""

    def __init__(
        self,
        process_handle: int,
        pid: int,
        loop: asyncio.AbstractEventLoop,
        *,
        stdin_fd: int | None,
        stdout_fd: int | None,
        stderr_fd: int | None,
        win32_provider: Callable[[], tuple[Any, Any]],
        win_error: Callable[[int | None], OSError],
        limit: int = 65536,
        rollback_threads: list[threading.Thread] | None = None,
    ) -> None:
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("limit must be a positive integer")
        self._win32 = win32_provider
        self._win_error = win_error
        self._handle_lock = threading.Lock()
        self._process_handle: int | None = process_handle
        self.pid = pid
        self.returncode: int | None = None
        self._loop = loop
        self._exit_future: asyncio.Future[int] = loop.create_future()
        self._reader_transports: list[_PipeReaderTransport] = []
        self.stdin: _AsyncPipeWriter | None = None
        self.stdout: asyncio.StreamReader | None = None
        self.stderr: asyncio.StreamReader | None = None
        unowned_fds: list[int] = [
            fd for fd in (stdin_fd, stdout_fd, stderr_fd) if fd is not None
        ]
        try:
            if stdin_fd is not None:
                self.stdin = _AsyncPipeWriter(stdin_fd, loop)
                unowned_fds.remove(stdin_fd)
            if stdout_fd is not None:
                self.stdout, out_transport = _start_pipe_reader(stdout_fd, loop, limit=limit)
                self._reader_transports.append(out_transport)
                unowned_fds.remove(stdout_fd)
            if stderr_fd is not None:
                self.stderr, err_transport = _start_pipe_reader(stderr_fd, loop, limit=limit)
                self._reader_transports.append(err_transport)
                unowned_fds.remove(stderr_fd)
            self._transport = _ProcessCloseShim(self)
            threading.Thread(
                target=self._wait_native, name="agent-procutil-low-wait", daemon=True,
            ).start()
        except BaseException:
            if self.stdin is not None:
                self.stdin._abort()
                if rollback_threads is not None:
                    rollback_threads.append(self.stdin._thread)
            for transport in self._reader_transports:
                transport.close()
                if rollback_threads is not None and transport._thread is not None:
                    rollback_threads.append(transport._thread)
            for fd in unowned_fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            raise

    def _wait_native(self) -> None:
        kernel, _ = self._win32()
        handle = self._process_handle
        code = wintypes.DWORD(1)
        try:
            if handle:
                kernel.WaitForSingleObject(handle, _INFINITE)
                kernel.GetExitCodeProcess(handle, ctypes.byref(code))
        finally:
            with self._handle_lock:
                closing, self._process_handle = self._process_handle, None
                self.returncode = int(code.value)
            if closing:
                kernel.CloseHandle(closing)
            if self.stdin is not None:
                self.stdin.on_process_exit()

            def _complete(exit_code: int = int(code.value)) -> None:
                if not self._exit_future.done():
                    self._exit_future.set_result(exit_code)

            try:
                self._loop.call_soon_threadsafe(_complete)
            except RuntimeError:
                pass

    async def wait(self) -> int:
        if self.returncode is not None:
            return self.returncode
        return await asyncio.shield(self._exit_future)

    def _terminate_native(self) -> None:
        kernel, _ = self._win32()
        with self._handle_lock:
            if self.returncode is not None or self._process_handle is None:
                raise ProcessLookupError("process has already exited")
            if kernel.TerminateProcess(self._process_handle, 1):
                return
            error = _CTYPES.get_last_error()
            code = wintypes.DWORD()
            if (
                kernel.GetExitCodeProcess(self._process_handle, ctypes.byref(code))
                and code.value != _STILL_ACTIVE
            ):
                raise ProcessLookupError("process has already exited")
            raise self._win_error(error)

    def terminate(self) -> None:
        self._terminate_native()

    def kill(self) -> None:
        self._terminate_native()

    def send_signal(self, sig: int) -> None:
        if sig == signal.SIGTERM:
            self.terminate()
            return
        raise ValueError(f"unsupported signal on Windows low-integrity process: {sig}")

    async def communicate(
        self, input: bytes | bytearray | memoryview | None = None,  # noqa: A002
    ) -> tuple[bytes, bytes]:
        async def _feed_stdin() -> None:
            if self.stdin is None:
                return
            cancelled = False
            try:
                if input is not None:
                    self.stdin.write(input)
                    await self.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            except asyncio.CancelledError:
                cancelled = True
                self.stdin._abort()
                raise
            finally:
                if not cancelled:
                    self.stdin.close()
                    await self.stdin.wait_closed()

        async def _read(stream: asyncio.StreamReader | None) -> bytes | None:
            if stream is None:
                return None
            return await stream.read()

        _, out, err, _ = await asyncio.gather(
            _feed_stdin(), _read(self.stdout), _read(self.stderr), self.wait(),
        )
        return cast(tuple[bytes, bytes], (out, err))
