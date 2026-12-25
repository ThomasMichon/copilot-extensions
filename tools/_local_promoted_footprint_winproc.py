"""Windows process ownership and PEB inspection helpers for local promoted footprints."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
import sys
import time

_MAX_WIN_PEB_ENV_BYTES = 256 * 1024
_MAX_WIN_PEB_STR_BYTES = 64 * 1024
_TEXT_SEGMENT_DELIMITERS = frozenset("/\\\x00:;\t\r\n \"')]},=")
_WINDOWS_OS_SHELL_EXES = frozenset({
    "applicationframehost.exe", "backgroundtaskhost.exe", "conhost.exe", "csrss.exe",
    "ctfmon.exe", "dllhost.exe", "dwm.exe", "explorer.exe", "fontdrvhost.exe",
    "msedgewebview2.exe", "runtimebroker.exe", "searchhost.exe", "searchindexer.exe",
    "securityhealthsystray.exe", "shellexperiencehost.exe", "sihost.exe", "ssh-agent.exe",
    "startmenuexperiencehost.exe", "svchost.exe", "taskhostw.exe", "textinputhost.exe",
    "widgetservice.exe", "widgets.exe", "wslhost.exe", "wslservice.exe",
})


def read_windows_start_ticks(pid: int) -> int | None:
    """Return 64-bit Windows FILETIME creation timestamp for ``pid``, or ``None`` if unavailable."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        creation = wintypes.FILETIME()
        exit_t = wintypes.FILETIME()
        kernel_t = wintypes.FILETIME()
        user_t = wintypes.FILETIME()
        if not kernel.GetProcessTimes(
            handle, ctypes.byref(creation), ctypes.byref(exit_t),
            ctypes.byref(kernel_t), ctypes.byref(user_t),
        ):
            return None
        return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
    finally:
        kernel.CloseHandle(handle)


def windows_pid_is_alive(pid: int, *, expected_ticks: int | None = None) -> bool:
    """True when Windows ``pid`` is still running and matches optional 64-bit creation FILETIME."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel.GetExitCodeProcess.restype = wintypes.BOOL
    kernel.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
        ctypes.POINTER(wintypes.FILETIME),
    ]
    kernel.GetProcessTimes.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return ctypes.get_last_error() == 5
    try:
        exit_code = wintypes.DWORD()
        if kernel.GetExitCodeProcess(handle, ctypes.byref(exit_code)) and exit_code.value != 259:
            return False
        if expected_ticks is not None:
            creation = wintypes.FILETIME()
            exit_t = wintypes.FILETIME()
            kernel_t = wintypes.FILETIME()
            user_t = wintypes.FILETIME()
            if kernel.GetProcessTimes(
                handle, ctypes.byref(creation), ctypes.byref(exit_t),
                ctypes.byref(kernel_t), ctypes.byref(user_t),
            ):
                observed = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
                if observed != expected_ticks:
                    return False
        return True
    finally:
        kernel.CloseHandle(handle)


def _generation_prefixes_text(output: Path, generations_dir: str) -> tuple[str, ...]:
    candidates: list[str] = []
    gen_dir = output / generations_dir
    for raw in (str(gen_dir), str(gen_dir.resolve())):
        trimmed = raw.rstrip("/\\")
        for variant in (trimmed.replace("\\", "/"), trimmed.replace("/", "\\")):
            for sep in ("/", "\\"):
                pref = (variant + sep).lower()
                if pref not in candidates:
                    candidates.append(pref)
    return tuple(candidates)


def _extract_referenced_generations_text(
    text: str,
    prefixes: tuple[str, ...],
    candidates_map: dict[str, str],
) -> set[str]:
    found: set[str] = set()
    if not text:
        return found
    haystack = text.lower()
    text_len = len(haystack)
    for prefix in prefixes:
        start = 0
        prefix_len = len(prefix)
        while True:
            idx = haystack.find(prefix, start)
            if idx < 0:
                break
            seg_start = idx + prefix_len
            seg_end = seg_start
            while seg_end < text_len and haystack[seg_end] not in _TEXT_SEGMENT_DELIMITERS:
                seg_end += 1
            segment = haystack[seg_start:seg_end]
            matched = candidates_map.get(segment)
            if matched is not None:
                found.add(matched)
                if len(found) == len(candidates_map):
                    return found
            start = seg_end if seg_end > seg_start else seg_start + 1
    return found


def _current_user_sid_bytes() -> bytes | None:
    """Return raw binary SID bytes for the current Windows process token, or ``None``."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)

    kernel.GetCurrentProcess.argtypes = []
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    advapi.GetLengthSid.argtypes = [ctypes.c_void_p]
    advapi.GetLengthSid.restype = wintypes.DWORD

    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        return None
    try:
        needed = wintypes.DWORD(0)
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if needed.value <= 0:
            return None
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, buf, needed.value, ctypes.byref(needed)):
            return None
        sid_ptr = ctypes.c_void_p.from_buffer(buf).value
        if not sid_ptr:
            return None
        sid_len = int(advapi.GetLengthSid(ctypes.c_void_p(sid_ptr)))
        if sid_len <= 0:
            return None
        return ctypes.string_at(sid_ptr, sid_len)
    finally:
        kernel.CloseHandle(token)


