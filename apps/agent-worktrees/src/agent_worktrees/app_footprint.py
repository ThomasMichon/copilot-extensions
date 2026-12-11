"""Installation-local paths for Worktrees running from a standalone app slot."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path, PurePath, PureWindowsPath
import re
import stat
import sys
from typing import TypeVar

_PathT = TypeVar("_PathT", bound=PurePath)


def strip_extended_prefix(path: _PathT) -> _PathT:
    """Remove Windows ``\\?\\`` / ``\\?\\UNC\\`` extended prefixes for URI and display use."""
    if not isinstance(path, PureWindowsPath):
        return path
    value = str(path)
    if not value.startswith("\\\\?\\"):
        return path
    if value[:8].casefold() == "\\\\?\\unc\\":
        return type(path)("\\\\" + value[8:])
    if len(value) >= 6 and value[5] == ":":
        return type(path)(value[4:])
    return path


def normalize_short_windows_path(raw: str, *, is_dir: bool = False) -> str:
    """Strip ``\\?\\`` when the plain path is under MAX_PATH and points to the same entry."""
    if os.name != "nt" or not raw.startswith("\\\\?\\"):
        return raw
    plain = str(strip_extended_prefix(Path(raw)))
    exists = os.path.isdir(plain) if is_dir else os.path.isfile(plain)
    if plain != raw and len(plain) < 248 and exists and os.path.samefile(plain, raw):
        return plain
    return raw


def sqlite_file_uri(
    path: Path | PureWindowsPath, query: str = "", *, resolve: bool = True,
) -> str:
    """Build a SQLite ``file:`` URI without a Windows ``\\?\\`` or host authority."""
    target: Path | PureWindowsPath
    if isinstance(path, Path):
        target = path.resolve() if resolve else path.absolute()
    else:
        target = path
    clean = strip_extended_prefix(target)
    uri = clean.as_uri()
    if uri.startswith("file://") and not uri.startswith("file:///"):
        # SQLite rejects non-empty authorities like file://server/share; use empty authority.
        uri = "file:////" + uri[len("file://"):]
    return f"{uri}?{query}" if query else uri


def _ordinary(path: Path, *, directory: bool, missing: bool = False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if missing:
            return
        raise
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"Worktrees footprint requires an ordinary path: {path.name}")


def _require_opt_in(profile: Path) -> None:
    directory = profile / ".copilot-extensions"
    path = directory / "install-footprint"
    try:
        _ordinary(directory, directory=True)
        _ordinary(path, directory=False)
        with path.open("rb") as stream:
            value = stream.read(9)
    except FileNotFoundError:
        value = b"legacy"
    if value in (b"new", b"new\n", b"new\r\n"):
        return
    if value in (b"legacy", b"legacy\n", b"legacy\r\n"):
        raise ValueError("New Worktrees slot is not enabled; use the legacy installation or opt in")
    raise ValueError("Invalid Worktrees footprint selector")


@dataclass(frozen=True)
class Layout:
    root: Path

    @property
    def suite(self) -> Path:
        return self.root.parent.parent

    @property
    def registry(self) -> Path:
        path = self.suite / "registry"
        _ordinary(path, directory=True, missing=True)
        return path

    @property
    def state(self) -> Path:
        path = self.root / "state"
        _ordinary(path, directory=True, missing=True)
        return path

    @property
    def commands(self) -> Path:
        path = self.root / "bin"
        _ordinary(path, directory=True, missing=True)
        return path

    def project(self, name: str) -> Path:
        if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", name)
                or name.endswith(".") or re.match(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(\.|$)", name)):
            raise ValueError("Invalid Worktrees footprint project name")
        base = self.suite / "repos"
        _ordinary(base, directory=True, missing=True)
        _ordinary(base / name, directory=True, missing=True)
        return base / name


@lru_cache(maxsize=1)
def _capture(prefix: str, origin: str, profile: str) -> Layout | None:
    env = Path(prefix)
    slot = env.parent
    root = slot.parent.parent
    if (env.name != ".venv" or slot.parent.name != "versions"
            or root.name != "agent-worktrees" or root.parent.name != "apps"):
        return None
    if not env.is_absolute() or not Path(profile).is_absolute():
        raise ValueError("Worktrees application and user profile must be absolute")
    for path in (root.parent.parent, root.parent, root, slot.parent, slot, env):
        _ordinary(path, directory=True)
    origin_resolved = strip_extended_prefix(Path(origin).resolve(strict=True))
    env_resolved = strip_extended_prefix(env.resolve(strict=True))
    if not origin_resolved.is_relative_to(env_resolved):
        raise ValueError("Worktrees code is outside the running application environment")
    _require_opt_in(Path(profile))
    _ordinary(slot / "application.json", directory=False)
    return Layout(Path(normalize_short_windows_path(str(root), is_dir=True)))


def current() -> Layout | None:
    """Keep the incoming invocation on its own footprint, including after selection changes."""
    app = _capture(sys.prefix, __file__, os.environ.get("USERPROFILE" if os.name == "nt" else "HOME", ""))
    if app is not None and os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip():
        raise ValueError("Worktrees app slot cannot act on a marketplace cell's installation context")
    return app


def source_application_root() -> Path | None:
    """Physical root for source applications, including the original marketplace owner."""
    environment = Path(sys.prefix).resolve()
    slot = environment.parent
    if (environment.name == ".venv" and slot.parent.name == "versions"
            and (slot / "application.json").is_file()):
        return slot.parent.parent
    return None


def projection_path(runtime_home: Path) -> Path:
    app = current()
    root = app.state if app is not None and runtime_home == app.root else runtime_home
    return root / "worktrees-current.sqlite3"
