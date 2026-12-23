"""Platform-specific durability barriers, Windows change times, and ACL preservation."""

from __future__ import annotations

import ctypes
import os
import secrets
import shutil
import stat
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from agent_logger.sync.provenance import is_link_or_reparse, windows_extended_path
from agent_logger.sync.publication_directory import publication_directory


def platform_supports_acl_preservation() -> bool:
    """Whether this platform can verify/preserve archive access control lists."""
    return sys.platform == "win32" or callable(getattr(os, "listxattr", None))


def sync_directory_durable(directory: Path) -> None:
    """Enforce a native directory durability barrier on both POSIX and Windows."""
    with publication_directory(directory, create=False) as pub:
        pub.sync()


def flush_regular_file(path: Path) -> None:
    """Flush a regular file's buffers to storage without following links."""
    if sys.platform == "win32":
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel.CreateFileW.restype = wintypes.HANDLE
        kernel.FlushFileBuffers.argtypes = [wintypes.HANDLE]
        kernel.FlushFileBuffers.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.CreateFileW(
            windows_extended_path(path),
            0x40000000,  # GENERIC_WRITE
            0x00000007,  # FILE_SHARE_READ | WRITE | DELETE
            None,
            3,  # OPEN_EXISTING
            0x00000080,  # FILE_ATTRIBUTE_NORMAL
            None,
        )
        if handle in (None, wintypes.HANDLE(-1).value):
            raise ctypes.WinError()
        try:
            if not kernel.FlushFileBuffers(handle):
                raise ctypes.WinError()
        finally:
            if not kernel.CloseHandle(handle):
                raise ctypes.WinError()
        return

    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def copy_windows_owner_and_dacl(source: Path, dest: Path) -> bool:
    """Copy the original archive's Windows owner SID & DACL onto *dest*.

    Returns ``True`` if both ownership and DACL match *source*, ``False`` if
    ownership differs and cannot be preserved (caller fails closed).
    """
    if sys.platform != "win32":
        return True
    from ctypes import wintypes

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi.EqualSid.restype = wintypes.BOOL
    advapi.GetSecurityDescriptorControl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD),
    ]
    advapi.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
    ]
    advapi.SetNamedSecurityInfoW.restype = wintypes.DWORD
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p

    src_owner, src_dacl, src_desc = ctypes.c_void_p(), ctypes.c_void_p(), ctypes.c_void_p()
    dst_owner, dst_desc = ctypes.c_void_p(), ctypes.c_void_p()
    err = advapi.GetNamedSecurityInfoW(
        windows_extended_path(source), 1, 0x05,
        ctypes.byref(src_owner), None, ctypes.byref(src_dacl), None, ctypes.byref(src_desc),
    )
    if err:
        return False
    try:
        d_err = advapi.GetNamedSecurityInfoW(
            windows_extended_path(dest), 1, 0x01,
            ctypes.byref(dst_owner), None, None, None, ctypes.byref(dst_desc),
        )
        if d_err:
            return False
        try:
            same_owner = bool(
                src_owner.value and dst_owner.value and advapi.EqualSid(src_owner, dst_owner)
            )
            control = wintypes.WORD()
            revision = wintypes.DWORD()
            if not advapi.GetSecurityDescriptorControl(
                src_desc, ctypes.byref(control), ctypes.byref(revision)
            ):
                return False
            sec_info = 0x00000004 | (0x80000000 if (control.value & 0x1000) else 0x20000000)
            owner_arg = None
            if not same_owner:
                if not src_owner.value:
                    return False
                sec_info |= 0x00000001
                owner_arg = src_owner
            set_err = advapi.SetNamedSecurityInfoW(
                windows_extended_path(dest), 1, sec_info, owner_arg, None, src_dacl, None
            )
            return bool(set_err == 0)
        finally:
            kernel.LocalFree(dst_desc)
    finally:
        kernel.LocalFree(src_desc)