def list_windows_processes() -> list[tuple[int, str, bool | None]] | None:
    """Return ``[(pid, exe_name, is_same_user), ...]`` via WTS, or ``None`` on failure."""
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes

    my_sid = _current_user_sid_bytes()
    if my_sid is None:
        return None

    class _WTS_PROCESS_INFOW(ctypes.Structure):
        _fields_ = [
            ("SessionId", wintypes.DWORD),
            ("ProcessId", wintypes.DWORD),
            ("pProcessName", wintypes.LPWSTR),
            ("pUserSid", ctypes.c_void_p),
        ]

    wtsapi = ctypes.WinDLL("wtsapi32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)

    wtsapi.WTSEnumerateProcessesW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_WTS_PROCESS_INFOW)),
        ctypes.POINTER(wintypes.DWORD),
    ]
    wtsapi.WTSEnumerateProcessesW.restype = wintypes.BOOL
    wtsapi.WTSFreeMemory.argtypes = [ctypes.c_void_p]
    wtsapi.WTSFreeMemory.restype = None
    advapi.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi.EqualSid.restype = wintypes.BOOL

    my_sid_buf = ctypes.create_string_buffer(my_sid)
    info_ptr = ctypes.POINTER(_WTS_PROCESS_INFOW)()
    count = wintypes.DWORD(0)
    if not wtsapi.WTSEnumerateProcessesW(None, 0, 1, ctypes.byref(info_ptr), ctypes.byref(count)):
        return None
    try:
        result: list[tuple[int, str, bool | None]] = []
        for idx in range(int(count.value)):
            item = info_ptr[idx]
            pid = int(item.ProcessId)
            exe_name = str(item.pProcessName or "")
            if item.pUserSid:
                same_user: bool | None = bool(advapi.EqualSid(my_sid_buf, ctypes.c_void_p(item.pUserSid)))
            else:
                same_user = None
            result.append((pid, exe_name, same_user))
        return result
    finally:
        wtsapi.WTSFreeMemory(info_ptr)


