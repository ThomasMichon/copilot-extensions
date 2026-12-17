"""Private inventory creation and current-token Windows ownership checks."""

from __future__ import annotations

import contextlib
import errno
from functools import lru_cache
import os
from pathlib import Path
from collections.abc import Iterator
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import ctypes


def _apis():
    import ctypes
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    return advapi, kernel


def _sid_text(pointer) -> str:
    if sys.platform != "win32":
        raise NotImplementedError("Windows SID conversion requires Windows")
    import ctypes
    from ctypes import wintypes

    advapi, kernel = _apis()
    text = wintypes.LPWSTR()
    if not advapi.ConvertSidToStringSidW(pointer, ctypes.byref(text)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return text.value or ""
    finally:
        kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))


@lru_cache(maxsize=4)
def _current_sids(pid: int) -> tuple[str, ...]:
    if sys.platform != "win32":
        raise NotImplementedError("Windows token lookup requires Windows")
    import ctypes
    from ctypes import wintypes

    advapi, kernel = _apis()
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    advapi.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        result = []
        for kind in (1, 4):  # TokenUser and TokenOwner (including elevated owner).
            size = wintypes.DWORD()
            advapi.GetTokenInformation(token, kind, None, 0, ctypes.byref(size))
            if not size.value:
                raise ctypes.WinError(ctypes.get_last_error())
            buffer = ctypes.create_string_buffer(size.value)
            if not advapi.GetTokenInformation(token, kind, buffer, size, ctypes.byref(size)):
                raise ctypes.WinError(ctypes.get_last_error())
            sid = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p)).contents.value
            result.append(_sid_text(sid))
        return tuple(result)
    finally:
        kernel.CloseHandle(token)


def _path_owner_sid(path: Path) -> str:
    if sys.platform != "win32":
        raise NotImplementedError("Windows owner lookup requires Windows")
    import ctypes
    from ctypes import wintypes

    advapi, kernel = _apis()
    advapi.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    owner, descriptor = ctypes.c_void_p(), ctypes.c_void_p()
    error = advapi.GetNamedSecurityInfoW(
        str(path), 1, 1, ctypes.byref(owner), None, None, None, ctypes.byref(descriptor),
    )
    if error:
        raise ctypes.WinError(error)
    try:
        return _sid_text(owner)
    finally:
        kernel.LocalFree(descriptor)


def assert_path_owner(path: Path) -> None:
    if _path_owner_sid(path) not in _current_sids(os.getpid()):
        raise OSError("daemon instance path has a foreign owner")


@lru_cache(maxsize=1)
def _attributes_type() -> type[ctypes.Structure]:
    import ctypes

    class _SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("length", ctypes.c_uint32),
            ("descriptor", ctypes.c_void_p),
            ("inherit_handle", ctypes.c_int32),
        ]
    return _SecurityAttributes


@contextlib.contextmanager
def _creation_attributes(*, directory: bool) -> Iterator[ctypes.Structure]:
    if sys.platform != "win32":
        raise NotImplementedError("Windows security attributes require Windows")
    import ctypes
    from ctypes import wintypes

    advapi, kernel = _apis()
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    user = _current_sids(os.getpid())[0]
    inheritance = "OICI" if directory else ""
    # Match private-mode access for the user, SYSTEM and Administrators, but
    # pin the owner to the user rather than the launcher-specific TokenOwner.
    sddl = (
        f"O:{user}D:P(A;{inheritance};FA;;;SY)"
        f"(A;{inheritance};FA;;;BA)(A;{inheritance};FA;;;{user})"
    )
    descriptor = ctypes.c_void_p()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), None,
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        attributes = _attributes_type()
        yield attributes(ctypes.sizeof(attributes), descriptor, 0)
    finally:
        if kernel.LocalFree(descriptor):
            raise OSError("private inventory security descriptor could not be released")


