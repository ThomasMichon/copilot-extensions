"""Sanitized inherited ``PATH`` propagation and owner-repo child env helpers.

Pure standard library so lightweight clients (such as :mod:`agent_mcp.sockio`)
can sanitize and propagate the invoking Copilot launch's ``PATH`` without
importing ``asyncio`` or the heavy bridge stack.
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

REPO_INDEPENDENT_VAULT_ENV = "AGENT_VAULT_REPO_INDEPENDENT"


def _norm_case(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _canonical(path: str) -> str:
    return os.path.normcase(os.path.realpath(os.path.abspath(path)))


def _is_under_one(candidate: str, root: str) -> bool:
    norm_cand = candidate.rstrip("\\/")
    norm_root = root.rstrip("\\/")
    return norm_cand == norm_root or norm_cand.startswith(norm_root + os.sep)


def _is_under(candidate: str, root: str) -> bool:
    """True when either lexical or canonical (symlink-resolved) target is inside ``root``."""
    cand_lex, root_lex = _norm_case(candidate), _norm_case(root)
    if _is_under_one(cand_lex, root_lex):
        return True
    cand_real, root_real = _canonical(candidate), _canonical(root)
    return (
        _is_under_one(cand_real, root_real)
        or _is_under_one(cand_real, root_lex)
        or _is_under_one(cand_lex, root_real)
    )


def _enclosing_workspace_root(path: Path) -> Path:
    """Expand a nested checkout directory to its enclosing ``.git`` repo root when present."""
    current = path if path.is_dir() else path.parent
    for candidate in (current, *current.parents):
        if os.path.lexists(candidate / ".git"):
            return candidate
    return path


def _trusted_fallback_path() -> str:
    """Minimal OS system PATH used when every inherited entry was rejected."""
    if sys.platform == "win32":
        windir = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
        return os.path.join(windir, "System32")
    return "/usr/bin:/bin"


def resolve_execution_cwd(
    owner_repo: str | None,
    owner_repo_root: Path | None,
    default_home: Path,
) -> str:
    """Return an explicit, isolated working directory for a bridge child process.

    - Repo-originated bridges (``owner_repo is not None``) require an existing
      ``owner_repo_root``; missing roots fail closed instead of inheriting a
      potentially conflicting caller checkout.
    - Machine-hoisted bridges (``owner_repo is None``) always run in
      ``default_home`` (created if absent) so they never inherit a checkout CWD.
    """
    if owner_repo is not None:
        if owner_repo_root is None or not owner_repo_root.is_dir():
            raise RuntimeError(
                f"owner repository {owner_repo!r} root is unavailable for bridge execution"
            )
        return str(owner_repo_root)
    default_home.mkdir(parents=True, exist_ok=True)
    return str(default_home)


def _broadly_writable_roots() -> list[str]:
    roots: list[str] = []
    for raw in (tempfile.gettempdir(), os.environ.get("TEMP"), os.environ.get("TMP")):
        if raw and Path(raw).is_absolute():
            roots.append(raw)
    if sys.platform == "win32":
        public = os.environ.get("PUBLIC")
        if public and Path(public).is_absolute():
            roots.append(public)
        windir = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
        if windir and Path(windir).is_absolute():
            roots.append(os.path.join(windir, "Temp"))
    else:
        roots.extend(("/tmp", "/var/tmp"))
    return roots


def _is_broadly_writable(entry: Path, writable_roots: Sequence[str]) -> bool:
    entry_str = str(entry)
    for root in writable_roots:
        if _is_under(entry_str, root):
            return True
    if sys.platform != "win32":
        for ancestor in (entry, *entry.parents):
            try:
                mode = ancestor.stat().st_mode
            except OSError:
                break
            if bool(mode & stat.S_IWOTH):
                # Reject world-writable directories and any directory under a
                # non-sticky world-writable ancestor (whose children can be replaced).
                if ancestor == entry or not bool(mode & stat.S_ISVTX):
                    return True
    return False


def sanitize_inherited_path(
    raw_path: str | None,
    *,
    workspace_roots: Sequence[Path | str] = (),
) -> str:
    """Filter untrusted entries out of an inherited ``PATH`` string.

    Preserves trusted absolute directories in order while removing:
    - empty segments and relative paths (such as ``.`` or ``./bin``);
    - directories equal to or inside any active workspace/repository root;
    - broadly writable directories (world-writable POSIX dirs, temp/public dirs).
    """
    if not raw_path:
        return ""
    excluded_workspaces: list[str] = []
    for root in workspace_roots:
        if not root:
            continue
        p = Path(root)
        if not p.is_absolute():
            continue
        excluded_workspaces.append(str(p))
        enclosing = _enclosing_workspace_root(p)
        if str(enclosing) != str(p):
            excluded_workspaces.append(str(enclosing))
    writable_roots = _broadly_writable_roots()
    seen: set[str] = set()
    kept: list[str] = []
    for raw_item in raw_path.split(os.pathsep):
        item = raw_item.strip().strip('"')
        if not item:
            continue
        candidate = Path(item)
        if not candidate.is_absolute():
            continue
        if any(_is_under(item, ws) for ws in excluded_workspaces):
            continue
        if _is_broadly_writable(candidate, writable_roots):
            continue
        key = _canonical(item)
        if key in seen:
            continue
        seen.add(key)
        kept.append(item)
    return os.pathsep.join(kept)


def merge_sanitized_path(
    base_path: str | None,
    caller_path: str | None,
    *,
    workspace_roots: Sequence[Path | str] = (),
) -> str:
    """Merge a sanitized invoking-Copilot ``PATH`` ahead of ``base_path``."""
    parts = [
        sanitize_inherited_path(caller_path, workspace_roots=workspace_roots),
        sanitize_inherited_path(base_path, workspace_roots=workspace_roots),
    ]
    combined = os.pathsep.join(part for part in parts if part)
    return sanitize_inherited_path(combined, workspace_roots=workspace_roots)


def build_child_env(
    base_env: Mapping[str, str],
    *,
    caller_path: str | None = None,
    owner_repo: str | None = None,
    owner_repo_root: Path | None = None,
    workspace_roots: Sequence[Path | str] = (),
) -> dict[str, str]:
    """Construct a child environment with sanitized ``PATH`` and vault scope.

    - Propagates sanitized ``caller_path`` ahead of ``base_env['PATH']`` so
      tools visible to the invoking Copilot launch (e.g. ``agent-vault``,
      ``uv``, ``node``) resolve reliably inside ``agent-mcp`` and its children.
    - For machine-hoisted bridges (``owner_repo is None``), sets
      ``AGENT_VAULT_REPO_INDEPENDENT=1`` so bare ``agent-vault`` commands
      resolve to the machine's default vault rather than an incidental checkout.
    - For repo-originated bridges (``owner_repo is not None``), removes
      ``AGENT_VAULT_REPO_INDEPENDENT`` so repo context stays authoritative.
    """
    env = dict(base_env)
    roots: list[Path | str] = list(workspace_roots)
    if owner_repo_root is not None:
        roots.append(owner_repo_root)
    merged = merge_sanitized_path(env.get("PATH"), caller_path, workspace_roots=roots)
    # Never leave an unsanitized PATH in env when every entry was rejected.
    env["PATH"] = merged if merged else _trusted_fallback_path()
    if sys.platform == "win32":
        env["NoDefaultCurrentDirectoryInExePath"] = "1"
    if owner_repo is None:
        env[REPO_INDEPENDENT_VAULT_ENV] = "1"
    else:
        env.pop(REPO_INDEPENDENT_VAULT_ENV, None)
    return env