def read_windows_peb_strings(pid: int) -> tuple[bool, str]:
    """Read CommandLine, CurrentDirectory, and Environment from a 64-bit Windows process PEB.

    Returns ``(complete, combined_text)``. Any failed, partial, or truncated read returns
    ``complete=False`` so callers retain candidates conservatively.
    """
    if sys.platform != "win32":
        return (False, "")
    import ctypes
    from ctypes import wintypes

    if ctypes.sizeof(ctypes.c_void_p) != 8:
        return (False, "")

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    ntdll = ctypes.WinDLL("ntdll", use_last_error=True)

    class _PBI(ctypes.Structure):
        _fields_ = [
            ("Reserved1", ctypes.c_void_p),
            ("PebBaseAddress", ctypes.c_void_p),
            ("Reserved2", ctypes.c_void_p * 2),
            ("UniqueProcessId", ctypes.c_size_t),
            ("Reserved3", ctypes.c_void_p),
        ]

    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.ReadProcessMemory.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel.ReadProcessMemory.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p,
        wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
    ]
    ntdll.NtQueryInformationProcess.restype = ctypes.c_long

    handle = kernel.OpenProcess(0x0410, False, pid)
    if not handle:
        # Process already exited => no longer holds references; otherwise inconclusive.
        return (ctypes.get_last_error() == 87, "")
    try:
        pbi = _PBI()
        ret_len = wintypes.ULONG(0)
        if ntdll.NtQueryInformationProcess(
            handle, 0, ctypes.byref(pbi), ctypes.sizeof(pbi), ctypes.byref(ret_len),
        ) != 0 or not pbi.PebBaseAddress:
            return (False, "")

        params_ptr = ctypes.c_uint64(0)
        read_bytes = ctypes.c_size_t(0)
        if not kernel.ReadProcessMemory(
            handle, ctypes.c_void_p(int(pbi.PebBaseAddress) + 0x20),
            ctypes.byref(params_ptr), 8, ctypes.byref(read_bytes),
        ) or not params_ptr.value:
            return (False, "")

        header_buf = ctypes.create_string_buffer(0x400)
        if not kernel.ReadProcessMemory(
            handle, ctypes.c_void_p(params_ptr.value), header_buf, 0x400, ctypes.byref(read_bytes),
        ) or read_bytes.value < 0x90:
            return (False, "")

        raw_header = header_buf.raw[:read_bytes.value]
        parts: list[str] = []
        complete = True

        def _read_utf16(
            address: int, byte_len: int, cap: int, *, require_double_nul: bool = False,
        ) -> bool:
            if address <= 0:
                return False
            if byte_len <= 0:
                return True
            truncated = byte_len > cap
            to_read = cap if truncated else byte_len
            buf = ctypes.create_string_buffer(to_read)
            got = ctypes.c_size_t(0)
            if not kernel.ReadProcessMemory(
                handle, ctypes.c_void_p(address), buf, to_read, ctypes.byref(got),
            ) or got.value < 2:
                return False
            usable = got.value - (got.value % 2)
            raw_slice = buf.raw[:usable]
            parts.append(raw_slice.decode("utf-16-le", errors="replace"))
            if truncated or (not require_double_nul and got.value < byte_len):
                return False
            if require_double_nul:
                return any(
                    raw_slice[i:i + 4] == b"\x00\x00\x00\x00"
                    for i in range(0, len(raw_slice) - 3, 2)
                )
            return True

        for offset in (0x38, 0x70):
            str_len = int.from_bytes(raw_header[offset:offset + 2], "little")
            str_ptr = int.from_bytes(raw_header[offset + 8:offset + 16], "little")
            if str_len > 0 and not _read_utf16(str_ptr, str_len, _MAX_WIN_PEB_STR_BYTES):
                complete = False

        env_ptr = int.from_bytes(raw_header[0x80:0x88], "little")
        env_size = (
            int.from_bytes(raw_header[0x3F0:0x3F8], "little")
            if len(raw_header) >= 0x3F8
            else 0
        )
        if env_ptr <= 0:
            complete = False
        elif env_size > 0:
            if not _read_utf16(env_ptr, env_size, _MAX_WIN_PEB_ENV_BYTES):
                complete = False
        else:
            if not _read_utf16(
                env_ptr, _MAX_WIN_PEB_ENV_BYTES, _MAX_WIN_PEB_ENV_BYTES, require_double_nul=True,
            ):
                complete = False

        return (complete, "\n".join(parts))
    finally:
        kernel.CloseHandle(handle)


def windows_process_generations(
    output: Path,
    candidates: frozenset[str],
    *,
    generations_dir: str = "generations",
    self_pid: int | None = None,
    deadline: float | None = None,
    list_processes: Callable[[], list[tuple[int, str, bool | None]] | None] | None = None,
    inspect_process: Callable[[int], tuple[bool, str]] | None = None,
) -> frozenset[str]:
    """Detect same-user Windows processes referencing ``candidates`` via PEB inspection.

    Other-user processes are excluded by SID ownership. Any incomplete inspection of a
    same-user (or unknown-owner) process, enumeration failure, or deadline expiry
    conservatively retains all ``candidates``.
    """
    if deadline is not None and time.monotonic() >= deadline:
        return candidates
    lister = list_windows_processes if list_processes is None else list_processes
    inspector = read_windows_peb_strings if inspect_process is None else inspect_process
    processes = lister()
    if processes is None:
        return candidates

    del self_pid  # Inspect current process too; exclude only Windows system PIDs 0 and 4.
    prefixes = _generation_prefixes_text(output, generations_dir)
    candidates_map = {name.lower(): name for name in candidates}
    found: set[str] = set()
    incomplete = False

    for entry in processes:
        if deadline is not None and time.monotonic() >= deadline:
            return candidates
        pid, exe_name, is_same_user = entry
        if pid in {0, 4}:
            continue
        if is_same_user is False:
            continue
        inspected, combined_text = inspector(pid)
        if combined_text:
            found.update(
                _extract_referenced_generations_text(combined_text, prefixes, candidates_map)
            )
            if len(found) == len(candidates):
                return frozenset(found)
        if not inspected and (
            bool(combined_text)
            or exe_name.lower() not in _WINDOWS_OS_SHELL_EXES
        ):
            incomplete = True

    if incomplete:
        return candidates
    return frozenset(found)