def _creation_error(error: int, path: Path) -> OSError:
    if error in (80, 183):
        return FileExistsError(errno.EEXIST, "private inventory entry already exists", str(path))
    if error in (2, 3):
        return FileNotFoundError(errno.ENOENT, "private inventory parent is missing", str(path))
    if error == 5:
        return PermissionError(errno.EACCES, "private inventory creation was denied", str(path))
    if sys.platform == "win32":
        import ctypes
        return ctypes.WinError(error)
    return OSError(error, "private inventory creation failed", str(path))


_WIN_FILE_RW_MASK = 0x0012019F  # FILE_GENERIC_READ | FILE_GENERIC_WRITE
_WIN_OWNER_DACL_INFO = 0x5
_WIN_PROTECTED_DACL_INFO = 0x80000004
_WIN_PROTECTED_OWNER_DACL_INFO = 0x80000005


def _sddl_has_explicit_user_dir_access(sddl: str, user_sid: str) -> bool:
    if not sddl or not user_sid:
        return False
    owner_idx = sddl.find("O:")
    if owner_idx < 0:
        return False
    owner_start = owner_idx + 2
    owner_end = len(sddl)
    for marker in ("G:", "D:", "S:"):
        pos = sddl.find(marker, owner_start)
        if 0 <= pos < owner_end:
            owner_end = pos
    if sddl[owner_start:owner_end] != user_sid:
        return False
    dacl_idx = sddl.find("D:")
    if dacl_idx < 0:
        return False
    dacl_start = dacl_idx + 2
    sacl_idx = sddl.find("S:", dacl_start)
    dacl_text = sddl[dacl_start:sacl_idx] if sacl_idx >= 0 else sddl[dacl_start:]
    has_allow = False
    pos = 0
    while True:
        open_idx = dacl_text.find("(", pos)
        if open_idx < 0:
            break
        close_idx = dacl_text.find(")", open_idx + 1)
        if close_idx < 0:
            break
        pos = close_idx + 1
        parts = dacl_text[open_idx + 1:close_idx].split(";")
        if len(parts) != 6:
            continue
        ace_type, ace_flags, rights, _, _, trustee = parts
        if trustee != user_sid:
            continue
        if ace_type in ("D", "OD"):
            return False
        if ace_type != "A" or "IO" in ace_flags or "OI" not in ace_flags or "CI" not in ace_flags:
            continue
        if rights.startswith(("0x", "0X")):
            try:
                grants = (int(rights, 16) & _WIN_FILE_RW_MASK) == _WIN_FILE_RW_MASK
            except ValueError:
                grants = False
        else:
            grants = "FA" in rights or "GA" in rights or ("FR" in rights and "FW" in rights)
        if grants:
            has_allow = True
    return has_allow


def _repair_legacy_dir_acl_if_needed(path: Path) -> None:
    """Repair a pre-existing ordinary Windows dir lacking an explicit TokenUser ACE."""
    import stat
    import sys

    if sys.platform != "win32":
        return
    for candidate in reversed((path, *path.parents)):
        try:
            meta = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & 0x400:
            return
    import ctypes
    from ctypes import wintypes

    advapi, kernel = _apis()
    advapi.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    advapi.GetSecurityDescriptorOwner.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
    ]
    advapi.GetSecurityDescriptorOwner.restype = wintypes.BOOL
    advapi.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL),
    ]
    advapi.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    advapi.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD

    user = _current_sids(os.getpid())[0]
    current_sd = ctypes.c_void_p()
    err = advapi.GetNamedSecurityInfoW(
        str(path), 1, _WIN_OWNER_DACL_INFO, None, None, None, None, ctypes.byref(current_sd),
    )
    if err:
        return
    sddl_ptr = wintypes.LPWSTR()
    try:
        if not advapi.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            current_sd, 1, _WIN_OWNER_DACL_INFO, ctypes.byref(sddl_ptr), None,
        ):
            return
        try:
            if _sddl_has_explicit_user_dir_access(sddl_ptr.value or "", user):
                return
        finally:
            kernel.LocalFree(ctypes.cast(sddl_ptr, ctypes.c_void_p))
    finally:
        kernel.LocalFree(current_sd)

    canonical = (
        f"O:{user}D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{user})"
    )
    new_sd = ctypes.c_void_p()
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        canonical, 1, ctypes.byref(new_sd), None,
    ):
        return
    try:
        owner_ptr, owner_def = ctypes.c_void_p(), wintypes.BOOL()
        dacl_pres, dacl_ptr, dacl_def = wintypes.BOOL(), ctypes.c_void_p(), wintypes.BOOL()
        if not advapi.GetSecurityDescriptorOwner(new_sd, ctypes.byref(owner_ptr), ctypes.byref(owner_def)):
            return
        if not advapi.GetSecurityDescriptorDacl(
            new_sd, ctypes.byref(dacl_pres), ctypes.byref(dacl_ptr), ctypes.byref(dacl_def),
        ) or not dacl_pres.value:
            return
        set_err = advapi.SetNamedSecurityInfoW(
            str(path), 1, _WIN_PROTECTED_OWNER_DACL_INFO, owner_ptr, None, dacl_ptr, None,
        )
        if set_err == 5:
            advapi.SetNamedSecurityInfoW(
                str(path), 1, _WIN_PROTECTED_DACL_INFO, None, None, dacl_ptr, None,
            )
    finally:
        kernel.LocalFree(new_sd)


