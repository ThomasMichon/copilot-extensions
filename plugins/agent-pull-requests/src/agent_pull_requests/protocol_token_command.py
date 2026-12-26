"""Execution-environment helper resolution for standalone PR token commands.

Mirrors the execution-environment boundary checks used by ``agent-worktrees`` so
standalone ``agent-pull-requests`` invocations resolve scoped helpers in the
environment that will call the provider and refuse mismatched host/guest
runtime marker context before pushing.
"""

from __future__ import annotations

import inspect
import os
import re
import shlex
import shutil
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .protocol_errors import ProtocolError

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_WINDOWS_UNC_RE = re.compile(r"^\\\\")
_POSIX_ONLY_RE = re.compile(r"^/(?!/)(?!\\)")
_WINDOWS_PATH_TOKEN_RE = re.compile(
    r'''"(?P<dqpath>(?:[A-Za-z]:[\\/]|\\\\[?.A-Za-z0-9_-])[^"`\r\n]+)"'''
    r"""|'(?P<sqpath>(?:[A-Za-z]:[\\/]|\\\\[?.A-Za-z0-9_-])[^'`\r\n]+)'"""
    r"""|(?P<upath>(?:[A-Za-z]:[\\/]|\\\\[?.A-Za-z0-9_-])[^\s'"`<>|;()]+)"""
)
_SHELL_VAR_SPLIT_RE = re.compile(r"(\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\}))")
_MISMATCHED_RUNTIME_ENV_VARS: frozenset[str] = frozenset({
    "AGENT_RT_ROOT",
    "AGENT_VAULT_HOME",
    "AGENT_VAULT_CONFIG",
    "AGENT_VAULT_CACHE_DIR",
    "AGENT_VAULT_RUN_DIR",
    "AGENT_VAULT_CORE_RUN_DIR",
    "AGENT_VAULT_SOCKET",
    "AGENT_VAULT_PID",
    "AGENT_VAULT_LOG",
    "AGENT_VAULT_TOKEN_CACHE_DIR",
    "AGENT_HOME",
    "AGENT_WORKTREES_HOME",
    "AGENT_PULL_REQUESTS_HOME",
    "COPILOT_EXTENSIONS_DURABLE_HOME",
    "GH_CONFIG_DIR",
})
_MARKER_FILES = frozenset({"current-version", "last-known-good"})
_WINDOWS_ONLY_SUFFIXES = frozenset({".ps1", ".cmd", ".bat"})
_APP_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
_TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def is_windows_form_path(value: str) -> bool:
    stripped = (value or "").strip()
    return bool(_WINDOWS_DRIVE_RE.match(stripped) or _WINDOWS_UNC_RE.match(stripped))


def is_posix_only_path(value: str) -> bool:
    stripped = (value or "").strip()
    return bool(_POSIX_ONLY_RE.match(stripped))


def _effective_posix_home(env: Mapping[str, str], home: Path | None) -> Path:
    if home is not None:
        return home
    raw_home = (env.get("HOME") or "").strip()
    if raw_home and not is_windows_form_path(raw_home):
        return Path(raw_home)
    return Path.home()


def _install_footprint(home: Path) -> str | None:
    selector = home / ".copilot-extensions" / "install-footprint"
    try:
        info = selector.lstat()
    except FileNotFoundError:
        return "legacy"
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > 64:
        return None
    try:
        raw = selector.read_bytes()
    except OSError:
        return None
    if raw in (b"new", b"new\n", b"new\r\n"):
        return "new"
    if raw in (b"legacy", b"legacy\n", b"legacy\r\n"):
        return "legacy"
    return None


def _read_valid_marker(root: Path, marker_name: str) -> str | None:
    marker = root / marker_name
    try:
        if marker.is_symlink() or not marker.is_file():
            return None
        version = marker.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    if (
        not version
        or version in (".", "..")
        or "/" in version
        or "\\" in version
        or any(ord(ch) < 32 for ch in version)
    ):
        return None
    versions = root / "versions"
    slot = versions / version
    try:
        if slot.is_symlink() or not slot.is_dir():
            return None
        if not slot.resolve(strict=True).is_relative_to(versions.resolve(strict=True)):
            return None
    except OSError:
        return None
    return version


