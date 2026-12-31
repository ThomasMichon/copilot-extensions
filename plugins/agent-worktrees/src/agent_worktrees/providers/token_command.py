"""Execution-environment resolution and pre-push validation for PR token commands.

Ensures a scoped credential helper runs in the execution environment that will
call the provider, rejects mismatched host/guest runtime context before pushing,
and keeps filesystem paths and credential material private in diagnostics.
"""

from __future__ import annotations

import contextvars
import os
import re
import shlex
import shutil
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_WINDOWS_UNC_RE = re.compile(r"^\\\\")
_POSIX_ONLY_RE = re.compile(r"^/(?!/)(?!\\)")

# Tokens resembling Windows drive or UNC/extended paths embedded in a POSIX shell command.
# Double- and single-quoted tokens stop only at their matching delimiter (allowing spaces
# and the opposing quote character, e.g. "C:\Users\O'Connor\.agent-vault\current-version").
_WINDOWS_PATH_TOKEN_RE = re.compile(
    r'''"(?P<dqpath>(?:[A-Za-z]:[\\/]|\\\\[?.A-Za-z0-9_-])[^"`\r\n]+)"'''
    r"""|'(?P<sqpath>(?:[A-Za-z]:[\\/]|\\\\[?.A-Za-z0-9_-])[^'`\r\n]+)'"""
    r"""|(?P<upath>(?:[A-Za-z]:[\\/]|\\\\[?.A-Za-z0-9_-])[^\s'"`<>|;()]+)"""
)
_SHELL_VAR_SPLIT_RE = re.compile(r"(\$(?:[A-Za-z_][A-Za-z0-9_]*|\{[A-Za-z_][A-Za-z0-9_]*\}))")

# Private filesystem paths scrubbed from user-facing diagnostics.
# Quoted paths (including spaces and opposing quotes) are scrubbed first, followed by
# unquoted Windows and arbitrary absolute POSIX paths (excluding URLs via lookbehind).
_DIAGNOSTIC_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r'"(?:\\\\\?\\UNC\\|\\\\\?\\|\\\\wsl(?:\$|\.localhost)\\|\\\\[A-Za-z0-9._-]+\\|[A-Za-z]:[\\/])[^"\r\n]+?"'
        ),
        '"<path>"',
    ),
    (
        re.compile(
            r"'(?:\\\\\?\\UNC\\|\\\\\?\\|\\\\wsl(?:\$|\.localhost)\\|\\\\[A-Za-z0-9._-]+\\|[A-Za-z]:[\\/])[^'\r\n]+?'"
        ),
        "'<path>'",
    ),
    (
        re.compile(r'"(?:/[A-Za-z0-9._-]+(?:/[^"\r\n]*)+|~/[^"\r\n]+)"'),
        '"<path>"',
    ),
    (
        re.compile(r"'(?:/[A-Za-z0-9._-]+(?:/[^'\r\n]*)+|~/[^'\r\n]+)'"),
        "'<path>'",
    ),
    (
        re.compile(
            r"(?:\\\\\?\\UNC\\|\\\\\?\\|\\\\wsl(?:\$|\.localhost)\\|\\\\[A-Za-z0-9._-]+\\)[^\s'\"`<>|;(),]+"
        ),
        "<path>",
    ),
    (re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/][^\s'\"`<>|;(),]+"), "<path>"),
    (
        re.compile(r"(?<![A-Za-z0-9_.:/-])/[A-Za-z0-9._-]+(?:/[^\s'\"`<>|;(),]+)+"),
        "<path>",
    ),
    (re.compile(r"(?<![A-Za-z0-9_.:/-])~/[^\s'\"`<>|;(),]+"), "<path>"),
)

# One-shot context-local handoff so a token resolved during create_pr preflight is reused
# by _open_via_provider without executing the credential helper a second time.
_PREFLIGHT_TOKEN: contextvars.ContextVar[tuple[str, str, str] | None] = contextvars.ContextVar(
    "agent_worktrees_preflight_pr_token", default=None,
)

# Runtime-root and helper-path env vars that can leak from Windows into WSL
# (e.g. via WSLENV) and break POSIX marker resolution.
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
    """Return True when *value* is a Windows drive or UNC/extended path."""
    stripped = (value or "").strip()
    return bool(_WINDOWS_DRIVE_RE.match(stripped) or _WINDOWS_UNC_RE.match(stripped))


def is_posix_only_path(value: str) -> bool:
    """Return True when *value* is a POSIX absolute path without a Windows drive."""
    stripped = (value or "").strip()
    return bool(_POSIX_ONLY_RE.match(stripped))


def redact_private_paths(text: str) -> str:
    """Scrub Windows and POSIX filesystem paths from diagnostic messages."""
    out = text
    for pattern, replacement in _DIAGNOSTIC_PATH_PATTERNS:
        out = pattern.sub(replacement, out)
    return out


