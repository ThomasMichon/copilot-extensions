"""Canonical footprint-aware peer root resolution and headless process launching.

Every tool and shared library resolves peer installation/state roots and spawns
peer CLIs through this module so ``~/.copilot-extensions/install-footprint``
(``new`` -> ``~/.copilot-extensions/apps/<tool>`` + ``~/.copilot-extensions/registry``;
``legacy`` -> ``~/.<tool>``) is honored consistently from one place.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

SUITE_DIRNAME = ".copilot-extensions"
APPS_DIRNAME = "apps"
REGISTRY_DIRNAME = "registry"
SELECTOR_FILENAME = "install-footprint"
FOOTPRINT_LEGACY = "legacy"
FOOTPRINT_NEW = "new"
_SELECTOR_MAX_BYTES = 64
_COMPLETE_MARKER = ".install-complete.json"
_MARKER_MAX_BYTES = 16384
_REPARSE_ATTR = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_TOOL_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SLOT_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]*")
_SELECTOR_TOKEN_RE = re.compile(r"(new|legacy)(?:\r?\n)?\Z")

TOOL_ENV_VARS: dict[str, tuple[str, ...]] = {
    "worktree-manager": ("WORKTREE_MANAGER_ROOT",),
    "agent-worktrees": ("AGENT_WORKTREES_ROOT",),
    "agent-bridge": ("AGENT_BRIDGE_INSTALL_DIR", "AGENT_BRIDGE_HOME"),
    "agent-dispatch": ("AGENT_DISPATCH_INSTALL_DIR", "AGENT_DISPATCH_HOME"),
    "agent-codespaces": ("AGENT_CODESPACES_HOME",),
    "agent-containers": ("AGENT_CONTAINERS_HOME",),
    "agent-index": ("AGENT_INDEX_HOME",),
    "agent-logger": ("AGENT_LOGGER_HOME",),
    "agent-machines": ("AGENT_MACHINES_HOME",),
    "agent-mcp": ("AGENT_MCP_INSTALL_DIR", "AGENT_MCP_HOME"),
    "agent-pull-requests": ("AGENT_PULL_REQUESTS_HOME",),
    "agent-ssh": ("AGENT_SSH_HOME",),
    "agent-vault": ("AGENT_VAULT_HOME",),
}

TOOL_MODULES: dict[str, str] = {
    "worktree-manager": "worktree_manager",
    "agent-worktrees": "agent_worktrees",
    "agent-bridge": "agent_bridge",
    "agent-dispatch": "agent_dispatch",
    "agent-codespaces": "agent_codespaces",
    "agent-containers": "agent_containers",
    "agent-index": "agent_index",
    "agent-logger": "agent_logger",
    "agent-machines": "agent_machines",
    "agent-mcp": "agent_mcp",
    "agent-pull-requests": "agent_pull_requests",
    "agent-remote-driver": "agent_remote_driver_app",
    "agent-ssh": "agent_ssh",
    "agent-vault": "agent_vault",
}

# Footprint migration intentionally retains SSH carriers in their legacy roots.
_LEGACY_RETAINED_TOOLS: frozenset[str] = frozenset({"agent-ssh", "agent-ssh-service"})


def _resolved_home(home: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    if home is not None:
        return Path(home)
    if env is not None:
        raw = (env.get("USERPROFILE") if os.name == "nt" else None) or env.get("HOME")
        if raw:
            return Path(raw).expanduser()
    return Path.home()


def _validate_tool_name(tool: str) -> str:
    if not isinstance(tool, str) or _TOOL_NAME_RE.fullmatch(tool) is None:
        raise ValueError(f"Invalid copilot-extensions tool name: {tool!r}")
    return tool


def selector_path(*, home: Path | None = None, env: Mapping[str, str] | None = None) -> Path:
    """Return ``<home>/.copilot-extensions/install-footprint``."""
    return _resolved_home(home, env) / SUITE_DIRNAME / SELECTOR_FILENAME


def running_suite_root(*, prefix: str | os.PathLike[str] | None = None) -> Path | None:
    """Return ``<suite>`` when running inside ``<suite>/apps/<app>/versions/<v>/.venv``."""
    environment = Path(sys.prefix if prefix is None else prefix)
    slot = environment.parent
    app_root = slot.parent.parent
    apps_dir = app_root.parent
    if (
        environment.name == ".venv"
        and slot.parent.name == "versions"
        and apps_dir.name == APPS_DIRNAME
        and _TOOL_NAME_RE.fullmatch(app_root.name) is not None
    ):
        return apps_dir.parent
    return None


def _is_stat_reparse(info: os.stat_result) -> bool:
    tag: Any = getattr(info, "st_reparse_tag", 0)
    attrs: Any = getattr(info, "st_file_attributes", 0)
    return bool(tag) or bool(int(attrs) & _REPARSE_ATTR)


def _is_link_or_reparse(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return True
    return stat.S_ISLNK(info.st_mode) or _is_stat_reparse(info)


def _same_path(left: Path, right: Path) -> bool:
    try:
        return os.path.normcase(str(left.resolve())) == os.path.normcase(str(right.resolve()))
    except OSError:
        return os.path.normcase(os.path.abspath(str(left))) == os.path.normcase(os.path.abspath(str(right)))


def _scoped_suite_root(*, home: Path | None, env: Mapping[str, str] | None, prefix: str | os.PathLike[str] | None) -> Path | None:
    """Return an explicitly scoped suite root outside the profile's default ``~/.copilot-extensions``."""
    if home is not None or env is not None:
        return None
    running = running_suite_root(prefix=prefix)
    if running is None:
        return None
    profile_suite = _resolved_home(None, None) / SUITE_DIRNAME
    if _same_path(running, profile_suite):
        return None
    return running


