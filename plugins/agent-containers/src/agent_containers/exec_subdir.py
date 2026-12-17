"""Validated relative subdirectory targeting for ``agent-containers exec``."""

from __future__ import annotations

import os
import posixpath
import re
import shlex

AGENT_CONTAINERS_EXEC_SUBDIR_ENV = "AGENT_CONTAINERS_EXEC_SUBDIR"

_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SHELL_WORD = r"""(?:[^'"\\\s;&|<>()]|'[^']*'|"[^"\\]*(?:\\.[^"\\]*)*"|\\.)+"""
_EMBEDDED_CD_RE = re.compile(
    rf"(^|[;\n]\s*|&&\s*)cd\s+(?:--\s+)?{_SHELL_WORD}(\s*(?:&&|;)\s*)",
)


def normalize_exec_subdir(raw: str | None) -> str | None:
    """Validate and normalize a repository-relative POSIX subdirectory path."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} must be a string")
    if _CONTROL_RE.search(raw):
        raise ValueError(f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} contains control characters")
    value = raw.strip()
    if not value:
        return None
    if _WINDOWS_DRIVE_RE.match(value):
        raise ValueError(
            f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} must be relative, not drive-qualified"
        )
    if value.startswith("/") or value.startswith("\\"):
        raise ValueError(f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} must be relative, not rooted")
    normalized = value.replace("\\", "/").rstrip("/")
    if not normalized:
        raise ValueError(f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} must name a subdirectory")
    segments = [segment for segment in normalized.split("/") if segment]
    if any(segment in (".", "..") for segment in segments):
        raise ValueError(
            f"{AGENT_CONTAINERS_EXEC_SUBDIR_ENV} cannot contain '.' or '..' traversal"
        )
    return "/".join(segments)


def resolve_exec_subdir() -> str | None:
    """Read and validate ``AGENT_CONTAINERS_EXEC_SUBDIR`` from the environment."""
    return normalize_exec_subdir(os.environ.get(AGENT_CONTAINERS_EXEC_SUBDIR_ENV))


def retarget_exec_subdir(acp_command: str, workspace_folder: str, subdir: str | None) -> str:
    """Retarget *acp_command* into *subdir* under *workspace_folder* with symlink guarding."""
    rel = normalize_exec_subdir(subdir)
    if not rel:
        return acp_command
    if (
        not isinstance(workspace_folder, str)
        or not workspace_folder.startswith("/")
        or "\0" in workspace_folder
    ):
        raise ValueError("exec subdir targeting requires an absolute POSIX workspace_folder")
    base = posixpath.normpath(workspace_folder)
    target_cwd = posixpath.normpath(posixpath.join(base, rel))
    prefix = base.rstrip("/") + "/"
    if not target_cwd.startswith(prefix):
        raise ValueError(f"subdir '{rel}' escapes workspace root '{workspace_folder}'")
    root_q = shlex.quote(base)
    sub_q = shlex.quote(target_cwd)
    guard = (
        f"(_ab_root=$(cd -P -- {root_q} && pwd -P) && "
        f"_ab_sub=$(cd -P -- {sub_q} && pwd -P) && "
        'case "$_ab_sub" in "$_ab_root"/*) ;; '
        '*) echo "subdir escapes workspace root" >&2; exit 1 ;; esac) '
        '|| { echo "subdir resolution failed" >&2; exit 1; } && '
        f"cd -- {sub_q} && "
    )
    matches = list(_EMBEDDED_CD_RE.finditer(acp_command))
    if matches:
        last = matches[-1]
        return acp_command[:last.start()] + last.group(1) + guard + acp_command[last.end():]
    return f"{guard}{acp_command}"