def _resolve_local_app_root(app: str, home: Path) -> Path | None:
    if not _APP_NAME_RE.fullmatch(app):
        return None
    footprint = _install_footprint(home)
    if footprint == "new":
        candidates = [home / ".copilot-extensions" / "apps" / app, home / f".{app}"]
    elif footprint == "legacy":
        candidates = [home / f".{app}", home / ".copilot-extensions" / "apps" / app]
    else:
        return None
    for root in candidates:
        if _read_valid_marker(root, "current-version") or _read_valid_marker(root, "last-known-good"):
            return root
    return None


def _map_app_tail(app: str, tail: list[str], home: Path) -> str | None:
    local_root = _resolve_local_app_root(app, home)
    if local_root is None:
        return None
    if not tail:
        return local_root.as_posix()
    first = tail[0].lower()
    if len(tail) == 1 and first in _MARKER_FILES:
        if _read_valid_marker(local_root, tail[0]) is None:
            return None
        return (local_root / tail[0]).as_posix()
    if first == "bin" and len(tail) == 2:
        leaf = tail[1]
        suffix = Path(leaf).suffix.lower()
        if suffix in _WINDOWS_ONLY_SUFFIXES:
            return None
        tool = leaf[:-4] if suffix == ".exe" else leaf
        if not _TOOL_NAME_RE.fullmatch(tool):
            return None
        candidate = local_root / "bin" / tool
        return candidate.as_posix() if candidate.is_file() else None
    if first == "versions":
        mapped: list[str] = ["versions"]
        for segment in tail[1:]:
            lower = segment.lower()
            if Path(segment).suffix.lower() in _WINDOWS_ONLY_SUFFIXES:
                return None
            if lower == "scripts":
                mapped.append("bin")
            elif lower.endswith(".exe"):
                mapped.append(segment[:-4])
            else:
                mapped.append(segment)
        return (local_root / Path(*mapped)).as_posix()
    return None


def _resolve_windows_path_for_posix(raw_path: str, home: Path, env: Mapping[str, str]) -> str | None:
    if not _WINDOWS_DRIVE_RE.match(raw_path):
        return None
    parts = [part for part in raw_path.replace("\\", "/").split("/") if part]
    if len(parts) < 2:
        return None
    rel_parts = parts[1:]
    if not rel_parts or any(part in (".", "..") for part in rel_parts):
        return None
    lower_parts = [part.lower() for part in rel_parts]
    for idx in range(len(lower_parts) - 2):
        if lower_parts[idx] == ".copilot-extensions" and lower_parts[idx + 1] == "apps":
            return _map_app_tail(rel_parts[idx + 2], rel_parts[idx + 3 :], home)
    for idx in range(len(lower_parts) - 2):
        if lower_parts[idx] == ".local" and lower_parts[idx + 1] == "bin" and idx + 2 == len(rel_parts) - 1:
            leaf = rel_parts[idx + 2]
            suffix = Path(leaf).suffix.lower()
            if suffix in _WINDOWS_ONLY_SUFFIXES:
                return None
            tool = leaf[:-4] if suffix == ".exe" else leaf
            if not _TOOL_NAME_RE.fullmatch(tool):
                return None
            local_bin = home / ".local" / "bin" / tool
            if local_bin.is_file():
                return local_bin.as_posix()
            found = shutil.which(tool, path=env.get("PATH"))
            if found and not is_windows_form_path(found):
                return Path(found).as_posix()
            return None
    for idx in range(len(lower_parts) - 1):
        seg = rel_parts[idx]
        if seg != ".local" and seg.startswith(".") and len(seg) > 1 and _APP_NAME_RE.fullmatch(seg[1:]):
            if lower_parts[idx + 1] in _MARKER_FILES or lower_parts[idx + 1] in ("versions", "bin", "scripts"):
                return _map_app_tail(seg[1:], rel_parts[idx + 1 :], home)
    return None


def _format_posix_path(resolved: str, quote: str) -> str:
    if quote:
        return f"{quote}{resolved}{quote}"
    if "$" not in resolved:
        return shlex.quote(resolved)
    parts = _SHELL_VAR_SPLIT_RE.split(resolved)
    formatted: list[str] = []
    for idx, part in enumerate(parts):
        if not part:
            continue
        if idx % 2 == 1:
            formatted.append(f'"{part}"')
        else:
            formatted.append(shlex.quote(part))
    return "".join(formatted)