def read_install_footprint_selector(
    *, home: Path | None = None, env: Mapping[str, str] | None = None,
) -> str:
    """Return exact selector state: ``'new'``, ``'legacy'``, ``'absent'``, or ``'invalid'``."""
    path = selector_path(home=home, env=env)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "absent"
    except OSError:
        return "invalid"
    if (
        not stat.S_ISREG(info.st_mode)
        or _is_stat_reparse(info)
        or info.st_size > _SELECTOR_MAX_BYTES
    ):
        return "invalid"
    try:
        with path.open("rb") as stream:
            raw = stream.read(_SELECTOR_MAX_BYTES + 1)
    except OSError:
        return "invalid"
    if len(raw) > _SELECTOR_MAX_BYTES:
        return "invalid"
    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return "invalid"
    match = _SELECTOR_TOKEN_RE.fullmatch(text)
    if match is None:
        return "invalid"
    return match.group(1)


def install_footprint(
    *, home: Path | None = None, env: Mapping[str, str] | None = None, strict: bool = False,
) -> str:
    """Read the profile's ``install-footprint`` selector (``new`` or ``legacy``).

    When *strict* is True, an unreadable or malformed selector raises
    ``ValueError`` instead of degrading to ``legacy``.
    """
    state = read_install_footprint_selector(home=home, env=env)
    if state == "invalid" and strict:
        raise ValueError(f"Invalid install-footprint selector: {selector_path(home=home, env=env)}")
    return FOOTPRINT_NEW if state == FOOTPRINT_NEW else FOOTPRINT_LEGACY


def suite_root(
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    prefix: str | os.PathLike[str] | None = None,
) -> Path:
    """Return the active ``.copilot-extensions`` suite root."""
    scoped = _scoped_suite_root(home=home, env=env, prefix=prefix)
    if scoped is not None:
        return scoped
    return _resolved_home(home, env) / SUITE_DIRNAME


