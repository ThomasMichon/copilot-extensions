"""Read-only Windows storage advisories for Copilot CLI state and cache roots.

On Windows, Copilot CLI's session state (``COPILOT_HOME``) and caches
(``COPILOT_CACHE_HOME``) perform frequent small writes that incur high
real-time antivirus overhead on standard NTFS volumes. Moving both to a
Windows Dev Drive (ReFS) enables Microsoft Defender's asynchronous
performance mode without weakening real-time protection globally.
"""

from __future__ import annotations

import ctypes
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path


def effective_copilot_home(
    env: Mapping[str, str] | None = None,
    *,
    home: Path | None = None,
) -> Path:
    """Return the effective ``COPILOT_HOME`` directory."""
    source = os.environ if env is None else env
    override = source.get("COPILOT_HOME", "").strip()
    if override and os.path.isabs(override):
        return Path(override)
    base = home if home is not None else Path.home()
    return base / ".copilot"


def effective_copilot_cache_home(
    env: Mapping[str, str] | None = None,
    *,
    home: Path | None = None,
    platform: str | None = None,
) -> Path:
    """Return the effective ``COPILOT_CACHE_HOME`` directory."""
    source = os.environ if env is None else env
    override = source.get("COPILOT_CACHE_HOME", "").strip()
    if override and os.path.isabs(override):
        return Path(override)
    plat = sys.platform if platform is None else platform
    base = home if home is not None else Path.home()
    if plat == "win32":
        local_app_data = source.get("LOCALAPPDATA", "").strip()
        if local_app_data and os.path.isabs(local_app_data):
            return Path(local_app_data) / "copilot"
        return base / "AppData" / "Local" / "copilot"
    if plat == "darwin":
        return base / "Library" / "Caches" / "copilot"
    xdg_cache = source.get("XDG_CACHE_HOME", "").strip()
    if xdg_cache and os.path.isabs(xdg_cache):
        return Path(xdg_cache) / "copilot"
    return base / ".cache" / "copilot"


def _existing_target_for(path: Path) -> Path:
    """Resolve junctions/symlinks on the deepest existing ancestor of ``path``."""
    candidate = path
    while not candidate.exists():
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    try:
        return Path(os.path.realpath(candidate))
    except OSError:
        return candidate


def _volume_root_for(
    path: Path,
    *,
    volume_path_name: Callable[[str], str | None] | None = None,
) -> str | None:
    """Return the containing volume mount root (handling mounted folders & junctions)."""
    resolved = _existing_target_for(path)
    if volume_path_name is not None:
        mount = volume_path_name(str(resolved))
        if mount:
            return mount if mount.endswith(("\\", "/")) else mount + "\\"
    anchor = resolved.anchor
    if not anchor:
        try:
            anchor = resolved.resolve().anchor
        except OSError:
            return None
    if not anchor:
        return None
    return anchor if anchor.endswith(("\\", "/")) else anchor + "\\"


def _win32_volume_path_name(target: str) -> str | None:
    kernel32 = getattr(ctypes, "windll", None)
    if kernel32 is None:
        return None
    buf_len = max(len(target) + 2, 260)
    buf = ctypes.create_unicode_buffer(buf_len)
    ok = kernel32.kernel32.GetVolumePathNameW(target, buf, buf_len)
    return buf.value or None if ok else None


def volume_filesystem(
    path: Path,
    *,
    volume_path_name: Callable[[str], str | None] | None = None,
    volume_info: Callable[[str], str | None] | None = None,
) -> str | None:
    """Return the Windows volume filesystem name (e.g. ``NTFS``, ``ReFS``), or None."""
    if volume_info is None and sys.platform != "win32":
        return None
    mount_resolver = _win32_volume_path_name if volume_path_name is None else volume_path_name
    root = _volume_root_for(path, volume_path_name=mount_resolver)
    if not root:
        return None
    if volume_info is not None:
        return volume_info(root)
    fs_buf = ctypes.create_unicode_buffer(64)
    flags = ctypes.c_uint32()
    kernel32 = getattr(ctypes, "windll", None)
    if kernel32 is None:
        return None
    ok = kernel32.kernel32.GetVolumeInformationW(
        root, None, 0, None, None, ctypes.byref(flags), fs_buf, len(fs_buf),
    )
    return fs_buf.value or None if ok else None


def inspect_windows_storage(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    filesystem_probe: Callable[[Path], str | None] | None = None,
) -> list[dict[str, str]]:
    """Return read-only Windows Dev Drive advisories for Copilot state/cache dirs."""
    plat = sys.platform if platform is None else platform
    if plat != "win32":
        return []
    probe = volume_filesystem if filesystem_probe is None else filesystem_probe
    targets = (
        (
            "copilot-home-not-dev-drive",
            "COPILOT_HOME",
            effective_copilot_home(env, home=home),
        ),
        (
            "copilot-cache-not-dev-drive",
            "COPILOT_CACHE_HOME",
            effective_copilot_cache_home(env, home=home, platform=plat),
        ),
    )
    advisories: list[dict[str, str]] = []
    for code, env_var, target in targets:
        try:
            fs = probe(target)
        except OSError:
            fs = None
        if not fs or fs.upper() == "REFS":
            continue
        advisories.append({
            "code": code,
            "env_var": env_var,
            "path": str(target),
            "filesystem": fs,
            "message": (
                f"{env_var} ({target}) is on {fs}, not a Windows Dev Drive (ReFS); "
                f"consider moving {env_var} to a Dev Drive to reduce Defender I/O overhead."
            ),
        })
    return advisories
