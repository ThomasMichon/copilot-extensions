"""Installation-local paths for Worktrees running from a standalone app slot."""
from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import os
from pathlib import Path
import re
import stat
import sys

from .footprint_guard import OVERRIDE, stale_legacy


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
    if not Path(origin).resolve(strict=True).is_relative_to(env.resolve(strict=True)):
        raise ValueError("Worktrees code is outside the running application environment")
    _require_opt_in(Path(profile))
    _ordinary(slot / "application.json", directory=False)
    return Layout(root)


def current() -> Layout | None:
    """Keep the incoming invocation on its own footprint, including after selection changes."""
    profile = os.environ.get("USERPROFILE" if os.name == "nt" else "HOME", "")
    app = _capture(sys.prefix, __file__, profile)
    if app is None and (stale := stale_legacy(sys.prefix, profile, os.environ.get(OVERRIDE, ""))):
        raise ValueError(stale)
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
