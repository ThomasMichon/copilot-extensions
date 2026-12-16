"""Continuous interactive-session admission gates for native SSH receivers.

Provides a bounded, fail-closed admission protocol so ``NativeReceiver`` can
restrict inbound SSH on roaming or user-interactive workstations to periods
when the enrolled human holds a qualifying active (including locked) desktop
session, revoking access immediately on disconnect, logoff, or uncertainty.

On Windows, native token and WTS queries use ``ctypes`` directly against
``advapi32``, ``secur32``, ``wtsapi32``, and ``kernel32`` with no third-party
dependencies.
"""

from __future__ import annotations

import ctypes
import math
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

_LOCAL_SYSTEM_SID = "S-1-5-18"
_INTERACTIVE_LOGON_TYPES = frozenset({2, 10, 11, 12})
_WTS_ACTIVE = 0
_WTS_VALID_STATES = range(10)
_WTS_USER_NAME = 5
_WTS_DOMAIN_NAME = 7
_WTS_INFO = 24
_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_TOKEN_STATISTICS = 10
_TOKEN_SESSION_ID = 12
_TOKEN_ELEVATION = 20
_ERROR_INSUFFICIENT_BUFFER = 122


class AdmissionDenied(PermissionError):
    """Transient admission refusal; transport must close and wait for re-admission."""


class AdmissionStalled(RuntimeError):
    """A single unresolved native admission query exceeded its stall deadline."""


@runtime_checkable
class AdmissionGate(Protocol):
    """Synchronous gate evaluated off the asyncio event loop before and during serving."""

    def check(self) -> None:
        """Return ``None`` when admitted; raise ``AdmissionDenied`` or ``AdmissionStalled``."""


@dataclass(frozen=True)
class SessionIdentity:
    """Observed primary-token identity and logon metadata for an interactive user."""

    user: str
    sid: str
    session: int
    authentication_id: str
    elevated: bool
    interactive: bool
    logon_time: int | None = None


@dataclass(frozen=True)
class InteractiveSession:
    """One observed OS desktop session entry."""

    session: int
    sid: str
    state: str
    logon_time: int | None = None


def qualifies(
    enrolled: SessionIdentity,
    current: SessionIdentity,
    sessions: Sequence[InteractiveSession],
) -> bool:
    """Require exactly one active interactive session matching the enrolled logon.

    A locked Windows desktop retains ``WTSActive`` (``state == "active"``) and
    the same desktop logon instance and therefore qualifies; disconnected,
    logged-out, replacement-logon (reused session ID with a different
    ``logon_time``), multi-user, elevated, SYSTEM, or remote-SSH-only sessions
    are refused.
    """
    if (
        (
            enrolled.user, enrolled.sid, enrolled.session,
            enrolled.authentication_id, enrolled.elevated, enrolled.interactive,
        ) != (
            current.user, current.sid, current.session,
            current.authentication_id, current.elevated, current.interactive,
        )
        or (
            enrolled.logon_time is not None
            and current.logon_time is not None
            and enrolled.logon_time != current.logon_time
        )
        or current.elevated
        or not current.interactive
        or current.session <= 0
        or not current.sid
        or current.sid == _LOCAL_SYSTEM_SID
    ):
        return False
    active = [item for item in sessions if item.state == "active"]
    if len(active) != 1:
        return False
    matched = active[0]
    if matched.session != current.session or matched.sid != current.sid:
        return False
    if enrolled.logon_time is not None and matched.logon_time != enrolled.logon_time:
        return False
    return True


@dataclass
class _Answer:
    started: float = field(default_factory=time.monotonic)
    done: threading.Event = field(default_factory=threading.Event)
    value: tuple[SessionIdentity, list[InteractiveSession]] | None = None
    error: Exception | None = None