def peer_root(
    tool: str,
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    respect_env: bool = True,
    strict: bool = False,
    prefix: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve *tool*'s active installation/state root honoring ``install-footprint``."""
    name = _validate_tool_name(tool)
    effective_env: Mapping[str, str] = os.environ if env is None else env
    if respect_env:
        for var in TOOL_ENV_VARS.get(name, ()):
            override = effective_env.get(var, "").strip()
            if override:
                return Path(override).expanduser()
    if name in _LEGACY_RETAINED_TOOLS:
        return _resolved_home(home, env) / f".{name}"
    scoped = _scoped_suite_root(home=home, env=env, prefix=prefix)
    if scoped is not None:
        return scoped / APPS_DIRNAME / name
    if install_footprint(home=home, env=env, strict=strict) == FOOTPRINT_NEW:
        return _resolved_home(home, env) / SUITE_DIRNAME / APPS_DIRNAME / name
    return _resolved_home(home, env) / f".{name}"


def peer_state_path(
    tool: str,
    *parts: str | os.PathLike[str],
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    respect_env: bool = True,
    strict: bool = False,
    prefix: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve a path inside *tool*'s active installation/state root."""
    return peer_root(
        tool, home=home, env=env, respect_env=respect_env, strict=strict, prefix=prefix,
    ).joinpath(*parts)


def registry_root(
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    respect_env: bool = True,
    strict: bool = False,
    prefix: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve the shared Worktrees registry root (``<suite>/registry`` on ``new``)."""
    effective_env: Mapping[str, str] = os.environ if env is None else env
    if respect_env:
        override = effective_env.get("AGENT_WORKTREES_HOME", "").strip()
        if override:
            return Path(override).expanduser()
    scoped = _scoped_suite_root(home=home, env=env, prefix=prefix)
    if scoped is not None:
        return scoped / REGISTRY_DIRNAME
    if install_footprint(home=home, env=env, strict=strict) == FOOTPRINT_NEW:
        return _resolved_home(home, env) / SUITE_DIRNAME / REGISTRY_DIRNAME
    return _resolved_home(home, env) / ".agent-worktrees"


def _read_bounded_delete_shared(path: Path, limit: int) -> bytes:
    """Read up to *limit* + 1 bytes while sharing Windows deletes with concurrent installers."""
    if sys.platform != "win32":
        with path.open("rb") as stream:
            return stream.read(limit + 1)
    import ctypes
    from ctypes import wintypes
    import msvcrt

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(path), 0x80000000, 0x7, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(handle)
        raise
    try:
        stream = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with stream:
        return stream.read(limit + 1)


def _read_selector_version(marker: Path) -> str | None:
    try:
        info = marker.lstat()
    except OSError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or _is_stat_reparse(info)
        or info.st_size > 256
    ):
        return None
    try:
        raw = _read_bounded_delete_shared(marker, 256)
        if len(raw) > 256:
            return None
        value = raw.decode("utf-8-sig").strip()
    except (OSError, UnicodeError):
        return None
    if not value or _SLOT_VERSION_RE.fullmatch(value) is None or ".." in value:
        return None
    return value


def _unique_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate JSON field: {key}")
        out[key] = value
    return out


def _slot_is_complete(slot: Path, version: str) -> bool:
    marker = slot / _COMPLETE_MARKER
    try:
        info = marker.lstat()
    except OSError:
        return False
    if (
        not stat.S_ISREG(info.st_mode)
        or _is_stat_reparse(info)
        or info.st_size > _MARKER_MAX_BYTES
    ):
        return False
    try:
        with marker.open("rb") as stream:
            raw = stream.read(_MARKER_MAX_BYTES + 1)
        if len(raw) > _MARKER_MAX_BYTES:
            return False
        data = json.loads(raw.decode("utf-8", errors="strict"), object_pairs_hook=_unique_object_pairs)
    except (OSError, UnicodeError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    allowed = {"version", "completed_at", "pid", "payload_hash"}
    required = {"version", "completed_at", "pid"}
    if not required.issubset(data) or not set(data).issubset(allowed):
        return False
    if not isinstance(data["version"], str) or data["version"] != version:
        return False
    if not isinstance(data["completed_at"], str):
        return False
    if not isinstance(data["pid"], int) or isinstance(data["pid"], bool) or data["pid"] < 0:
        return False
    if "payload_hash" in data and not isinstance(data["payload_hash"], str):
        return False
    return True


def resolve_slot_python(root: Path, *, version: str | None = None) -> Path | None:
    """Return the selected completed version slot's Python executable under *root*, or ``None``.

    Always honors only explicit ``current-version`` / ``last-known-good`` markers
    (or the explicitly requested *version*) with a valid ``.install-complete.json``
    marker so every consumer gets identical resolution regardless of sys.path.
    """
    candidates: list[str] = []
    if version is not None:
        if _SLOT_VERSION_RE.fullmatch(version) is None or ".." in version:
            return None
        candidates.append(version)
    else:
        for marker_name in ("current-version", "last-known-good"):
            selected = _read_selector_version(root / marker_name)
            if selected is not None and selected not in candidates:
                candidates.append(selected)
    rel_paths = (
        (Path(".venv") / "Scripts" / "python.exe", Path("Scripts") / "python.exe")
        if os.name == "nt"
        else (Path(".venv") / "bin" / "python", Path("bin") / "python")
    )
    versions_dir = root / "versions"
    for candidate in candidates:
        slot = versions_dir / candidate
        try:
            if _is_link_or_reparse(slot) or not slot.is_dir():
                continue
        except OSError:
            continue
        if not _slot_is_complete(slot, candidate):
            continue
        nested = slot / ".venv"
        if nested.exists() and _is_link_or_reparse(nested):
            continue
        for rel in rel_paths:
            py = slot / rel
            if py.is_file() and (os.name == "nt" or os.access(py, os.X_OK)):
                return py
    return None


def resolve_peer_command(
    tool: str,
    *,
    module: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    respect_env: bool = True,
    isolated: bool = True,
    prefix: str | os.PathLike[str] | None = None,
) -> list[str] | None:
    """Resolve an executable Python argv prefix for *tool*'s active footprint slot."""
    name = _validate_tool_name(tool)
    mod = module or TOOL_MODULES.get(name) or name.replace("-", "_")
    root = peer_root(name, home=home, env=env, respect_env=respect_env, prefix=prefix)
    py = resolve_slot_python(root)
    if py is None:
        return None
    slot = py.parent.parent.parent if py.parent.parent.name == ".venv" else py.parent.parent
    bootstrap = slot / ".runtime-bootstrap" / "runtime_launcher.py"
    if bootstrap.is_file() and not _is_link_or_reparse(bootstrap):
        return [str(py), *(["-I"] if isolated else []), "-S", "-X", "utf8", "-B", str(bootstrap), "-m", mod]
    return [str(py), *(["-I"] if isolated else []), "-X", "utf8", "-B", "-m", mod]


def launch_peer(
    tool: str,
    args: Sequence[str],
    *,
    module: str | None = None,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    respect_env: bool = True,
    isolated: bool = True,
    cwd: str | os.PathLike[str] | None = None,
    timeout: float | None = None,
    capture_output: bool = False,
    text: bool = True,
    check: bool = False,
    prefix: str | os.PathLike[str] | None = None,
) -> subprocess.CompletedProcess[Any]:
    """Run *tool* headlessly from its active footprint slot."""
    from . import no_window_kwargs

    argv_prefix = resolve_peer_command(
        tool, module=module, home=home, env=env,
        respect_env=respect_env, isolated=isolated, prefix=prefix,
    )
    if argv_prefix is None:
        raise FileNotFoundError(f"No installed runtime slot found for {tool!r}")
    run_env = dict(os.environ) if env is None else dict(env)
    if not respect_env:
        name = _validate_tool_name(tool)
        for var in TOOL_ENV_VARS.get(name, ()):
            run_env.pop(var, None)
    return subprocess.run(  # noqa: S603
        [*argv_prefix, *args],
        cwd=cwd,
        env=run_env,
        timeout=timeout,
        capture_output=capture_output,
        text=text,
        check=check,
        **no_window_kwargs(),
    )
