"""Windows Named Pipe transport helpers for OS-authenticated local control IPC."""

from __future__ import annotations

import ctypes as c
import hashlib
import os
import secrets
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx

_WIN_PIPE_ACCESS_DUPLEX = 0x00000003
_WIN_FILE_FLAG_OVERLAPPED = 0x40000000
_WIN_FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
_WIN_PIPE_TYPE_BYTE = 0x00000000
_WIN_PIPE_READMODE_BYTE = 0x00000000
_WIN_PIPE_WAIT = 0x00000000
_WIN_PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
_WIN_GENERIC_READ = 0x80000000
_WIN_GENERIC_WRITE = 0x40000000
_WIN_OPEN_EXISTING = 3
_WIN_SECURITY_SQOS_PRESENT = 0x00100000
_WIN_SECURITY_IDENTIFICATION = 0x00010000
_WIN_ERROR_IO_PENDING = 997
_WIN_ERROR_PIPE_CONNECTED = 535
_WIN_ERROR_FILE_NOT_FOUND = 2
_WIN_ERROR_PIPE_BUSY = 231
_WIN_ERROR_BROKEN_PIPE = 109
_WIN_ERROR_NO_DATA = 232
_WIN_ERROR_PIPE_NOT_CONNECTED = 233
_WIN_PIPE_EOF_ERRORS = (_WIN_ERROR_BROKEN_PIPE, _WIN_ERROR_NO_DATA, _WIN_ERROR_PIPE_NOT_CONNECTED)
_WIN_WAIT_OBJECT_0 = 0
_WIN_INVALID_HANDLE = c.c_void_p(-1).value
# PIPE_UNLIMITED_INSTANCES (255): Python's control & stream semaphores enforce admission caps.
_MAX_PIPE_INSTANCES = 255
# SYSTEM (S-1-5-18), BUILTIN\Administrators (S-1-5-32-544), and OWNER RIGHTS (S-1-3-4,
# which applies strictly to the already-verified file owner and is emitted by Python 3.12+
# mkdir(0o700) / tempfile.mkdtemp() on Windows).
_TRUSTED_SYSTEM_SIDS = frozenset({"S-1-5-18", "S-1-5-32-544", "S-1-3-4"})


def windows_dacl_is_private(
    owner_sid: str | None,
    allowed_owners: set[str],
    aces: list[tuple[int, int, int, str]] | None,
) -> str | None:
    """Validate owner SID and restrictive DACL for a Windows credential file.

    Returns ``None`` if the owner is trusted and no untrusted principal holds an
    allow ACE (read or write); otherwise returns a human-readable rejection reason.
    """
    if not owner_sid or owner_sid not in allowed_owners:
        return "control token file is not owned by the current user"
    if aces is None:
        return "control token file must have a restrictive DACL"
    trusted = allowed_owners | _TRUSTED_SYSTEM_SIDS
    for ace_type, ace_flags, ace_mask, ace_sid in aces:
        if ace_flags & 0x08:  # INHERIT_ONLY_ACE does not apply to this object.
            continue
        if ace_type == 1:  # ACCESS_DENIED_ACE_TYPE never grants access.
            continue
        if ace_type != 0:  # Reject unknown/callback ACE types fail-closed.
            return "control token file has an unsupported Windows ACL entry"
        if ace_mask != 0 and ace_sid not in trusted:
            return "control token file permissions must restrict access to the current user"
    return None