def mkdir_private(path: Path, *, exist_ok: bool = False) -> None:
    if sys.platform != "win32":
        path.mkdir(mode=0o700, exist_ok=exist_ok)
        return
    import ctypes
    from ctypes import wintypes

    _, kernel = _apis()
    kernel.CreateDirectoryW.argtypes = [wintypes.LPCWSTR, ctypes.c_void_p]
    kernel.CreateDirectoryW.restype = wintypes.BOOL
    with _creation_attributes(directory=True) as attributes:
        created = kernel.CreateDirectoryW(str(path), ctypes.byref(attributes))
        error = 0 if created else ctypes.get_last_error()
    if not created:
        if error in (80, 183) and exist_ok and path.is_dir():
            _repair_legacy_dir_acl_if_needed(path)
            return
        raise _creation_error(error, path)


def open_private(path: Path, flags: int, mode: int = 0o600) -> int:
    if sys.platform != "win32":
        return os.open(path, flags, mode)
    if mode != 0o600:
        raise ValueError("private inventory file creation requires mode 0600")
    import ctypes
    from ctypes import wintypes
    import msvcrt

    _, kernel = _apis()
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes, kernel.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    access_mode = flags & (os.O_WRONLY | os.O_RDWR)
    access = 0x40000000 if access_mode == os.O_WRONLY else 0xC0000000 if access_mode == os.O_RDWR else 0x80000000
    disposition = (
        1 if flags & os.O_CREAT and flags & os.O_EXCL
        else 2 if flags & os.O_CREAT and flags & os.O_TRUNC
        else 4 if flags & os.O_CREAT
        else 5 if flags & os.O_TRUNC
        else 3
    )
    handle = None
    invalid_handle = ctypes.c_void_p(-1).value
    try:
        with _creation_attributes(directory=False) as attributes:
            # OPEN_REPARSE_POINT preserves the caller's no-indirection checks;
            # existing files keep their original security descriptor unchanged.
            handle = kernel.CreateFileW(
                str(path), access, 3, ctypes.byref(attributes), disposition, 0x00200080, None,
            )
            if handle is None or handle == invalid_handle:
                raise _creation_error(ctypes.get_last_error(), path)
        # The HANDLE already carries access and noninheritance. Omitting text
        # flags keeps the CRT descriptor binary; append is its remaining policy.
        descriptor = msvcrt.open_osfhandle(handle, flags & os.O_APPEND)
        handle = None
        try:
            os.set_inheritable(descriptor, False)
        except BaseException:
            os.close(descriptor)
            raise
        return int(descriptor)
    finally:
        if handle is not None and handle != invalid_handle and not kernel.CloseHandle(handle):
            raise OSError("private inventory file handle could not be closed")