def _has_posix_acl(path: Path) -> bool | None:
    listxattr = getattr(os, "listxattr", None)
    if not callable(listxattr):
        return None
    try:
        xattrs = listxattr(path, follow_symlinks=False)
    except OSError:
        return None
    return any(
        x in ("system.posix_acl_access", "system.posix_acl_default")
        or x.startswith("system.posix_acl_")
        for x in xattrs
    )


def preserve_posix_access(source: Path, dest: Path) -> bool:
    """Preserve POSIX mode/owner/group and fail closed if source OR dest has/may have ACLs."""
    if sys.platform == "win32":
        return True
    for target in (source, dest):
        has_acl = _has_posix_acl(target)
        if has_acl is None or has_acl is True:
            return False
    orig_stat = source.lstat()
    dest_stat = dest.lstat()
    if orig_stat.st_uid != dest_stat.st_uid or orig_stat.st_gid != dest_stat.st_gid:
        try:
            os.chown(dest, orig_stat.st_uid, orig_stat.st_gid)
        except OSError:
            return False
    os.chmod(dest, stat.S_IMODE(orig_stat.st_mode) & 0o777)
    return True


def _make_tree_removable(tree: Path) -> None:
    """Grant owner rwx on every real directory in *tree* before unlinking children.

    On POSIX, a read-only (``0555``) session directory can be renamed into a
    retirement directory, yet unlinking its children fails with ``EACCES``
    unless the parent directory itself is writable. Walking top-down without
    following links prepares every real directory in *tree* before removal.
    """
    pending: list[Path] = [tree]
    while pending:
        cur = pending.pop()
        try:
            info = cur.lstat()
        except OSError:
            continue
        if is_link_or_reparse(cur, info.st_mode) or not stat.S_ISDIR(info.st_mode):
            continue
        with suppress(OSError):
            os.chmod(cur, stat.S_IMODE(info.st_mode) | stat.S_IRWXU)
        try:
            with os.scandir(cur) as it:
                for dirent in it:
                    child = cur / dirent.name
                    try:
                        cinfo = dirent.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not is_link_or_reparse(child, cinfo.st_mode) and stat.S_ISDIR(
                        cinfo.st_mode
                    ):
                        pending.append(child)
        except OSError:
            continue


def remove_retired_tree(tree: Path) -> None:
    """Remove an already-renamed retirement tree, clearing read-only dirs and files."""
    _make_tree_removable(tree)

    def _handle_readonly(func: Any, path_str: str, _exc: Any) -> None:
        target = Path(path_str)
        parent = target.parent
        if parent == tree or tree in parent.parents:
            with suppress(OSError):
                os.chmod(parent, stat.S_IRWXU)
        with suppress(OSError):
            os.chmod(path_str, stat.S_IREAD | stat.S_IWRITE | stat.S_IEXEC)
        func(path_str)

    if sys.version_info >= (3, 12):
        shutil.rmtree(tree, onexc=_handle_readonly)
    else:
        shutil.rmtree(tree, onerror=_handle_readonly)


def publish_bytes_exclusive(
    store: Path,
    filename: str,
    data: bytes,
    *,
    access_source: Path | None = None,
) -> tuple[str, bool]:
    """Atomically publish *filename* inside *store* privately (preserving *access_source* ACL).

    Returns ``("created", True)``, ``("exists", False)``, or
    ``("permissions_not_preservable", False)``.
    """
    tmp_name = f".{filename}.{secrets.token_hex(6)}.tmp"
    tmp_path = store / tmp_name
    with publication_directory(store, create=False) as pub:
        created = False
        try:
            with pub.create(tmp_name, mode=0o600) as fh:
                created = True
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if access_source is not None:
                ok = (
                    copy_windows_owner_and_dacl(access_source, tmp_path)
                    if sys.platform == "win32"
                    else preserve_posix_access(access_source, tmp_path)
                )
                if not ok:
                    return "permissions_not_preservable", False
                flush_regular_file(tmp_path)
            try:
                os.link(tmp_path, store / filename)
            except FileExistsError:
                return "exists", False
            pub.sync()
            return "created", True
        finally:
            if created:
                pub.unlink(tmp_name)
