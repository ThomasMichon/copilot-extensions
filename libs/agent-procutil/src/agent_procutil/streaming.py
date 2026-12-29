"""Incremental capture for processes whose lifecycle remains caller-owned."""

from __future__ import annotations

import io
import math
import logging
import os
import queue
import selectors
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from typing import Any, IO, TYPE_CHECKING, cast

if TYPE_CHECKING:
    import asyncio


def _windows_pipe_probe(binary: IO[Any]) -> Callable[[], int | None]:
    import ctypes
    import msvcrt
    from ctypes import wintypes

    native: Any = ctypes
    kernel = native.WinDLL("kernel32", use_last_error=True)
    kernel.PeekNamedPipe.argtypes = [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel.PeekNamedPipe.restype = wintypes.BOOL
    get_osfhandle: Callable[[int], int] = getattr(msvcrt, "get_osfhandle")
    handle = get_osfhandle(binary.fileno())

    def available() -> int | None:
        count = wintypes.DWORD()
        if kernel.PeekNamedPipe(handle, None, 0, None, ctypes.byref(count), None):
            return count.value
        error = native.get_last_error()
        if error == 109:  # ERROR_BROKEN_PIPE is EOF, not an idle live writer.
            return None
        raise native.WinError(error)

    return available


class WindowsOutputActivity:
    """A coalescing, non-blocking signal for an owned child's captured output."""

    def __init__(self, handle: int | None = None) -> None:
        import ctypes
        from ctypes import wintypes

        self._native: Any = ctypes
        kernel = self._kernel = self._native.WinDLL("kernel32", use_last_error=True)
        kernel.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
        kernel.CreateEventW.restype = wintypes.HANDLE
        kernel.SetEvent.argtypes = [wintypes.HANDLE]
        kernel.SetEvent.restype = wintypes.BOOL
        kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        self.handle = handle if handle is not None else int(kernel.CreateEventW(None, False, False, None) or 0)
        if not self.handle:
            raise self._native.WinError(self._native.get_last_error())

    def notify(self) -> None:
        if not self._kernel.SetEvent(self.handle):
            raise self._native.WinError(self._native.get_last_error())

    def observe(self) -> bool:
        result = self._kernel.WaitForSingleObject(self.handle, 0)
        if result == 0:
            return True
        if result == 258:  # WAIT_TIMEOUT
            return False
        raise self._native.WinError(self._native.get_last_error())

    def close(self) -> None:
        self._kernel.CloseHandle(self.handle)


def bounded_stderr_notice(message: str) -> None:
    sink = sys.stderr
    if isinstance(sink, io.StringIO) or (
        isinstance(sink, io.TextIOWrapper) and isinstance(sink.buffer, io.BytesIO)
    ):
        try:
            sink.write(message)
        except (OSError, ValueError):
            pass
        return

    def notify() -> None:
        descriptor = None
        try:
            descriptor = os.dup(sink.fileno())
            os.write(descriptor, message.encode("ascii"))
        except (OSError, ValueError, AttributeError):
            pass
        finally:
            if descriptor is not None:
                os.close(descriptor)

    try:
        thread = threading.Thread(target=notify, name="installer-guardian-notice", daemon=True)
        thread.start()
        thread.join(.05)
    except RuntimeError:
        pass


class SyncProcessOutput:
    """Drain captured pipes without line buffering or taking process custody.

    Native ``output_fds`` remain live through finite, cancellable byte relays.
    Legacy callbacks run only through ``deliver`` after ``finish``; their
    bytes share the ordinary captured-output storage. After timeout or output
    failure, retire the owned producer before ``finish``. No other reader may
    consume these pipes.

    Optional ``archive_fds`` are borrowed regular files, written before queueing
    each chunk. Archive failures set ``archive_failed`` without changing capture
    or process results; pipes and other potentially blocking sinks are refused.
    Archival or explicit ``presentation_best_effort`` mode never holds capture
    behind presentation; incomplete delivery sets ``presentation_incomplete``.
    ``diagnostic_prefix`` retains the first 4096 bytes per channel and the
    last 4096 bytes of stderr before forwarding, even when presentation fails.
    The caller owns redaction.
    """

    def __init__(
        self, process: subprocess.Popen[Any], *,
        on_output: Callable[[str, bytes], None] | None = None,
        output_fds: Mapping[str, int] | None = None, capture: bool = True,
        input_bytes: bytes | None = None,
        cleanup_deadline: float | None = None,
        archive_fds: Mapping[str, int] | None = None,
        presentation_best_effort: bool = False,
        diagnostic_prefix: bool = False,
    ) -> None:
        from . import SyncProcessLaunchError
        from ._output_relay import ByteRelay, _OutputRelayStartupError

        if input_bytes is not None and (
            type(input_bytes) is not bytes or len(input_bytes) > 12 * 1024 * 1024
            or process.stdin is None
        ):
            raise ValueError("captured input requires a bounded byte packet and a stdin pipe")
        self.process = process
        self._input_writer = None
        self._input_errors: list[BaseException] = []
        self.on_output = on_output
        self._notified = False
        self._finished = False
        self.archive_failed = False
        self.presentation_incomplete = False
        self._best_effort = bool(archive_fds) or presentation_best_effort
        self._archive_fds: dict[str, int] = {}
        for name, descriptor in (archive_fds or {}).items():
            try:
                if name not in ("stdout", "stderr") or not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise ValueError("output archives require regular stdout/stderr files")
            except (OSError, ValueError, TypeError):
                self.archive_failed = True
            else:
                self._archive_fds[name] = descriptor
        self._relays = {}
        self._relay_failed = False
        try:
            for name, descriptor in (output_fds or {}).items():
                if name not in ("stdout", "stderr"):
                    raise ValueError("output relay requires stdout or stderr")
                self._relays[name] = ByteRelay(
                    descriptor, **({"deadline": cleanup_deadline} if cleanup_deadline is not None else {}),
                )
        except (SyncProcessLaunchError, _OutputRelayStartupError) as error:
            self._abort_relays(**(
                {"deadline": cleanup_deadline} if cleanup_deadline is not None else {}
            ))
            if not self._best_effort:
                if isinstance(error, _OutputRelayStartupError):
                    raise error.primary from error
                raise
            self._stop_presentation()
        except BaseException:
            self._abort_relays(**(
                {"deadline": cleanup_deadline} if cleanup_deadline is not None else {}
            ))
            raise
        self._capture = capture
        self._pending: tuple[str, bytes | BaseException | None] | None = None
        self._events: queue.Queue[tuple[str, bytes | BaseException | None]] = queue.Queue(maxsize=64)
        self._output = {"stdout": bytearray(), "stderr": bytearray()}
        self._diagnostic_prefix = (
            {"stdout": bytearray(), "stderr": bytearray()} if diagnostic_prefix else {}
        )
        self._diagnostic_stderr_tail = bytearray()
        self._diagnostic_stderr_truncated = False
        self._last_output = time.monotonic()
        self._has_output = False
        self._lock = threading.Lock()
        self._stop_at_idle = threading.Event()
        self._readers = []
        self._startup_errors = []
        self._done = set()
        self._streams: dict[str, IO[Any]] = {}
        for name in ("stdout", "stderr"):
            stream = getattr(process, name)
            if stream is None:
                continue
            self._streams[name] = stream
            thread = threading.Thread(
                target=self._read, args=(name, stream), name=f"process-{name}", daemon=True,
            )
            try:
                thread.start()
            except BaseException as error:
                self._startup_errors.append(error)
                self._done.add(name)
            else:
                self._readers.append(thread)
        if not self._streams:
            self._abort_relays()
            raise ValueError("progress capture requires at least one captured output stream")
        if input_bytes is not None:
            writer = threading.Thread(
                target=self._write_input, args=(input_bytes,),
                name="process-input", daemon=False,
            )
            try:
                writer.start()
            except BaseException as error:
                self._startup_errors.append(error)
                cast(IO[Any], process.stdin).close()
            else:
                self._input_writer = writer

    def _write_input(self, content: bytes) -> None:
        stream = cast(IO[Any], self.process.stdin)
        try:
            binary = getattr(stream, "buffer", stream)
            remaining = memoryview(content)
            while remaining:
                count = binary.write(remaining[:4096])
                if count is None or count <= 0:
                    raise OSError("captured input made no progress")
                remaining = remaining[count:]
            binary.flush()
        except BaseException as error:
            self._input_errors.append(error)
        finally:
            try:
                stream.close()
            except BaseException as error:
                self._input_errors.append(error)

    def _read(self, name: str, stream: IO[Any]) -> None:
        try:
            binary = getattr(stream, "buffer", stream)
            read = getattr(binary, "read1", binary.read)
            available = _windows_pipe_probe(binary) if os.name == "nt" else None
            with (
                selectors.DefaultSelector() if os.name != "nt" else nullcontext()
            ) as poller:
                if poller is not None:
                    poller.register(binary, selectors.EVENT_READ)
                while True:
                    size = 4096
                    if available is not None:
                        retiring = self._stop_at_idle.is_set()
                        count = available()
                        if count is None:
                            return
                        if not count:
                            if retiring:
                                return
                            self._stop_at_idle.wait(.01)
                            continue
                        size = min(size, count)
                    if poller is not None and not poller.select(
                        0 if self._stop_at_idle.is_set() else .1,
                    ):
                        if self._stop_at_idle.is_set():
                            return
                        continue
                    chunk = read(size)
                    if not chunk:
                        return
                    self._archive(name, chunk)
                    with self._lock:
                        self._last_output = time.monotonic()
                        self._has_output = True
                        prefix = self._diagnostic_prefix.get(name)
                        if prefix is not None and len(prefix) < 4096:
                            prefix.extend(chunk[:4096 - len(prefix)])
                        if prefix is not None and name == "stderr":
                            tail = self._diagnostic_stderr_tail
                            overflow = len(tail) + len(chunk) - 4096
                            if overflow > 0:
                                self._diagnostic_stderr_truncated = True
                                del tail[:overflow]
                            tail.extend(chunk[-4096:])
                        if self._best_effort and (self._capture or self.on_output is not None):
                            self._output[name].extend(chunk)
                    if self._best_effort:
                        if name not in self._relays or self._relay_failed:
                            continue
                        try:
                            self._events.put_nowait((name, chunk))
                        except queue.Full:
                            self._stop_presentation()
                    else:
                        self._events.put((name, chunk))
        except BaseException as error:
            self._events.put((name, error))
        finally:
            self._events.put((name, None))

    def diagnostic_prefix(self) -> dict[str, bytes]:
        """Snapshot complete lines only; never export a sliced terminal record."""
        with self._lock:
            return {
                name: bytes(prefix[:prefix.rfind(b"\n") + 1])
                for name, prefix in self._diagnostic_prefix.items()
            }

    def diagnostic_stderr_tail(self) -> bytes:
        """Return complete trailing lines only when stderr exceeded the prefix."""
        with self._lock:
            if not self._diagnostic_stderr_truncated:
                return b""
            tail = self._diagnostic_stderr_tail
            return bytes(tail[tail.find(b"\n") + 1:tail.rfind(b"\n") + 1])

    def _archive(self, name: str, chunk: bytes) -> None:
        descriptor = self._archive_fds.get(name)
        if descriptor is None:
            return
        try:
            remaining = memoryview(chunk)
            while remaining:
                count = os.write(descriptor, remaining)
                if count <= 0:
                    raise OSError("output archive made no progress")
                remaining = remaining[count:]
        except (OSError, ValueError, TypeError):
            self.archive_failed = True
            self._archive_fds.pop(name, None)

    def _deliver(self, name: str, chunk: bytes | BaseException | None) -> bool:
        if chunk is None:
            self._done.add(name)
        elif isinstance(chunk, BaseException):
            raise chunk
        else:
            relay = self._relays.get(name)
            if not self._relay_failed and relay is not None:
                try:
                    accepted = relay.offer(chunk)
                except Exception:
                    if not self._best_effort:
                        self._pending = (name, chunk)
                        raise
                    accepted = False
                except BaseException:
                    self._pending = (name, chunk)
                    raise
                if not accepted:
                    if not self._best_effort:
                        return False
                    self._stop_presentation()
            if not self._best_effort and (self._capture or self.on_output is not None):
                self._output[name].extend(chunk)
        return True

    def _stop_presentation(self) -> None:
        self.presentation_incomplete = True
        self._relay_failed = True

    def with_presentation_notice(self, stderr: str, notice: str) -> str:
        if not self.presentation_incomplete or notice in stderr:
            return stderr
        separator = "\n" if stderr and not stderr.endswith("\n") else ""
        return stderr + separator + notice

    def raw_output_progress(self) -> float:
        with self._lock:
            return self._last_output if self._has_output else 0.0

    def _finish_presentation(self, deadline: float) -> None:
        from ._output_relay import OutputRelayCleanupError

        end = min(deadline, time.monotonic() + .05)
        while not self._relay_failed:
            try:
                ended = [relay.end() for relay in self._relays.values()]
            except Exception:
                self._stop_presentation()
                break
            if all(ended):
                try:
                    for relay in self._relays.values():
                        relay.close()
                except OutputRelayCleanupError:
                    raise
                except Exception:
                    self._stop_presentation()
                    break
                return
            remaining = end - time.monotonic()
            if remaining <= 0:
                self._stop_presentation()
                break
            time.sleep(min(.005, remaining))
        self._abort_relays(deadline=deadline)

    def _abort_relays(self, *, deadline: float | None = None) -> None:
        failure = None
        for relay in self._relays.values():
            try:
                relay.abort(10 if deadline is None else max(0, deadline - time.monotonic()))
            except BaseException as error:
                if failure is None:
                    failure = error
                else:
                    add_note = getattr(failure, "add_note", None)
                    if callable(add_note):
                        add_note(str(error))
        if failure is not None:
            raise failure

    def wait(
        self, timeout: float | None, *, deadline: float | None = None,
        on_wait: Callable[[], None] | None = None, wait_for_eof: bool = True,
        inactivity_start: float | None = None,
        startup_timeout: float | None = None,
        exit_observer: Callable[[], bool] | None = None,
        cleanup_deadline: float | None = None,
        activity_observer: Callable[[], bool] | None = None,
        soft_timeout: float | None = None,
    ) -> None:
        """Renew from bytes or attested activity, never beyond the absolute cap.

        An optional caller-owned observer returns strictly bool: True only for
        new completed work. Its errors propagate for caller-owned retirement.
        Startup grace ends at the first byte or positive activity observation.
        A soft timeout warns once per output-idle period without terminating.
        Only new captured bytes reset it; an absolute deadline is required.
        """
        last_activity = None
        warned_output: float | None = None
        try:
            if timeout is not None and (not math.isfinite(timeout) or timeout <= 0):
                raise ValueError("process inactivity timeout must be finite and positive")
            if deadline is not None and not math.isfinite(deadline):
                raise ValueError("process absolute deadline must be finite")
            if soft_timeout is not None and (
                type(soft_timeout) not in (int, float)
                or not math.isfinite(soft_timeout) or soft_timeout <= 0 or deadline is None
            ):
                raise ValueError("process soft timeout requires a positive window and absolute deadline")
            if inactivity_start is not None and not math.isfinite(inactivity_start):
                raise ValueError("process inactivity phase start must be finite")
            if startup_timeout is not None and (
                not math.isfinite(startup_timeout) or startup_timeout <= 0
            ):
                raise ValueError("process startup timeout must be finite and positive")
            if self._startup_errors:
                raise self._startup_errors.pop(0)
            while True:
                if self._input_errors:
                    raise self._input_errors.pop(0)
                if deadline is not None and time.monotonic() >= deadline:
                    raise subprocess.TimeoutExpired(self.process.args, cast(float, timeout), *self.output())
                for _ in range(64):
                    try:
                        event = self._pending or self._events.get_nowait()
                    except queue.Empty:
                        break
                    if not self._deliver(*event):
                        self._pending = event
                        break
                    self._pending = None
                if not self._relay_failed:
                    try:
                        for relay in self._relays.values():
                            relay.check()
                    except Exception:
                        if not self._best_effort:
                            raise
                        self._stop_presentation()
                if on_wait is not None:
                    on_wait()
                if activity_observer is not None:
                    advanced = activity_observer()
                    if type(advanced) is not bool:
                        raise TypeError("process activity observer must return bool")
                    if advanced:
                        last_activity = time.monotonic()
                exited = (
                    exit_observer() if exit_observer is not None
                    else self.process.poll() is not None
                )
                if exited and (
                    not wait_for_eof or len(self._done) == len(self._streams)
                ):
                    if not wait_for_eof or self._relay_failed or self._best_effort:
                        return
                    ended = [relay.end() for relay in self._relays.values()]
                    if all(ended):
                        for relay in self._relays.values():
                            relay.close()
                        return
                with self._lock:
                    last_progress = self._last_output
                    has_output = self._has_output
                last_output = last_progress
                if inactivity_start is not None:
                    last_progress = max(last_progress, inactivity_start)
                if last_activity is not None:
                    last_progress = max(last_progress, last_activity)
                if not self._relay_failed:
                    last_progress = max(
                        last_progress,
                        *(relay.last_progress for relay in self._relays.values()),
                    ) if self._relays else last_progress
                quiet = (
                    startup_timeout
                    if not has_output and last_activity is None and startup_timeout is not None
                    else timeout
                )
                expires = None if quiet is None else last_progress + quiet
                if deadline is not None:
                    expires = deadline if expires is None else min(expires, deadline)
                remaining = None if expires is None else expires - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise subprocess.TimeoutExpired(self.process.args, cast(float, timeout), *self.output())
                if soft_timeout is not None and warned_output != last_output:
                    soft_remaining = last_output + soft_timeout - time.monotonic()
                    if soft_remaining <= 0:
                        logging.getLogger(__name__).warning(
                            "Child produced no output for %.1fs; continuing until the hard deadline",
                            soft_timeout,
                        )
                        warned_output = last_output
                    else:
                        remaining = soft_remaining if remaining is None else min(remaining, soft_remaining)
                if self._pending is not None:
                    time.sleep(.01 if remaining is None else min(.01, remaining))
                    continue
                try:
                    event = self._events.get(timeout=.1 if remaining is None else min(.1, remaining))
                except queue.Empty:
                    continue
                if not self._deliver(*event):
                    self._pending = event
        except BaseException as error:
            self._relay_failed = True
            try:
                self._abort_relays(**(
                    {"deadline": cleanup_deadline} if cleanup_deadline is not None else {}
                ))
            except BaseException as cleanup_error:
                add_note = getattr(cleanup_error, "add_note", None)
                if callable(add_note):
                    add_note(f"relay cleanup failed after {type(error).__name__}: {error}")
                raise cleanup_error from error
            raise

    def output(self) -> tuple[str | bytes | None, str | bytes | None]:
        values: list[str | bytes | None] = []
        for name in ("stdout", "stderr"):
            stream = self._streams.get(name)
            with self._lock:
                value = bytes(self._output[name]) if stream is not None else None
            if value is not None and stream is not None and getattr(self.process, "text_mode"):
                values.append(
                    value.decode(getattr(stream, "encoding"), getattr(stream, "errors"))
                    .replace("\r\n", "\n").replace("\r", "\n")
                )
            else:
                values.append(value)
        return values[0], values[1]

    def finish(
        self, timeout: float, *, stop_at_idle: bool = False, deadline: float | None = None,
    ) -> tuple[str | bytes | None, str | bytes | None]:
        if stop_at_idle:
            self._stop_at_idle.set()
        failure = None
        absolute = deadline
        deadline = min(time.monotonic() + timeout, absolute) if absolute is not None else time.monotonic() + timeout
        try:
            if timeout > 0:
                self.wait(
                    timeout, inactivity_start=time.monotonic(),
                    deadline=absolute, cleanup_deadline=absolute,
                )
                deadline = min(time.monotonic() + timeout, absolute) if absolute is not None else time.monotonic() + timeout
            else:
                self.wait(None, deadline=deadline, cleanup_deadline=absolute)
        except BaseException as error:
            failure = error
            # The caller has retired the producer. Finish its bounded reader
            # queue even when the sink failed or its delivery deadline expired.
            deadline = min(time.monotonic() + 10, absolute) if absolute is not None else time.monotonic() + 10
            self.wait(None, deadline=deadline, cleanup_deadline=absolute)
        if self._best_effort:
            self._finish_presentation(deadline)
        elif self._relay_failed:
            self._abort_relays(**({"deadline": absolute} if absolute is not None else {}))
        for reader in self._readers:
            reader.join(max(0, deadline - time.monotonic()))
            if reader.is_alive():
                raise TimeoutError("captured output reader did not settle")
        if self._input_writer is not None:
            self._input_writer.join(max(0, deadline - time.monotonic()))
            if self._input_writer.is_alive():
                raise TimeoutError("captured input writer did not settle")
        if self._input_errors:
            raise self._input_errors.pop(0)
        for stream in self._streams.values():
            stream.close()
        if absolute is not None and time.monotonic() > absolute:
            raise TimeoutError("captured output settlement exceeded its absolute deadline")
        self._finished = True
        if failure is not None:
            raise failure
        return self.output()

    def deliver(self) -> None:
        """Invoke legacy observers only after the caller has settled its producer."""
        if not self._finished:
            raise RuntimeError("legacy output delivery requires settled capture")
        if self.on_output is not None and not self._notified:
            self._notified = True
            for name, data in self._output.items():
                for offset in range(0, len(data), 4096):
                    self.on_output(name, bytes(data[offset:offset + 4096]))


async def communicate_progress(
    process: asyncio.subprocess.Process,
    *,
    input_bytes: bytes | None = None,
    on_output: Callable[[str, bytes], None],
) -> tuple[bytes, bytes]:
    import asyncio

    if process.stdout is None or process.stderr is None:
        raise ValueError("progress capture requires both captured output streams")
    if input_bytes is not None and process.stdin is None:
        raise ValueError("progress capture input requires a stdin pipe")

    async def collect(name: str, stream: asyncio.StreamReader) -> bytes:
        chunks: list[bytes] = []
        while chunk := await stream.read(4096):
            on_output(name, chunk)
            chunks.append(chunk)
        return b"".join(chunks)

    async def write_input() -> None:
        writer = process.stdin
        if writer is None:
            return
        try:
            if input_bytes:
                writer.write(input_bytes)
                await writer.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            writer.close()

    stdout_task = asyncio.create_task(collect("stdout", process.stdout))
    stderr_task = asyncio.create_task(collect("stderr", process.stderr))
    input_task = asyncio.create_task(write_input())
    tasks = (stdout_task, stderr_task, input_task)
    try:
        stdout, stderr, _ = await asyncio.gather(stdout_task, stderr_task, input_task)
        await process.wait()
        return stdout, stderr
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
