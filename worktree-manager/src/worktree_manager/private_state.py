"""Protect local user content before reading or writing it."""

from __future__ import annotations

import os
from pathlib import Path


OWNER_SECURITY_INFORMATION = 0x00000001
DACL_SECURITY_INFORMATION = 0x00000004
PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000


def _windows_token_user_sid() -> str:
    import ctypes
    from ctypes import wintypes
    import sys

    if sys.platform != "win32":
        return ""

    class _SidAttr(ctypes.Structure):
        _fields_ = [("sid", wintypes.LPVOID), ("attributes", wintypes.DWORD)]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [wintypes.LPVOID]
    kernel.LocalFree.restype = wintypes.LPVOID
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = wintypes.BOOL

    token, text = wintypes.HANDLE(), wintypes.LPWSTR()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
        if not needed.value:
            raise ctypes.WinError(ctypes.get_last_error())
        buf = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, 1, buf, needed, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        user_ptr = ctypes.cast(buf, ctypes.POINTER(_SidAttr)).contents.sid
        if not advapi.ConvertSidToStringSidW(user_ptr, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return text.value or ""
        finally:
            kernel.LocalFree(ctypes.cast(text, wintypes.LPVOID))
    finally:
        kernel.CloseHandle(token)


def reject_links(path: Path) -> None:
    """Inspect the path and its ancestors for symlink/reparse indirection,
    including dangling links.
    """
    import stat

    for candidate in (path, *path.parents):
        try:
            metadata = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400:
            raise OSError("Private storage must not use symlinks or reparse points.")


def _private_metadata(path: Path, *, directory: bool) -> os.stat_result:
    import stat

    reject_links(path)
    metadata = path.lstat()
    if not (stat.S_ISDIR(metadata.st_mode) if directory else stat.S_ISREG(metadata.st_mode)):
        raise OSError("Private storage requires a real directory or regular file.")
    return metadata


def protect(path: Path, *, directory: bool = False) -> None:
    import sys

    _private_metadata(path, directory=directory)
    if sys.platform != "win32":
        path.chmod(0o700 if directory else 0o600)
        return
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    convert = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [wintypes.LPCWSTR, wintypes.DWORD,
                        ctypes.POINTER(wintypes.LPVOID), ctypes.POINTER(wintypes.DWORD)]
    convert.restype = wintypes.BOOL
    apply = advapi.SetFileSecurityW
    apply.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID]
    apply.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [wintypes.LPVOID]
    kernel.LocalFree.restype = wintypes.LPVOID
    descriptor = wintypes.LPVOID()
    # Pin both Owner and explicit allow ACE to TokenUser (not OW) so S4U tasks
    # whose TokenOwner defaults to BUILTIN\Administrators never lock out TokenUser.
    sid = _windows_token_user_sid()
    inheritance = "OICI" if directory else ""
    sddl = f"O:{sid}D:P(A;{inheritance};FA;;;{sid})(A;{inheritance};FA;;;SY)"
    if not convert(sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        owner_dacl_info = (
            OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
        )
        if not apply(str(path), owner_dacl_info, descriptor):
            if ctypes.get_last_error() != 5 or not apply(
                str(path), DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION, descriptor,
            ):
                raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)


def verify_private(
    path: Path, *, directory: bool = False, allow_inherited: bool = False,
) -> None:
    """Read-only verification for private evidence readers, never ACL repair."""
    import stat
    import sys

    metadata = _private_metadata(path, directory=directory)
    if sys.platform != "win32":
        expected = 0o700 if directory else 0o600
        if metadata.st_uid != os.geteuid() or stat.S_IMODE(metadata.st_mode) != expected:
            raise OSError("Private storage requires owner-only permissions.")
        return
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    get_security = advapi.GetFileSecurityW
    get_security.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    get_security.restype = wintypes.BOOL
    info_flags = OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION
    needed = wintypes.DWORD()
    get_security(str(path), info_flags, None, 0, ctypes.byref(needed))
    if not needed.value:
        raise ctypes.WinError(ctypes.get_last_error())
    descriptor = ctypes.create_string_buffer(needed.value)
    if not get_security(str(path), info_flags, descriptor, needed, ctypes.byref(needed)):
        raise ctypes.WinError(ctypes.get_last_error())
    convert = advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.DWORD),
    ]
    convert.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [wintypes.LPVOID]
    kernel.LocalFree.restype = wintypes.LPVOID
    text = wintypes.LPWSTR()
    if not convert(descriptor, 1, info_flags, ctypes.byref(text), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        sid = _windows_token_user_sid()
        raw = text.value or ""
        if not raw.startswith(f"O:{sid}D:"):
            raise OSError("Private storage requires TokenUser ownership and a protected DACL.")
        dacl_sddl = raw[len(f"O:{sid}"):]
        inheritance = "OICI" if directory else ""
        system = f"(A;{inheritance};FA;;;SY)"
        for principal in (sid, "OW"):
            owner = f"(A;{inheritance};FA;;;{principal})"
            if dacl_sddl in {"D:P" + owner + system, "D:P" + system + owner}:
                return
        if allow_inherited and not directory:
            import re

            # SQLite sidecars inherit the already-verified private parent's ACEs.
            escaped_sid = re.escape(sid)
            match = re.fullmatch(
                rf"D:(?:P|AI|AR)*((?:\(A;(?:ID)?;FA;;;(?:{escaped_sid}|OW|SY)\)){{2}})",
                dacl_sddl,
            )
            if match:
                trustees = set(re.findall(rf";;;({escaped_sid}|OW|SY)\)", match[1]))
                if trustees in ({sid, "SY"}, {"OW", "SY"}):
                    return
        raise OSError("Private storage requires a protected owner/SYSTEM DACL.")
    finally:
        kernel.LocalFree(text)
