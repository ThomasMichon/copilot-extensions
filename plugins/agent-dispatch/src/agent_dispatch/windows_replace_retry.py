"""Retry transient Windows file-lock errors around ``os.replace``.

A managed-runtime cell rename or status-file publication (``os.replace``) can
race **Windows Defender** or a concurrent status reader briefly holding a
handle open on the destination -- surfacing as ``WinError 5`` (access denied)
or a sharing/lock violation (``32``/``33``), not a real, permanent failure.
"""

from __future__ import annotations

import errno
import os
import sys
import time
from pathlib import Path

_RETRY_ATTEMPTS = 4
_RETRY_BACKOFF_SECONDS = 0.5  # grows linearly per attempt
_TRANSIENT_WINERRORS = frozenset({5, 32, 33})
_UNSUPPORTED_POSIX_RENAME_WINERRORS = frozenset({1, 50, 87})  # INVALID_FUNCTION, NOT_SUPPORTED, INVALID_PARAMETER
_OS_REPLACE = os.replace


def _windows_posix_replace(src: Path, dst: Path) -> None:
    """Replace ``dst`` with regular file ``src`` using NTFS POSIX rename semantics.

    Unlike ``MoveFileExW``/``os.replace``, ``FileRenameInfoEx`` with
    ``FILE_RENAME_FLAG_REPLACE_IF_EXISTS | FILE_RENAME_FLAG_POSIX_SEMANTICS``
    succeeds atomically even while concurrent readers hold ``dst`` open with
    ``FILE_SHARE_DELETE``.
    """
    if sys.platform != "win32":
        os.replace(src, dst)
        return
    import ctypes
    from ctypes import wintypes

    encoded = str(dst.absolute()).encode("utf-16-le", errors="surrogatepass")

    class _RenameInfo(ctypes.Structure):
        _fields_ = [
            ("flags", wintypes.DWORD),
            ("root", wintypes.HANDLE),
            ("length", wintypes.DWORD),
            ("name", wintypes.WCHAR * (len(encoded) // 2 + 1)),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel.SetFileInformationByHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL

    # DELETE (0x10000), share READ|WRITE|DELETE (0x7), OPEN_EXISTING (3), OPEN_REPARSE_POINT (0x00200000) | NORMAL (0x80)
    handle = kernel.CreateFileW(str(src), 0x10000, 0x7, None, 3, 0x00200080, None)
    invalid = ctypes.c_void_p(-1).value
    if handle is None or handle == invalid:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        info = _RenameInfo()
        info.flags = 0x1 | 0x2  # REPLACE_IF_EXISTS | POSIX_SEMANTICS
        info.length = len(encoded)
        ctypes.memmove(ctypes.addressof(info) + _RenameInfo.name.offset, encoded, len(encoded))
        if not kernel.SetFileInformationByHandle(handle, 22, ctypes.byref(info), ctypes.sizeof(info)):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)


def _replace_once(src: Path, dst: Path) -> None:
    if sys.platform == "win32" and os.replace is _OS_REPLACE and not src.is_dir():
        try:
            _windows_posix_replace(src, dst)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in _UNSUPPORTED_POSIX_RENAME_WINERRORS:
                raise
    os.replace(src, dst)


def is_transient_windows_lock(exc: OSError) -> bool:
    """True when ``exc`` looks like a *transient* Windows file lock worth retrying,
    rather than a real, permanent failure (see module docstring)."""
    if getattr(exc, "winerror", None) in _TRANSIENT_WINERRORS:
        return True
    if os.name != "nt":
        return False
    return isinstance(exc, PermissionError) or getattr(exc, "errno", None) == errno.EACCES


def replace_with_retry(
    src: Path,
    dst: Path,
    *,
    attempts: int = _RETRY_ATTEMPTS,
    backoff_seconds: float = _RETRY_BACKOFF_SECONDS,
) -> None:
    """``os.replace(src, dst)`` with NTFS POSIX-rename and transient Windows file-lock retries.

    On Windows regular files, attempts ``FileRenameInfoEx`` with POSIX rename
    semantics (falling back to ``os.replace`` if unsupported by the volume),
    and retries a bounded number of times with a short linear backoff when the
    failure looks transient (see :func:`is_transient_windows_lock`); any
    other -- or still-unresolved after retries -- ``OSError`` propagates to
    the caller unchanged, so existing fail-closed handling at each call site
    is preserved.
    """
    max_attempts = max(1, attempts)
    base_delay = max(0.0, backoff_seconds)
    for attempt in range(max_attempts):
        try:
            _replace_once(src, dst)
            return
        except OSError as exc:
            if not is_transient_windows_lock(exc) or attempt == max_attempts - 1:
                raise
            if base_delay > 0:
                time.sleep(base_delay * (attempt + 1))
