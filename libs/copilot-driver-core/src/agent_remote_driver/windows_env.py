"""Child environments that keep Windows' native variable-name casing.

CPython upper-cases every ``os.environ`` key on Windows, so a child spawned
with a copy of it sees ``SYSTEMROOT`` instead of ``SystemRoot``. Win32 lookups
ignore case, but case-sensitive consumers do not. :func:`windows_spawn_env`
restores the native spelling; apply it only at the spawn call, after any
Python-side ``env["PATH"]``-style lookups.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping

_CANONICAL = {name.upper(): name for name in (
    "SystemRoot", "SystemDrive", "ComSpec", "Path", "windir", "ProgramFiles",
    "ProgramFiles(x86)", "ProgramW6432", "ProgramData", "CommonProgramFiles",
    "CommonProgramFiles(x86)", "CommonProgramW6432", "DriverData", "PSModulePath",
)}


def _native_key_map() -> dict[str, str]:
    """Upper-cased name -> spelling in this process's native environment block."""
    if sys.platform != "win32":
        return {}
    import ctypes

    try:
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetEnvironmentStringsW.restype = ctypes.c_void_p
        kernel32.FreeEnvironmentStringsW.argtypes = [ctypes.c_void_p]
        block = kernel32.GetEnvironmentStringsW()
    except (AttributeError, OSError):
        return {}
    if not block:
        return {}
    names: dict[str, str] = {}
    try:
        address = int(block)
        while entry := ctypes.wstring_at(address):
            address += (len(entry) + 1) * ctypes.sizeof(ctypes.c_wchar)
            if not entry.startswith("="):  # Hidden per-drive "=C:" entries.
                name = entry.partition("=")[0]
                names[name.upper()] = name
    finally:
        kernel32.FreeEnvironmentStringsW(block)
    return names


def windows_spawn_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return ``env`` with one entry per name and native Windows name casing.

    Names compare case-insensitively and a later entry wins. An all-uppercase
    name takes this process's native mixed-case spelling, else its standard
    Windows spelling; an explicitly mixed-case name is kept as given.
    Off Windows ``env`` is returned unchanged.
    """
    if sys.platform != "win32":
        return dict(env)
    native = _native_key_map()
    merged: dict[str, tuple[str, str]] = {}
    for key, value in env.items():
        upper = key.upper()
        if key == upper:
            spelled = native.get(upper, key)
            key = spelled if spelled != upper else _CANONICAL.get(upper, key)
        merged[upper] = (key, value)
    return dict(merged.values())