class BoundedAdmissionReader:
    """Fresh bounded native queries with single-inflight protection and no thread growth."""

    def __init__(
        self,
        query: Callable[[], tuple[SessionIdentity, list[InteractiveSession]]],
        *,
        query_timeout: float = 0.75,
        stall_timeout: float = 30.0,
    ) -> None:
        for value in (query_timeout, stall_timeout):
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError("Admission reader requires finite positive deadlines")
        self._query = query
        self._query_timeout = float(query_timeout)
        self._stall_timeout = float(stall_timeout)
        self._lock = threading.Lock()
        self._pending: _Answer | None = None

    def pending_age(self) -> float:
        with self._lock:
            pending = self._pending
        if pending is None or pending.done.is_set():
            return 0.0
        return max(0.0, time.monotonic() - pending.started)

    def read(self) -> tuple[SessionIdentity, list[InteractiveSession]]:
        with self._lock:
            pending = self._pending
            if pending is not None and not pending.done.is_set():
                age = max(0.0, time.monotonic() - pending.started)
                if age >= self._stall_timeout:
                    raise AdmissionStalled(
                        "Native session admission stalled; owner restart required"
                    )
                raise AdmissionDenied("Previous native session admission query remains unresolved")
            answer = _Answer()
            self._pending = answer

        def _worker() -> None:
            try:
                answer.value = self._query()
            except Exception as error:
                answer.error = error
            finally:
                answer.done.set()

        threading.Thread(target=_worker, name="agent-ssh-admission", daemon=True).start()
        if not answer.done.wait(self._query_timeout):
            raise AdmissionDenied("Native session admission query deadline expired")
        if answer.error is not None:
            raise AdmissionDenied(f"Native session admission query failed: {answer.error}")
        if answer.value is None:
            raise AdmissionDenied("Native session admission returned no result")
        return answer.value


