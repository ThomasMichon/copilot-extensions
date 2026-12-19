"""Canonical footprint-aware peer root resolution and headless process launching.

Every tool and shared library resolves peer installation/state roots and spawns
peer CLIs through this module so ``~/.copilot-extensions/install-footprint``
(``new`` -> ``~/.copilot-extensions/apps/<tool>`` + ``~/.copilot-extensions/registry``;
``legacy`` -> ``~/.<tool>``) is honored consistently from one place.
"""

from __future__ import annotations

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

_TOOL_NAME_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SLOT_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._+-]*")

TOOL_ENV_VARS: dict[str, tuple[str, ...]] = {
    "worktree-manager": ("WORKTREE_MANAGER_ROOT",),
    "agent-worktrees": ("AGENT_WORKTREES_ROOT", "AGENT_WORKTREES_HOME"),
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
    "agent-ssh": "agent_ssh",
    "agent-vault": "agent_vault",
}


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


def install_footprint(*, home: Path | None = None, env: Mapping[str, str] | None = None) -> str:
    """Read the profile's ``install-footprint`` selector (``new`` or ``legacy``)."""
    path = selector_path(home=home, env=env)
    try:
        info = path.lstat()
    except OSError:
        return FOOTPRINT_LEGACY
    if not stat.S_ISREG(info.st_mode):
        return FOOTPRINT_LEGACY
    try:
        text = path.read_text(encoding="utf-8", errors="strict").strip().lower()
    except (OSError, UnicodeDecodeError):
        return FOOTPRINT_LEGACY
    return FOOTPRINT_NEW if text == FOOTPRINT_NEW else FOOTPRINT_LEGACY


def suite_root(
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    prefix: str | os.PathLike[str] | None = None,
) -> Path:
    """Return the active ``.copilot-extensions`` suite root."""
    if home is None and env is None:
        running = running_suite_root(prefix=prefix)
        if running is not None:
            return running
    return _resolved_home(home, env) / SUITE_DIRNAME


def peer_root(
    tool: str,
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    respect_env: bool = True,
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
    if home is None and env is None:
        running = running_suite_root(prefix=prefix)
        if running is not None:
            return running / APPS_DIRNAME / name
    if install_footprint(home=home, env=env) == FOOTPRINT_NEW:
        return _resolved_home(home, env) / SUITE_DIRNAME / APPS_DIRNAME / name
    return _resolved_home(home, env) / f".{name}"


def peer_state_path(
    tool: str,
    *parts: str | os.PathLike[str],
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    respect_env: bool = True,
    prefix: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve a path inside *tool*'s active installation/state root."""
    return peer_root(
        tool, home=home, env=env, respect_env=respect_env, prefix=prefix,
    ).joinpath(*parts)


def registry_root(
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
    respect_env: bool = True,
    prefix: str | os.PathLike[str] | None = None,
) -> Path:
    """Resolve the shared Worktrees registry root (``<suite>/registry`` on ``new``)."""
    effective_env: Mapping[str, str] = os.environ if env is None else env
    if respect_env:
        override = effective_env.get("AGENT_WORKTREES_HOME", "").strip()
        if override:
            return Path(override).expanduser()
    if home is None and env is None:
        running = running_suite_root(prefix=prefix)
        if running is not None:
            return running / REGISTRY_DIRNAME
    if install_footprint(home=home, env=env) == FOOTPRINT_NEW:
        return _resolved_home(home, env) / SUITE_DIRNAME / REGISTRY_DIRNAME
    return _resolved_home(home, env) / ".agent-worktrees"


def _read_selector_version(marker: Path) -> str | None:
    try:
        info = marker.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    try:
        value = marker.read_text(encoding="utf-8-sig").strip()
    except (OSError, UnicodeError):
        return None
    if not value or _SLOT_VERSION_RE.fullmatch(value) is None or ".." in value:
        return None
    return value


def resolve_slot_python(root: Path, *, version: str | None = None) -> Path | None:
    """Return the selected version slot's Python executable under *root*, or ``None``."""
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
            if slot.is_symlink() or not slot.is_dir():
                continue
        except OSError:
            continue
        for rel in rel_paths:
            py = slot / rel
            if py.is_file():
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
