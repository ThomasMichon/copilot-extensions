"""Windows named-pipe transport for agent-vault (standard library only).

The vision's transport ladder (``docs/patterns/service-transport.md``) puts a
**named pipe** at rung 2 -- the idiomatic Windows-local endpoint, immune by
construction to the loopback port lottery and the Windows/WSL shared-``127.0.0.1``
collision. This module provides both halves with no third-party dependency:

* :func:`pipe_send` -- a synchronous client dialer (``CreateFileW`` +
  ``WaitNamedPipe`` retry via ``ctypes``) that speaks the same newline-framed
  JSON as the TCP/UDS transports.
* :func:`start_pipe_server` -- an ``asyncio`` proactor-loop pipe listener that
  bridges each accepted pipe instance into the daemon's existing
  ``handle_client(reader, writer)`` coroutine.

Everything here is a no-op / unavailable off Windows (guarded on
``sys.platform``), so importing the module is always safe.
"""

from __future__ import annotations

import ctypes
import json
import logging
import sys
from collections.abc import Callable
from threading import local
from typing import TYPE_CHECKING, Any, Literal, cast

if TYPE_CHECKING:
    import asyncio
    from zdd.private_protocol import PeerIdentity

IS_WINDOWS = sys.platform == "win32"
log = logging.getLogger("agent-vault.winpipe")

# Win32 constants
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_WRITE_OWNER = 0x00080000
_OPEN_EXISTING = 3
_FILE_FLAG_OVERLAPPED = 0x40000000
_SECURITY_IDENTIFICATION_SQOS = 0x00110000
_ERROR_PIPE_BUSY = 231
_ERROR_IO_PENDING = 997
_ERROR_SEM_TIMEOUT = 121
_WAIT_OBJECT_0 = 0x00000000
_WAIT_TIMEOUT = 0x00000102
_INFINITE = 0xFFFFFFFF
_DEFAULT_CONNECT_TIMEOUT_S = 5.0
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_SE_KERNEL_OBJECT = 6
_LABEL_SECURITY_INFORMATION = 0x00000010
_SDDL_REVISION_1 = 1
_MEDIUM_INTEGRITY_SACL_SDDL = "S:(ML;;NW;;;ME)"
PipeError = Literal["access_denied", "timeout", "unreachable"]
_pipe_state = local()


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p),
        ("InternalHigh", ctypes.c_void_p),
        ("Offset", ctypes.c_uint32),
        ("OffsetHigh", ctypes.c_uint32),
        ("hEvent", ctypes.c_void_p),
    ]


def classify_pipe_error(code: int | None) -> PipeError:
    if code == 5:  # ERROR_ACCESS_DENIED
        return "access_denied"
    if code in (_ERROR_PIPE_BUSY, _ERROR_SEM_TIMEOUT):
        return "timeout"
    return "unreachable"


def last_pipe_error() -> PipeError | None:
    return getattr(_pipe_state, "error", None)


def _kernel32() -> Any:
    """Return kernel32 with the handful of signatures this module uses set.

    Setting ``restype``/``argtypes`` matters on 64-bit Windows: a HANDLE is a
    pointer, and the default ``c_int`` restype would *truncate* it and corrupt
    the comparison against ``INVALID_HANDLE_VALUE``.
    """
    k32 = cast(Any, ctypes).windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    k32.WaitNamedPipeW.restype = ctypes.c_int
    k32.WaitNamedPipeW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
    k32.WriteFile.restype = ctypes.c_int
    k32.WriteFile.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
    ]
    k32.ReadFile.restype = ctypes.c_int
    k32.ReadFile.argtypes = [
        ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
    ]
    k32.CreateEventW.restype = ctypes.c_void_p
    k32.CreateEventW.argtypes = [
        ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_wchar_p,
    ]
    k32.ResetEvent.restype = ctypes.c_int
    k32.ResetEvent.argtypes = [ctypes.c_void_p]
    k32.WaitForSingleObject.restype = ctypes.c_uint32
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.GetOverlappedResult.restype = ctypes.c_int
    k32.GetOverlappedResult.argtypes = [
        ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32), ctypes.c_int,
    ]
    k32.CancelIo.restype = ctypes.c_int
    k32.CancelIo.argtypes = [ctypes.c_void_p]
    cancel_ex = getattr(k32, "CancelIoEx", None)
    if cancel_ex is not None:
        cancel_ex.restype = ctypes.c_int
        cancel_ex.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    return k32


def _cancel_overlapped(
    k32: Any, handle: Any, overlapped: _OVERLAPPED, transferred: ctypes.c_uint32,
) -> None:
    """Cancel pending overlapped I/O and wait for kernel completion before freeing buffers."""
    cancel_ex = getattr(k32, "CancelIoEx", None)
    if cancel_ex is not None:
        cancel_ex(handle, ctypes.byref(overlapped))
    else:
        k32.CancelIo(handle)
    k32.GetOverlappedResult(handle, ctypes.byref(overlapped), ctypes.byref(transferred), 1)


