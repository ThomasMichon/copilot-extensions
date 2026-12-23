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

IS_WINDOWS = sys.platform == "win32"
log = logging.getLogger("agent-vault.winpipe")

# Win32 constants
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_WRITE_OWNER = 0x00080000
_OPEN_EXISTING = 3
_ERROR_PIPE_BUSY = 231
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_SE_KERNEL_OBJECT = 6
_LABEL_SECURITY_INFORMATION = 0x00000010
_SDDL_REVISION_1 = 1
_MEDIUM_INTEGRITY_SACL_SDDL = "S:(ML;;NW;;;ME)"
PipeError = Literal["access_denied", "timeout", "unreachable"]
_pipe_state = local()


def classify_pipe_error(code: int | None) -> PipeError:
    if code == 5:  # ERROR_ACCESS_DENIED
        return "access_denied"
    if code in (_ERROR_PIPE_BUSY, 121):  # ERROR_SEM_TIMEOUT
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
    k32.CloseHandle.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    return k32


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
) -> dict[str, Any] | None:
    """Send a newline-framed JSON request over a Windows named pipe; parse reply.

    Returns the decoded response dict, or ``None`` on any failure (unreachable
    pipe, timeout, protocol error) so callers can fall through to another
    transport. Off Windows this always returns ``None``.
    """
    _pipe_state.error = None
    if not IS_WINDOWS:
        return None
    import time

    k32 = _kernel32()
    deadline = time.monotonic() + (timeout if timeout is not None else 5.0)
    handle = None
    try:
        while True:
            handle = k32.CreateFileW(
                pipe_path, _GENERIC_READ | _GENERIC_WRITE, 0, None, _OPEN_EXISTING, 0, None
            )
            if handle and handle != _INVALID_HANDLE_VALUE:
                break
            err = k32.GetLastError()
            remaining = deadline - time.monotonic()
            if err == _ERROR_PIPE_BUSY and remaining > 0:
                if k32.WaitNamedPipeW(pipe_path, min(200, max(1, int(remaining * 1000)))):
                    continue
                err = k32.GetLastError()
                if err == 121 and time.monotonic() < deadline:
                    continue
            _pipe_state.error = classify_pipe_error(err)
            return None

        data = (json.dumps(request) + "\n").encode()
        written = ctypes.c_uint32(0)
        if not k32.WriteFile(handle, data, len(data), ctypes.byref(written), None):
            _pipe_state.error = classify_pipe_error(k32.GetLastError())
            return None

        buf = ctypes.create_string_buffer(4096)
        out = b""
        while b"\n" not in out:
            read = ctypes.c_uint32(0)
            if not k32.ReadFile(handle, buf, 4096, ctypes.byref(read), None):
                _pipe_state.error = classify_pipe_error(k32.GetLastError())
                break
            if read.value == 0:
                break
            out += buf.raw[: read.value]
        if not out:
            return None
        return cast(dict[str, Any], json.loads(out.decode().strip()))
    except Exception:
        return None
    finally:
        if handle and handle != _INVALID_HANDLE_VALUE:
            k32.CloseHandle(handle)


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
