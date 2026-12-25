"""Trust boundary for OS directories excluded from read-only scheduler inventory."""

from __future__ import annotations

import os
from pathlib import Path
import stat

from .scheduler_retirement import RetirementRefused

_OS_UNIT_PATHS = frozenset(
    Path(prefix) / scope
    for prefix in (
        "/etc/systemd", "/run/systemd", "/usr/local/lib/systemd", "/usr/lib/systemd",
        "/lib/systemd",
    )
    for scope in ("system", "user")
) | {Path(path) for path in (
    "/etc/xdg/systemd/user", "/usr/local/share/systemd/user", "/usr/share/systemd/user",
)}


def require_trusted_os_unit_path(root: Path) -> None:
    """Check path metadata, without scanning units or traversing an unchecked link."""
    seen: set[Path] = set()
    while root in _OS_UNIT_PATHS and root not in seen:
        seen.add(root)
        chain = (*reversed(root.parents), root)
        for index, path in enumerate(chain):
            try:
                info = path.lstat()
            except FileNotFoundError:
                return  # All existing ancestors were protected.
            if info.st_uid != 0:
                raise RetirementRefused(f"OS unit path is not root-owned: {path}")
            if stat.S_ISLNK(info.st_mode):
                target = path.readlink()
                parts = target.parts
                if not target.is_absolute():
                    while parts and parts[0] == "..":
                        parts = parts[1:]
                    target = path.parent / target
                # Collapsing an interior '..' could conceal a symlink hop.
                if ".." in parts:
                    raise RetirementRefused(f"OS unit path link has an untrusted target: {path}")
                root = Path(os.path.normpath(target)).joinpath(
                    *(part.name for part in chain[index + 1:])
                )
                break
            if not stat.S_ISDIR(info.st_mode) or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                raise RetirementRefused(f"OS unit path is not a protected directory: {path}")
        else:
            return
    raise RetirementRefused(f"OS unit path link has an untrusted target or cycle: {root}")


def inventory_search_paths(
    roots: tuple[str, ...], directory: Path,
) -> tuple[tuple[str, ...], tuple[Path, ...]]:
    local: list[str] = []
    excluded: list[Path] = []
    for entry in dict.fromkeys(roots):
        path = Path(entry)
        if entry == str(path) and path != directory and path in _OS_UNIT_PATHS:
            require_trusted_os_unit_path(path)
            excluded.append(path)
        else:
            local.append(entry)
    return tuple(local), tuple(excluded)