def _format_posix_path(resolved: str, quote: str) -> str:
    """Format a mapped POSIX path, preserving variable expansion when originally unquoted."""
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


def _context_mismatch_error(message: str) -> Any:
    from .base import ProviderError

    return ProviderError(
        message,
        transient=False,
        error_kind="token_command_context_mismatch",
        details={"exit_code": None, "stderr": ""},
    )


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
    candidates: list[Path] = []
    if footprint == "new":
        candidates.append(home / ".copilot-extensions" / "apps" / app)
        candidates.append(home / f".{app}")
    elif footprint == "legacy":
        candidates.append(home / f".{app}")
        candidates.append(home / ".copilot-extensions" / "apps" / app)
    else:
        return None
    for root in candidates:
        if _read_valid_marker(root, "current-version") or _read_valid_marker(root, "last-known-good"):
            return root
    return None


def _resolve_windows_path_for_posix(raw_path: str, home: Path, env: Mapping[str, str]) -> str | None:
    """Map a Windows-form runtime marker/app/binstub path to the local POSIX environment.

    Never converts to ``/mnt/<drive>/...`` (a Windows slot carries Windows executables
    and host-local state). Resolves strictly to a verified local POSIX runtime root
    or local POSIX binstub in the execution environment, or returns ``None``.
    """
    normalized = raw_path.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    if len(parts) < 2:
        return None
    # Strip leading drive ("C:") or UNC server/share prefix.
    if _WINDOWS_DRIVE_RE.match(raw_path):
        rel_parts = parts[1:]
    else:
        return None
    if not rel_parts or any(part in (".", "..") for part in rel_parts):
        return None

    lower_parts = [part.lower() for part in rel_parts]

    # Case 1: .../.copilot-extensions/apps/<app>[/<tail>...]
    for idx in range(len(lower_parts) - 2):
        if lower_parts[idx] == ".copilot-extensions" and lower_parts[idx + 1] == "apps":
            app = rel_parts[idx + 2]
            tail = rel_parts[idx + 3 :]
            return _map_app_tail(app, tail, home)

    # Case 2: .../.local/bin/<tool>[.exe]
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

    # Case 3: .../.<app>/<marker|versions|bin|scripts>[/<tail>...]
    for idx in range(len(lower_parts) - 1):
        seg = rel_parts[idx]
        if seg != ".local" and seg.startswith(".") and len(seg) > 1 and _APP_NAME_RE.fullmatch(seg[1:]):
            nxt = lower_parts[idx + 1]
            if nxt in _MARKER_FILES or nxt in ("versions", "bin", "scripts"):
                app = seg[1:]
                tail = rel_parts[idx + 1 :]
                return _map_app_tail(app, tail, home)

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
        if candidate.is_file():
            return candidate.as_posix()
        return None
    if first == "versions":
        # Re-anchor a Windows versions/<ver>/Scripts/<tool>.exe or versions/$ver/... path
        # only when it stays strictly within the verified local POSIX root.
        mapped_tail: list[str] = ["versions"]
        for segment in tail[1:]:
            lower = segment.lower()
            if Path(segment).suffix.lower() in _WINDOWS_ONLY_SUFFIXES:
                return None
            if lower == "scripts":
                mapped_tail.append("bin")
            elif lower.endswith(".exe"):
                mapped_tail.append(segment[:-4])
            else:
                mapped_tail.append(segment)
        return (local_root / Path(*mapped_tail)).as_posix()
    return None


def sanitize_helper_environment(
    env: Mapping[str, str] | None = None,
    *,
    execution_os: str | None = None,
) -> dict[str, str]:
    """Return a helper child env safe for *execution_os*, refusing mismatched context."""
    target_os = execution_os or os.name
    source = dict(os.environ if env is None else env)
    context = (source.get("COPILOT_EXTENSIONS_CONTEXT") or "").strip()
    if target_os == "posix":
        if context and is_windows_form_path(context):
            raise _context_mismatch_error(
                "Credential helper runtime context uses a Windows-form path in a POSIX "
                "execution environment; resolve the scoped helper in the target environment."
            )
        for key in _MISMATCHED_RUNTIME_ENV_VARS:
            value = source.get(key)
            if value and is_windows_form_path(value):
                source.pop(key, None)
        userprofile = (source.get("USERPROFILE") or "").strip()
        if userprofile and is_windows_form_path(userprofile):
            source.pop("USERPROFILE", None)
    elif target_os == "nt":
        if context and is_posix_only_path(context):
            raise _context_mismatch_error(
                "Credential helper runtime context uses a POSIX path in a Windows "
                "execution environment; resolve the scoped helper in the target environment."
            )
    return source


