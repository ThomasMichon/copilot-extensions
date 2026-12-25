"""Child environments that keep Windows' standard variable-name casing.

CPython upper-cases every ``os.environ`` key on Windows, so a child spawned
with a copy of it sees ``SYSTEMROOT`` instead of ``SystemRoot``. Win32 lookups
ignore case, but case-sensitive consumers do not. Apply
:func:`windows_spawn_env` only at the spawn call, after any Python-side
``env["PATH"]``-style lookups.
"""

from __future__ import annotations

import sys
from collections.abc import Mapping

_CANONICAL = {name.upper(): name for name in (
    "SystemRoot", "SystemDrive", "ComSpec", "Path", "windir", "ProgramFiles",
    "ProgramFiles(x86)", "ProgramW6432", "ProgramData", "CommonProgramFiles",
    "CommonProgramFiles(x86)", "CommonProgramW6432", "DriverData", "PSModulePath",
)}


def windows_spawn_env(env: Mapping[str, str]) -> dict[str, str]:
    """Return ``env`` with one entry per name and native Windows name casing.

    Names compare case-insensitively and a later entry wins. An all-uppercase
    name takes this process's native mixed-case spelling (``nt.environ`` keeps
    it), else its standard Windows spelling; a mixed-case name is kept as given.
    Off Windows ``env`` is returned unchanged.
    """
    if sys.platform != "win32":
        return dict(env)
    import nt

    native = {key.upper(): key for key in nt.environ if key != key.upper()}
    merged: dict[str, tuple[str, str]] = {}
    for key, value in env.items():
        upper = key.upper()
        if key == upper:
            key = native.get(upper) or _CANONICAL.get(upper, key)
        merged[upper] = (key, value)
    return dict(merged.values())
