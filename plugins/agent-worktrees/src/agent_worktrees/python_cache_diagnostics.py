"""Cheap legacy-cache observations shared by status, update and doctor."""
from __future__ import annotations

import ctypes
import errno
import os
from pathlib import Path
import shlex
import stat
import sys
from typing import Any, TextIO

from agent_procutil import python_cache_status, python_cache_store

from . import config as cfg

_REPARSE_POINT = 0x400
_DIRECTORY_ATTR = 0x10
_FILE_READ_ATTRIBUTES = 0x80
_FILE_SHARE_PIN = 0x1 | 0x2
_FILE_SHARE_ALL = 0x1 | 0x2 | 0x4
_OPEN_EXISTING = 3
_FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
_FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
_WIN_ABSENT_ERRORS = frozenset({2, 3, 267})


def _inspect_argv(root: Path) -> list[str]:
    return [
        "agent-worktrees", "python-cache", "collect", "--root", str(root), "--drain", "--json",
    ]


def _format_command(argv: list[str]) -> str:
    if os.name == "nt":
        return "& " + " ".join("'" + str(arg).replace("'", "''") + "'" for arg in argv)
    return shlex.join(argv)


def _describe_root(root: Path) -> dict[str, Any]:
    argv = _inspect_argv(root)
    try:
        return python_cache_status.describe(root, argv=argv)
    except (OSError, ValueError, TypeError, OverflowError, RecursionError):
        return {"observation": "unavailable", "inspect_command": _format_command(argv)}


def _probe_windows_open(path: Path, *, pin_parent: bool) -> tuple[str, Any, Any]:
    """Open and inspect *path* on Windows without following any reparse point.

    When *pin_parent* is True, omits ``FILE_SHARE_DELETE`` and returns the open
    handle so the caller keeps the directory anchored while probing its child.
    """
    from ctypes import wintypes

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]

    native: Any = ctypes
    kernel32 = native.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    create_file.restype = wintypes.HANDLE
    get_info = kernel32.GetFileInformationByHandle
    get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ByHandleFileInformation)]
    get_info.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL

    share = _FILE_SHARE_PIN if pin_parent else _FILE_SHARE_ALL
    flags = _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT
    handle = create_file(
        str(path), _FILE_READ_ATTRIBUTES, share, None, _OPEN_EXISTING, flags, None,
    )
    invalid_handle = wintypes.HANDLE(-1).value
    if handle in (None, invalid_handle):
        error = native.get_last_error()
        return ("absent" if error in _WIN_ABSENT_ERRORS else "inaccessible"), None, None
    try:
        info = _ByHandleFileInformation()
        if not get_info(handle, ctypes.byref(info)):
            error = native.get_last_error()
            close_handle(handle)
            return ("absent" if error in _WIN_ABSENT_ERRORS else "inaccessible"), None, None
        attrs = int(info.dwFileAttributes)
        if attrs & _REPARSE_POINT:
            close_handle(handle)
            return "linked", None, None
        if not (attrs & _DIRECTORY_ATTR):
            close_handle(handle)
            return "absent", None, None
        if not pin_parent:
            close_handle(handle)
            return "present", None, None
        return "present", close_handle, handle
    except BaseException:
        close_handle(handle)
        raise


def _probe_posix_chain(root: Path) -> str:
    """Anchor ``root -> cache -> python`` via ``O_DIRECTORY | O_NOFOLLOW`` dir_fds."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent_fd: int | None = None
    try:
        for step in (str(root), "cache", "python"):
            try:
                child_fd = (
                    os.open(step, flags)
                    if parent_fd is None
                    else os.open(step, flags, dir_fd=parent_fd)
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    return "linked"
                if exc.errno == errno.ENOENT:
                    return "absent"
                if exc.errno == errno.ENOTDIR:
                    try:
                        st = (
                            os.stat(step, follow_symlinks=False)
                            if parent_fd is None
                            else os.stat(step, dir_fd=parent_fd, follow_symlinks=False)
                        )
                    except (FileNotFoundError, NotADirectoryError):
                        return "absent"
                    except OSError:
                        return "inaccessible"
                    return "linked" if stat.S_ISLNK(st.st_mode) else "absent"
                return "inaccessible"
            if parent_fd is not None:
                os.close(parent_fd)
            parent_fd = child_fd
        return "present"
    finally:
        if parent_fd is not None:
            os.close(parent_fd)


def _legacy_cache_state(root: Path) -> str:
    """Anchored O(1) presence check for ``<root>/cache/python`` without following links."""
    if sys.platform != "win32":
        return _probe_posix_chain(root)
    current = python_cache_store.native(root)
    pinned: list[tuple[Any, Any]] = []
    try:
        steps: tuple[tuple[str | None, bool], ...] = ((None, True), ("cache", True), ("python", False))
        for part, pin in steps:
            if part is not None:
                current = current / part
            state, closer, handle = _probe_windows_open(current, pin_parent=pin)
            if closer is not None and handle is not None:
                pinned.append((closer, handle))
            if state != "present":
                return state
        return "present"
    finally:
        for closer, handle in reversed(pinned):
            closer(handle)


def report() -> dict[str, Any]:
    root = Path(cfg.install_dir()).absolute()
    value = _describe_root(root)
    value.pop("legacy_root", None)
    legacy = Path(cfg.legacy_install_dir()).absolute()
    if os.path.normcase(os.path.abspath(str(legacy))) != os.path.normcase(os.path.abspath(str(root))):
        cache_state = _legacy_cache_state(legacy)
        if cache_state != "absent":
            value["legacy_root"] = {
                "observation": "not-measured",
                "root": str(legacy),
                "cache_dir_state": cache_state,
                "inspect_command": _format_command(_inspect_argv(legacy)),
            }
    return value


def _render_entry(value: dict[str, Any], *, label: str, stream: TextIO) -> None:
    summary = value.get("summary")
    state = value.get("cache_dir_state")
    if not summary:
        detail = f" (cache/python {state})" if state and state != "absent" else ""
        print(f"{label}: {value['observation']}{detail}; size unknown.", file=stream)
    else:
        unmeasured = summary.get("unmeasured_prefixes")
        state_note = f" [cache/python: {state}]" if state else ""
        print(
            f"{label} (cached){state_note}: "
            f"{summary.get('measured_bytes', 'unknown')} measured bytes; "
            f"{summary.get('eligible_bytes', 'unknown')} snapshot-eligible; "
            f"{summary.get('held_bytes', 'unknown')} held; "
            f"{unmeasured if unmeasured is not None else 'unknown'} unmeasured prefixes; "
            f"observation age {value['observation_age_seconds']:.0f}s.",
            file=stream,
        )
        for reason, count in sorted(value.get("reasons", {}).items()):
            print(f"  {reason}: {count}", file=stream)
    print(f"  Inspect (dry run): {value['inspect_command']}", file=stream)


def render(value: dict[str, Any] | None = None, *, stream: TextIO | None = None) -> None:
    value = report() if value is None else value
    stream = sys.stdout if stream is None else stream
    _render_entry(value, label="Legacy bytecode", stream=stream)
    legacy = value.get("legacy_root")
    if isinstance(legacy, dict):
        _render_entry(
            legacy,
            label=f"Legacy runtime root ({legacy.get('root', 'unknown')}) bytecode",
            stream=stream,
        )
    print("  Observations do not authorize apply; collection rechecks current proof.", file=stream)