def verify_windows_private_token_file_handle(fd: int) -> str | None:
    """Verify owner SID, non-reparse status, and restrictive DACL on an opened Windows file."""
    import sys

    if sys.platform != "win32":
        return None
    import msvcrt
    from ctypes import wintypes as w

    try:
        handle = int(msvcrt.get_osfhandle(fd))
    except OSError:
        return "cannot inspect opened control token file handle"

    kernel: Any = c.WinDLL("kernel32", use_last_error=True)
    security: Any = c.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = (w.HANDLE,)
    kernel.LocalFree.argtypes = (w.LPVOID,)
    kernel.LocalFree.restype = w.LPVOID
    kernel.GetFileInformationByHandleEx.argtypes = (
        w.HANDLE, c.c_int, w.LPVOID, w.DWORD,
    )
    kernel.GetFileInformationByHandleEx.restype = w.BOOL
    security.OpenProcessToken.argtypes = (
        w.HANDLE, w.DWORD, c.POINTER(w.HANDLE),
    )
    security.OpenProcessToken.restype = w.BOOL
    security.GetTokenInformation.argtypes = (
        w.HANDLE, c.c_int, w.LPVOID, w.DWORD, c.POINTER(w.DWORD),
    )
    security.GetTokenInformation.restype = w.BOOL
    security.GetSecurityInfo.argtypes = (
        w.HANDLE, c.c_int, w.DWORD,
        c.POINTER(w.LPVOID), w.LPVOID, c.POINTER(w.LPVOID),
        w.LPVOID, c.POINTER(w.LPVOID),
    )
    security.GetSecurityInfo.restype = w.DWORD
    security.ConvertSidToStringSidW.argtypes = (w.LPVOID, c.POINTER(w.LPWSTR))
    security.ConvertSidToStringSidW.restype = w.BOOL
    security.GetAclInformation.argtypes = (w.LPVOID, w.LPVOID, w.DWORD, c.c_int)
    security.GetAclInformation.restype = w.BOOL
    security.GetAce.argtypes = (w.LPVOID, w.DWORD, c.POINTER(w.LPVOID))
    security.GetAce.restype = w.BOOL

    class _SidAndAttrs(c.Structure):
        _fields_ = [("Sid", w.LPVOID), ("Attributes", w.DWORD)]

    class _TokenGroups(c.Structure):
        _fields_ = [("GroupCount", w.DWORD), ("Groups", _SidAndAttrs * 1)]

    class _AclSize(c.Structure):
        _fields_ = [("AceCount", w.DWORD), ("BytesInUse", w.DWORD), ("BytesFree", w.DWORD)]

    class _AceHeaderMask(c.Structure):
        _fields_ = [
            ("Type", c.c_ubyte),
            ("Flags", c.c_ubyte),
            ("Size", w.WORD),
            ("Mask", w.DWORD),
            ("SidStart", w.DWORD),
        ]

    # FileAttributeTagInfo (9): [FileAttributes, ReparseTag]
    attr_tag = (w.DWORD * 2)()
    if not kernel.GetFileInformationByHandleEx(handle, 9, attr_tag, c.sizeof(attr_tag)):
        return "cannot inspect opened control token file attributes"
    if (attr_tag[0] & 0x400) or (attr_tag[0] & 0x10):
        return "control token file must be an ordinary regular file (no symlinks)"

    def _sid_str(sid_ptr: Any) -> str:
        text = w.LPWSTR()
        if not security.ConvertSidToStringSidW(sid_ptr, c.byref(text)) or not text.value:
            raise OSError("ConvertSidToStringSidW failed")
        try:
            return str(text.value)
        finally:
            kernel.LocalFree(c.cast(text, w.LPVOID))

    def _token_buf(tok: Any, info_class: int) -> Any:
        size = w.DWORD()
        security.GetTokenInformation(tok, info_class, None, 0, c.byref(size))
        if not size.value:
            raise OSError("GetTokenInformation size lookup failed")
        buf = c.create_string_buffer(size.value)
        if not security.GetTokenInformation(tok, info_class, buf, size, c.byref(size)):
            raise OSError("GetTokenInformation failed")
        return buf

    token = w.HANDLE()
    if not security.OpenProcessToken(kernel.GetCurrentProcess(), 8, c.byref(token)):
        return "cannot inspect current Windows user token"
    descriptor = w.LPVOID()
    try:
        user_buf = _token_buf(token, 1)  # TokenUser
        user_sid = _sid_str(c.cast(user_buf, c.POINTER(_SidAndAttrs)).contents.Sid)
        allowed_owners: set[str] = {user_sid}
        groups_buf = _token_buf(token, 2)  # TokenGroups
        group_count = c.cast(groups_buf, c.POINTER(_TokenGroups)).contents.GroupCount
        entries = (_SidAndAttrs * group_count).from_buffer(groups_buf, _TokenGroups.Groups.offset)
        for entry in entries:
            if (entry.Attributes & 0xC) == 0xC and not (entry.Attributes & 0x10):
                allowed_owners.add(_sid_str(entry.Sid))

        owner_ptr = w.LPVOID()
        dacl_ptr = w.LPVOID()
        # SE_FILE_OBJECT (1), OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION (5)
        code = int(security.GetSecurityInfo(
            handle, 1, 5, c.byref(owner_ptr), None, c.byref(dacl_ptr), None, c.byref(descriptor),
        ))
        if code != 0:
            return "cannot query control token file Windows security descriptor"
        owner_sid = _sid_str(owner_ptr) if owner_ptr else None
        aces: list[tuple[int, int, int, str]] | None
        if not dacl_ptr:
            aces = None
        else:
            acl_size = _AclSize()
            if not security.GetAclInformation(dacl_ptr, c.byref(acl_size), c.sizeof(acl_size), 2):
                return "cannot inspect control token file Windows DACL"
            aces = []
            for idx in range(acl_size.AceCount):
                ace_addr = w.LPVOID()
                if not security.GetAce(dacl_ptr, idx, c.byref(ace_addr)) or not ace_addr.value:
                    return "cannot inspect control token file Windows ACE"
                ace = c.cast(ace_addr, c.POINTER(_AceHeaderMask)).contents
                ace_sid = _sid_str(int(ace_addr.value) + _AceHeaderMask.SidStart.offset)
                aces.append((int(ace.Type), int(ace.Flags), int(ace.Mask), ace_sid))
        return windows_dacl_is_private(owner_sid, allowed_owners, aces)
    except OSError:
        return "cannot verify control token file Windows security descriptor"
    finally:
        if descriptor:
            kernel.LocalFree(descriptor)
        kernel.CloseHandle(token)