def _wait_overlapped(
    k32: Any,
    handle: Any,
    event: Any,
    overlapped: _OVERLAPPED,
    transferred: ctypes.c_uint32,
    deadline: float | None,
) -> tuple[bool, int | None]:
    import time

    if deadline is None:
        wait_ms = _INFINITE
    else:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _cancel_overlapped(k32, handle, overlapped, transferred)
            return False, _ERROR_SEM_TIMEOUT
        wait_ms = max(1, int(remaining * 1000))
    rc = k32.WaitForSingleObject(event, wait_ms)
    if rc == _WAIT_OBJECT_0:
        if k32.GetOverlappedResult(handle, ctypes.byref(overlapped), ctypes.byref(transferred), 0):
            return True, None
        return False, int(k32.GetLastError())
    if rc == _WAIT_TIMEOUT:
        _cancel_overlapped(k32, handle, overlapped, transferred)
        return False, _ERROR_SEM_TIMEOUT
    err = int(k32.GetLastError())
    _cancel_overlapped(k32, handle, overlapped, transferred)
    return False, err


def pipe_absent(pipe_path: str) -> bool:
    """Only native not-found proves absence; busy and denied remain occupied."""
    if not IS_WINDOWS:
        return False
    kernel = _kernel32()
    if kernel.WaitNamedPipeW(pipe_path, 1):
        return False
    return bool(kernel.GetLastError() == 2)


def pipe_send(
    pipe_path: str, request: dict[str, Any], timeout: float | None = 5.0,
    *, expected_peer: PeerIdentity | None = None,
) -> dict[str, Any] | None:
    """Send a newline-framed JSON request over a Windows named pipe; parse reply.

    When ``timeout`` is provided, enforces it across the entire open + write +
    read exchange using overlapped I/O. When ``timeout is None``, keeps the
    default connect-open timeout while allowing unbounded response waits (e.g.
    interactive unlock prompts). Returns the decoded response dict, or ``None``
    on any failure. Off Windows this always returns ``None``.
    An expected peer pins the native server before sending and bounds the reply.
    """
    _pipe_state.error = None
    if not IS_WINDOWS:
        return None
    import time

    k32 = _kernel32()
    now = time.monotonic()
    connect_deadline = now + (timeout if timeout is not None else _DEFAULT_CONNECT_TIMEOUT_S)
    io_deadline: float | None = (now + float(timeout)) if timeout is not None else None
    handle = None
    event = None
    process = None
    try:
        if expected_peer is not None:
            from zdd.private_windows_native import native, validate_path

            validate_path(pipe_path)
        while True:
            handle = k32.CreateFileW(
                pipe_path,
                _GENERIC_READ | _GENERIC_WRITE,
                0,
                None,
                _OPEN_EXISTING,
                _FILE_FLAG_OVERLAPPED | (_SECURITY_IDENTIFICATION_SQOS if expected_peer is not None else 0),
                None,
            )
            if handle and handle != _INVALID_HANDLE_VALUE:
                break
            err = k32.GetLastError()
            remaining = connect_deadline - time.monotonic()
            if err == _ERROR_PIPE_BUSY and remaining > 0:
                if k32.WaitNamedPipeW(pipe_path, min(200, max(1, int(remaining * 1000)))):
                    continue
                err = k32.GetLastError()
                if err == _ERROR_SEM_TIMEOUT and time.monotonic() < connect_deadline:
                    continue
            _pipe_state.error = classify_pipe_error(err)
            return None

        if expected_peer is not None:
            api = native()
            _, process = api.pin_peer(handle, server=True, expected=expected_peer)
        event = k32.CreateEventW(None, 1, 0, None)
        if not event:
            _pipe_state.error = classify_pipe_error(k32.GetLastError())
            return None

        data = (json.dumps(request) + "\n").encode()
        offset = 0
        while offset < len(data):
            if io_deadline is not None and time.monotonic() >= io_deadline:
                _pipe_state.error = "timeout"
                return None
            k32.ResetEvent(event)
            ov = _OVERLAPPED()
            ov.hEvent = event
            written = ctypes.c_uint32(0)
            chunk = data[offset:]
            ok = bool(
                k32.WriteFile(handle, chunk, len(chunk), ctypes.byref(written), ctypes.byref(ov)),
            )
            if not ok:
                err = int(k32.GetLastError())
                if err == _ERROR_IO_PENDING:
                    ok, err = _wait_overlapped(k32, handle, event, ov, written, io_deadline)
                if not ok:
                    _pipe_state.error = classify_pipe_error(err)
                    return None
            if written.value == 0:
                _pipe_state.error = "unreachable"
                return None
            offset += written.value

        buf = ctypes.create_string_buffer(4096)
        out = b""
        while b"\n" not in out:
            if io_deadline is not None and time.monotonic() >= io_deadline:
                _pipe_state.error = "timeout"
                return None
            k32.ResetEvent(event)
            ov = _OVERLAPPED()
            ov.hEvent = event
            read = ctypes.c_uint32(0)
            ok = bool(k32.ReadFile(handle, buf, 4096, ctypes.byref(read), ctypes.byref(ov)))
            if not ok:
                err = int(k32.GetLastError())
                if err == _ERROR_IO_PENDING:
                    ok, err = _wait_overlapped(k32, handle, event, ov, read, io_deadline)
                if not ok:
                    _pipe_state.error = classify_pipe_error(err)
                    if _pipe_state.error == "timeout":
                        return None
                    break
            if read.value == 0:
                break
            out += buf.raw[: read.value]
            if expected_peer is not None and len(out) > 4096:
                return None
        if not out:
            return None
        if expected_peer is not None and process is not None:
            api.alive(process)
            if b"\n" not in out or api.peer_pid(handle, server=True) != expected_peer.pid:
                return None
        return cast(dict[str, Any], json.loads(out.decode().strip()))
    except Exception:
        return None
    finally:
        if handle and handle != _INVALID_HANDLE_VALUE:
            k32.CloseHandle(handle)
        if event:
            k32.CloseHandle(event)
        if process is not None:
            api.close(process)