def resolve_token_command(
    command: str,
    *,
    env: Mapping[str, str] | None = None,
    execution_os: str | None = None,
    home: Path | None = None,
) -> tuple[str, dict[str, str]]:
    """Resolve *command* and child env for *execution_os*, refusing mismatched context."""
    target_os = execution_os or os.name
    helper_env = dict(os.environ if env is None else env)
    context = (helper_env.get("COPILOT_EXTENSIONS_CONTEXT") or "").strip()
    if target_os == "posix":
        if context and is_windows_form_path(context):
            raise ProtocolError(
                "credential helper runtime context uses a Windows-form path in a POSIX "
                "execution environment; resolve the scoped helper in the target environment",
                transient=False,
            )
        for key in _MISMATCHED_RUNTIME_ENV_VARS:
            value = helper_env.get(key)
            if value and is_windows_form_path(value):
                helper_env.pop(key, None)
        userprofile = (helper_env.get("USERPROFILE") or "").strip()
        if userprofile and is_windows_form_path(userprofile):
            helper_env.pop("USERPROFILE", None)
    elif target_os == "nt":
        if context and is_posix_only_path(context):
            raise ProtocolError(
                "credential helper runtime context uses a POSIX path in a Windows "
                "execution environment; resolve the scoped helper in the target environment",
                transient=False,
            )

    stripped = command.strip()
    if not stripped:
        return "", helper_env

    if target_os == "posix":
        matches = list(_WINDOWS_PATH_TOKEN_RE.finditer(stripped))
        if not matches:
            return stripped, helper_env
        posix_home = _effective_posix_home(helper_env, home)
        rebuilt: list[str] = []
        cursor = 0
        for match in matches:
            rebuilt.append(stripped[cursor : match.start()])
            if match.group("dqpath") is not None:
                quote, raw_path = '"', match.group("dqpath")
            elif match.group("sqpath") is not None:
                quote, raw_path = "'", match.group("sqpath")
            else:
                quote, raw_path = "", match.group("upath")
            resolved = _resolve_windows_path_for_posix(raw_path, posix_home, helper_env)
            if resolved is None:
                raise ProtocolError(
                    "credential helper command references an unreadable Windows-form path "
                    "or runtime marker in a POSIX execution environment; resolve the scoped "
                    "helper in the target environment before pushing",
                    transient=False,
                )
            rebuilt.append(_format_posix_path(resolved, quote))
            cursor = match.end()
        rebuilt.append(stripped[cursor:])
        return "".join(rebuilt), helper_env

    if target_os == "nt":
        first = stripped.split(None, 1)[0].strip("'\"")
        if is_posix_only_path(first) and not Path(first).exists():
            raise ProtocolError(
                "credential helper command references a POSIX-only path in a Windows "
                "execution environment; resolve the scoped helper in the target environment",
                transient=False,
            )

    return stripped, helper_env


def preflight_driver_token(driver: Any, config: Any) -> Any:
    """Resolve and return provider credentials before pushing when opening a PR."""
    token_command = (getattr(config, "token_command", "") or "").strip()
    if token_command:
        resolve_token_command(token_command)
    resolver = getattr(driver, "resolve_token", None)
    if callable(resolver):
        return resolver(config)
    return None


def create_pull_with_token(
    driver: Any,
    repo: str,
    *,
    head: str,
    base: str,
    title: str,
    body: str,
    draft: bool,
    config: Any,
    token: Any = None,
) -> dict[str, Any]:
    """Call ``driver.create_pull`` reusing a preflighted token when supported."""
    kwargs: dict[str, Any] = {
        "head": head, "base": base, "title": title, "body": body,
        "draft": draft, "config": config,
    }
    if token is not None:
        try:
            params = inspect.signature(driver.create_pull).parameters
            if "token" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                kwargs["token"] = token
        except (TypeError, ValueError):
            pass
    result: dict[str, Any] = driver.create_pull(repo, **kwargs)
    return result