def win_pipe_name(run_directory: Path) -> str:
    digest = hashlib.sha256(
        os.path.abspath(str(run_directory)).lower().encode("utf-8")
    ).hexdigest()[:12]
    return f"\\\\.\\pipe\\agent-dispatch-ctrl-{digest}-{os.getpid()}-{secrets.token_hex(4)}"


class WinPipeAPI:
    """Minimal typed Win32 named-pipe bindings with owner-only SDDL and SID verification."""

    def __init__(self) -> None:
        from zdd.private_windows_native import OVERLAPPED, SECURITY_ATTRIBUTES, Native

        self.native = Native()
        self.OVERLAPPED = OVERLAPPED
        self.SECURITY_ATTRIBUTES = SECURITY_ATTRIBUTES
        k = self.native.k
        k.DisconnectNamedPipe.argtypes = [c.c_void_p]
        k.DisconnectNamedPipe.restype = c.c_int32
        k.WaitNamedPipeW.argtypes = [c.c_wchar_p, c.c_uint32]
        k.WaitNamedPipeW.restype = c.c_int32
        k.SetEvent.argtypes = [c.c_void_p]
        k.SetEvent.restype = c.c_int32
        k.WaitForMultipleObjects.argtypes = [
            c.c_uint32, c.POINTER(c.c_void_p), c.c_int32, c.c_uint32,
        ]
        k.WaitForMultipleObjects.restype = c.c_uint32
        self.current_sid = self.native.current_sid()

    def create_event(self, *, manual_reset: bool = True) -> int:
        ev = self.native.k.CreateEventW(None, manual_reset, False, None)
        if not ev:
            raise OSError(f"CreateEventW failed ({self.native.error()})")
        return int(ev)

    def create_server_pipe(self, name: str, *, first_instance: bool) -> int:
        descriptor = c.c_void_p()
        sddl = f"O:{self.current_sid}D:P(A;;GA;;;{self.current_sid})"
        if not self.native.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, c.byref(descriptor), None,
        ):
            raise PermissionError("failed to construct owner-only pipe security descriptor")
        try:
            sa = self.SECURITY_ATTRIBUTES(c.sizeof(self.SECURITY_ATTRIBUTES), descriptor, False)
            open_mode = _WIN_PIPE_ACCESS_DUPLEX | _WIN_FILE_FLAG_OVERLAPPED
            if first_instance:
                open_mode |= _WIN_FILE_FLAG_FIRST_PIPE_INSTANCE
            pipe_mode = (
                _WIN_PIPE_TYPE_BYTE | _WIN_PIPE_READMODE_BYTE
                | _WIN_PIPE_WAIT | _WIN_PIPE_REJECT_REMOTE_CLIENTS
            )
            handle = self.native.k.CreateNamedPipeW(
                name, open_mode, pipe_mode, _MAX_PIPE_INSTANCES,
                65536, 65536, 0, c.byref(sa),
            )
            if not handle or handle == _WIN_INVALID_HANDLE:
                raise OSError(f"CreateNamedPipeW failed ({self.native.error()})")
            return int(handle)
        finally:
            self.native.free(descriptor)

    def wait_connect(self, pipe: int, stop_event: int) -> bool:
        io_event = self.create_event(manual_reset=True)
        try:
            ov = self.OVERLAPPED()
            ov.hEvent = io_event
            ok = self.native.k.ConnectNamedPipe(pipe, c.byref(ov))
            if ok:
                return True
            err = self.native.error()
            if err == _WIN_ERROR_PIPE_CONNECTED:
                return True
            if err != _WIN_ERROR_IO_PENDING:
                return False
            handles = (c.c_void_p * 2)(stop_event, io_event)
            wait = self.native.k.WaitForMultipleObjects(2, handles, False, 0xFFFFFFFF)
            if wait == _WIN_WAIT_OBJECT_0:
                self.native.k.CancelIoEx(pipe, c.byref(ov))
                transferred = c.c_uint32()
                self.native.k.GetOverlappedResult(pipe, c.byref(ov), c.byref(transferred), True)
                return False
            if wait == _WIN_WAIT_OBJECT_0 + 1:
                transferred = c.c_uint32()
                return bool(
                    self.native.k.GetOverlappedResult(
                        pipe, c.byref(ov), c.byref(transferred), False,
                    )
                )
            return False
        finally:
            self.native.k.CloseHandle(io_event)

    def verify_client_peer(self, pipe: int) -> tuple[int, str] | None:
        try:
            impersonated_sid = self.native.connected_sid(pipe)
            if impersonated_sid != self.current_sid:
                return None
            pid = self.native.peer_pid(pipe, server=False)
            proc = self.native.k.OpenProcess(0x1000, False, pid)
            if not proc:
                return None
            try:
                proc_sid = self.native.process_sid(int(proc))
            finally:
                self.native.k.CloseHandle(proc)
            if proc_sid != self.current_sid:
                return None
            return int(pid), proc_sid
        except Exception:
            return None

    def connect_client_pipe(
        self,
        *,
        pipe_name: str,
        expected_pid: int,
        expected_birth: str,
        birth_fn: Any,
        timeout: float,
    ) -> WinPipeStream:
        deadline = time.monotonic() + max(0.2, timeout)
        flags = (
            _WIN_FILE_FLAG_OVERLAPPED
            | _WIN_SECURITY_SQOS_PRESENT
            | _WIN_SECURITY_IDENTIFICATION
        )
        handle: int | None = None
        while True:
            h = self.native.k.CreateFileW(
                pipe_name,
                _WIN_GENERIC_READ | _WIN_GENERIC_WRITE,
                0,
                None,
                _WIN_OPEN_EXISTING,
                flags,
                None,
            )
            if h and h != _WIN_INVALID_HANDLE:
                handle = int(h)
                break
            err = self.native.error()
            rem = deadline - time.monotonic()
            if err == _WIN_ERROR_PIPE_BUSY and rem > 0:
                self.native.k.WaitNamedPipeW(pipe_name, max(10, min(200, int(rem * 1000))))
                continue
            if err == _WIN_ERROR_FILE_NOT_FOUND and rem > 0:
                # At saturation (e.g. max_connections=1), the last worker closing its
                # pipe instance can briefly remove the pipe name before the accept loop
                # creates the replacement instance. Retry only while the exact expected
                # server process generation is still alive.
                live_birth = birth_fn(expected_pid)
                if live_birth is not None and live_birth == expected_birth:
                    time.sleep(min(0.05, rem))
                    continue
            raise httpx.ConnectError(f"cannot connect to local control pipe (win32 error {err})")
        try:
            try:
                server_pid = self.native.peer_pid(handle, server=True)
            except Exception as exc:
                raise httpx.ConnectError(
                    f"cannot inspect local control pipe server PID ({exc})",
                ) from exc
            if server_pid != expected_pid:
                raise httpx.ConnectError("local control pipe server PID mismatch")
            proc = self.native.k.OpenProcess(0x1000, False, server_pid)
            if not proc:
                raise httpx.ConnectError("cannot inspect local control pipe server process")
            try:
                server_sid = self.native.process_sid(int(proc))
            except Exception as exc:
                raise httpx.ConnectError(
                    f"cannot inspect local control pipe server token ({exc})",
                ) from exc
            finally:
                self.native.k.CloseHandle(proc)
            if server_sid != self.current_sid:
                raise httpx.ConnectError("local control pipe server principal mismatch")
            live_birth = birth_fn(server_pid)
            if live_birth is None or live_birth != expected_birth:
                raise httpx.ConnectError("local control pipe server generation mismatch")
            return WinPipeStream(self, handle, server_side=False)
        except BaseException:
            self.native.k.CloseHandle(handle)
            raise