def _apply_medium_integrity_label(pipe_path: str) -> bool:
    """Lower a Windows named pipe's Mandatory Integrity Label to Medium.

    When the daemon starts under an elevated (High-integrity) token such as an
    administrative SSH shell, Windows stamps newly created named pipes with a
    High Mandatory Integrity Label (``NO_WRITE_UP``), causing same-user
    Medium-integrity clients to fail with ``ERROR_ACCESS_DENIED`` (Error 5).
    Opens the pipe explicitly with ``WRITE_OWNER`` (required by Windows for
    ``LABEL_SECURITY_INFORMATION``) and updates only the mandatory integrity
    label, leaving the existing DACL unchanged.
    """
    if not IS_WINDOWS or not pipe_path:
        return False
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False
    k32 = _kernel32()
    advapi32: Any = windll.advapi32
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = ctypes.c_int
    advapi32.GetSecurityDescriptorSacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_int),
    ]
    advapi32.GetSecurityDescriptorSacl.restype = ctypes.c_int
    advapi32.SetSecurityInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetSecurityInfo.restype = ctypes.c_uint32
    k32.LocalFree.argtypes = [ctypes.c_void_p]
    k32.LocalFree.restype = ctypes.c_void_p

    handle = k32.CreateFileW(
        pipe_path, _WRITE_OWNER, 0, None, _OPEN_EXISTING, 0, None,
    )
    if not handle or handle == _INVALID_HANDLE_VALUE:
        return False
    sd = ctypes.c_void_p()
    try:
        if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            _MEDIUM_INTEGRITY_SACL_SDDL,
            _SDDL_REVISION_1,
            ctypes.byref(sd),
            None,
        ):
            return False
        try:
            present = ctypes.c_int(0)
            sacl = ctypes.c_void_p()
            defaulted = ctypes.c_int(0)
            if not advapi32.GetSecurityDescriptorSacl(
                sd, ctypes.byref(present), ctypes.byref(sacl), ctypes.byref(defaulted),
            ) or not present.value:
                return False
            rc = advapi32.SetSecurityInfo(
                ctypes.c_void_p(handle),
                _SE_KERNEL_OBJECT,
                _LABEL_SECURITY_INFORMATION,
                None,
                None,
                None,
                sacl,
            )
            return bool(rc == 0)
        finally:
            k32.LocalFree(sd)
    finally:
        k32.CloseHandle(handle)


async def start_pipe_server(
    pipe_path: str,
    connected_cb: Callable[[asyncio.StreamReader, asyncio.StreamWriter], object],
) -> list[Any]:
    """Start an asyncio named-pipe server, bridging each client to ``connected_cb``.

    ``connected_cb(reader, writer)`` mirrors the ``asyncio.start_server`` callback
    contract (it may return a coroutine, which is scheduled). Requires a proactor
    event loop (the Windows default). Returns the list of pipe-server objects
    (each has ``.close()``); raises off Windows or if the loop lacks pipe support.
    """
    if not IS_WINDOWS:
        raise RuntimeError("named pipes are Windows-only")
    import asyncio

    loop = asyncio.get_event_loop()
    serve = getattr(loop, "start_serving_pipe", None)
    if serve is None:
        raise RuntimeError("event loop has no named-pipe support (need a proactor loop)")

    # Retain references to in-flight handler tasks so they aren't GC'd mid-run
    # (the server closures keep this set alive for the server's lifetime).
    pending: set[asyncio.Future[Any]] = set()

    def factory() -> asyncio.Protocol:
        reader = asyncio.StreamReader()

        def _on_connect(r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
            result = connected_cb(r, w)
            if asyncio.iscoroutine(result):
                task = asyncio.ensure_future(result)
                pending.add(task)
                task.add_done_callback(pending.discard)

        return asyncio.StreamReaderProtocol(reader, _on_connect)

    servers = cast(list[Any], await serve(factory, pipe_path))
    try:
        if not _apply_medium_integrity_label(pipe_path):
            log.debug("Could not apply Medium integrity label to %s", pipe_path)
    except Exception as exc:
        log.debug("Applying Medium integrity label to %s failed: %s", pipe_path, exc)
    return servers