def windows_identity() -> SessionIdentity:
    """Query the current process primary token and LSA logon type via Win32 ctypes."""
    if sys.platform != "win32":
        raise OSError("Windows WTS interactive session admission requires Windows")
    from ctypes import wintypes

    class _LUID(ctypes.Structure):
        _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]

    class _SID_AND_ATTRIBUTES(ctypes.Structure):
        _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

    class _TokenUserStruct(ctypes.Structure):
        _fields_ = [("User", _SID_AND_ATTRIBUTES)]

    class _TokenStatisticsStruct(ctypes.Structure):
        _fields_ = [
            ("TokenId", _LUID),
            ("AuthenticationId", _LUID),
            ("ExpirationTime", ctypes.c_int64),
            ("TokenType", wintypes.DWORD),
            ("ImpersonationLevel", wintypes.DWORD),
            ("DynamicCharged", wintypes.DWORD),
            ("DynamicAvailable", wintypes.DWORD),
            ("GroupCount", wintypes.DWORD),
            ("PrivilegeCount", wintypes.DWORD),
            ("ModifiedId", _LUID),
        ]

    class _TokenElevationStruct(ctypes.Structure):
        _fields_ = [("TokenIsElevated", wintypes.DWORD)]

    class _LSA_UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", wintypes.LPWSTR),
        ]

    class _SECURITY_LOGON_SESSION_DATA(ctypes.Structure):
        _fields_ = [
            ("Size", wintypes.ULONG),
            ("LogonId", _LUID),
            ("UserName", _LSA_UNICODE_STRING),
            ("LogonDomain", _LSA_UNICODE_STRING),
            ("AuthenticationPackage", _LSA_UNICODE_STRING),
            ("LogonType", wintypes.ULONG),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    secur32 = ctypes.WinDLL("secur32", use_last_error=True)

    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.LookupAccountSidW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_void_p, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.LookupAccountSidW.restype = wintypes.BOOL

    secur32.LsaGetLogonSessionData.argtypes = [
        ctypes.POINTER(_LUID), ctypes.POINTER(ctypes.POINTER(_SECURITY_LOGON_SESSION_DATA)),
    ]
    secur32.LsaGetLogonSessionData.restype = wintypes.LONG
    secur32.LsaFreeReturnBuffer.argtypes = [ctypes.c_void_p]
    secur32.LsaFreeReturnBuffer.restype = wintypes.LONG

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD(0)
        advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        user_buf = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            token, _TOKEN_USER, user_buf, needed.value, ctypes.byref(needed),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        sid_ptr = ctypes.cast(user_buf, ctypes.POINTER(_TokenUserStruct)).contents.User.Sid

        str_sid_ptr = ctypes.c_void_p()
        if not advapi32.ConvertSidToStringSidW(sid_ptr, ctypes.byref(str_sid_ptr)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if str_sid_ptr.value is None:
                raise OSError("ConvertSidToStringSidW returned null pointer")
            sid_text = ctypes.wstring_at(str_sid_ptr.value)
        finally:
            kernel32.LocalFree(str_sid_ptr)

        name_len, dom_len = wintypes.DWORD(256), wintypes.DWORD(256)
        sid_use = wintypes.DWORD(0)
        name_buf = ctypes.create_unicode_buffer(name_len.value)
        dom_buf = ctypes.create_unicode_buffer(dom_len.value)
        if not advapi32.LookupAccountSidW(
            None, sid_ptr, name_buf, ctypes.byref(name_len),
            dom_buf, ctypes.byref(dom_len), ctypes.byref(sid_use),
        ):
            if ctypes.get_last_error() != _ERROR_INSUFFICIENT_BUFFER:
                raise ctypes.WinError(ctypes.get_last_error())
            name_buf = ctypes.create_unicode_buffer(name_len.value)
            dom_buf = ctypes.create_unicode_buffer(dom_len.value)
            if not advapi32.LookupAccountSidW(
                None, sid_ptr, name_buf, ctypes.byref(name_len),
                dom_buf, ctypes.byref(dom_len), ctypes.byref(sid_use),
            ):
                raise ctypes.WinError(ctypes.get_last_error())

        stats = _TokenStatisticsStruct()
        stats_len = wintypes.DWORD(ctypes.sizeof(stats))
        if not advapi32.GetTokenInformation(
            token, _TOKEN_STATISTICS, ctypes.byref(stats), stats_len.value,
            ctypes.byref(stats_len),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        session_id = wintypes.DWORD(0)
        sess_len = wintypes.DWORD(ctypes.sizeof(session_id))
        if not advapi32.GetTokenInformation(
            token, _TOKEN_SESSION_ID, ctypes.byref(session_id), sess_len.value,
            ctypes.byref(sess_len),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        elevation = _TokenElevationStruct()
        elev_len = wintypes.DWORD(ctypes.sizeof(elevation))
        if not advapi32.GetTokenInformation(
            token, _TOKEN_ELEVATION, ctypes.byref(elevation), elev_len.value,
            ctypes.byref(elev_len),
        ):
            raise ctypes.WinError(ctypes.get_last_error())

        logon_ptr = ctypes.POINTER(_SECURITY_LOGON_SESSION_DATA)()
        status = secur32.LsaGetLogonSessionData(
            ctypes.byref(stats.AuthenticationId), ctypes.byref(logon_ptr),
        )
        if status != 0 or not logon_ptr:
            raise OSError(f"LsaGetLogonSessionData failed with NTSTATUS {status:#x}")
        try:
            logon_type = int(logon_ptr.contents.LogonType)
        finally:
            secur32.LsaFreeReturnBuffer(logon_ptr)

        auth_id = f"{stats.AuthenticationId.HighPart}:{stats.AuthenticationId.LowPart}"
        return SessionIdentity(
            user=f"{dom_buf.value}\\{name_buf.value}",
            sid=sid_text,
            session=int(session_id.value),
            authentication_id=auth_id,
            elevated=bool(elevation.TokenIsElevated),
            interactive=logon_type in _INTERACTIVE_LOGON_TYPES,
        )
    finally:
        kernel32.CloseHandle(token)


def windows_active_sessions() -> list[InteractiveSession]:
    """Enumerate nonzero ``WTSActive`` Windows desktop sessions via Win32 ctypes."""
    if sys.platform != "win32":
        raise OSError("Windows WTS interactive session admission requires Windows")
    from ctypes import wintypes

    class _WTS_SESSION_INFOW(ctypes.Structure):
        _fields_ = [
            ("SessionId", wintypes.DWORD),
            ("pWinStationName", wintypes.LPWSTR),
            ("State", ctypes.c_int),
        ]

    class _WTSINFOW(ctypes.Structure):
        _fields_ = [
            ("State", ctypes.c_int),
            ("SessionId", wintypes.DWORD),
            ("IncomingBytes", wintypes.DWORD),
            ("OutgoingBytes", wintypes.DWORD),
            ("IncomingFrames", wintypes.DWORD),
            ("OutgoingFrames", wintypes.DWORD),
            ("IncomingCompressedBytes", wintypes.DWORD),
            ("OutgoingCompressedBytes", wintypes.DWORD),
            ("WinStationName", wintypes.WCHAR * 32),
            ("Domain", wintypes.WCHAR * 17),
            ("UserName", wintypes.WCHAR * 21),
            ("ConnectTime", ctypes.c_int64),
            ("DisconnectTime", ctypes.c_int64),
            ("LastInputTime", ctypes.c_int64),
            ("LogonTime", ctypes.c_int64),
            ("CurrentTime", ctypes.c_int64),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    wtsapi32 = ctypes.WinDLL("wtsapi32", use_last_error=True)

    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    advapi32.LookupAccountNameW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD),
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.LookupAccountNameW.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL

    wtsapi32.WTSEnumerateSessionsW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_WTS_SESSION_INFOW)), ctypes.POINTER(wintypes.DWORD),
    ]
    wtsapi32.WTSEnumerateSessionsW.restype = wintypes.BOOL
    wtsapi32.WTSQuerySessionInformationW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_int,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD),
    ]
    wtsapi32.WTSQuerySessionInformationW.restype = wintypes.BOOL
    wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
    wtsapi32.WTSFreeMemory.restype = None

    def _query_str(session_id: int, info_class: int) -> str:
        buf = ctypes.c_void_p()
        size = wintypes.DWORD(0)
        if not wtsapi32.WTSQuerySessionInformationW(
            None, session_id, info_class, ctypes.byref(buf), ctypes.byref(size),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return ctypes.wstring_at(buf.value) if buf.value else ""
        finally:
            if buf.value:
                wtsapi32.WTSFreeMemory(buf)

    def _query_logon_time(session_id: int) -> int:
        buf = ctypes.c_void_p()
        size = wintypes.DWORD(0)
        if not wtsapi32.WTSQuerySessionInformationW(
            None, session_id, _WTS_INFO, ctypes.byref(buf), ctypes.byref(size),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not buf.value or size.value < ctypes.sizeof(_WTSINFOW):
                raise AdmissionDenied("Active session logon instance metadata is unavailable")
            info = ctypes.cast(buf, ctypes.POINTER(_WTSINFOW)).contents
            if int(info.SessionId) != session_id or info.State != _WTS_ACTIVE:
                raise AdmissionDenied("Desktop session is no longer WTSActive")
            logon_time = int(info.LogonTime)
            if logon_time <= 0:
                raise AdmissionDenied("Active session logon instance time is unavailable")
            return logon_time
        finally:
            if buf.value:
                wtsapi32.WTSFreeMemory(buf)

    def _lookup_sid(account: str) -> str:
        sid_len, dom_len = wintypes.DWORD(0), wintypes.DWORD(0)
        sid_use = wintypes.DWORD(0)
        advapi32.LookupAccountNameW(
            None, account, None, ctypes.byref(sid_len),
            None, ctypes.byref(dom_len), ctypes.byref(sid_use),
        )
        if sid_len.value == 0:
            raise ctypes.WinError(ctypes.get_last_error())
        sid_buf = ctypes.create_string_buffer(sid_len.value)
        dom_buf = ctypes.create_unicode_buffer(max(1, dom_len.value))
        if not advapi32.LookupAccountNameW(
            None, account, sid_buf, ctypes.byref(sid_len),
            dom_buf, ctypes.byref(dom_len), ctypes.byref(sid_use),
        ):
            raise ctypes.WinError(ctypes.get_last_error())
        str_ptr = ctypes.c_void_p()
        if not advapi32.ConvertSidToStringSidW(sid_buf, ctypes.byref(str_ptr)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if str_ptr.value is None:
                raise OSError("ConvertSidToStringSidW returned null pointer")
            return ctypes.wstring_at(str_ptr.value)
        finally:
            kernel32.LocalFree(str_ptr)

    sessions_ptr = ctypes.POINTER(_WTS_SESSION_INFOW)()
    count = wintypes.DWORD(0)
    if not wtsapi32.WTSEnumerateSessionsW(
        None, 0, 1, ctypes.byref(sessions_ptr), ctypes.byref(count),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    result: list[InteractiveSession] = []
    try:
        for index in range(count.value):
            entry = sessions_ptr[index]
            if entry.State not in _WTS_VALID_STATES:
                raise AdmissionDenied("Unknown native WTS connection state")
            if entry.State != _WTS_ACTIVE or entry.SessionId == 0:
                continue
            name = _query_str(int(entry.SessionId), _WTS_USER_NAME)
            if not name:
                raise AdmissionDenied("An active nonzero session has unknown user identity")
            domain = _query_str(int(entry.SessionId), _WTS_DOMAIN_NAME)
            account = f"{domain}\\{name}" if domain else name
            logon_time = _query_logon_time(int(entry.SessionId))
            result.append(
                InteractiveSession(
                    int(entry.SessionId), _lookup_sid(account), "active", logon_time=logon_time,
                ),
            )
    finally:
        wtsapi32.WTSFreeMemory(sessions_ptr)
    return result


class WTSInteractiveSessionGate:
    """Reusable interactive-session admission gate backed by ``BoundedAdmissionReader``.

    Supply ``enrolled`` explicitly to bind to a specific logon identity, or omit
    it to pin the first valid non-elevated interactive identity observed. Supply
    ``query`` in cross-platform unit tests; omitting it queries the live Windows
    token and WTS session table via Win32 ``ctypes``.
    """

    def __init__(
        self,
        enrolled: SessionIdentity | None = None,
        *,
        query: Callable[[], tuple[SessionIdentity, list[InteractiveSession]]] | None = None,
        query_timeout: float = 0.75,
        stall_timeout: float = 30.0,
    ) -> None:
        self.enrolled = enrolled
        reader_query = query if query is not None else (
            lambda: (windows_identity(), windows_active_sessions())
        )
        self._reader = BoundedAdmissionReader(
            reader_query, query_timeout=query_timeout, stall_timeout=stall_timeout,
        )

    def pending_age(self) -> float:
        return self._reader.pending_age()

    def check(self) -> None:
        current, sessions = self._reader.read()
        target = self.enrolled
        if target is None:
            if not qualifies(current, current, sessions):
                raise AdmissionDenied("Current session is not a qualifying interactive logon")
            target = current
        elif not qualifies(target, current, sessions):
            raise AdmissionDenied("Enrolled interactive session is not uniquely WTSActive")
        if self.enrolled is None or self.enrolled.logon_time is None:
            active = [item for item in sessions if item.state == "active"]
            pinned_logon = (
                target.logon_time if target.logon_time is not None else active[0].logon_time
            )
            self.enrolled = SessionIdentity(
                user=target.user,
                sid=target.sid,
                session=target.session,
                authentication_id=target.authentication_id,
                elevated=target.elevated,
                interactive=target.interactive,
                logon_time=pinned_logon,
            )
