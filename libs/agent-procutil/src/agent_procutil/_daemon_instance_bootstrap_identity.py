"""The explicit NTFS file-index representation used by stock PowerShell."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from pathlib import Path
import sys

_FILE_READ_ATTRIBUTES = 0x80
_FILE_SHARE_READ = 1
_FILE_SHARE_WRITE = 2
_FILE_SHARE_DELETE = 4
_OPEN_EXISTING = 3
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


class _FileInformation(ctypes.Structure):
    _fields_ = [
        ("attributes", wintypes.DWORD),
        ("created", wintypes.FILETIME), ("accessed", wintypes.FILETIME),
        ("written", wintypes.FILETIME), ("volume", wintypes.DWORD),
        ("size_high", wintypes.DWORD), ("size_low", wintypes.DWORD),
        ("links", wintypes.DWORD),
        ("index_high", wintypes.DWORD), ("index_low", wintypes.DWORD),
    ]


def ntfs_identity(path: Path) -> tuple[str, str]:
    """Query this representation directly; never truncate a FILE_ID_INFO value."""
    if sys.platform != "win32":
        raise OSError("native bootstrap identity requires Windows")
    if len(path.drive) != 2 or not path.drive.endswith(":"):
        raise OSError("native bootstrap identity requires a local NTFS drive")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetVolumeInformationW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.LPWSTR, wintypes.DWORD,
    ]
    kernel.GetVolumeInformationW.restype = wintypes.BOOL
    filesystem = ctypes.create_unicode_buffer(256)
    if not kernel.GetVolumeInformationW(
        path.anchor, None, 0, None, None, None, filesystem, len(filesystem),
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    if filesystem.value != "NTFS":
        raise OSError("native bootstrap file-index identity requires NTFS")
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.GetFileInformationByHandle.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_FileInformation),
    ]
    kernel.GetFileInformationByHandle.restype = wintypes.BOOL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(
        str(path), _FILE_READ_ATTRIBUTES, _FILE_SHARE_READ | _FILE_SHARE_WRITE | _FILE_SHARE_DELETE,
        None, _OPEN_EXISTING, _FILE_FLAG_OPEN_REPARSE_POINT | _FILE_FLAG_BACKUP_SEMANTICS, None,
    )
    if handle is None or handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    failure: BaseException | None = None
    try:
        information = _FileInformation()
        if not kernel.GetFileInformationByHandle(handle, ctypes.byref(information)):
            raise ctypes.WinError(ctypes.get_last_error())
        if information.attributes & _FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("native bootstrap identity refuses indirection")
        return str(information.volume), str(
            (information.index_high << 32) | information.index_low,
        )
    except BaseException as error:
        failure = error
        raise
    finally:
        if not kernel.CloseHandle(handle):
            cleanup = ctypes.WinError(ctypes.get_last_error())
            if failure is not None:
                raise failure from cleanup
            raise cleanup