class WinPipeStream:
    def __init__(
        self,
        api: WinPipeAPI,
        handle: int,
        *,
        server_side: bool,
        stop_event: int | None = None,
        drain_timeout: float = 2.0,
        on_release_handle: Any = None,
    ) -> None:
        self._api = api
        self._handle: int | None = handle
        self._server_side = server_side
        self._stop_event = stop_event
        self._drain_timeout = max(0.05, drain_timeout)
        self._on_release_handle = on_release_handle
        self._wrote = False
        self._peer_eof = False

    def _wait_io(self, ov: Any, io_event: int, timeout: float) -> int:
        ms = max(1, int(timeout * 1000))
        if self._stop_event is not None:
            handles = (c.c_void_p * 2)(self._stop_event, io_event)
            wait = self._api.native.k.WaitForMultipleObjects(2, handles, False, ms)
            if wait == _WIN_WAIT_OBJECT_0 + 1:
                transferred = c.c_uint32()
                if not self._api.native.k.GetOverlappedResult(
                    self._handle, c.byref(ov), c.byref(transferred), False,
                ):
                    err = self._api.native.error()
                    if err in _WIN_PIPE_EOF_ERRORS:
                        self._peer_eof = True
                        return 0
                    raise OSError(f"pipe overlapped I/O failed ({err})")
                return int(transferred.value)
            self._api.native.k.CancelIoEx(self._handle, c.byref(ov))
            transferred = c.c_uint32()
            self._api.native.k.GetOverlappedResult(
                self._handle, c.byref(ov), c.byref(transferred), True,
            )
            if wait == _WIN_WAIT_OBJECT_0:
                return 0
            raise TimeoutError("local control pipe I/O timed out")
        wait = self._api.native.k.WaitForSingleObject(io_event, ms)
        if wait == _WIN_WAIT_OBJECT_0:
            transferred = c.c_uint32()
            if not self._api.native.k.GetOverlappedResult(
                self._handle, c.byref(ov), c.byref(transferred), False,
            ):
                err = self._api.native.error()
                if err in _WIN_PIPE_EOF_ERRORS:
                    self._peer_eof = True
                    return 0
                raise OSError(f"pipe overlapped I/O failed ({err})")
            return int(transferred.value)
        self._api.native.k.CancelIoEx(self._handle, c.byref(ov))
        transferred = c.c_uint32()
        self._api.native.k.GetOverlappedResult(
            self._handle, c.byref(ov), c.byref(transferred), True,
        )
        raise TimeoutError("local control pipe I/O timed out")

    def read(self, size: int, timeout: float) -> bytes:
        if self._handle is None:
            return b""
        buf = c.create_string_buffer(size)
        read_n = c.c_uint32()
        io_event = self._api.create_event(manual_reset=True)
        try:
            ov = self._api.OVERLAPPED()
            ov.hEvent = io_event
            ok = self._api.native.k.ReadFile(self._handle, buf, size, c.byref(read_n), c.byref(ov))
            if ok:
                if read_n.value == 0:
                    self._peer_eof = True
                return buf.raw[: read_n.value]
            err = self._api.native.error()
            if err in _WIN_PIPE_EOF_ERRORS:
                self._peer_eof = True
                return b""
            if err != _WIN_ERROR_IO_PENDING:
                raise OSError(f"ReadFile failed ({err})")
            n = self._wait_io(ov, io_event, timeout)
            return buf.raw[:n]
        finally:
            self._api.native.k.CloseHandle(io_event)

    def write_all(self, data: bytes, timeout: float) -> None:
        if self._handle is None:
            raise OSError("pipe closed")
        deadline = time.monotonic() + max(0.0, timeout)
        view = memoryview(data)
        offset = 0
        while offset < len(view):
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                raise TimeoutError("local control pipe write timed out")
            chunk = bytes(view[offset : offset + 65536])
            buf = c.create_string_buffer(chunk, len(chunk))
            written = c.c_uint32()
            io_event = self._api.create_event(manual_reset=True)
            try:
                ov = self._api.OVERLAPPED()
                ov.hEvent = io_event
                ok = self._api.native.k.WriteFile(
                    self._handle, buf, len(chunk), c.byref(written), c.byref(ov),
                )
                if ok:
                    n = int(written.value)
                else:
                    err = self._api.native.error()
                    if err != _WIN_ERROR_IO_PENDING:
                        raise OSError(f"WriteFile failed ({err})")
                    rem = deadline - time.monotonic()
                    if rem <= 0.0:
                        self._api.native.k.CancelIoEx(self._handle, c.byref(ov))
                        transferred = c.c_uint32()
                        self._api.native.k.GetOverlappedResult(
                            self._handle, c.byref(ov), c.byref(transferred), True,
                        )
                        raise TimeoutError("local control pipe write timed out")
                    n = self._wait_io(ov, io_event, rem)
                if n <= 0:
                    raise OSError("pipe closed during write")
                self._wrote = True
                offset += n
            finally:
                self._api.native.k.CloseHandle(io_event)

    def _drain_client_close(self) -> None:
        """Bound-wait for client close so DisconnectNamedPipe never drops unread responses."""
        deadline = time.monotonic() + self._drain_timeout
        while not self._peer_eof:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                break
            if not self.read(1, rem):
                break

    def shutdown(self) -> None:
        """Cancel pending I/O on this handle only (never aborting unrelated busy streams)."""
        self._peer_eof = True
        handle = self._handle
        if handle is not None:
            with suppress(Exception):
                self._api.native.k.CancelIoEx(handle, None)

    def close(self) -> None:
        handle = self._handle
        if handle is None:
            return
        if self._server_side and self._wrote and not self._peer_eof:
            with suppress(OSError, TimeoutError):
                self._drain_client_close()
        self._handle = None
        if self._server_side:
            with suppress(Exception):
                self._api.native.k.DisconnectNamedPipe(handle)
        if self._on_release_handle is not None:
            self._on_release_handle(handle)
            return
        with suppress(Exception):
            self._api.native.k.CloseHandle(handle)

    def __del__(self) -> None:
        if getattr(self, "_handle", None) is not None:
            self._peer_eof = True
            with suppress(Exception):
                self.close()