def resolve_helper_command(
    command: str,
    *,
    env: Mapping[str, str] | None = None,
    execution_os: str | None = None,
    home: Path | None = None,
) -> tuple[str, dict[str, str]]:
    """Resolve *command* and child env for the execution environment calling the provider.

    Raises :class:`~agent_worktrees.providers.base.ProviderError` with
    ``error_kind="token_command_context_mismatch"`` when *command* carries a
    mismatched-OS runtime marker or helper path that cannot be safely resolved
    in the execution environment. All paths are omitted from raised diagnostics.
    """
    target_os = execution_os or os.name
    helper_env = sanitize_helper_environment(env, execution_os=target_os)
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
                raise _context_mismatch_error(
                    "Credential helper command references an unreadable Windows-form path "
                    "or runtime marker in a POSIX execution environment; resolve the scoped "
                    "helper in the target environment before pushing."
                )
            rebuilt.append(_format_posix_path(resolved, quote))
            cursor = match.end()
        rebuilt.append(stripped[cursor:])
        return "".join(rebuilt), helper_env

    if target_os == "nt":
        first = stripped.split(None, 1)[0].strip("'\"")
        if is_posix_only_path(first) and not Path(first).exists():
            raise _context_mismatch_error(
                "Credential helper command references a POSIX-only path in a Windows "
                "execution environment; resolve the scoped helper in the target environment."
            )

    return stripped, helper_env


def preflight_provider_credentials(
    repo_slug: str | None,
    prcfg: object,
    *,
    env: Mapping[str, str] | None = None,
    execution_os: str | None = None,
    home: Path | None = None,
) -> str | None:
    """Validate/resolve scoped provider credentials before pushing a PR branch.

    - When ``pr.token_command`` is configured, validates execution-environment
      compatibility and resolves the token before any Git push.
    - When ``pr.provider == "github"`` without ``token_command``/``token_env``,
      validates any explicitly configured ``repos.yaml`` account selection so a
      missing or ambiguous scoped credential refuses before pushing.
    - Unconfigured ambient flows remain untouched.
    """
    from . import base

    cmd = (getattr(prcfg, "token_command", "") or "").strip()
    if cmd:
        if env is not None or execution_os is not None or home is not None:
            resolve_helper_command(cmd, env=env, execution_os=execution_os, home=home)
        return base.resolve_token(prcfg)

    token_env = (getattr(prcfg, "token_env", "") or "").strip()
    if token_env:
        return base.resolve_token(prcfg)

    if (getattr(prcfg, "provider", "") or "") != "github" or not repo_slug:
        return None

    from .. import git_ops
    from ..github_credentials import account_selection
    from ..repos_registry_reader import RepositoryResolutionError

    try:
        selection = account_selection(repo_slug)
    except RepositoryResolutionError as exc:
        raise base.ProviderError(str(exc)) from exc
    if not selection.configured or not selection.login:
        return None
    active = git_ops.active_gh_account()
    if active and active.casefold() == selection.login.casefold():
        return None
    try:
        return git_ops.gh_token_for_target(selection)
    except git_ops.AccountCredentialError as exc:
        raise base.ProviderError(str(exc)) from exc


def cached_preflight_token(cmd: str, token_env: str) -> str | None:
    """Return a preflighted token matching ``(cmd, token_env)`` inside an active scope."""
    cached = _PREFLIGHT_TOKEN.get()
    if cached is not None and cached[0] == cmd and cached[1] == token_env:
        return cached[2]
    return None


def preflight_scope(func: Any) -> Any:
    """Scope a preflighted credential token strictly to one ``create_pr`` invocation."""
    import functools

    @functools.wraps(func)
    def wrapped(*args: Any, **kwargs: Any) -> Any:
        reset_token = _PREFLIGHT_TOKEN.set(None)
        try:
            return func(*args, **kwargs)
        finally:
            _PREFLIGHT_TOKEN.reset(reset_token)

    return wrapped


def create_pr_credential_preflight(
    repo_slug: str | None,
    prcfg: Any,
    *,
    open_pr: bool | None,
    target_pr: Any,
    new: bool,
) -> str | None:
    """Return an error string if ``create_pr`` should refuse before pushing, else ``None``.

    When a token is resolved for ``prcfg.token_command``, caches it in the enclosing
    ``preflight_scope`` so provider open and head observation reuse it without
    re-invoking the helper.
    """
    from .base import ProviderError

    _PREFLIGHT_TOKEN.set(None)
    if not (prcfg.auto_open if open_pr is None else open_pr):
        return None
    if not (new or target_pr is None or getattr(target_pr, "number", None) is None):
        return None
    try:
        tok = preflight_provider_credentials(repo_slug, prcfg)
    except ProviderError as exc:
        return str(exc)
    cmd = (getattr(prcfg, "token_command", "") or "").strip()
    token_env = (getattr(prcfg, "token_env", "") or "").strip()
    if cmd and tok:
        _PREFLIGHT_TOKEN.set((cmd, token_env, tok))
    return None
